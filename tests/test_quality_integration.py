"""Quality notices are private, advisory-only, and outside tracked delivery."""
import json
from datetime import datetime
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch
from zoneinfo import ZoneInfo

from aiogram.types import CallbackQuery, Chat, Message, User

from callbacks import PreviewCallback, ScheduleCallback
from config import CommunityConfig, Config
from database import Database
from handlers import schedule
from moderation_quality_warning import warn_about_quality
from poller import VKPoller


class QualityIntegrationTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.db = Database(str(Path(self.temp.name) / "test.db"))
        await self.db.connect()
        await self.db.upsert_community(1, "Test", "fake", -100111, 11, 12)
        self.cfg = Config("fake", -100222, [7], [CommunityConfig(1, "Test", "fake", -100111)])
        self.bot = SimpleNamespace(send_message=AsyncMock(), edit_message_reply_markup=AsyncMock())
        self.original = json.dumps({"text": "Сдам квартиру за 35000 ₽", "photos": []},ensure_ascii=False)
        self.pid = await self.db.save_post_get_id(10,1,"published",11,self.original)
        self.analyzer = SimpleNamespace(review_post=AsyncMock(return_value={}),format_review_warning=lambda result: "⚠️ Возможный повтор: VK #8")

    async def asyncTearDown(self):
        await self.db.close()
        self.temp.cleanup()

    async def deliver(self):
        with patch("poller.send_vk_post_to_topic",new=AsyncMock(return_value=[91])), patch.dict(sys.modules,{"quality_review":self.analyzer}):
            await VKPoller(self.bot,self.db,self.cfg,None)._deliver_post(await self.db.get_post_by_id(self.pid))

    async def test_warning_after_durable_commit_original_unchanged(self):
        async def analyze(db, config, post):
            self.assertEqual(post["delivery_status"], "sent")
            self.assertEqual(post["tg_message_id"],91)
            self.assertEqual(post["content_json"],self.original)
            return {}
        self.analyzer.review_post.side_effect = analyze
        await self.deliver()
        self.bot.send_message.assert_awaited_once()
        params=self.bot.send_message.await_args.kwargs
        self.assertEqual(params["chat_id"], self.cfg.GROUP_ID)
        self.assertEqual(params["message_thread_id"],11)
        self.assertEqual(params["reply_parameters"].message_id,91)
        self.assertEqual(PreviewCallback.unpack(params["reply_markup"].inline_keyboard[0][0].callback_data).post_db_id,self.pid)
        row=await self.db.get_post_by_id(self.pid)
        self.assertEqual(row["delivery_status"],"sent")
        self.assertEqual(row["content_json"],self.original)
        self.assertEqual(await self.db.get_pending_scheduled_posts(),[])

    async def test_analyzer_or_telegram_failure_never_changes_sent(self):
        self.analyzer.review_post.side_effect=RuntimeError("local analysis failed")
        await self.deliver()
        self.bot.send_message.assert_not_awaited()
        self.assertEqual((await self.db.get_post_by_id(self.pid))["delivery_status"],"sent")
        self.analyzer.review_post.side_effect=None
        self.bot.send_message.side_effect=TimeoutError()
        with patch.dict(sys.modules,{"quality_review":self.analyzer}):
            self.assertFalse(await warn_about_quality(self.bot,self.db,self.cfg,self.pid))
        self.assertEqual((await self.db.get_post_by_id(self.pid))["delivery_status"],"sent")
        self.assertEqual(await self.db.get_due_deliveries(),[])

    async def test_clean_post_and_wrong_topic_never_send_warning(self):
        self.analyzer.format_review_warning=lambda result: ""
        await self.deliver()
        self.bot.send_message.assert_not_awaited()
        self.analyzer.format_review_warning=lambda result:"⚠️ Alert"
        await self.db._change("UPDATE posts SET tg_topic_id=99 WHERE id=?",(self.pid,))
        with patch.dict(sys.modules,{"quality_review":self.analyzer}):
            self.assertFalse(await warn_about_quality(self.bot,self.db,self.cfg,self.pid))
        self.bot.send_message.assert_not_awaited()

    async def test_real_analyzer_warning_uses_original_price_and_known_source(self):
        text="Сдам светлую однокомнатную квартиру рядом с метро. Большая кухня, балкон, мебель и бытовая техника. Аренда: 35000 ₽/мес"
        current=json.dumps({"text":text,"photos":[]},ensure_ascii=False)
        historic=json.dumps({"text":text.replace("35000","30000"),"photos":[]},ensure_ascii=False)
        await self.db._change("UPDATE posts SET content_json=? WHERE id=?",(current,self.pid))
        other=await self.db.save_post_get_id(8,1,"suggested",12,historic)
        await self.db.claim_post_delivery(other,12)
        await self.db.save_post_message_ids(other,[80])
        await self.db.set_post_delivery(other,"sent")
        with patch("poller.send_vk_post_to_topic",new=AsyncMock(return_value=[91])):
            await VKPoller(self.bot,self.db,self.cfg,None)._deliver_post(await self.db.get_post_by_id(self.pid))
        self.bot.send_message.assert_awaited_once()
        notice=self.bot.send_message.await_args.kwargs["text"]
        self.assertIn("8",notice)
        self.assertIn("30",notice)
        self.assertIn("35",notice)
        self.assertEqual((await self.db.get_post_by_id(self.pid))["content_json"],current)

    async def test_direct_schedule_runs_advisory_before_commit(self):
        self.analyzer.format_review_warning=lambda result:""
        await self.deliver()
        self.analyzer.format_review_warning=lambda result:"⚠️ Alert"
        async def analyze(db,config,post):
            self.assertEqual(await db.get_pending_scheduled_posts(),[])
            return {}
        self.analyzer.review_post.side_effect=analyze
        cb=CallbackQuery(id="cb",from_user=User(id=7,is_bot=False,first_name="Admin"),chat_instance="x",message=Message(message_id=91,date=datetime.now(ZoneInfo("UTC")),chat=Chat(id=self.cfg.GROUP_ID,type="supergroup"),message_thread_id=11))
        fake_scheduler=SimpleNamespace(add_job=lambda *args,**kwargs:None)
        with patch.dict(sys.modules,{"quality_review":self.analyzer}),patch.object(CallbackQuery,"answer",new=AsyncMock()) as answer,patch.object(schedule,"sync_plan_ui",new=AsyncMock()):
            await schedule.handle_schedule_callback(cb,ScheduleCallback(post_db_id=self.pid,option="next"),SimpleNamespace(clear=AsyncMock()),self.bot,self.db,self.cfg,fake_scheduler)
        self.assertEqual(len(await self.db.get_pending_scheduled_posts()),1)
        self.bot.send_message.assert_awaited_once()
        self.assertIn("Перед планированием", self.bot.send_message.await_args.kwargs["text"])
        self.assertIn("Запланировано", answer.await_args.args[0])


if __name__ == "__main__":
    unittest.main()
