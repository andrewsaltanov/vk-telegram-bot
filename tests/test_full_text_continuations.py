import json
from pathlib import Path
import tempfile
import time
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock

from database import Database
from channel_comments import queue_continuation,flush_stale_continuations,_send_continuation,FULL_TEXT_PREFIX
from post_sender import build_continuation_messages,build_legacy_continuation_messages

class FullTextContinuationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.tmp.name)/'test.db')); await self.db.connect()
        await self.db.upsert_community(1,'fake','fake',-100111,11,12)
        self.bot=SimpleNamespace(send_message=AsyncMock())
        self.config=SimpleNamespace(GROUP_ID=-100222)

    async def asyncTearDown(self):
        await self.db.close(); self.tmp.cleanup()

    async def test_full_chunks_reply_to_confirmed_mirror_and_resume_cas(self):
        raw=('😀  <x>\n '*1700)+'END'
        await queue_continuation(self.db,-100111,55,raw)
        pending=await self.db.get_pending_continuation(-100111,55)
        self.assertTrue(pending['continuation_text'].startswith(FULL_TEXT_PREFIX))
        await self.db.record_forward(-100111,55,-100333,81)
        self.assertTrue(await self.db.claim_continuation(pending['id']))
        await self.db.record_continuation_chunk(pending['id'],1)
        await self.db.reset_continuation_pending(pending['id'])
        # Stale pre-claim snapshot cannot replay chunk 0.
        await _send_continuation(self.bot,-100333,81,pending,self.db)
        self.bot.send_message.assert_not_awaited()
        await flush_stale_continuations(self.bot,self.db,self.config)
        expected=build_continuation_messages(raw)[1:]
        self.assertEqual([x.kwargs['text'] for x in self.bot.send_message.await_args_list],expected)
        self.assertTrue(all(x.kwargs['reply_to_message_id']==81 for x in self.bot.send_message.await_args_list))
        self.assertEqual((await self.db.get_delivery_stats())['continuations']['sent'],1)

    async def test_missing_mirror_no_orphan_and_remains_stored(self):
        await queue_continuation(self.db,-100111,55,'Сохранённый остаток')
        await self.db._change('UPDATE pending_comment_continuations SET created_at=?',(int(time.time())-1000,))
        await flush_stale_continuations(self.bot,self.db,self.config)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],self.config.GROUP_ID)
        self.assertIn('сохранено',self.bot.send_message.await_args.kwargs['text'])
        self.assertEqual((await self.db.get_delivery_stats())['continuations']['failed'],1)
        await flush_stale_continuations(self.bot,self.db,self.config)
        self.bot.send_message.assert_awaited_once()

    async def test_legacy_partial_chunk_index_stays_stable(self):
        text='старый  текст 😀 '*800
        rid=await self.db.create_pending_continuation(-100111,56,text)
        await self.db.record_forward(-100111,56,-100333,82)
        await self.db.claim_continuation(rid); await self.db.record_continuation_chunk(rid,1); await self.db.reset_continuation_pending(rid)
        await flush_stale_continuations(self.bot,self.db,self.config)
        self.assertEqual([x.kwargs['text'] for x in self.bot.send_message.await_args_list],build_legacy_continuation_messages(text)[1:])

    async def test_anchor_arriving_at_timeout_prevents_failed_claim(self):
        await queue_continuation(self.db,-100111,57,'text')
        row=await self.db.get_pending_continuation(-100111,57)
        await self.db.record_forward(-100111,57,-100333,83)
        self.assertFalse(await self.db.claim_continuation(row['id'],require_unmapped=True))
        await flush_stale_continuations(self.bot,self.db,self.config)
        self.assertEqual(self.bot.send_message.await_args.kwargs['reply_to_message_id'],83)
