"""Regress SQLite WAL snapshot contention under concurrent startup workers."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
import unittest

import aiosqlite

from bootstrap import parse_cutoff
from config import Config,CommunityConfig
from database import Database


class DatabaseConcurrencyTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.path=Path(self.temp.name)/'test.db'
        self.db=Database(str(self.path))
        await self.db.connect()
        await self.db.upsert_community(1,'fake','fake',-100111,11,12)
        for n in range(1,4):
            await self.db.save_post_get_id(n,1,'published',11,'{}')

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_wal_read_snapshot_cannot_be_upgraded_by_concurrent_write(self):
        # Old implementation reproduces SQLITE_BUSY_SNAPSHOT (517) here: the
        # shared SELECT cursor has read an old WAL snapshot, isolated writer
        # commits a change, then shared `_change` tries to upgrade that snapshot.
        async with self.db._conn.execute('SELECT * FROM posts ORDER BY id') as cursor:
            self.assertIsNotNone(await cursor.fetchone())
            async with aiosqlite.connect(str(self.path),timeout=1) as writer:
                await writer.execute("UPDATE posts SET moderation_status='approved' WHERE id=2")
                await writer.commit()
            self.assertTrue(await self.db._change("UPDATE posts SET moderation_status='approved' WHERE id=1"))
        self.assertEqual((await self.db.get_post_by_id(1))['moderation_status'],'approved')
        self.assertEqual((await self.db.get_post_by_id(2))['moderation_status'],'approved')
        self.assertFalse(self.db._writer.in_transaction)

    async def test_duplicate_insert_cannot_strand_implicit_write_transaction(self):
        self.assertIsNone(await self.db.save_post_get_id(1,1,'published',11,'{}'))
        self.assertFalse(self.db._writer.in_transaction)
        # A second owned transaction must acquire its write lock immediately.
        async with aiosqlite.connect(str(self.path),timeout=0.1) as writer:
            await writer.execute('BEGIN IMMEDIATE')
            await writer.execute("UPDATE posts SET moderation_status='approved' WHERE id=1")
            await writer.commit()
        self.assertTrue(await self.db.claim_reminder('concurrency-test'))

    async def test_startup_bootstrap_progress_comments_board_and_delivery_overlap(self):
        cfg=Config('fake',-100222,[7],[CommunityConfig(1,'fake','fake',-100111)],
            BOOTSTRAP_FROM='2026-11-10T21:00:00+03:00',OLD_BOT_STOPPED_AT='2026-11-11T04:30:30+03:00',
            BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE=True)
        await self.db.initialize_bootstrap(cfg)
        source_date=parse_cutoff(cfg.OLD_BOT_STOPPED_AT)+1
        async def ingest():
            for i in range(100,130):
                await self.db.save_bootstrap_candidate(i,1,'published',11,'{"text":"test"}',source_date)
                await self.db.save_bootstrap_progress(1,'published',i,130,0)
        async def maintenance():
            for i in range(30):
                await self.db.release_bootstrap_deferred()
                await self.db.release_due_moderation()
                await self.db.set_schedule_board_msg_id(1,1000+i)
                await self.db.get_bootstrap_status()
                await self.db.get_due_deliveries()
                await self.db.get_delivery_stats()
        async def comments():
            for i in range(30):
                cid=await self.db.create_pending_continuation(-100111,500+i,'text')
                await self.db.mark_continuation_sent(cid)
        # Keep a read cursor open during many commits, as occurred on startup.
        async with self.db._conn.execute('SELECT * FROM posts ORDER BY id') as cursor:
            await cursor.fetchone()
            await asyncio.wait_for(asyncio.gather(ingest(),comments()),timeout=15)
        await asyncio.wait_for(asyncio.gather(maintenance(),maintenance()),timeout=15)
        self.assertEqual(len(await self.db.get_due_deliveries()),30)
        self.assertEqual((await self.db.get_bootstrap_lane(1,'published'))['next_offset'],129)
        self.assertEqual((await self.db.get_delivery_stats())['continuations']['sent'],30)
        self.assertFalse(self.db._writer.in_transaction)
        async with self.db._conn.execute('PRAGMA quick_check') as cur:
            self.assertEqual((await cur.fetchone())[0],'ok')
        # Close/reopen just as deployment does; all durable records persist.
        await self.db.close()
        self.db=Database(str(self.path)); await self.db.connect()
        self.assertEqual(len(await self.db.get_due_deliveries()),30)
        self.assertEqual((await self.db.get_bootstrap_lane(1,'published'))['next_offset'],129)

    async def test_shared_runtime_reader_query_only(self):
        with self.assertRaises(aiosqlite.OperationalError):
            await self.db._conn.execute("UPDATE posts SET moderation_status='reject' WHERE id=1")
        self.assertTrue(await self.db._change("UPDATE posts SET moderation_status='approved' WHERE id=1"))
        self.assertEqual((await self.db.get_post_by_id(1))['moderation_status'],'approved')


if __name__=='__main__':
    unittest.main()
