import asyncio
import logging
import os
import re
import tempfile
from contextlib import suppress
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, CopyTextButton, ForceReply,
                           InlineKeyboardButton, InlineKeyboardMarkup, Message)
from dotenv import load_dotenv
from PIL.Image import DecompressionBombError as ImageError

from packet import MAX_PHOTO, normalize_image, packet_chunks, short_packet

ROOT = Path(__file__).resolve().parent
ACTION = 'Разбери приложенное ТЗ. Если данных достаточно, построй векторный чертёж и отправь PDF. Иначе задай уточняющие вопросы.'
MENU = InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='📐 Сделать чертёж', callback_data='make')]])
def edit(order):
    return InlineKeyboardMarkup(inline_keyboard=[
        [InlineKeyboardButton(text='✅ ТЗ готово', callback_data=f'done:{order}')],
        [InlineKeyboardButton(text='Отменить черновик', callback_data=f'cancel:{order}')],
    ])


SCHEMA = '''
CREATE TABLE IF NOT EXISTS orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT, chat INTEGER NOT NULL,
    status TEXT NOT NULL DEFAULT 'draft', admin_message INTEGER
);
CREATE UNIQUE INDEX IF NOT EXISTS active_draft ON orders(chat) WHERE status = 'draft';
CREATE TABLE IF NOT EXISTS result_prompts (
    message_id INTEGER PRIMARY KEY, order_id INTEGER NOT NULL REFERENCES orders(id)
);
CREATE TABLE IF NOT EXISTS items (
    order_id INTEGER NOT NULL REFERENCES orders(id), message_id INTEGER NOT NULL,
    text TEXT NOT NULL, path TEXT, PRIMARY KEY(order_id, message_id)
);
'''


