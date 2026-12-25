"""Regress real-send timing jitter and archive-only migration review rows."""
import asyncio
import tempfile
import time
import unittest
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import scheduler
from database import Database


class SchedulingWaitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        self.record={"id":9,"post_id":7,"schedule_time":int(time.time()),"policy_start_min":0,"policy_end_min":1439,"policy_interval_seconds":3600,"manual_override":0}
        self.db=SimpleNamespace(begin_scheduled_send=AsyncMock(side_effect=[False,False,True]),
            get_scheduled_post_record=AsyncMock(return_value={"status":"processing"}),
            get_post_by_id=AsyncMock(return_value={"id":7,"source_deleted":0}),
            mark_scheduled_post_cancelled=AsyncMock())
        self.config=SimpleNamespace(tz=ZoneInfo("UTC"))

    async def test_real_send_spacing_waits_and_claims_once_safe(self):
        with patch.object(scheduler,"_db",self.db),patch.object(scheduler,"_config",self.config),patch.object(scheduler.asyncio,"sleep",new=AsyncMock()) as sleep:
            self.assertEqual(await scheduler._await_scheduled_send_slot(9,self.record,wait_limit=20),"started")
        self.assertEqual(self.db.begin_scheduled_send.await_count,3)
        self.assertEqual(sleep.await_count,2)

    async def test_guard_timeout_is_known_not_sent(self):
        self.db.begin_scheduled_send=AsyncMock(return_value=False)
        with patch.object(scheduler,"_db",self.db),patch.object(scheduler,"_config",self.config):
            self.assertEqual(await scheduler._await_scheduled_send_slot(9,self.record,wait_limit=0),"blocked")
        self.db.begin_scheduled_send.assert_awaited_once()

    async def test_cancelled_source_is_never_sent_during_wait(self):
        self.db.get_post_by_id.return_value={"id":7,"source_deleted":1}
        with patch.object(scheduler,"_db",self.db),patch.object(scheduler,"_config",self.config):
            self.assertEqual(await scheduler._await_scheduled_send_slot(9,self.record,wait_limit=20),"gone")
        self.db.mark_scheduled_post_cancelled.assert_awaited_once_with(9)
        self.db.begin_scheduled_send.assert_awaited_once()

    async def test_wait_does_not_send_after_quiet_window(self):
        self.record.update(schedule_time=int(time.time())-120,policy_start_min=1,policy_end_min=2)
        with patch.object(scheduler,"_db",self.db),patch.object(scheduler,"_config",self.config),patch("schedule_policy.inside_window",return_value=False):
            self.assertEqual(await scheduler._await_scheduled_send_slot(9,self.record,wait_limit=20),"quiet_window")
        self.db.begin_scheduled_send.assert_not_awaited()

class ActualSpacingRegression(unittest.IsolatedAsyncioTestCase):
    async def test_real_sqlite_guard_retries_two_seconds_early_without_uncertain(self):
        with tempfile.TemporaryDirectory() as d:
            db=Database(str(Path(d)/"test.db"));await db.connect()
            try:
                await db.upsert_community(11,"Test","test",-100111,12,13)
                a=await db.save_post_get_id(1,11,"published",12,"{}")
                b=await db.save_post_get_id(2,11,"published",12,"{}")
                now=int(time.time())
                prior=await db.save_scheduled_post_record(a,-100111,"{}",False,now-3600)
                target=await db.save_scheduled_post_record(b,-100111,"{}",False,now)
                await db._change("UPDATE scheduled_channel_posts SET status='sent',sent_at=? WHERE id=?",(now-3598,prior))
                await db._change("UPDATE scheduled_channel_posts SET policy_interval_seconds=3600 WHERE id=?",(target,))
                await db.claim_scheduled_post(target)
                self.assertFalse(await db.begin_scheduled_send(target))
                rec=await db.get_scheduled_post_record(target)
                with patch.object(scheduler,"_db",db),patch.object(scheduler,"_config",SimpleNamespace(tz=ZoneInfo("UTC"))):
                    result=await scheduler._await_scheduled_send_slot(target,rec,wait_limit=5)
                self.assertEqual(result,"started")
                self.assertEqual((await db.get_scheduled_post_record(target))["status"],"sending")
                self.assertEqual(await db.get_review_deliveries("scheduled"),[])
            finally:await db.close()

class ReviewArchiveTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_rows_hidden_from_active_review_not_deleted(self):
        with tempfile.TemporaryDirectory() as d:
            db=Database(str(Path(d)/"test.db"));await db.connect()
            try:
                await db.upsert_community(11,"Test","test",-100111,12,13)
                old=await db.save_post_get_id(1,11,"published",12,"{}")
                await db._change("UPDATE posts SET delivery_status='uncertain' WHERE id=?",(old,))
                sid=await db.save_scheduled_post_record(old,-100111,"{}",False,1)
                await db._change("UPDATE scheduled_channel_posts SET status='uncertain' WHERE id=?",(sid,))
                self.assertEqual(len(await db.get_review_deliveries("inbound")),1)
                await db._change("INSERT INTO bootstrap_state(id,cutoff_ts,started_at,safe_live_after) VALUES(1,?,?,?)",(1,2,2))
                await db._change("UPDATE sqlite_sequence SET seq=1000000000 WHERE name='posts'")
                new=await db.save_post_get_id(2,11,"published",12,"{}")
                await db._change("UPDATE posts SET delivery_status='uncertain' WHERE id=?",(new,))
                self.assertEqual([x['id'] for x in await db.get_review_deliveries("inbound")],[new])
                self.assertEqual((await db.get_post_by_id(old))["delivery_status"],"uncertain")
                self.assertEqual(await db.get_review_deliveries("scheduled"),[])
                self.assertEqual((await db.get_scheduled_post_record(sid))["status"],"uncertain")
                self.assertEqual(await db.count_legacy_review_deliveries(),{"inbound":1,"scheduled":1})
                stats=await db.get_delivery_stats()
                self.assertEqual(stats["inbound"].get("uncertain"),1)
                self.assertEqual(stats["scheduled"].get("uncertain",0),0)
            finally:await db.close()
