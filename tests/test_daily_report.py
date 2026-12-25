"""Offline regression tests for General daily reports. No live API or DB."""
import asyncio
from collections import Counter
from datetime import datetime, timedelta
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

import aiosqlite
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import SendMessage

from daily_report import (
    ReportPeriod, ReportStore, collect_statistics, latest_period,
    render_report, report_once,
)
from database import Database


class PeriodTests(unittest.TestCase):
    def test_cutoff_and_catchup(self):
        tz = ZoneInfo("Europe/Moscow")
        cutoff = datetime(2026, 12, 25, 23, 15, tzinfo=tz)
        at = latest_period(cutoff, "23:15")
        self.assertEqual(at.report_key, "2026-12-25")
        self.assertEqual(at.end, int(cutoff.timestamp()))
        self.assertEqual(at.end - at.start, 86400)
        before = latest_period(cutoff - timedelta(seconds=1), "23:15")
        self.assertEqual(before.report_key, "2026-12-24")
        self.assertEqual(before.end, at.start)
        following_morning = latest_period(cutoff + timedelta(hours=8), "23:15")
        self.assertEqual(following_morning, at)

    def test_local_day_dst_and_configured_time(self):
        tz = ZoneInfo("Europe/Berlin")
        spring = latest_period(datetime(2026, 3, 29, 22, 16, tzinfo=tz), "22:15")
        self.assertEqual(spring.end - spring.start, 23 * 3600)
        fall = latest_period(datetime(2026, 10, 25, 22, 16, tzinfo=tz), "22:15")
        self.assertEqual(fall.end - fall.start, 25 * 3600)
        self.assertEqual(latest_period(datetime(2026, 10, 25, 22, 14, tzinfo=tz), "22:15"), None)


class ReportTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "test.sqlite3"))
        await self.db.connect()
        self.cfg = SimpleNamespace(
            GROUP_ID=-1001234, DAILY_REPORT_ENABLED=True, DAILY_REPORT_TIME="23:15",
            TIMEZONE="Europe/Moscow", tz=ZoneInfo("Europe/Moscow"),
            POLL_ENABLED=True, POLL_INTERVAL=1200, PUBLISHED_SAFETY_POLL_INTERVAL=14400,
            COMMUNITIES=[
                SimpleNamespace(group_id=1, name="Test <&> Alpha", token="not_a_report_token"),
                SimpleNamespace(group_id=2, name="Beta", token="not_a_report_token_2"),
            ],
        )
        self.now = datetime(2026, 12, 25, 23, 16, tzinfo=self.cfg.tz)
        self.period = latest_period(self.now, self.cfg.DAILY_REPORT_TIME)
        self.store = ReportStore(self.db.db_path)
        await self.store.initialize()
        await self.db.upsert_community(1, "Test Alpha", "x", -100111, 11, 12)
        await self.db.upsert_community(2, "Beta", "y", -100222, 21, 22)

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def add_post(self, vk, community, post_type, stamp, *, delivery="sent",
                       moderation="pending", deleted=0):
        async with aiosqlite.connect(self.db.db_path) as conn:
            cur = await conn.execute("""
                INSERT INTO posts(vk_post_id,community_id,post_type,tg_message_id,tg_topic_id,
                                  content_json,created_at,delivery_status,moderation_status,source_deleted)
                VALUES(?,?,?,?,?,?,?,?,?,?)
            """, (vk, community, post_type, 900 + vk, community * 10 + 1,
                  '{"text":"PRIVATE_RAW_SUBMITTED_CONTENT"}', stamp,delivery,moderation,deleted))
            result = cur.lastrowid
            await conn.commit()
            return result

    async def add_schedule(self, post_id, schedule_time, status, *, sent_at=None, reconcile=False):
        async with aiosqlite.connect(self.db.db_path) as conn:
            cur = await conn.execute("""
                INSERT INTO scheduled_channel_posts(post_id,channel_id,content_json,schedule_time,status,sent_at)
                VALUES(?, -100111, '{"text":"PRIVATE_RAW_SUBMITTED_CONTENT"}', ?, ?, ?)
            """, (post_id,schedule_time,status,sent_at))
            result = cur.lastrowid
            if reconcile:
                await conn.execute("""
                    INSERT INTO moderation_events(post_id,moderator_id,event,details)
                    VALUES(?,7,'resolve_sent',?)
                """, (post_id, '{"record_id":'+str(result)+'}'))
            await conn.commit()
            return result

    async def test_real_sent_time_cutoff_queue_and_private_payload(self):
        start,end = self.period.start,self.period.end
        p1=await self.add_post(1,1,"published",start)
        p2=await self.add_post(2,1,"suggested",end-1,moderation="reject")
        p3=await self.add_post(3,1,"suggested",end,moderation="skip")
        p4=await self.add_post(4,2,"published",start-1)
        p5=await self.add_post(5,2,"suggested",start+1,deleted=1)
        p6=await self.add_post(6,2,"suggested",start+2,delivery="uncertain")
        p7=await self.add_post(7,2,"suggested",start+3,delivery="failed")
        # Actual recorded send inside the period despite scheduled time outside.
        await self.add_schedule(p1,start-1800,"sent",sent_at=start)
        # Actual send outside, despite schedule_time inside.
        await self.add_schedule(p2,start+100,"sent",sent_at=end)
        await self.add_schedule(p3,start+200,"sent",sent_at=end-1)
        await self.add_schedule(p4,start+300,"sent",sent_at=end-2,reconcile=True)
        await self.add_schedule(p5,end+3600,"pending")
        await self.add_schedule(p6,end-60,"pending")
        await self.add_schedule(p7,end+7200,"sending")
        await self.add_schedule(p7,end+7300,"failed")
        await self.add_schedule(p6,end+7400,"uncertain")
        async with aiosqlite.connect(self.db.db_path) as conn:
            await conn.execute("""
                INSERT INTO pending_comment_continuations(channel_id,channel_msg_id,continuation_text,status)
                VALUES(-100111,1,'SECRET_CONTINUATION','uncertain')
            """)
            await conn.commit()

        stats = await collect_statistics(self.db,self.cfg,self.period,self.now)
        rows = dict(stats["communities"])
        self.assertEqual(rows[1]["received"], {"published":1,"suggested":1})
        self.assertEqual(rows[2]["received"], {"suggested":3})
        self.assertEqual(rows[1]["sent"], 2)
        self.assertEqual(rows[2]["sent"], 0)
        self.assertEqual(rows[2]["reconciled"], 1)
        self.assertEqual(rows[2]["queue"]["pending"], 2)
        self.assertEqual(rows[2]["overdue"], 1)
        self.assertEqual(rows[2]["next"], end+3600)
        self.assertEqual(rows[1]["moderation"], {"pending":1,"reject":1,"skip":1})
        self.assertEqual(rows[2]["inbound_errors"], {"uncertain":1,"failed":1})
        self.assertEqual(stats["continuations"]["uncertain"], 1)
        text = "\n".join(render_report(stats,self.cfg,self.period,read_status=lambda _: {}))
        self.assertIn("Получено из VK: 5",text)
        self.assertIn("Опубликовано ботом в каналах: 2",text)
        self.assertIn("Подтверждено вручную: 1",text)
        self.assertIn("Ожидает публикации: 2",text)
        self.assertIn("Test <&> Alpha",text)
        self.assertNotIn("PRIVATE_RAW_SUBMITTED_CONTENT",text)
        self.assertNotIn("SECRET_CONTINUATION",text)
        self.assertNotIn("not_a_report_token",text)

    async def test_general_once_and_restart(self):
        bot = SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=123)))
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"sent")
        call=bot.send_message.call_args.kwargs
        self.assertEqual(call["chat_id"],self.cfg.GROUP_ID)
        self.assertIsNone(call["parse_mode"])
        self.assertNotIn("message_thread_id",call)
        after_restart=ReportStore(self.db.db_path)
        await after_restart.initialize()
        self.assertEqual(await report_once(bot,self.db,self.cfg,after_restart,now=self.now),"sent")
        self.assertEqual(bot.send_message.await_count,1)
        row=await self.store.get(self.period.report_key)
        self.assertEqual(row["message_ids"],"[123]")
        self.assertIsNone(row["payload_json"])

    async def test_ambiguous_network_never_retried(self):
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError("secret API URL")))
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"uncertain")
        await self.store.initialize()
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"uncertain")
        self.assertEqual(bot.send_message.await_count,1)

    async def test_interrupted_partial_report_not_retried(self):
        await self.store.prepare(self.period,["A","B"])
        claimed=await self.store.claim(self.period.report_key,int(self.now.timestamp()))
        self.assertEqual(claimed["status"],"sending")
        await self.store.checkpoint(self.period.report_key,0,[1001])
        await self.store.initialize()
        bot=SimpleNamespace(send_message=AsyncMock())
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"uncertain")
        bot.send_message.assert_not_called()

    async def test_all_confirmed_chunks_recover_as_sent(self):
        await self.store.prepare(self.period,["A","B"])
        await self.store.claim(self.period.report_key,int(self.now.timestamp()))
        await self.store.checkpoint(self.period.report_key,0,[1001])
        await self.store.checkpoint(self.period.report_key,1,[1001,1002])
        await self.store.initialize()
        bot=SimpleNamespace(send_message=AsyncMock())
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"sent")
        bot.send_message.assert_not_called()

    async def test_rate_limit_retries_only_rejected_chunk(self):
        await self.store.prepare(self.period,["A","B"])
        method=SendMessage(chat_id=self.cfg.GROUP_ID,text="B")
        rejection=TelegramRetryAfter(method=method,message="retry",retry_after=5)
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=[
            SimpleNamespace(message_id=1001), rejection, SimpleNamespace(message_id=1002)
        ]))
        with patch("daily_report.time.time",return_value=self.now.timestamp()):
            self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"pending")
        row=await self.store.get(self.period.report_key)
        self.assertEqual(row["next_part"],1)
        await self.store.initialize()  # confirmed parts survive a safe retry restart
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now+timedelta(seconds=5)),"pending")
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now+timedelta(seconds=31)),"sent")
        texts=[c.kwargs["text"] for c in bot.send_message.await_args_list]
        self.assertEqual(texts,["A","B","B"])
        row=await self.store.get(self.period.report_key)
        self.assertEqual(row["message_ids"],"[1001, 1002]")

    async def test_explicit_chat_rejection_is_terminal_and_disabled_sends_nothing(self):
        method=SendMessage(chat_id=self.cfg.GROUP_ID,text="example")
        bot=SimpleNamespace(send_message=AsyncMock(side_effect=TelegramBadRequest(method=method,message="topic closed")))
        self.cfg.DAILY_REPORT_ENABLED=False
        self.assertIsNone(await report_once(bot,self.db,self.cfg,self.store,now=self.now))
        bot.send_message.assert_not_called()
        self.cfg.DAILY_REPORT_ENABLED=True
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"failed")
        self.assertEqual(await report_once(bot,self.db,self.cfg,self.store,now=self.now),"failed")
        self.assertEqual(bot.send_message.await_count,1)

    async def test_claim_serializes_concurrent_report_ticks(self):
        bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=111)))
        await asyncio.gather(
            report_once(bot,self.db,self.cfg,self.store,now=self.now),
            report_once(bot,self.db,self.cfg,self.store,now=self.now),
        )
        self.assertEqual(bot.send_message.await_count,1)

    async def test_changed_cutoff_starts_at_previous_persisted_end(self):
        previous=ReportPeriod("2026-12-24",self.period.start-86400,self.period.start-1800)
        await self.store.prepare(previous,["previous"])
        await self.store.claim(previous.report_key,int(self.now.timestamp()))
        await self.store.finish(previous.report_key,"sent")
        bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=42)))
        await report_once(bot,self.db,self.cfg,self.store,now=self.now)
        row=await self.store.get(self.period.report_key)
        self.assertEqual(row["period_start"],previous.end)

    def test_large_community_reports_safely_split_and_include_everyone(self):
        communities=[]
        for i in range(100):
            row={"name":f"Группа {i} "+("😀"*90),"configured":True,
                 "received":Counter(published=1),"sent":2,"reconciled":0,
                 "queue":Counter(pending=1),"overdue":0,"next":self.period.end,
                 "moderation":Counter(),"inbound_errors":Counter()}
            communities.append((i,row))
        stats={"communities":communities,"continuations":Counter(),
               "snapshot_at":int(self.now.timestamp())}
        parts=render_report(stats,self.cfg,self.period,read_status=lambda _: {})
        self.assertGreater(len(parts),1)
        self.assertTrue(all(len(p.encode("utf-16-le"))//2 <= 4096 for p in parts))
        self.assertEqual("\n".join(parts).count("• Группа "),100)


if __name__ == "__main__":
    unittest.main()
