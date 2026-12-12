import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite
from PIL import Image

from bot import Intake, SCHEMA, font_path
from packet import normalize_image, packet_chunks, short_packet


class Packets(unittest.TestCase):
    def test_text_and_limits(self):
        self.assertIn('1. Размер 80', short_packet([{'text': 'Размер 80', 'path': None}]))
        self.assertIsNone(short_packet([{'text': '📐' * 2048, 'path': None}]))

    def test_photo_and_markup(self):
        with tempfile.TemporaryDirectory() as d:
            raw, clean = Path(d) / 'source.jpg', Path(d) / 'clean.png'
            Image.new('RGB', (250, 500), '#598ccc').save(raw)
            normalize_image(raw, clean)
            result = list(packet_chunks([{'text': 'Размер < 80 & Ø12\nСтрока', 'path': clean},
                                         {'text': 'Текст ' * 2000, 'path': None}], font_path()))
            self.assertEqual(len(result), 1)
            self.assertTrue(result[0].startswith(b'%PDF-'))


class Workflow(unittest.IsolatedAsyncioTestCase):
    async def test_close_then_stale_button(self):
        async with aiosqlite.connect(':memory:') as db:
            db.row_factory = aiosqlite.Row
            await db.executescript(SCHEMA)
            app = Intake(None, 42, db, Path('.'), font_path())
            m = SimpleNamespace(chat=SimpleNamespace(id=12), answer=AsyncMock(), message_id=2,
                                reply_to_message=None, text='Пластина 80×40', photo=None, document=None,
                                media_group_id=None)
            async def click(data):
                await app.callback(SimpleNamespace(data=data, message=m, answer=AsyncMock()))
            await click('make')
            await click('done:1')  # Empty draft cannot close.
            self.assertIsNotNone(await app.draft(12))
            await app.receive(m)
            await click('done:1')
            await click('make')
            await click('discard:1')  # Old confirmation must not touch the new draft.
            self.assertEqual((await app.draft(12))['id'], 2)
            self.assertEqual((await app.one('SELECT status FROM orders WHERE id=1'))['status'], 'queued')

            await app.receive(m)
            await click('done:2')
            self.assertEqual((await app.one('SELECT status FROM orders WHERE id=2'))['status'], 'queued')
            self.assertFalse(await app.one('SELECT 1 FROM payments'))
            await app.rules_command(m)
            self.assertIn('все чертежи бесплатны', m.answer.call_args.args[0])

    async def test_admin_pdf_requires_link_or_number(self):
        async with aiosqlite.connect(':memory:') as db:
            db.row_factory = aiosqlite.Row
            await db.executescript(SCHEMA)
            await db.execute("INSERT INTO orders (chat, status, admin_message) VALUES (17, 'delivered', 100)")
            mock_bot = SimpleNamespace(send_document=AsyncMock())
            app = Intake(mock_bot, 42, db, Path('.'), font_path())
            m = SimpleNamespace(chat=SimpleNamespace(id=42), document=SimpleNamespace(
                mime_type='application/pdf', file_id='pdf'), reply_to_message=None, caption=None, answer=AsyncMock())
            await app.receive(m)
            mock_bot.send_document.assert_not_awaited()
            self.assertIn('не удалось определить заявку', m.answer.call_args.args[0])
            m.caption = '№1 Печатать на А3'
            await app.receive(m)
            mock_bot.send_document.assert_awaited_once()
            self.assertEqual(mock_bot.send_document.call_args.args, (17, 'pdf'))
            self.assertEqual(mock_bot.send_document.call_args.kwargs['caption'],
                             '📐 Готовый чертёж по заявке №1\n\nПечатать на А3')
            await db.execute("UPDATE orders SET status='delivered' WHERE id=1")
            mock_bot.send_document.reset_mock()
            m.caption = '№2 Не тот заказ'
            m.reply_to_message = SimpleNamespace(message_id=100)
            await app.receive(m)
            mock_bot.send_document.assert_not_awaited()
            m.caption = 'Исправлено ✅\nМасштаб 1:2'
            await app.receive(m)
            mock_bot.send_document.assert_awaited_once()
            self.assertTrue(mock_bot.send_document.call_args.kwargs['caption'].endswith(m.caption))

    async def test_result_button_opens_reply_for_matching_card(self):
        async with aiosqlite.connect(':memory:') as db:
            db.row_factory = aiosqlite.Row
            await db.executescript(SCHEMA)
            await db.execute("INSERT INTO orders (chat, status, admin_message) VALUES (17, 'delivered', 100)")
            bot = SimpleNamespace(send_document=AsyncMock())
            app = Intake(bot, 42, db, Path('.'), font_path())
            chat = SimpleNamespace(id=42)
            card = SimpleNamespace(chat=chat, message_id=100, answer=AsyncMock(return_value=SimpleNamespace(message_id=101)))
            q = SimpleNamespace(data='result:1', message=card, from_user=SimpleNamespace(id=42), answer=AsyncMock())
            await app.ask_result(q)
            self.assertTrue(card.answer.call_args.kwargs['reply_markup'].force_reply)
            await app.receive(SimpleNamespace(chat=chat, caption=None, answer=AsyncMock(),
                reply_to_message=SimpleNamespace(message_id=101),
                document=SimpleNamespace(mime_type='application/pdf', file_id='pdf')))
            bot.send_document.assert_awaited_once()
            self.assertEqual(bot.send_document.call_args.args, (17, 'pdf'))

    async def test_receipt_requires_owner_and_current_admin_card(self):
        async with aiosqlite.connect(':memory:') as db:
            db.row_factory = aiosqlite.Row
            await db.executescript(SCHEMA)
            bot = SimpleNamespace(send_message=AsyncMock(), send_photo=AsyncMock(return_value=SimpleNamespace(message_id=88)))
            app = Intake(bot, 42, db, Path('.'), font_path(), dict(phone='+70000000000', bank='Т-Банк', recipient='Тест'))
            m = SimpleNamespace(chat=SimpleNamespace(id=12), answer=AsyncMock(return_value=SimpleNamespace(message_id=77)),
                                message_id=2, reply_to_message=None, text='Пластина', photo=None, document=None,
                                media_group_id=None)
            for i in (1, 2):
                await app.callback(SimpleNamespace(data='make', message=m, answer=AsyncMock()))
                await app.receive(m)
                await app.callback(SimpleNamespace(data=f'done:{i}', message=m, answer=AsyncMock()))
            self.assertEqual((await app.one('SELECT status FROM orders WHERE id=1'))['status'], 'queued')
            self.assertEqual((await app.one('SELECT status FROM orders WHERE id=2'))['status'], 'unpaid')
            m.photo = [SimpleNamespace(file_id='photo', file_unique_id='unique', file_size=20)]
            m.reply_to_message = SimpleNamespace(message_id=77)
            m.chat.id = 13
            self.assertFalse(await app.receipt_reply(m))
            m.chat.id = 12
            self.assertTrue(await app.receipt_reply(m))
            self.assertTrue(await app.receipt_reply(m))
            with patch('bot.send_payment_email') as email:
                await app.notify_payment()
                await app.notify_payment()
                email.assert_called_once_with(app.mail, 2)
            bot.send_photo.assert_awaited_once()
            q = SimpleNamespace(data='approve:2', message=SimpleNamespace(message_id=88,
                                chat=SimpleNamespace(id=42), edit_reply_markup=AsyncMock()),
                                from_user=SimpleNamespace(id=12), answer=AsyncMock())
            await app.actions(q)
            self.assertEqual((await app.one('SELECT status FROM orders WHERE id=2'))['status'], 'review')
            q.from_user.id = 42
            await app.actions(q)
            self.assertEqual((await app.one('SELECT status FROM orders WHERE id=2'))['status'], 'queued')

    async def test_revision_limit_and_stale_reply(self):
        async with aiosqlite.connect(':memory:') as db:
            db.row_factory = aiosqlite.Row
            await db.executescript(SCHEMA)
            await db.execute("INSERT INTO orders (chat, status) VALUES (17, 'complete')")
            app = Intake(None, 42, db, Path('.'), font_path())
            for i in range(4):
                await db.execute('INSERT INTO revision_prompts VALUES (17, ?, 1, ?)', (100 + i, i))
                m = SimpleNamespace(chat=SimpleNamespace(id=17), text='Поправить размер',
                                    reply_to_message=SimpleNamespace(message_id=100 + i), answer=AsyncMock())
                await app.receive(m)
                await app.receive(m)
                await db.execute("UPDATE orders SET status='complete' WHERE id=1")
            self.assertEqual(await app.revision_count(1), 3)
