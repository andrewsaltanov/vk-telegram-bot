
"""Regression tests for durable delivery, using disposable SQLite files and fake APIs."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from config import Config, CommunityConfig
from database import Database, ScheduleConflict, message_ids
from poller import VKPoller
import scheduler
from tracked_send import TrackedSender


class FakeBot:
    def __init__(self):
        self.sent=[]
        self.deleted=[]
    async def send_message(self,**kwargs):
        self.sent.append(kwargs)
        return SimpleNamespace(message_id=len(self.sent)+100)
    async def delete_message(self,**kwargs):
        self.deleted.append(kwargs["message_id"])
        return True
    async def edit_message_reply_markup(self,**kwargs):
        return True


class FakeVK:
    def __init__(self,posts):
        self.posts=posts
        self.calls=[]
    async def get_wall_posts(self,community_id,count=50,offset=0):
        self.calls.append(offset)
        return self.posts[offset:offset+count]
    get_suggested_posts=get_wall_posts
    async def post_exists(self,*args):
        return True


class DeliveryTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.temp.name)/"test.db"))
        await self.db.connect()
        await self.db.upsert_community(1,"Test","test",-100111,11,12)
        self.bot=FakeBot()
        self.cfg=Config("fake", -100222, [1],[CommunityConfig(1,"Test","fake",-100111)],
                        VK_CATCHUP_MAX_PAGES=2,DELIVERY_RETRY_SECONDS=1)
        self.poller=VKPoller(self.bot,self.db,self.cfg,None)

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def new_post(self,vk_id=1):
        content=json.dumps({"text":"test","photos":[]})
        return await self.db.save_post_get_id(vk_id,1,"published",11,content)

    async def new_schedule(self,vk_id=1):
        post=await self.new_post(vk_id)
        now=int(time.time())
        record=await self.db.save_scheduled_post_record(post,-100111,json.dumps({"text":"test","photos":[]}),False,now)
        return post,record

    async def test_inbound_dedup_and_retry(self):
        post={"id":7,"text":"example","date":7,"from_id":-1,"owner_id":-1}
        await self.poller.handle_new_published_post(1,post)
        await self.poller.handle_new_published_post(1,post)
        row=(await self.db.get_due_deliveries())[0]
        self.assertEqual(len(await self.db.get_due_deliveries()),1)
        with patch("poller.send_vk_post_to_topic", side_effect=TelegramBadRequest(SendMessage(chat_id=1,text="x"),"temporary rejection")):
            await self.poller._deliver_post(row)
        row=await self.db.get_post_by_id(row["id"])
        self.assertEqual(row["delivery_status"],"pending")
        self.assertEqual(row["delivery_attempts"],1)
        async def send(bot,**kwargs):
            m=await bot.send_message(chat_id=1,text="x")
            return [m.message_id]
        with patch("poller.send_vk_post_to_topic",side_effect=send):
            await self.poller._deliver_post(row)
        row=await self.db.get_post_by_id(row["id"])
        self.assertEqual(row["delivery_status"],"sent")
        self.assertEqual(message_ids(row,"tg_message_ids","tg_message_id"),[101])

    async def test_inbound_timeout_uncertain_not_replayed(self):
        post_id=await self.new_post()
        row=await self.db.get_post_by_id(post_id)
        with patch("poller.send_vk_post_to_topic",side_effect=TimeoutError()):
            await self.poller._deliver_post(row)
        await self.db.recover_deliveries()
        self.assertEqual((await self.db.get_post_by_id(post_id))["delivery_status"],"uncertain")
        self.assertEqual(await self.db.get_due_deliveries(),[])
        self.assertTrue(await self.db.reconcile_post_delivery(post_id,"retry"))
        self.assertEqual(len(await self.db.get_due_deliveries()),1)

    async def test_crash_recovery_marks_only_ambiguous(self):
        post,record=await self.new_schedule()
        self.assertTrue(await self.db.claim_post_delivery(post,11))
        self.assertTrue(await self.db.claim_scheduled_post(record))
        await self.db.recover_deliveries()
        self.assertEqual((await self.db.get_post_by_id(post))["delivery_status"],"uncertain")
        self.assertEqual((await self.db.get_scheduled_post_record(record))["status"],"pending")
        await self.db.claim_scheduled_post(record)
        await self.db.begin_scheduled_send(record)
        await self.db.save_channel_message_ids(record,[41,42,43])
        await self.db.recover_deliveries()
        row=await self.db.get_scheduled_post_record(record)
        self.assertEqual(row["status"],"uncertain")
        self.assertEqual(message_ids(row,"channel_message_ids","channel_message_id"),[41,42,43])

    async def test_scheduler_claim_prevents_duplicate_send(self):
        _,record=await self.new_schedule()
        scheduler.init(self.bot,self.db,self.cfg)
        async def fake_send(bot,**kwargs):
            m=await bot.send_message(chat_id=-100111,text="test")
            await asyncio.sleep(.01)
            return [m.message_id],None,False
        with patch("scheduler._check_vk_content",new=AsyncMock(return_value=({"text":"test"},False,False))),patch("scheduler.send_post_to_channel",side_effect=fake_send):
            await asyncio.gather(scheduler.execute_scheduled_post(record),scheduler.execute_scheduled_post(record))
        self.assertEqual(len([s for s in self.bot.sent if s["chat_id"]==-100111]),1)
        self.assertEqual((await self.db.get_scheduled_post_record(record))["status"],"sent")

    async def test_partial_channel_send_preserves_all_confirmed_ids(self):
        _,record=await self.new_schedule()
        scheduler.init(self.bot,self.db,self.cfg)
        async def fake_send(bot,**kwargs):
            await bot.send_message(chat_id=-100111,text="part 1")
            await bot.send_message(chat_id=-100111,text="part 2")
            raise TimeoutError()
        with patch("scheduler._check_vk_content",new=AsyncMock(return_value=({"text":"test"},False,False))),patch("scheduler.send_post_to_channel",side_effect=fake_send):
            await scheduler.execute_scheduled_post(record)
            await scheduler.execute_scheduled_post(record)
        row=await self.db.get_scheduled_post_record(record)
        self.assertEqual(row["status"],"uncertain")
        self.assertEqual(message_ids(row,"channel_message_ids","channel_message_id"),[101,102])
        self.assertEqual(len([s for s in self.bot.sent if s["chat_id"]==-100111]),2)

    async def test_paginated_catchup_advances_only_when_finished(self):
        await self.db.update_community_last_id(1,"published",10)
        # 130 unseen posts exceeds the two-page quota.
        vk=FakeVK([{"id":i,"date":i,"text":"test","from_id":-1,"owner_id":-1} for i in range(140,0,-1)])
        c=await self.db.get_community(1)
        with patch("poller.BETWEEN_WALL_TYPES_DELAY",0):
            await self.poller._poll_wall(vk,c,"published")
            self.assertEqual((await self.db.get_community(1))["last_post_id"],10)
            self.assertIsNotNone(await self.db.get_catchup(1,"published"))
            for _ in range(6):
                await self.poller._poll_wall(vk,await self.db.get_community(1),"published")
                if not await self.db.get_catchup(1,"published"):
                    break
        self.assertEqual((await self.db.get_community(1))["last_post_id"],140)
        self.assertEqual(len(await self.db.get_posts_by_community(1,"published")),130)
        self.assertIn(80,vk.calls)

    async def test_long_poll_does_not_skip_wall_gap(self):
        await self.db.update_community_last_id(1,"published",5)
        await self.poller.handle_new_published_post(1,{"id":100,"date":1,"text":"test","from_id":-1,"owner_id":-1})
        self.assertEqual((await self.db.get_community(1))["last_post_id"],5)

    async def test_delete_uses_all_confirmed_ids_without_losing_history(self):
        post=await self.new_post()
        await self.db.save_post_message_ids(post,[99,100,101])
        await self.poller._handle_deleted(await self.db.get_post_by_id(post))
        self.assertEqual(self.bot.deleted,[99,100,101])
        self.assertEqual((await self.db.get_post_by_id(post))["source_deleted"],1)

    async def test_schedule_conflict_atomic_and_draft(self):
        p1=await self.new_post(1)
        p2=await self.new_post(2)
        content=json.dumps({"text":"source"})
        t=int(time.time())+3600
        self.assertTrue(await self.db.set_post_draft_text(p1,"editor"))
        first,_=await self.db.replace_pending_schedule(p1,-100111,content,False,t)
        self.assertTrue(await self.db.set_post_draft_text(p1,"new"))
        rec=await self.db.get_scheduled_post_record(first)
        self.assertEqual(json.loads(rec["content_json"])["text"],"new")
        self.assertTrue(json.loads(rec["content_json"])["editor_override"])
        with self.assertRaises(ScheduleConflict):
            await self.db.replace_pending_schedule(p2,-100111,content,False,t+60)
        second,old=await self.db.replace_pending_schedule(p1,-100111,content,False,t+120)
        self.assertEqual(old[0]["id"],first)
        self.assertEqual((await self.db.get_scheduled_post_record(first))["status"],"cancelled")
        self.assertTrue(await self.db.claim_scheduled_post(second))
        self.assertFalse(await self.db.set_post_draft_text(p1,"must not edit processing"))
        await self.db.mark_scheduled_uncertain(second)
        self.assertFalse(await self.db.set_post_draft_text(p1,"must not edit uncertain"))
        with self.assertRaises(ScheduleConflict):
            await self.db.replace_pending_schedule(p1,-100111,content,False,t+180)

    async def test_atomic_claim_cancellation_and_queue(self):
        _,record=await self.new_schedule()
        self.assertTrue(await self.db.mark_scheduled_post_cancelled(record))
        self.assertFalse(await self.db.claim_scheduled_post(record))

    async def test_comment_forward_saved_before_schedule(self):
        await self.db.record_forward(-100111,44,-100333,55)
        rid=await self.db.create_pending_continuation(-100111,44,"text")
        ready=await self.db.get_ready_continuations()
        self.assertEqual((ready[0]["chat_id"],ready[0]["message_id"]),(-100333,55))
        self.assertTrue(await self.db.claim_continuation(rid))
        self.assertFalse(await self.db.claim_continuation(rid))
        await self.db.record_continuation_chunk(rid,1)
        await self.db.recover_deliveries()
        self.assertEqual((await self.db.get_delivery_stats())["continuations"]["uncertain"],1)


class LegacyMigrationTests(unittest.IsolatedAsyncioTestCase):
    async def test_legacy_rows_never_auto_retry(self):
        with tempfile.TemporaryDirectory() as tmp:
            path=str(Path(tmp)/"legacy.db")
            full=Database._MIGRATIONS
            try:
                Database._MIGRATIONS=full[:4]
                old=Database(path)
                await old.connect()
                a=await old.save_post_get_id(1,1,"published",11,"{}")
                b=await old.save_post_get_id(2,1,"published",11,"{}")
                await old.update_post_message_id(b,99)
                await old.close()
            finally:
                Database._MIGRATIONS=full
            new=Database(path)
            await new.connect()
            self.assertEqual((await new.get_post_by_id(a))["delivery_status"],"uncertain")
            self.assertEqual((await new.get_post_by_id(b))["delivery_status"],"sent")
            self.assertEqual(await new.get_due_deliveries(),[])
            await new.close()
