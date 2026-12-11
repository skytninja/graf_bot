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
