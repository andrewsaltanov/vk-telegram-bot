"""Offline General panel lifecycle and moderator routing tests."""
import asyncio
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import EditMessageText

with patch("dotenv.load_dotenv"):
    from callbacks import PanelActionCallback,PanelCommunityCallback,PlanCallback
    from database import Database
    from general_context import context_reply,is_general_message
    from general_panel import refresh_general_panel,panel_keyboard,PANEL_TITLE
    from handlers import panel,moderator,editor

GROUP=-1001234567890
COMM={"vk_id":11,"name":"A < B","channel_id":-100555,
      "published_topic_id":101,"suggested_topic_id":102}


def config():
    from datetime import timezone
    return SimpleNamespace(
        GROUP_ID=GROUP,ADMIN_IDS=[42,43],TIMEZONE="UTC",tz=timezone.utc,
        POLL_ENABLED=True,POLL_INTERVAL=1200,PUBLISHED_SAFETY_POLL_INTERVAL=14400,
        DELIVERY_MAX_ATTEMPTS=5,
        PUBLISH_START_MIN=480,PUBLISH_END_MIN=1380,PUBLISH_INTERVAL_MIN=60,
        COMMUNITIES=[SimpleNamespace(group_id=11,channel_id=-100555)],
    )


def bot():
    return SimpleNamespace(
        id=987,send_message=AsyncMock(return_value=SimpleNamespace(message_id=500)),
        edit_message_text=AsyncMock(),pin_chat_message=AsyncMock(),create_forum_topic=AsyncMock(),
    )


def msg(thread=None,user=42,group=GROUP,**kw):
    attrs={"chat":SimpleNamespace(id=group),"message_thread_id":thread,"message_id":50,
           "from_user":SimpleNamespace(id=user),"text":"","reply_to_message":None,
           "reply":AsyncMock(),"edit_text":AsyncMock(),"edit_reply_markup":AsyncMock()}
    attrs.update(kw)
    return SimpleNamespace(**attrs)


def cb(thread=None,user=42,group=GROUP):
    return SimpleNamespace(
        message=msg(thread,user,group),from_user=SimpleNamespace(id=user),answer=AsyncMock()
    )


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.temp.name)/"test.db"))
        await self.db.connect()
        self.bot=bot()
        self.cfg=config()

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def test_send_once_edit_and_repin_even_concurrent(self):
        results=await asyncio.gather(
            refresh_general_panel(self.bot,self.db,self.cfg),
            refresh_general_panel(self.bot,self.db,self.cfg),
        )
        self.assertEqual(results,["ready","ready"])
        self.bot.send_message.assert_awaited_once()
        self.assertNotIn("message_thread_id",self.bot.send_message.await_args.kwargs)
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.bot.pin_chat_message.await_count,2)
        self.bot.create_forum_topic.assert_not_awaited()
        state=await self.db.get_general_panel_state(GROUP)
        self.assertEqual((state["message_id"],state["status"]),(500,"ready"))

    async def test_actual_deleted_panel_recreated_only_once(self):
        await refresh_general_panel(self.bot,self.db,self.cfg)
        self.bot.edit_message_text.side_effect=TelegramBadRequest(
            method=EditMessageText(chat_id=GROUP,message_id=500,text="test"),
            message="Bad Request: message to edit not found",
        )
        self.bot.send_message.return_value=SimpleNamespace(message_id=501)
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"ready")
        self.assertEqual(self.bot.send_message.await_count,2)
        state=await self.db.get_general_panel_state(GROUP)
        self.assertEqual(state["message_id"],501)

    async def test_unknown_send_never_automatically_retried(self):
        self.bot.send_message.side_effect=TimeoutError()
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"uncertain")
        self.bot.send_message.side_effect=None
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"uncertain")
        self.bot.send_message.assert_awaited_once()
        self.assertTrue(await self.db.reset_general_panel_for_retry(GROUP))
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"ready")

    async def test_pin_failure_preserves_id_and_never_resends(self):
        self.bot.pin_chat_message.side_effect=RuntimeError()
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"pin_failed")
        self.bot.pin_chat_message.side_effect=None
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"ready")
        self.bot.send_message.assert_awaited_once()

    async def test_database_receipt_failure_never_resends(self):
        with patch.object(self.db,"save_general_panel_message",new=AsyncMock(side_effect=RuntimeError())):
            self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"uncertain")
        self.assertEqual(await refresh_general_panel(self.bot,self.db,self.cfg),"uncertain")
        self.bot.send_message.assert_awaited_once()

    async def test_adopt_requires_actual_bot_panel_and_recovers_uncertain(self):
        self.bot.send_message.side_effect=TimeoutError()
        await refresh_general_panel(self.bot,self.db,self.cfg)
        candidate=msg(user=987,text=PANEL_TITLE+"\nКоманды",reply_markup=panel_keyboard())
        command=msg(text="/panel adopt",reply_to_message=candidate)
        await panel.panel_command(command,self.db,self.cfg,self.bot)
        state=await self.db.get_general_panel_state(GROUP)
        self.assertEqual((state["status"],state["message_id"]),("ready",candidate.message_id))
        self.bot.send_message.assert_awaited_once()

    async def test_foreign_panel_cannot_be_adopted(self):
        candidate=msg(user=123,text=PANEL_TITLE,reply_markup=panel_keyboard())
        command=msg(text="/panel adopt",reply_to_message=candidate)
        await panel.panel_command(command,self.db,self.cfg,self.bot)
        self.assertIsNone(await self.db.get_general_panel_state(GROUP))
        self.bot.send_message.assert_not_awaited()


class RoutingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self):
        moderator._plans.clear()
        self.cfg=config()
        self.db=SimpleNamespace(
            get_communities=AsyncMock(return_value=[COMM]),
            get_community=AsyncMock(return_value=COMM),
            get_post_by_id=AsyncMock(return_value={"id":1,"community_id":11,"tg_topic_id":102}),
        )

    async def test_general_replies_omit_thread_id(self):
        b=bot()
        message=msg(thread=1,chat=SimpleNamespace(id=GROUP,type="supergroup"),bot=b)
        await context_reply(message,"reply")
        b.send_message.assert_awaited_once()
        self.assertNotIn("message_thread_id",b.send_message.await_args.kwargs)
        self.assertTrue(is_general_message(message,self.cfg))

    async def test_buttons_require_admin_and_configured_group(self):
        for callback in (cb(user=99),cb(group=-100999),cb(thread=101)):
            await panel.panel_action(callback,PanelActionCallback(action="queue"),self.db,self.cfg,bot())
            callback.message.reply.assert_not_awaited()
        self.db.get_communities.assert_not_awaited()

    async def test_selector_then_real_calendar_action(self):
        callback=cb()
        await panel.panel_action(callback,PanelActionCallback(action="calendar"),self.db,self.cfg,bot())
        markup=callback.message.reply.await_args.kwargs["reply_markup"]
        selected=PanelCommunityCallback.unpack(markup.inline_keyboard[0][0].callback_data)
        self.assertEqual(selected.community_id,11)
        with patch.object(editor,"send_calendar",new=AsyncMock()) as calendar:
            await panel.panel_community(cb(thread=1),selected,self.db,self.cfg)
            calendar.assert_awaited_once()
            self.assertEqual(calendar.await_args.args[3],COMM)

    async def test_general_moderation_and_settings_route_to_real_views(self):
        with patch.object(moderator,"_moderation_page",new=AsyncMock(return_value=("view",None))) as page:
            await panel.panel_community(cb(),PanelCommunityCallback(action="moderation",community_id=11),self.db,self.cfg)
            page.assert_awaited_once_with(self.db,self.cfg,COMM,42,"pending",0)
        with patch.object(moderator,"_show_settings",new=AsyncMock()) as settings:
            await panel.panel_community(cb(),PanelCommunityCallback(action="settings",community_id=11),self.db,self.cfg)
            settings.assert_awaited_once()

    async def test_general_preview_requires_real_configured_community(self):
        post=await editor._load_authorized_post(cb(),self.db,self.cfg,1)
        self.assertEqual(post["id"],1)
        self.db.get_community.return_value={"vk_id":12,"channel_id":-100222}
        self.assertIsNone(await editor._load_authorized_post(cb(),self.db,self.cfg,1))

    async def test_general_confirm_accepts_none_and_thread_one_same_context(self):
        now=int(time.time())
        plan={"action":"bulk","expires_at":now+120,"changes":[{"post_id":1,"new_time":now+3600}]}
        with patch("scheduler_plans.preview_plan",new=AsyncMock(return_value=plan)), \
             patch("scheduler_plans.apply_plan",new=AsyncMock(return_value=[{"post_id":1}])) as apply, \
             patch("scheduler_plans.sync_plan_ui",new=AsyncMock()):
            await moderator._send_plan_preview(msg(thread=None),self.db,self.cfg,COMM,42,"bulk",post_ids=[1])
            token=next(iter(moderator._plans))
            await moderator.confirm_plan(cb(thread=1),PlanCallback(token=token,action="apply"),self.db,self.cfg,object(),bot())
            apply.assert_awaited_once()


if __name__=="__main__":
    unittest.main()
