"""Offline regression tests for temporary picker isolation and cleanup."""
import unittest
from datetime import datetime,timezone,timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

from callbacks import ScheduleCallback,RescheduleCallback
from handlers import schedule,slot_picker
from keyboards import get_calendar_keyboard

GROUP=-1001234567890
POST={"id":21,"community_id":11,"tg_message_id":100}
CHANNEL=-1009876543210

def msg(mid=100,**kwargs):
    m=SimpleNamespace(chat=SimpleNamespace(id=GROUP),message_thread_id=101,message_id=mid,
                      from_user=SimpleNamespace(id=42),reply=AsyncMock(return_value=SimpleNamespace(message_id=500)),
                      edit_reply_markup=AsyncMock(),text=None)
    for k,v in kwargs.items(): setattr(m,k,v)
    return m

def config():
    return SimpleNamespace(GROUP_ID=GROUP,ADMIN_IDS=[42,43],TIMEZONE="UTC",tz=timezone.utc)

def db_fake():
    return SimpleNamespace(get_community=AsyncMock(return_value={"vk_id":11,"channel_id":CHANNEL}),
        get_community_by_topic_id=AsyncMock(return_value={"vk_id":11,"channel_id":CHANNEL}),
        get_pending_scheduled_for_post=AsyncMock(return_value=[]),get_reserved_for_channel=AsyncMock(return_value=[]),
        get_channel_policy=AsyncMock(return_value=None),get_post_by_id=AsyncMock(return_value=POST),
        get_scheduled_post_record=AsyncMock(return_value={"id":7,"post_id":21,"status":"pending"}))

def transport():
    return SimpleNamespace(id=99,delete_message=AsyncMock(),edit_message_reply_markup=AsyncMock(),send_message=AsyncMock(return_value=SimpleNamespace(message_id=501)))

def callback(m,user=42):
    return SimpleNamespace(message=m,from_user=SimpleNamespace(id=user),answer=AsyncMock())

class SlotPickerTests(unittest.IsolatedAsyncioTestCase):
    async def asyncTearDown(self):
        for token,item in list(slot_picker.pickers.items()):
            item["expiry"].cancel()
            slot_picker.pickers.pop(token,None)

    async def create(self,db,bot):
        original=msg()
        token=await slot_picker.open_picker(original,42,POST,db,config(),bot)
        picker=msg(500)
        ts=int((datetime.now(timezone.utc)+timedelta(hours=2)).timestamp())
        return original,picker,token,ScheduleCallback(post_db_id=21,option=f"p{token}_{ts}")

    async def test_success_only_deletes_temporary_picker_and_passes_snapshot(self):
        db,bot=db_fake(),transport()
        db.get_pending_scheduled_for_post.return_value=[{"id":7,"schedule_time":123}]
        original,picker,token,data=await self.create(db,bot)
        state=SimpleNamespace(clear=AsyncMock())
        with patch.object(schedule,"_do_schedule",new=AsyncMock(return_value="success")) as run:
            await schedule.handle_schedule_callback(callback(picker),data,state,bot,db,config(),object())
            self.assertEqual(run.await_args.kwargs["expected_reservation"],((7,123),))
        bot.delete_message.assert_awaited_once_with(chat_id=GROUP,message_id=500)
        original.edit_reply_markup.assert_not_awaited()
        self.assertNotIn(token,slot_picker.pickers)

    async def test_other_moderator_and_duplicate_click_do_not_book(self):
        db,bot=db_fake(),transport()
        _,picker,token,data=await self.create(db,bot)
        state=SimpleNamespace(clear=AsyncMock())
        with patch.object(schedule,"_do_schedule",new=AsyncMock(return_value="success")) as run:
            await schedule.handle_schedule_callback(callback(picker,43),data,state,bot,db,config(),object())
            run.assert_not_awaited()
            await schedule.handle_schedule_callback(callback(picker),data,state,bot,db,config(),object())
            await schedule.handle_schedule_callback(callback(picker),data,state,bot,db,config(),object())
            run.assert_awaited_once()

    async def test_conflict_refreshes_picker_but_does_not_delete_new_or_canonical(self):
        db,bot=db_fake(),transport()
        _,picker,token,data=await self.create(db,bot)
        picker.reply.return_value=SimpleNamespace(message_id=501)
        with patch.object(schedule,"_do_schedule",new=AsyncMock(return_value="conflict")):
            await schedule.handle_schedule_callback(callback(picker),data,SimpleNamespace(clear=AsyncMock()),bot,db,config(),object())
        self.assertNotIn(token,slot_picker.pickers)
        self.assertEqual([x["message_id"] for x in slot_picker.pickers.values()],[501])
        bot.delete_message.assert_awaited_once_with(chat_id=GROUP,message_id=500)

    async def test_old_legacy_picker_hides_keyboard_without_scheduling(self):
        db,bot=db_fake(),transport()
        ts=datetime.now(timezone.utc)+timedelta(hours=2)
        picker=msg(500,text="📅 08:00–23:00 (UTC). Выберите время. Слот будет перепроверен.",
                   from_user=SimpleNamespace(id=99),reply_markup=get_calendar_keyboard(21,[ts]))
        data=ScheduleCallback.unpack(picker.reply_markup.inline_keyboard[0][0].callback_data)
        with patch.object(schedule,"_do_schedule",new=AsyncMock()) as run:
            await schedule.handle_schedule_callback(callback(picker),data,SimpleNamespace(clear=AsyncMock()),bot,db,config(),object())
            run.assert_not_awaited()
        picker.edit_reply_markup.assert_awaited_once_with(reply_markup=None)
        bot.delete_message.assert_not_awaited()

    async def test_reschedule_preserves_canonical_badge_and_opens_fresh_slots(self):
        db,bot=db_fake(),transport()
        original=msg()
        await schedule.handle_reschedule(callback(original),RescheduleCallback(post_db_id=21,record_id=7),db,bot,config())
        original.reply.assert_awaited_once()
        bot.edit_message_reply_markup.assert_not_awaited()
        self.assertEqual(len(slot_picker.pickers),1)

    async def test_custom_time_success_removes_picker_and_exact_prompt_only(self):
        db,bot=db_fake(),transport()
        _,picker,token,_=await self.create(db,bot)
        picker.reply.return_value=SimpleNamespace(message_id=502)
        state=SimpleNamespace(clear=AsyncMock(),set_state=AsyncMock(),set_data=AsyncMock())
        await schedule.handle_schedule_callback(callback(picker),ScheduleCallback(post_db_id=21,option=f"p{token}_custom"),state,bot,db,config(),object())
        snapshot=state.set_data.await_args.args[0]
        self.assertEqual(snapshot["prompt_id"],502)
        state.get_data=AsyncMock(return_value=snapshot)
        answer=msg(503,text="20:00",reply_to_message=SimpleNamespace(message_id=502))
        with patch.object(schedule,"_do_schedule",new=AsyncMock(return_value="success")) as run:
            await schedule.handle_custom_time_input(answer,state,bot,db,config(),object())
            self.assertEqual(run.await_args.kwargs["expected_reservation"],())
        self.assertEqual({x.kwargs["message_id"] for x in bot.delete_message.await_args_list},{500,502})

    async def test_cancel_picker_keeps_canonical(self):
        db,bot=db_fake(),transport()
        _,picker,token,_=await self.create(db,bot)
        await schedule.handle_schedule_callback(callback(picker),ScheduleCallback(post_db_id=21,option=f"p{token}_cancel"),SimpleNamespace(),bot,db,config(),object())
        bot.delete_message.assert_awaited_once_with(chat_id=GROUP,message_id=500)
        self.assertNotIn(token,slot_picker.pickers)

    async def test_cancel_custom_time_removes_exact_picker_and_prompt(self):
        from callbacks import CancelCustomTimeCallback
        db,bot=db_fake(),transport()
        _,picker,token,_=await self.create(db,bot)
        picker.reply.return_value=SimpleNamespace(message_id=502)
        state=SimpleNamespace(set_state=AsyncMock(),set_data=AsyncMock(),clear=AsyncMock())
        await schedule.handle_schedule_callback(callback(picker),ScheduleCallback(post_db_id=21,option=f"p{token}_custom"),state,bot,db,config(),object())
        state.get_data=AsyncMock(return_value=state.set_data.await_args.args[0])
        await schedule.handle_cancel_custom_time(callback(msg(502)),CancelCustomTimeCallback(post_db_id=21),state,config(),bot)
        self.assertEqual({x.kwargs["message_id"] for x in bot.delete_message.await_args_list},{500,502})
        self.assertNotIn(token,slot_picker.pickers)

    async def test_expiry_waits_for_inflight_click(self):
        db,bot=db_fake(),transport()
        _,_,token,_=await self.create(db,bot)
        item=slot_picker.pickers[token]
        item["expiry"].cancel()
        item["busy"]=True
        waits=[]
        async def fake_sleep(seconds):
            waits.append(seconds)
            if seconds==1:
                bot.delete_message.assert_not_awaited()
                item["busy"]=False
        with patch.object(slot_picker.asyncio,"sleep",side_effect=fake_sleep):
            await slot_picker._expire(token,bot)
        self.assertEqual(waits,[slot_picker.TTL,1])
        bot.delete_message.assert_awaited_once_with(chat_id=GROUP,message_id=500)

