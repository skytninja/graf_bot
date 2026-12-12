import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite

from bot import Intake, SCHEMA, font_path
from packet import packet_chunks


class Upload(unittest.IsolatedAsyncioTestCase):
    async def test_pdf_upload_and_delivery(self):
        data = next(packet_chunks([{'text': 'Размер 100', 'path': None}], font_path()))
        with tempfile.TemporaryDirectory() as folder:
            async with aiosqlite.connect(':memory:') as db:
                db.row_factory = aiosqlite.Row
                await db.executescript(SCHEMA)
                bot = AsyncMock()
                app = Intake(bot, 42, db, Path(folder), font_path())
                doc = SimpleNamespace(file_name='Вариант.PDF', mime_type='application/pdf', file_size=len(data))
                m = SimpleNamespace(chat=SimpleNamespace(id=12), answer=AsyncMock(), message_id=2,
                                    reply_to_message=None, text=None, caption='Вариант 2', photo=None,
                                    document=doc, media_group_id=None)
                await app.callback(SimpleNamespace(data='make', message=m, answer=AsyncMock()))
                bot.download.side_effect = lambda _, destination: destination.write(b'not pdf')
                await app.receive(m)
                self.assertFalse(await app.all('SELECT * FROM items'))
                bot.download.side_effect = lambda _, destination: destination.write(data)
                await app.receive(m)
                items = await app.all('SELECT * FROM items')
                self.assertEqual(items[0]['text'], m.caption)
                await app.deliver(1, items)
                self.assertEqual(bot.send_document.await_count, 2)
                self.assertEqual(bot.send_document.await_args.args[1].data, data)
