
"""Second-round moderation/queue and atomic plan regression tests."""
import asyncio
import json
from datetime import datetime,timedelta
from pathlib import Path
import tempfile
import time
import unittest
from unittest.mock import AsyncMock,patch
from types import SimpleNamespace
from zoneinfo import ZoneInfo
from aiogram.types import CallbackQuery,User,Message,Chat

from config import Config,CommunityConfig
from database import Database,ScheduleConflict
from schedule_policy import next_slot,inside_window,defaults
from scheduler_plans import preview_plan,apply_plan,schedule_direct
from handlers import schedule
from callbacks import ScheduleCallback,CancelSchedCallback


class FakeScheduler:
    def __init__(self):
        self.jobs={}
    def add_job(self,func,**kwargs):
        self.jobs[kwargs["id"]]=kwargs
    def remove_job(self,job):
        self.jobs.pop(job,None)


class PlanTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.tmp.name)/"test.db"))
        await self.db.connect()
        await self.db.upsert_community(1,"Test","test",-100111,11,12)
        self.cfg=Config("fake",-100222,[7],[CommunityConfig(1,"Test","fake",-100111)])
        self.scheduler=FakeScheduler()
        self.tomorrow=(datetime.now(self.cfg.tz)+timedelta(days=1)).replace(hour=8,minute=0,second=0,microsecond=0)
        self.ts=int(self.tomorrow.timestamp())
        self.bot=SimpleNamespace(edit_message_reply_markup=AsyncMock(),send_message=AsyncMock())

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def post(self,vk):
        pid=await self.db.save_post_get_id(vk,1,"suggested",12,json.dumps({"text":f"ad {vk}","photos":[]}))
        await self.db.claim_post_delivery(pid,12)
        await self.db.save_post_message_ids(pid,[1000+vk])
        await self.db.set_post_delivery(pid,"sent")
        return pid

    async def manual(self,pid,ts):
        return (await schedule_direct(self.db,self.scheduler,self.cfg,-100111,"manual",pid,7,ts))[0]

    async def test_policy_grid_inclusive_end_and_rollover(self):
        policy=defaults(self.cfg)
        self.assertEqual(policy,{"start_min":480,"end_min":1380,"interval_min":60})
        end=self.ts+15*3600
        self.assertTrue(inside_window(end,policy,self.cfg.tz))
        self.assertFalse(inside_window(end+60,policy,self.cfg.tz))
        self.assertEqual(next_slot(end,[],policy,self.cfg.tz),end)
        self.assertEqual(next_slot(end+60,[],policy,self.cfg.tz),self.ts+86400)

    async def test_channel_policy_preserves_existing_booking(self):
        p1=await self.post(1)
        item=await self.manual(p1,self.ts)
        self.assertTrue(await self.db.set_channel_policy(-100111,540,1320,90,7))
        self.assertEqual((await self.db.get_scheduled_post_record(item["record_id"]))["schedule_time"],self.ts)
        self.assertEqual(await self.db.get_channel_policy(-100111),{"start_min":540,"end_min":1320,"interval_min":90})
        p2=await self.post(2)
        with self.assertRaises(ScheduleConflict):
            await self.manual(p2,self.ts+3600)

    async def test_concurrent_next_serializes_and_audits(self):
        p1,p2=await self.post(1),await self.post(2)
        a,b=await asyncio.gather(
            schedule_direct(self.db,self.scheduler,self.cfg,-100111,"next",p1,7),
            schedule_direct(self.db,self.scheduler,self.cfg,-100111,"next",p2,7),
        )
        self.assertGreaterEqual(abs(a[0]["schedule_time"]-b[0]["schedule_time"]),3600)
        self.assertEqual((await self.db.get_post_by_id(p1))["moderation_status"],"scheduled")
        self.assertEqual((await self.db.get_moderation_events(p1))[0]["moderator_id"],7)

    async def test_bulk_preview_only_and_atomic_stale_revalidation(self):
        p1,p2,p3=await self.post(1),await self.post(2),await self.post(3)
        plan=await preview_plan(self.db,self.cfg,-100111,"bulk",post_ids=[p1,p2],earliest=self.ts)
        self.assertEqual(await self.db.get_pending_scheduled_posts(),[])
        self.assertEqual([x["post_id"] for x in plan["changes"]],[p1,p2])
        await self.db.set_moderation(p2,"reject",7)
        with self.assertRaises(ScheduleConflict):
            await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        self.assertEqual(await self.db.get_pending_scheduled_posts(),[])
        with self.assertRaises(ScheduleConflict):
            await preview_plan(self.db,self.cfg,-100111,"bulk",post_ids=[p1,p2],earliest=self.ts)
        plan=await preview_plan(self.db,self.cfg,-100111,"bulk",post_ids=[p1,p3],earliest=self.ts)
        result=await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        self.assertEqual(len(result),2)
        with self.assertRaises(ScheduleConflict):
            await apply_plan(self.db,self.scheduler,self.cfg,plan,7)

    async def test_urgent_preview_shifts_chain_only_after_confirmation(self):
        a,b,c,d=await self.post(1),await self.post(2),await self.post(3),await self.post(4)
        one=await self.manual(a,self.ts)
        two=await self.manual(b,self.ts+3600)
        untouched=await self.manual(c,self.ts+4*3600)
        plan=await preview_plan(self.db,self.cfg,-100111,"urgent",post_ids=[d],target_time=self.ts,override=True)
        self.assertEqual({x["post_id"] for x in plan["changes"]},{a,b,d})
        self.assertEqual((await self.db.get_scheduled_post_record(one["record_id"]))["status"],"pending")
        result=await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        self.assertEqual({x["schedule_time"] for x in result},{self.ts,self.ts+3600,self.ts+7200})
        self.assertEqual((await self.db.get_scheduled_post_record(two["record_id"]))["status"],"cancelled")
        self.assertEqual((await self.db.get_scheduled_post_record(untouched["record_id"]))["status"],"pending")

    async def test_processing_records_never_shift(self):
        a,b=await self.post(1),await self.post(2)
        one=await self.manual(a,self.ts)
        plan=await preview_plan(self.db,self.cfg,-100111,"urgent",post_ids=[b],target_time=self.ts,override=True)
        await self.db.claim_scheduled_post(one["record_id"])
        with self.assertRaises(ScheduleConflict):
            await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        self.assertEqual((await self.db.get_scheduled_post_record(one["record_id"]))["status"],"processing")
        with self.assertRaises(ScheduleConflict):
            await preview_plan(self.db,self.cfg,-100111,"urgent",post_ids=[b],target_time=self.ts,override=True)

    async def test_swap_and_compact_are_explicit_and_preserve_ids_history(self):
        a,b=await self.post(1),await self.post(2)
        one=await self.manual(a,self.ts+3600)
        two=await self.manual(b,self.ts+7200)
        plan=await preview_plan(self.db,self.cfg,-100111,"swap",record_ids=[one["record_id"],two["record_id"]])
        swapped=await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        self.assertEqual({x["post_id"]:x["schedule_time"] for x in swapped},{a:self.ts+7200,b:self.ts+3600})
        plan=await preview_plan(self.db,self.cfg,-100111,"compact",earliest=self.ts)
        compact=await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        self.assertEqual({x["schedule_time"] for x in compact},{self.ts,self.ts+3600})
        self.assertEqual((await self.db.get_scheduled_post_record(one["record_id"]))["status"],"cancelled")

    async def test_manual_outside_window_requires_preview(self):
        pid=await self.post(1)
        outside=self.ts-4*3600
        with self.assertRaises(ScheduleConflict):
            await self.manual(pid,outside)
        plan=await preview_plan(self.db,self.cfg,-100111,"manual",post_ids=[pid],target_time=outside,override=True)
        self.assertEqual(await self.db.get_pending_scheduled_posts(),[])
        result=await apply_plan(self.db,self.scheduler,self.cfg,plan,7)
        rec=await self.db.get_scheduled_post_record(result[0]["record_id"])
        self.assertEqual(rec["manual_override"],1)

    async def test_moderation_and_defer_expiry(self):
        p=await self.post(1)
        self.assertTrue(await self.db.set_moderation(p,"defer",7,int(time.time())+3600))
        with self.assertRaises(ScheduleConflict):
            await preview_plan(self.db,self.cfg,-100111,"bulk",post_ids=[p],earliest=self.ts)
        await self.db._change("UPDATE posts SET moderation_until=? WHERE id=?",(int(time.time())-1,p))
        self.assertEqual((await self.db.release_due_moderation())[0]["id"],p)
        self.assertEqual((await self.db.get_post_by_id(p))["moderation_status"],"pending")
        self.assertEqual((await self.db.get_moderation_events(p))[0]["event"],"defer_expired")
        self.assertTrue(await self.db.mark_manual_moderation(p,7))
        self.assertEqual((await self.db.get_post_by_id(p))["moderation_status"],"sent")
        self.assertTrue(await self.db.mark_manual_moderation(p,7,undo=True))

    async def test_real_send_spacing_guard(self):
        a,b=await self.post(1),await self.post(2)
        one=await self.manual(a,self.ts)
        two=await self.manual(b,self.ts+3600)
        await self.db.claim_scheduled_post(one["record_id"])
        await self.db.claim_scheduled_post(two["record_id"])
        self.assertTrue(await self.db.begin_scheduled_send(one["record_id"]))
        self.assertFalse(await self.db.begin_scheduled_send(two["record_id"]))
        await self.db.mark_scheduled_post_sent(one["record_id"])
        self.assertFalse(await self.db.begin_scheduled_send(two["record_id"]))
        self.assertEqual((await self.db.get_post_by_id(a))["moderation_status"],"sent")

    def callback(self,message_id=77,topic_id=12,chat_id=-100222):
        return CallbackQuery(id="cb",from_user=User(id=7,is_bot=False,first_name="Admin"),chat_instance="x",
            message=Message(message_id=message_id,date=datetime.now(ZoneInfo("UTC")),chat=Chat(id=chat_id,type="supergroup"),
                            message_thread_id=topic_id,text="queue"))

    async def test_cancel_from_queue_edits_originating_post_only(self):
        pid=await self.post(1)
        item=await self.manual(pid,self.ts)
        cb=self.callback(message_id=77)
        with patch.object(CallbackQuery,"answer",new=AsyncMock()):
            await schedule.handle_cancel_sched(cb,CancelSchedCallback(record_id=item["record_id"]),self.db,self.cfg,self.scheduler,self.bot)
        self.assertEqual(self.bot.edit_message_reply_markup.await_args.kwargs["message_id"],1001)
        self.assertEqual((await self.db.get_post_by_id(pid))["moderation_status"],"approved")
        self.assertEqual((await self.db.get_moderation_events(pid))[0]["event"],"cancel")

    async def test_next_real_callback_one_click_without_marker(self):
        pid=await self.post(1)
        cb=self.callback(message_id=1001)
        state=SimpleNamespace(clear=AsyncMock())
        with patch.object(CallbackQuery,"answer",new=AsyncMock()):
            await schedule.handle_schedule_callback(cb,ScheduleCallback(post_db_id=pid,option="next"),
                state,self.bot,self.db,self.cfg,self.scheduler)
        self.assertEqual(len(await self.db.get_pending_scheduled_posts()),1)
        self.assertEqual(self.bot.edit_message_reply_markup.await_args.kwargs["message_id"],1001)
        self.bot.send_message.assert_not_awaited()


class ModerationMigration(unittest.IsolatedAsyncioTestCase):
    async def test_old_schedules_not_shifted_by_migration(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/"legacy.db")
            full=Database._MIGRATIONS
            cutoff=next(i for i,s in enumerate(full) if "ADD COLUMN moderation_status " in s)
            try:
                Database._MIGRATIONS=full[:cutoff]
                old=Database(path)
                await old.connect()
                p=await old.save_post_get_id(1,1,"published",11,"{}")
                rid=await old.save_scheduled_post_record(p,-100111,"{}",False,123456)
                await old.close()
            finally:
                Database._MIGRATIONS=full
            current=Database(path)
            await current.connect()
            record=await current.get_scheduled_post_record(rid)
            self.assertEqual(record["schedule_time"],123456)
            self.assertIsNone(record["policy_start_min"])
            self.assertEqual((await current.get_post_by_id(p))["moderation_status"],"scheduled")
            await current.close()