class ReservationCASTests(unittest.IsolatedAsyncioTestCase):
    async def test_two_moderators_same_snapshot_only_one_can_reserve(self):
        import asyncio
        import json
        import tempfile
        from pathlib import Path
        from config import Config,CommunityConfig
        from database import Database,ScheduleConflict
        with tempfile.TemporaryDirectory() as tmp:
            db=Database(str(Path(tmp)/"test.db"))
            await db.connect()
            try:
                await db.upsert_community(11,"Test","test",CHANNEL,101,102)
                cfg=Config("fake",GROUP,[42,43],[CommunityConfig(11,"Test","fake",CHANNEL)])
                pid=await db.save_post_get_id(15,11,"suggested",102,json.dumps({"text":"test","photos":[]}))
                await db.claim_post_delivery(pid,102)
                await db.save_post_message_ids(pid,[100])
                await db.set_post_delivery(pid,"sent")
                tomorrow=(datetime.now(cfg.tz)+timedelta(days=1)).replace(hour=8,minute=0,second=0,microsecond=0)
                ts=int(tomorrow.timestamp())
                result=await asyncio.gather(
                    db.direct_channel_schedule(cfg,CHANNEL,"manual",pid,42,ts,expected_reservation=()),
                    db.direct_channel_schedule(cfg,CHANNEL,"manual",pid,43,ts+3600,expected_reservation=()),
                    return_exceptions=True)
                self.assertEqual(sum(isinstance(x,ScheduleConflict) for x in result),1)
                pending=await db.get_pending_scheduled_for_post(pid)
                self.assertEqual(len(pending),1)
                snapshot=slot_picker.reservation_snapshot(pending)
                await db.direct_channel_schedule(cfg,CHANNEL,"manual",pid,42,ts+7200,expected_reservation=snapshot)
                with self.assertRaises(ScheduleConflict):
                    await db.direct_channel_schedule(cfg,CHANNEL,"manual",pid,43,ts+10800,expected_reservation=snapshot)
                self.assertEqual(len(await db.get_pending_scheduled_for_post(pid)),1)
            finally:
                await db.close()
