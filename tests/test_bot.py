import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
            m.caption = '№1'
            await app.receive(m)
            mock_bot.send_document.assert_awaited_once_with(17, 'pdf', caption='Готовый чертёж по заявке №1')
            mock_bot.send_document.reset_mock()
            m.caption = None
            m.reply_to_message = SimpleNamespace(message_id=100)
            await app.receive(m)
            mock_bot.send_document.assert_awaited_once()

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
            bot.send_document.assert_awaited_once_with(17, 'pdf', caption='Готовый чертёж по заявке №1')
