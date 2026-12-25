"""Offline regression tests for moderator UI and exact plan confirmation."""
import unittest
import asyncio
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

with patch("dotenv.load_dotenv"):
    from handlers import moderator, editor
    from callbacks import PlanCallback, ScheduleCallback
    from schedule_board import render_board
    from keyboards import get_schedule_keyboard

from ux_utils import parse_policy, policy_free_slots


GROUP=-1001234567890
COMMUNITY={"vk_id":5,"name":"A < B","channel_id":-100123,"published_topic_id":14,
           "suggested_topic_id":15,"schedule_board_msg_id":99,"suggested_board_msg_id":98}


def config():
    return SimpleNamespace(
        GROUP_ID=GROUP,ADMIN_IDS=[42,43],TIMEZONE="UTC",tz=timezone.utc,
        PUBLISH_START_MIN=480,PUBLISH_END_MIN=1380,PUBLISH_INTERVAL_MIN=60,
    )


def msg(user=42,topic=15,**kw):
    return SimpleNamespace(
        chat=SimpleNamespace(id=GROUP),message_thread_id=topic,message_id=99,
        from_user=SimpleNamespace(id=user),reply=AsyncMock(return_value=SimpleNamespace(message_id=55)),
        edit_reply_markup=AsyncMock(),edit_text=AsyncMock(),**kw,
    )


def cb(user=42,topic=15):
    return SimpleNamespace(message=msg(user,topic),from_user=SimpleNamespace(id=user),answer=AsyncMock())


def db_fake():
    return SimpleNamespace(
        get_community_by_topic_id=AsyncMock(return_value=COMMUNITY),
        get_community=AsyncMock(return_value=COMMUNITY),
        get_communities=AsyncMock(return_value=[COMMUNITY]),
        get_post_by_id=AsyncMock(return_value={"id":1,"community_id":5,"tg_topic_id":15,
                                              "content_json":'{"text":"Объявление"}',"moderation_status":"pending"}),
        get_channel_policy=AsyncMock(return_value=None),
        get_channel_schedule=AsyncMock(return_value=[]),
        get_reserved_for_channel=AsyncMock(return_value=[]),
        set_channel_policy=AsyncMock(return_value=True),
    )


class PolicyTests(unittest.TestCase):
    def test_default_grid_inclusive_and_hour_spacing(self):
        now=datetime(2026,12,25,7,30,tzinfo=timezone.utc)
        policy=parse_policy("08:00 23:00 60")
        reserved=[{"id":1,"schedule_time":int(datetime(2026,12,25,9,30,tzinfo=timezone.utc).timestamp())}]
        slots=policy_free_slots(now,reserved,policy,days=1)
        same_day=[s.strftime("%H:%M") for s in slots if s.date()==now.date()]
        self.assertIn("08:00",same_day)
        self.assertNotIn("09:00",same_day)
        self.assertNotIn("10:00",same_day)
        self.assertIn("23:00",same_day)
        self.assertNotIn("00:00",same_day)
        with self.assertRaises(ValueError):
            parse_policy("23:00 08:00 60")

    def test_exact_six_actions_keep_legacy_now_callback(self):
        keyboard=get_schedule_keyboard(1)
        labels=[b.text for row in keyboard.inline_keyboard for b in row]
        self.assertEqual(labels,["✅ В очередь","⚡ Сейчас","📅 Выбрать время","✏️ Редактировать","⏭ Пропустить","❌ Отклонить"])
        self.assertEqual(ScheduleCallback.unpack(keyboard.inline_keyboard[0][1].callback_data).option,"0")


class ModeratorTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        moderator._plans.clear()
        moderator._selected.clear()

    async def test_paginated_board_and_status(self):
        db=db_fake()
        now=int(time.time())
        db.get_channel_schedule.return_value=[
            {"id":n,"schedule_time":now+n*60,"status":"pending" if n%2 else "sent",
             "content_json":'{"text":"A < B"}'} for n in range(1,13)
        ]
        body,markup,page=await render_board(db,config(),COMMUNITY,day=0,page=1)
        self.assertEqual(page,1)
        self.assertIn("стр. 2/2",body)
        self.assertIn("A &lt; B",body)
        self.assertIn("Опубликован",body)
        self.assertIn("Сегодня"," ".join(b.text for row in markup.inline_keyboard for b in row))
        self.assertIn("Завтра"," ".join(b.text for row in markup.inline_keyboard for b in row))

    async def test_board_links_active_posts_to_moderation_and_sent_to_channel(self):
        db=db_fake();now=int(time.time())
        common={"schedule_time":now,"community_id":5,"channel_id":-100123,"post_type":"published","source_delivery_status":"sent","source_deleted":0,"content_json":'{"text":"Квартира < 30 & уютная"}'}
        db.get_channel_schedule.return_value=[
            {**common,"id":1,"status":"pending","tg_topic_id":14,"tg_message_id":1234},
            {**common,"id":2,"status":"pending","post_type":"suggested","tg_topic_id":15,"tg_message_id":1235},
            {**common,"id":3,"status":"sent","tg_topic_id":14,"tg_message_id":1236,"channel_message_id":9876},
            {**common,"id":4,"status":"sent","channel_message_id":None,"channel_message_ids":"[9877,9878]"},
            {**common,"id":5,"status":"pending","tg_topic_id":669,"tg_message_id":1237},
            {**common,"id":6,"status":"sent","channel_message_id":9879,"lifecycle_status":"removed"},
            {**common,"id":7,"status":"pending","tg_topic_id":14,"tg_message_id":1238,"source_deleted":1},
            {**common,"id":8,"status":"sent","channel_message_ids":"broken"},
        ]
        body,markup,_=await render_board(db,config(),COMMUNITY)
        self.assertIn('href="https://t.me/c/1234567890/14/1234"',body)
        self.assertIn('href="https://t.me/c/1234567890/15/1235"',body)
        self.assertIn('href="https://t.me/c/123/9876"',body)
        self.assertIn('href="https://t.me/c/123/9877"',body)
        self.assertNotIn('/14/1236',body);self.assertNotIn('/669/1237',body)
        self.assertNotIn('/123/9879',body);self.assertNotIn('/14/1238',body)
        self.assertEqual(body.count('href="https://t.me/c/'),4)
        self.assertIn('Квартира &lt; 30 &amp; уютная',body)
        self.assertEqual(sum('Открыть' in b.text for row in markup.inline_keyboard for b in row),8)

    async def test_plan_preview_does_not_apply_and_confirm_owner_once(self):
        db=db_fake(); message=msg()
        now=int(time.time())
        plan={"channel_id":COMMUNITY["channel_id"],"action":"bulk","expires_at":now+120,
              "changes":[{"post_id":1,"old_time":None,"new_time":now+3600}]}
        with patch("scheduler_plans.preview_plan",new=AsyncMock(return_value=plan)) as mock_preview, \
             patch("scheduler_plans.apply_plan",new=AsyncMock(return_value=[{"post_id":1}])) as mock_apply, \
             patch("scheduler_plans.sync_plan_ui",new=AsyncMock()) as sync:
            await moderator._send_plan_preview(message,db,config(),COMMUNITY,42,"bulk",post_ids=[1])
            mock_preview.assert_awaited_once()
            mock_apply.assert_not_awaited()
            token=next(iter(moderator._plans))
            action=PlanCallback(token=token,action="apply")
            await moderator.confirm_plan(cb(43),action,db,config(),object(),object())
            mock_apply.assert_not_awaited()
            owner=cb()
            await moderator.confirm_plan(owner,action,db,config(),object(),object())
            mock_apply.assert_awaited_once()
            sync.assert_awaited_once()
            await moderator.confirm_plan(owner,action,db,config(),object(),object())
            mock_apply.assert_awaited_once()

    async def test_concurrent_confirmation_claims_plan_once(self):
        db=db_fake(); now=int(time.time())
        plan={"action":"urgent","expires_at":now+120,"changes":[{"post_id":1,"new_time":now+60}]}
        with patch("scheduler_plans.preview_plan",new=AsyncMock(return_value=plan)), \
             patch("scheduler_plans.apply_plan",new=AsyncMock(return_value=[{"post_id":1}])) as apply, \
             patch("scheduler_plans.sync_plan_ui",new=AsyncMock()):
            await moderator._send_plan_preview(msg(),db,config(),COMMUNITY,42,"urgent",post_ids=[1])
            token=next(iter(moderator._plans))
            data=PlanCallback(token=token,action="apply")
            barrier=asyncio.Event()
            entered=0
            async def concurrent_lookup(*args):
                nonlocal entered
                entered+=1
                if entered==2:
                    barrier.set()
                await barrier.wait()
                return COMMUNITY
            db.get_community_by_topic_id.side_effect=concurrent_lookup
            await asyncio.wait_for(asyncio.gather(
                moderator.confirm_plan(cb(),data,db,config(),object(),object()),
                moderator.confirm_plan(cb(),data,db,config(),object(),object())),timeout=2)
            apply.assert_awaited_once()

    async def test_cancel_plan_never_applies(self):
        db=db_fake(); now=int(time.time())
        plan={"action":"urgent","expires_at":now+120,"changes":[{"post_id":1,"new_time":now+60}]}
        with patch("scheduler_plans.preview_plan",new=AsyncMock(return_value=plan)), \
             patch("scheduler_plans.apply_plan",new=AsyncMock()) as apply:
            await moderator._send_plan_preview(msg(),db,config(),COMMUNITY,42,"urgent",post_ids=[1])
            token=next(iter(moderator._plans))
            await moderator.confirm_plan(cb(),PlanCallback(token=token,action="cancel"),db,config(),object(),object())
            apply.assert_not_awaited()
            self.assertNotIn(token,moderator._plans)

    async def test_shared_channel_post_tools_authorized(self):
        db=db_fake()
        db.get_post_by_id.return_value={"id":1,"community_id":9,"tg_topic_id":20}
        db.get_community.return_value={"vk_id":9,"channel_id":COMMUNITY["channel_id"]}
        post=await editor._load_authorized_post(cb(),db,config(),1)
        self.assertEqual(post["id"],1)
        db.get_community.return_value={"vk_id":9,"channel_id":-555}
        self.assertIsNone(await editor._load_authorized_post(cb(),db,config(),1))

    async def test_policy_persisted_for_channel_by_admin(self):
        db=db_fake()
        with patch.object(moderator,"refresh_schedule_board",new=AsyncMock()) as refresh:
            ok=await moderator._save_policy(msg(),db,config(),COMMUNITY,"08:00 23:00 60")
            self.assertTrue(ok)
            db.set_channel_policy.assert_awaited_once_with(COMMUNITY["channel_id"],480,1380,60,moderator_id=42)
            refresh.assert_awaited_once_with(5)


if __name__=="__main__":
    unittest.main()