class Intake:
    def __init__(self, bot, admin, db, storage, font):
        self.bot, self.admin, self.db, self.storage, self.font = bot, admin, db, storage, font
        self.lock = asyncio.Lock()
        self.router = Router()
        r = self.router
        r.message.register(self.start, CommandStart(), F.chat.type == 'private')
        r.message.register(self.retry, Command('retry'), F.chat.type == 'private')
        r.callback_query.register(self.callback, F.data.regexp(r'^(make|(done|cancel|keep|discard):[0-9]+)$'),
                                  F.message.chat.type == 'private')
        r.callback_query.register(self.ask_result, F.data.regexp(r'^result:[0-9]+$'),
                                  F.message.chat.type == 'private')
        r.message.register(self.receive, F.chat.type == 'private')

    async def one(self, sql, args=()):
        async with self.db.execute(sql, args) as rows:
            return await rows.fetchone()

    async def all(self, sql, args=()):
        async with self.db.execute(sql, args) as rows:
            return await rows.fetchall()

    async def draft(self, chat):
        return await self.one("SELECT id FROM orders WHERE chat=? AND status='draft'", (chat,))

    async def start(self, m: Message):
        await m.answer('Соберу условие и фотографии в одну заявку по инженерной графике.', reply_markup=MENU)

    async def callback(self, q: CallbackQuery):
        await q.answer()
        m = q.message
        async with self.lock:
            draft = await self.draft(m.chat.id)
            action, _, target = q.data.partition(':')
            if action == 'make':
                if draft is None:
                    await self.db.execute('INSERT INTO orders(chat) VALUES (?)', (m.chat.id,))
                    await self.db.commit()
                    draft = await self.draft(m.chat.id)
                await m.answer('Пришлите тексты и фото, можно альбомами. Мелкие размеры лучше прислать крупным планом или как файл JPEG/PNG. '
                               'Укажите вариант, а если известно — формат, масштаб и нужные виды. Материалы получит оператор для обработки в нейросети. '
                               'Не присылайте личные данные. После отправки всех вложений нажмите «ТЗ готово».', reply_markup=edit(draft["id"]))
                return
            if draft is None or str(draft['id']) != target:
                await m.answer('Эта кнопка относится к уже закрытому черновику.', reply_markup=MENU)
                return
            order = draft['id']
            if action == 'cancel':
                await m.answer('Удалить все материалы черновика?', reply_markup=InlineKeyboardMarkup(inline_keyboard=[[
                    InlineKeyboardButton(text='Удалить', callback_data=f'discard:{order}'), InlineKeyboardButton(text='Продолжить', callback_data=f'keep:{order}')]]))
            elif action == 'keep':
                await m.answer('Продолжайте отправлять ТЗ.', reply_markup=edit(order))
            elif action == 'discard':
                items = await self.all('SELECT path FROM items WHERE order_id=?', (order,))
                await self.db.execute('DELETE FROM items WHERE order_id=?', (order,))
                await self.db.execute('DELETE FROM orders WHERE id=?', (order,))
                await self.db.commit()
                for item in items:
                    if item['path']:
                        Path(item['path']).unlink(missing_ok=True)
                await m.answer('Черновик удалён.', reply_markup=MENU)
            elif not await self.one('SELECT 1 FROM items WHERE order_id=? LIMIT 1', (order,)):
                await m.answer('ТЗ пока пустое. Пришлите текст или фотографию.', reply_markup=edit(order))
            else:
                await self.db.execute("UPDATE orders SET status='queued' WHERE id=?", (order,))
                await self.db.commit()
                await m.answer(f'Ваш чертёж принят в работу. Заявка №{order}.', reply_markup=MENU)

    async def ask_result(self, q: CallbackQuery):
        if q.from_user.id != self.admin or q.message.chat.id != self.admin:
            await q.answer('Только для администратора.', show_alert=True)
            return
        async with self.lock:
            order = await self.one("SELECT id FROM orders WHERE id=? AND admin_message=? AND status='delivered'",
                                   (int(q.data.split(':')[1]), q.message.message_id))
            if not order:
                await q.answer('Карточка недоступна.', show_alert=True)
                return
            await q.answer()
            prompt = await q.message.answer(
                f'Заявка №{order["id"]}: прикрепи готовый PDF ответом на это сообщение.',
                reply_markup=ForceReply(force_reply=True, input_field_placeholder='Прикрепи готовый PDF'))
            await self.db.execute('INSERT INTO result_prompts(message_id, order_id) VALUES (?,?)',
                                  (prompt.message_id, order['id']))
            await self.db.commit()

    async def receive(self, m: Message):
        async with self.lock:
            if m.chat.id == self.admin and m.document and (
                    m.document.mime_type == 'application/pdf' or (m.document.file_name or '').lower().endswith('.pdf')):
                explicit = re.fullmatch(r'№\s*([1-9][0-9]{0,17})', (m.caption or '').strip())
                order = None
                if m.reply_to_message:
                    order = await self.one("SELECT * FROM orders WHERE status='delivered' AND (admin_message=? OR id=(SELECT order_id FROM result_prompts WHERE message_id=?))", (m.reply_to_message.message_id,)*2)
                if explicit:
                    number = int(explicit[1])
                    if order and order['id'] != number:
                        await m.answer('Номер в подписи не совпадает с заявкой в ответе. PDF не отправлен.')
                        return
                    if not order:
                        order = await self.one("SELECT * FROM orders WHERE id=? AND status='delivered'", (number,))
                if not order:
                    await m.answer('PDF не отправлен: не удалось определить заявку. Нажми «Ответить» на карточке ТЗ и прикрепи PDF. Или загрузи файл с подписью «№1», заменив 1 на номер заявки.')
                    return
                try:
                    await self.bot.send_document(order['chat'], m.document.file_id, caption=f'Готовый чертёж по заявке №{order["id"]}')
                except TelegramAPIError:
                    await m.answer('Не удалось отправить PDF пользователю.')
                else:
                    await m.answer(f'Чертёж по заявке №{order["id"]} отправлен.')
                return
            draft = await self.draft(m.chat.id)
            if not draft:
                if not m.media_group_id:
                    await m.answer('Сначала нажмите «Сделать чертёж».', reply_markup=MENU)
                return
            order = draft['id']
            if await self.one('SELECT 1 FROM items WHERE order_id=? AND message_id=?', (order, m.message_id)):
                return
            text = m.text or m.caption or ''
            path = None
            attachment = m.photo[-1] if m.photo else m.document
            if attachment:
                if m.document and not (m.document.file_name or '').lower().endswith(('.png', '.jpeg', '.jpg')):
                    await m.answer('Принимаю текст, фото и изображения JPEG/PNG. Этот файл не добавлен.')
                    return
                if (attachment.file_size or 0) > MAX_PHOTO:
                    await m.answer('Файл больше 20 МБ и не добавлен. Уменьшите его и пришлите снова.')
                    return
                path = self.storage / f'{order}-{m.message_id}.png'
                try:
                    with tempfile.TemporaryFile() as raw:
                        await self.bot.download(attachment, destination=raw)
                        await asyncio.to_thread(normalize_image, raw, path)
                except (TelegramAPIError, OSError, ValueError, TimeoutError, ImageError):
                    path.unlink(missing_ok=True)
                    await m.answer('Не удалось добавить изображение. Пришлите его ещё раз как JPEG или PNG.')
                    return
            elif not m.text:
                await m.answer('Принимаю только текст и фотографии. Это сообщение не добавлено.')
                return
            await self.db.execute('INSERT INTO items VALUES (?,?,?,?)', (order, m.message_id, text, str(path) if path else None))
            await self.db.commit()
            if not m.media_group_id:
                await m.answer('Добавлено в ТЗ.', reply_markup=edit(order))

    async def retry(self, m: Message):
        if m.chat.id != self.admin:
            return
        args = m.text.split()
        if len(args) != 2 or not args[1].isascii() or not args[1].isdigit() or len(args[1]) > 18:
            await m.answer('Формат: /retry 42')
            return
        async with self.lock:
            cursor = await self.db.execute("UPDATE orders SET status='queued' WHERE id=? AND status='failed'", (int(args[1]),))
            await self.db.commit()
        await m.answer('Поставлено в очередь.' if cursor.rowcount else 'Не найдена заявка с ошибкой отправки.')

    async def deliver(self, order, items):
        keys = InlineKeyboardMarkup(inline_keyboard=[[
            InlineKeyboardButton(text=f'📎 Отправить готовый PDF · №{order}', callback_data=f'result:{order}')], [
            InlineKeyboardButton(text='Скопировать команду для ИИ', copy_text=CopyTextButton(text=ACTION))]])
        text = short_packet(items)
        if text:
            return await self.bot.send_message(self.admin, text, reply_markup=keys)
        chunks = await asyncio.to_thread(lambda: list(packet_chunks(items, self.font)))
        first = None
        for i, part in enumerate(chunks, 1):
            suffix = f'-{i}' if len(chunks) > 1 else ''
            sent = await self.bot.send_document(
                self.admin, BufferedInputFile(part, filename=f'TZ-{order}{suffix}.pdf'),
                caption=f'ТЗ №{order}' + (f' · часть {i}/{len(chunks)}' if suffix else '') +
                ('\nПерешли в @graf12_bot. Готовый PDF пришли ответом на эту карточку.' if i == 1 else ''),
                reply_markup=keys if i == 1 else None)
            first = first or sent
        return first

    async def worker(self):
        while True:
            async with self.lock:
                row = await self.one("SELECT id FROM orders WHERE status='queued' ORDER BY id LIMIT 1")
                if row:
                    order = row['id']
                    items = await self.all('SELECT * FROM items WHERE order_id=? ORDER BY message_id', (order,))
                    await self.db.execute("UPDATE orders SET status='sending' WHERE id=?", (order,))
                    await self.db.commit()
            if not row:
                await asyncio.sleep(1)
                continue
            try:
                message = await self.deliver(order, items)
            except Exception as e:
                logging.error('Delivery of order %s failed: %s', order, type(e).__name__)
                async with self.lock:
                    await self.db.execute("UPDATE orders SET status='failed' WHERE id=?", (order,))
                    await self.db.commit()
                if isinstance(e, TelegramRetryAfter):
                    await asyncio.sleep(e.retry_after)
                with suppress(TelegramAPIError):
                    await self.bot.send_message(self.admin, f'Не удалось доставить ТЗ №{order}. Проверь чат на дубликаты и повтори: /retry {order}')
            else:
                async with self.lock:
                    await self.db.execute("UPDATE orders SET status='delivered', admin_message=? WHERE id=?", (message.message_id, order))
                    await self.db.commit()


