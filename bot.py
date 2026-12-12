import asyncio
import logging
import os
import re
import smtplib
import ssl
from email.message import EmailMessage
import tempfile
from contextlib import suppress
from pathlib import Path

import aiosqlite
from aiogram import Bot, Dispatcher, F, Router
from aiogram.exceptions import TelegramAPIError, TelegramRetryAfter
from aiogram.filters import Command, CommandStart
from aiogram.types import (BufferedInputFile, CallbackQuery, CopyTextButton, ForceReply,
                           InlineKeyboardButton, InlineKeyboardMarkup, BotCommand, Message)
from dotenv import load_dotenv
from PIL.Image import DecompressionBombError as ImageError

from illustration import illustrated_messages
from packet import MAX_PHOTO, normalize_image, save_pdf, packet_chunks, short_packet

ROOT = Path(__file__).resolve().parent
ACTION = 'Разбери приложенное ТЗ. Если данных достаточно, построй векторный чертёж и отправь PDF. Иначе задай уточняющие вопросы.'
def buttons(*rows):
    return InlineKeyboardMarkup(inline_keyboard=[[
        InlineKeyboardButton(text=text, callback_data=data) for text, data in row] for row in rows])


MENU = buttons([('📐 Сделать готовый чертёж', 'rules')])
RULES = (
    '<b>📐 Чертёжная · инженерная графика</b>\n\n'
    'Подготовим векторный PDF по вашему заданию: виды, разрезы и другие учебные чертежи. '
    'Файл можно распечатать для перерисовки.\n\n'
    '<b>Главное правило: одна заявка — одна работа.</b> '
    'Если у вас несколько заданий или вариантов, оформите их отдельно. '
    'Несколько фото и PDF одной работы отправлять можно.\n\n'
    '<b>Как заказать</b>\n1. Пришлите условие, вариант и читаемые фото или PDF.\n'
    '2. Нажмите «ТЗ готово».{payment}\n'
    '3. Получите PDF в этом чате. администратор обрабатывает заявки вручную: '
    'подготовка может занять до 1 часа после принятия полного ТЗ.\n\n'
    '<b>{price}</b> В каждый заказ входят 3 правки в рамках исходного ТЗ. '
    'Новый вариант или другая работа — отдельная заявка.'
)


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
CREATE TABLE IF NOT EXISTS free_claims (chat INTEGER PRIMARY KEY);
CREATE TABLE IF NOT EXISTS payments (
    order_id INTEGER PRIMARY KEY REFERENCES orders(id),
    receipt TEXT, kind TEXT, receipt_key TEXT UNIQUE, admin_notice INTEGER,
    emailed INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS receipt_prompts (chat INTEGER NOT NULL, message_id INTEGER NOT NULL,
    order_id INTEGER NOT NULL REFERENCES orders(id), PRIMARY KEY(chat, message_id));
CREATE TABLE IF NOT EXISTS revisions (
    order_id INTEGER NOT NULL REFERENCES orders(id),
    number INTEGER NOT NULL, text TEXT NOT NULL, PRIMARY KEY(order_id, number)
);
CREATE TABLE IF NOT EXISTS revision_prompts (
    chat INTEGER NOT NULL, message_id INTEGER NOT NULL, order_id INTEGER NOT NULL,
    version INTEGER NOT NULL, PRIMARY KEY(chat, message_id)
);
CREATE TABLE IF NOT EXISTS items (
    order_id INTEGER NOT NULL REFERENCES orders(id), message_id INTEGER NOT NULL,
    text TEXT NOT NULL, path TEXT, PRIMARY KEY(order_id, message_id)
);
'''


class Intake:
    def __init__(self, bot, admin, db, storage, font, mail=None):
        self.bot, self.admin, self.db, self.storage, self.font = bot, admin, db, storage, font
        self.mail = mail
        self.lock = asyncio.Lock()
        self.router = Router()
        r = self.router
        r.message.register(self.start, CommandStart(), F.chat.type == 'private')
        r.message.register(self.show_revisions, Command('revisions'), F.chat.type == 'private')
        r.message.register(self.retry, Command('retry'), F.chat.type == 'private')
        r.callback_query.register(self.callback, F.data.regexp(r'^(make|(done|cancel|keep|discard):[0-9]+)$'),
                                  F.message.chat.type == 'private')
        r.callback_query.register(self.ask_result, F.data.regexp(r'^result:[0-9]+$'),
                                  F.message.chat.type == 'private')
        r.message.register(self.rules_command, Command('draw', 'help'), F.chat.type == 'private')
        r.message.register(self.orders, Command('orders'), F.chat.type == 'private')
        r.message.register(self.payment_help, Command('paysupport'), F.chat.type == 'private')
        r.callback_query.register(self.actions, F.data.regexp(r'^(rules|(pay|approve|reject|rev):[0-9]{1,18})$'),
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
        price = 'Первая работа бесплатно.' if self.mail else 'Сейчас все чертежи бесплатны.'
        await m.answer('<b>📐 Чертёжная</b>\nПодготовим PDF по вашему заданию по инженерной графике. '
                       f'{price}\n\n/draw — правила и заказ\n/orders — мои заявки\n'
                       '/paysupport — помощь с оплатой', parse_mode='HTML', reply_markup=MENU)

    async def rules_command(self, m):
        rules = RULES.format(
            price='Первый чертёж бесплатно, далее 50 ₽ за работу.' if self.mail else 'Сейчас все чертежи бесплатны.',
            payment=' Для платного заказа сделайте перевод и пришлите чек.' if self.mail else '')
        await m.answer(rules, parse_mode='HTML', reply_markup=buttons([('➕ Начать заявку', 'make')]))

    async def payment_help(self, m):
        if not self.mail:
            await m.answer('Сейчас все чертежи бесплатны. Оплата и чек не нужны.', reply_markup=MENU)
            return
        support = os.getenv('SUPPORT_CONTACT', '').strip()
        await m.answer('По вопросам оплаты и возврата укажите номер заявки. ' +
                       (f'Поддержка: {support}' if support else 'Если платёж ожидает проверки, администратор получит уведомление.'))

    async def orders(self, m):
        rows = await self.all('SELECT id, status FROM orders WHERE chat=? ORDER BY id DESC LIMIT 10', (m.chat.id,))
        labels = dict(draft='Черновик', unpaid='Ожидает оплаты', review='Платёж на проверке',
                      queued='Принята', sending='Принята', failed='Принята, администратор проверяет доставку',
                      delivered='В работе', complete='PDF отправлен')
        if not rows:
            await m.answer('Заявок пока нет.', reply_markup=MENU)
        for row in rows:
            n, status = row['id'], row['status']
            keys = None
            if status == 'unpaid':
                keys = buttons([('💳 Реквизиты и чек', f'pay:{n}')])
            elif status == 'complete':
                keys = buttons([('✏️ Запросить правку', f'rev:{n}')])
            await m.answer(f'№{n} · {labels.get(status, status)}', reply_markup=keys)

    async def actions(self, q):
        m = q.message
        if q.data == 'rules':
            await q.answer()
            await self.rules_command(m)
            return
        action, number = q.data.split(':')
        order = int(number)
        async with self.lock:
            row = await self.one('SELECT * FROM orders WHERE id=?', (order,))
            staff = action in ('approve', 'reject')
            if not row or (staff and (q.from_user.id != self.admin or m.chat.id != self.admin)) or (
                    not staff and row['chat'] != q.from_user.id):
                await q.answer('Заявка недоступна.', show_alert=True)
                return
            if staff:
                payment = await self.one('SELECT * FROM payments WHERE order_id=? AND receipt IS NOT NULL', (order,))
                if not payment or row['status'] != 'review' or payment['admin_notice'] != m.message_id:
                    await q.answer('Этот чек уже обработан или карточка устарела.', show_alert=True)
                    return
                if action == 'approve':
                    await self.db.execute("UPDATE orders SET status='queued' WHERE id=?", (order,))
                    text = f'✅ Оплата одобрена. Ваш чертёж по заявке №{order} принят в работу.'
                else:
                    await self.db.execute("UPDATE orders SET status='unpaid' WHERE id=?", (order,))
                    await self.db.execute('UPDATE payments SET receipt=NULL, kind=NULL, receipt_key=NULL, admin_notice=NULL WHERE order_id=?', (order,))
                    text = f'Оплату по заявке №{order} не удалось подтвердить. Не переводите деньги повторно, пока не проверите первый перевод. Можно отправить уточнённый чек.'
                await self.db.commit()
                await q.answer('Решение сохранено')
                with suppress(TelegramAPIError):
                    await m.edit_reply_markup(reply_markup=None)
                with suppress(TelegramAPIError):
                    await self.bot.send_message(row['chat'], text, reply_markup=(
                        buttons([('💳 Реквизиты и чек', f'pay:{order}')]) if action == 'reject' else None))
                return
            if action == 'pay' and row['status'] == 'unpaid' and self.mail:
                await q.answer()
                await self.receipt_prompt(m, order)
                return
            if action == 'rev' and row['status'] == 'complete':
                count = await self.revision_count(order)
                if count < 3:
                    await q.answer()
                    prompt = await m.answer(f'✏️ Правка {count + 1} из 3 · заявка №{order}\n'
                                            'Ответьте одним текстовым сообщением: перечислите все изменения этой правки.',
                                            reply_markup=ForceReply(force_reply=True))
                    await self.db.execute('INSERT INTO revision_prompts VALUES (?,?,?,?)',
                                          (row['chat'], prompt.message_id, order, count))
                    await self.db.commit()
                    return
                await q.answer('Все три правки уже использованы.', show_alert=True)
                return
            await q.answer('Действие больше недоступно. Проверьте /orders.', show_alert=True)

    async def receipt_prompt(self, m, order):
        prompt = await m.answer(
            f'💳 <b>Заявка №{order} · 50 ₽</b>\n\n'
            f'Переведите 50 ₽ по номеру <code>{self.mail["phone"]}</code>\n'
            f'{self.mail["bank"]} · {self.mail["recipient"]}\n\n'
            'Проверьте банк и имя получателя. Ответом на это сообщение прикрепите '
            'чек: фото или PDF. Не присылайте данные карты или коды. '
            'администратор проверит поступление и подтвердит заказ.', parse_mode='HTML',
            reply_markup=ForceReply(force_reply=True, input_field_placeholder='Прикрепите чек'))
        await self.db.execute('INSERT INTO receipt_prompts VALUES (?,?,?)', (m.chat.id, prompt.message_id, order))
        await self.db.commit()

    async def receipt_reply(self, m):
        if not m.reply_to_message:
            return False
        row = await self.one('SELECT p.order_id, o.status FROM receipt_prompts p JOIN orders o ON o.id=p.order_id '
                             'WHERE p.chat=? AND p.message_id=? AND o.chat=?', (m.chat.id, m.reply_to_message.message_id, m.chat.id))
        if not row:
            return False
        if row['status'] != 'unpaid' or not self.mail:
            await m.answer('Чек сейчас не требуется. Статус заявки: /orders.')
            return True
        kind, file = ('photo', m.photo[-1]) if m.photo else ('document', m.document)
        if not file or (kind == 'document' and file.mime_type != 'application/pdf') or (file.file_size or 0) > 10_000_000:
            await m.answer('Пришлите чек фото или PDF не больше 10 МБ ответом на сообщение с реквизитами.')
            return True
        if await self.one('SELECT 1 FROM payments WHERE receipt_key=?', (file.file_unique_id,)):
            await m.answer('Этот файл чека уже использован для другой заявки. Обратитесь через /paysupport.')
            return True
        await self.db.execute('UPDATE payments SET receipt=?, kind=?, receipt_key=?, emailed=0 WHERE order_id=?',
                              (file.file_id, kind, file.file_unique_id, row['order_id']))
        await self.db.execute("UPDATE orders SET status='review' WHERE id=?", (row['order_id'],))
        await self.db.commit()
        await m.answer(f'🧾 Чек по заявке №{row["order_id"]} получен. Оплату проверит администратор.')
        return True

    async def revision_count(self, order):
        return (await self.one('SELECT COUNT(*) AS n FROM revisions WHERE order_id=?', (order,)))['n']

    async def revision_reply(self, m):
        if not m.reply_to_message:
            return False
        row = await self.one('SELECT p.*, o.status FROM revision_prompts p JOIN orders o ON o.id=p.order_id '
                             'WHERE p.chat=? AND p.message_id=?', (m.chat.id, m.reply_to_message.message_id))
        if not row:
            return False
        order = row['order_id']
        count = await self.revision_count(order)
        if row['status'] != 'complete' or count >= 3 or count != row['version']:
            await m.answer('Этот запрос правки уже закрыт. Проверьте /orders.')
        elif not m.text or not m.text.strip():
            await m.answer('Ответьте на запрос правки одним текстовым сообщением.')
        else:
            await self.db.execute('INSERT INTO revisions VALUES (?,?,?)', (order, count + 1, m.text))
            await self.db.execute("UPDATE orders SET status='queued', admin_message=NULL WHERE id=?", (order,))
            await self.db.execute('DELETE FROM result_prompts WHERE order_id=?', (order,))
            await self.db.commit()
            await m.answer(f'✅ Правка {count + 1} из 3 по заявке №{order} сохранена и поставлена в очередь.')
        return True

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
                await m.answer('Пришлите текст, фото или PDF до 20 МБ, можно альбомами. Мелкие размеры лучше прислать крупным планом или как файл JPEG/PNG. '
                               'Укажите вариант, а если известно — формат, масштаб и нужные виды. Материалы получит администратор для обработки. '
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
                await m.answer('ТЗ пока пустое. Пришлите текст, фотографию или PDF.', reply_markup=edit(order))
            else:
                used = await self.one('SELECT 1 FROM free_claims WHERE chat=?', (m.chat.id,))
                if not self.mail or not used:
                    await self.db.execute('INSERT OR IGNORE INTO free_claims VALUES (?)', (m.chat.id,))
                    await self.db.execute("UPDATE orders SET status='queued' WHERE id=?", (order,))
                    await self.db.commit()
                    await m.answer(f'✅ Ваш чертёж принят в работу. Заявка №{order} · бесплатно.', reply_markup=MENU)
                else:
                    await self.db.execute('INSERT INTO payments(order_id) VALUES (?)', (order,))
                    await self.db.execute("UPDATE orders SET status='unpaid' WHERE id=?", (order,))
                    await self.db.commit()
                    await self.receipt_prompt(m, order)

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
                note = (m.caption or '').strip()
                explicit = re.match(r'№\s*([1-9][0-9]{0,17})(?:\s+|$)', note)
                order = None
                if m.reply_to_message:
                    order = await self.one("SELECT * FROM orders WHERE status='delivered' AND (admin_message=? OR id=(SELECT order_id FROM result_prompts WHERE message_id=?))", (m.reply_to_message.message_id,)*2)
                if explicit:
                    number = int(explicit[1])
                    note = note[explicit.end():]
                    if order and order['id'] != number:
                        await m.answer('Номер в подписи не совпадает с заявкой в ответе. PDF не отправлен.')
                        return
                    if not order:
                        order = await self.one("SELECT * FROM orders WHERE id=? AND status='delivered'", (number,))
                if not order:
                    await m.answer('PDF не отправлен: не удалось определить заявку. Нажми «Ответить» на карточке ТЗ и прикрепи PDF. Или загрузи файл с подписью «№1», заменив 1 на номер заявки.')
                    return
                title = f'📐 Готовый чертёж по заявке №{order["id"]}'
                caption = f'{title}\n\n{note}' if note else title
                if len(caption.encode('utf-16-le')) > 2048:
                    caption = note
                separate = len(caption.encode('utf-16-le')) > 2048
                try:
                    await self.bot.send_document(order['chat'], m.document.file_id, caption=title if separate else caption,
                        reply_markup=buttons([('✏️ Запросить правку', f'rev:{order["id"]}')]) if await self.revision_count(order['id']) < 3 else None)
                except TelegramAPIError:
                    await m.answer('Не удалось отправить PDF пользователю.')
                else:
                    await self.db.execute("UPDATE orders SET status='complete' WHERE id=?", (order['id'],))
                    await self.db.commit()
                    if separate:
                        try:
                            await self.bot.send_message(order['chat'], note)
                        except TelegramAPIError:
                            await m.answer(f'PDF по заявке №{order["id"]} отправлен, но текст доставить не удалось.')
                            return
                    await m.answer(f'Чертёж по заявке №{order["id"]} отправлен.')
                return
            if await self.receipt_reply(m) or await self.revision_reply(m):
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
            usage = await self.one('SELECT COUNT(*) AS n, COUNT(path) AS photos FROM items WHERE order_id=?', (order,))
            if usage['n'] >= 60 or (usage['photos'] >= 12 and (m.photo or m.document)):
                await m.answer('Лимит одной заявки: 60 сообщений, из них до 12 изображений и PDF суммарно. Завершите ТЗ или начните заново.')
                return
            path = None
            attachment = m.photo[-1] if m.photo else m.document
            if attachment:
                pdf = m.document and (m.document.mime_type == 'application/pdf' or
                                      (m.document.file_name or '').lower().endswith('.pdf'))
                if m.document and not pdf and not (m.document.file_name or '').lower().endswith(('.png', '.jpeg', '.jpg')):
                    await m.answer('Принимаю текст, фото, JPEG, PNG и PDF. Этот файл не добавлен.')
                    return
                if (attachment.file_size or 0) > MAX_PHOTO:
                    await m.answer('Файл больше 20 МБ и не добавлен. Уменьшите его и пришлите снова.')
                    return
                path = self.storage / (f'{order}-{m.message_id}' + ('.pdf' if pdf else '.png'))
                try:
                    with tempfile.TemporaryFile() as raw:
                        await self.bot.download(attachment, destination=raw)
                        await asyncio.to_thread(save_pdf if pdf else normalize_image, raw, path)
                except (TelegramAPIError, OSError, ValueError, TimeoutError, ImageError):
                    path.unlink(missing_ok=True)
                    await m.answer('Не удалось добавить файл. Пришлите корректный PDF, JPEG или PNG.')
                    return
            elif not m.text:
                await m.answer('Принимаю текст, фотографии и PDF. Это сообщение не добавлено.')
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

    async def show_revisions(self, m):
        if m.chat.id != self.admin:
            return
        args = m.text.split()
        if len(args) != 2 or not re.fullmatch(r'[0-9]{1,18}', args[1]):
            await m.answer('Формат: /revisions 5')
            return
        order = int(args[1])
        rows = await self.all('SELECT number, text FROM revisions WHERE order_id=? ORDER BY number', (order,))
        if not rows:
            await m.answer(f'Нет сохранённых правок по заявке №{order}.')
        for row in rows:
            await self.send_revision(order, row)

    async def send_revision(self, order, row):
        title = f'✏️ Правка {row["number"]} из 3 · заявка №{order}'
        text = title + '\n\n' + row['text']
        keys = buttons([(f'📎 Отправить исправленный PDF · №{order}', f'result:{order}')])
        if len(text.encode('utf-16-le')) <= 8192:
            return await self.bot.send_message(self.admin, text, reply_markup=keys)
        file = BufferedInputFile(text.encode(), filename=f'revision-{order}-{row["number"]}.txt')
        return await self.bot.send_document(self.admin, file, caption=title, reply_markup=keys)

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

    async def notify_payment(self):
        payment = await self.one("SELECT p.* FROM payments p JOIN orders o ON o.id=p.order_id "
                                 "WHERE p.receipt IS NOT NULL AND (p.emailed=0 OR "
                                 "(o.status='review' AND p.admin_notice IS NULL)) ORDER BY p.order_id LIMIT 1")
        if not payment or not self.mail:
            return
        order = payment['order_id']
        if payment['admin_notice'] is None:
            async with self.lock:
                caption = f'🧾 Чек · заявка №{order} · 50 ₽\nПроверь фактическое поступление в Т-Банке. Чек сам по себе не подтверждает перевод.'
                keys = buttons([('✅ Одобрить', f'approve:{order}'), ('❌ Отклонить', f'reject:{order}')])
                send = self.bot.send_photo if payment['kind'] == 'photo' else self.bot.send_document
                notice = await send(self.admin, payment['receipt'], caption=caption, reply_markup=keys)
                await self.db.execute('UPDATE payments SET admin_notice=? WHERE order_id=?', (notice.message_id, order))
                await self.db.commit()
        if not payment['emailed']:
            await asyncio.to_thread(send_payment_email, self.mail, order)
            async with self.lock:
                await self.db.execute('UPDATE payments SET emailed=1 WHERE order_id=? AND receipt_key=?', (order, payment['receipt_key']))
                await self.db.commit()

    async def worker(self):
        while True:
            try:
                await self.notify_payment()
            except (TelegramAPIError, OSError, ValueError) as e:
                logging.warning('Payment notification failed: %s', type(e).__name__)
                await asyncio.sleep(e.retry_after if isinstance(e, TelegramRetryAfter) else 5)
            async with self.lock:
                row = await self.one("SELECT id FROM orders WHERE status='queued' ORDER BY id LIMIT 1")
                if row:
                    order = row['id']
                    revision = await self.one('SELECT number, text FROM revisions WHERE order_id=? ORDER BY number DESC LIMIT 1', (order,))
                    if not revision:
                        items = await self.all('SELECT * FROM items WHERE order_id=? ORDER BY message_id', (order,))
                    await self.db.execute("UPDATE orders SET status='sending' WHERE id=?", (order,))
                    await self.db.commit()
            if not row:
                await asyncio.sleep(1)
                continue
            try:
                if revision:
                    message = await self.send_revision(order, revision)
                else:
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


def send_payment_email(config, order):
    email = EmailMessage()
    email['From'] = config['SMTP_USER']
    email['To'] = config['PAYMENT_EMAIL']
    email['Subject'] = f'Чертёжная: чек по заявке №{order}'
    email.set_content(f'Поступил чек по заявке №{order} на 50 ₽. Откройте чат с ботом-приёмщиком, проверьте фактический перевод и примите решение. Чек остаётся в Telegram.')
    context = ssl.create_default_context()
    if config['port'] == 465:
        connection = smtplib.SMTP_SSL(config['SMTP_HOST'], config['port'], timeout=10, context=context)
    else:
        connection = smtplib.SMTP(config['SMTP_HOST'], config['port'], timeout=10)
    with connection as smtp:
        if config['port'] != 465:
            smtp.starttls(context=context)
        smtp.login(config['SMTP_USER'], config['SMTP_PASSWORD'])
        smtp.send_message(email)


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
    mail = None
    if os.getenv('MANUAL_PAYMENTS') == '1':
        required = ('SMTP_HOST', 'SMTP_USER', 'SMTP_PASSWORD', 'PAYMENT_EMAIL', 'SUPPORT_CONTACT', 'PAYMENT_PHONE')
        if any(not os.getenv(k, '').strip() for k in required):
            raise SystemExit('Заполни SMTP_HOST, SMTP_USER, SMTP_PASSWORD, PAYMENT_EMAIL, SUPPORT_CONTACT и PAYMENT_PHONE.')
        from html import escape
        mail = {k: os.environ[k] for k in required}
        mail.update(phone=escape(mail['PAYMENT_PHONE']),
                    bank=escape(os.getenv('PAYMENT_BANK') or 'Т-Банк'),
                    recipient=escape(os.getenv('PAYMENT_RECIPIENT') or 'Дмитрий П.'),
                    port=int(os.getenv('SMTP_PORT') or '465'))
    storage = ROOT / 'data' / 'images'
    storage.mkdir(mode=0o700, parents=True, exist_ok=True)
    async with Bot(token) as bot, aiosqlite.connect(storage.parent / 'orders.db') as db:
        bot.session.middleware(illustrated_messages)
        db.row_factory = aiosqlite.Row
        await db.execute('PRAGMA foreign_keys=ON')
        await db.execute('PRAGMA journal_mode=WAL')
        await db.executescript(SCHEMA)
        await db.execute("INSERT OR IGNORE INTO free_claims SELECT DISTINCT chat FROM orders WHERE status NOT IN ('draft','unpaid','review')")
        await db.execute("UPDATE orders SET status='failed' WHERE status='sending'")
        await db.commit()
        intake = Intake(bot, int(admin), db, storage, font_path(), mail)
        await bot.set_my_commands([BotCommand(command=c, description=d) for c, d in (
            ('start', 'Главное меню'), ('draw', 'Сделать готовый чертёж'),
            ('orders', 'Мои заявки'), ('help', 'Как работает сервис'), ('paysupport', 'Помощь с оплатой'))])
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
