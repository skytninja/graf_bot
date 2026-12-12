import asyncio
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import aiosqlite
from bot import Intake, SCHEMA


class RevisionDelivery(unittest.IsolatedAsyncioTestCase):
    async def test_admin_delivery_and_lookup(self):
        async with aiosqlite.connect(':memory:') as db:
            db.row_factory = aiosqlite.Row
            await db.executescript(SCHEMA)
            await db.execute("INSERT INTO orders (id,chat,status) VALUES (5,12,'complete')")
            await db.execute('INSERT INTO revision_prompts VALUES (12,77,5,0)')
            bot = AsyncMock()
            bot.send_message.return_value = SimpleNamespace(message_id=88)
            app = Intake(bot, 42, db, Path('.'), None)
            m = SimpleNamespace(chat=SimpleNamespace(id=12), text='Изменить размер', answer=AsyncMock(),
                                reply_to_message=SimpleNamespace(message_id=77))
            await app.receive(m)
            worker = asyncio.create_task(app.worker())
            try:
                async with asyncio.timeout(3):
                    while not await app.one("SELECT 1 FROM orders WHERE admin_message=88 AND status='delivered'"):
                        await asyncio.sleep(.01)
            finally:
                worker.cancel()
                await asyncio.gather(worker, return_exceptions=True)
            self.assertEqual(bot.send_message.await_args.args, (42, '✏️ Правка 1 из 3 · заявка №5\n\nИзменить размер'))
            m.text = '/revisions 5'
            await app.show_revisions(m)
            self.assertEqual(bot.send_message.await_count, 1)
            m.chat.id = 42
            await app.show_revisions(m)
            self.assertEqual(bot.send_message.await_count, 2)