def font_path():
    for candidate in (os.getenv('FONT_PATH'), '/System/Library/Fonts/Supplemental/Arial.ttf',
                      '/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf'):
        if candidate and Path(candidate).is_file():
            return candidate
    raise SystemExit('Укажи путь к TTF-шрифту с кириллицей в FONT_PATH.')


async def main():
    load_dotenv(ROOT / '.env')
    token, admin = os.getenv('BOT_TOKEN', ''), os.getenv('ADMIN_ID', '')
    if not token or not admin.isdecimal() or int(admin) <= 0:
        raise SystemExit('Заполни BOT_TOKEN и ADMIN_ID в .env')
    hermes_env = Path.home() / '.hermes/profiles/graf/.env'
    if hermes_env.is_file() and token in hermes_env.read_text():
        raise SystemExit('Нужен отдельный токен: текущий уже используется Hermes.')
    storage = ROOT / 'data' / 'images'
    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with Bot(token) as bot, aiosqlite.connect(storage.parent / 'orders.db') as db:
        db.row_factory = aiosqlite.Row
        await db.executescript(SCHEMA)
        await db.execute("UPDATE orders SET status='failed' WHERE status='sending'")
        await db.commit()
        intake = Intake(bot, int(admin), db, storage, font_path())
        dp = Dispatcher()
        dp.include_router(intake.router)
        worker = asyncio.create_task(intake.worker())
        try:
            await dp.start_polling(bot, handle_as_tasks=False, allowed_updates=dp.resolve_used_update_types())
        finally:
            worker.cancel()
            with suppress(asyncio.CancelledError):
                await worker


if __name__ == '__main__':
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO)
    asyncio.run(main())
