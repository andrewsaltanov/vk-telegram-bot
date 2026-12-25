"""Offline moderation controls and daily deduped reminders."""
import json
import unittest
from datetime import datetime,timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock,patch

with patch("dotenv.load_dotenv"):
    from callbacks import ModerationCallback, ReviewHubCallback, DelChannelCallback
    from handlers import review_hub, moderator, manual
    from moderator_reminders import send_due_reminders

GROUP=-1001234567890
CHANNEL=-1009876543210

def cfg():
    return SimpleNamespace(GROUP_ID=GROUP,ADMIN_IDS=[42],TIMEZONE="UTC",tz=timezone.utc)

def msg(chat=GROUP,topic=None):
    return SimpleNamespace(chat=SimpleNamespace(id=chat),message_thread_id=topic,reply=AsyncMock(),
                           from_user=SimpleNamespace(id=42))

def cb(message=None,uid=42):
    return SimpleNamespace(message=message or msg(),from_user=SimpleNamespace(id=uid),answer=AsyncMock())

def replies(m):
    return "\n".join(str(c.args[0]) for c in m.reply.await_args_list)

def markup(m):
    return [b.callback_data for c in m.reply.await_args_list for row in
            c.kwargs["reply_markup"].inline_keyboard for b in row if b.callback_data]

class HubTests(unittest.IsolatedAsyncioTestCase):
    async def test_attention_scope_and_preview(self):
        row={"id":1,"attention_status":"open","attention_flags":json.dumps(["Дубликат <тест>","Нет контакта"]),
             "content_json":json.dumps({"text":"Автор & оригинал"}),"community_id":11,"vk_post_id":22}
        db=SimpleNamespace(get_post_by_id=AsyncMock(return_value=row),resolve_attention=AsyncMock(return_value=True))
        data=ReviewHubCallback(section="attention",action="open",record_id=1)
        outsider=cb(uid=7)
        await review_hub.review_action(outsider,data,db,cfg(),object())
        db.get_post_by_id.assert_not_awaited()
        same=cb()
        await review_hub.review_action(same,data,db,cfg(),object())
        self.assertIn("Дубликат &lt;тест&gt;",replies(same.message))
        self.assertIn("Автор &amp; оригинал",replies(same.message))
        self.assertTrue(any(x.startswith("ad_preview:") for x in markup(same.message)))
        db.resolve_attention.assert_not_awaited()
        await review_hub.review_action(same,ReviewHubCallback(section="attention",action="ack",record_id=1),db,cfg(),object())
        db.resolve_attention.assert_awaited_once_with(1,42,action="acknowledge")

    async def test_lifecycle_compare_and_explicit_confirmation(self):
        row={"id":7,"record_id":5,"status":"open","kind":"price_changed",
             "old_content_json":json.dumps({"text":"Цена 31 000 ₽"}),
             "new_content_json":json.dumps({"text":"Цена 35 000 ₽"}),"community_id":11,"vk_post_id":22}
        db=SimpleNamespace(get_lifecycle_alert=AsyncMock(return_value=row))
        same=cb()
        await review_hub.review_action(same,ReviewHubCallback(section="lifecycle",action="open",record_id=7),db,cfg(),object())
        self.assertIn("Цена 31 000 ₽",replies(same.message))
        self.assertIn("Цена 35 000 ₽",replies(same.message))
        same=cb()
        await review_hub.review_action(same,ReviewHubCallback(section="lifecycle",action="ask_remove",record_id=7),db,cfg(),object())
        self.assertIn("Подтвердите",replies(same.message))
        self.assertIn("hub:lifecycle:do_remove:7:0",markup(same.message))
        call=AsyncMock(return_value={"status":"resolved"})
        with patch.dict("sys.modules",{"lifecycle":SimpleNamespace(apply_lifecycle_action=call)}):
            await review_hub.review_action(same,ReviewHubCallback(section="lifecycle",action="do_remove",record_id=7),db,cfg(),object())
        call.assert_awaited_once()
        self.assertEqual(call.await_args.args[3:6],(7,"remove",42))

    async def test_report_reason_aggregate_no_personal_info(self):
        row={"id":9,"status":"open","reasons":{"outdated":3,"suspicious":1},"reporter_count":4,
             "channel_id":CHANNEL,"channel_message_id":15}
        with patch("public_subscriber.get_report_case",new=AsyncMock(return_value=row)):
            same=cb()
            await review_hub.review_action(same,ReviewHubCallback(section="reports",action="open",record_id=9),object(),cfg(),object())
        self.assertIn("неактуально: 3",replies(same.message))
        self.assertIn("Сигналов: 4",replies(same.message))
        self.assertNotIn("reporter_id",replies(same.message))

    async def test_reject_reason_is_explicit_and_saved(self):
        row={"id":8,"moderation_status":"pending","tg_message_id":99}
        db=SimpleNamespace(set_moderation=AsyncMock(return_value=True))
        bot=SimpleNamespace(edit_message_reply_markup=AsyncMock())
        with patch.object(moderator,"_load_authorized_post",new=AsyncMock(return_value=row)):
            same=cb()
            await moderator.moderate_post(same,ModerationCallback(post_db_id=8,action="reject"),db,cfg(),bot)
            db.set_moderation.assert_not_awaited()
            packed=next(x for x in markup(same.message) if x.endswith("_duplicate"))
            confirm=ModerationCallback.unpack(packed)
            config=cfg()
            config.ADMIN_IDS=[42,43]
            await moderator.moderate_post(cb(uid=43),confirm,db,config,bot)
            db.set_moderation.assert_not_awaited()
            await moderator.moderate_post(same,confirm,db,config,bot)
            await moderator.moderate_post(same,confirm,db,config,bot)
        db.set_moderation.assert_awaited_once_with(8,"reject",42,defer_until=None,reason="Дубликат / повтор",
                                                  expected_moderation_status="pending",expected_moderated_at=None)

    async def test_operational_commands_never_read_or_mutate_other_group(self):
        from handlers import admin
        other=msg(chat=-1005555555555,topic=101)
        db=SimpleNamespace(get_communities=AsyncMock(),get_all_pending_with_community=AsyncMock(),
                           get_community_by_topic_id=AsyncMock(),set_notifications_muted=AsyncMock())
        await admin.cmd_status(other,db,cfg())
        await admin.cmd_queue(other,db,cfg())
        await admin.cmd_mute(other,db,cfg())
        await admin.cmd_unmute(other,db,cfg())
        db.get_communities.assert_not_awaited()
        db.get_all_pending_with_community.assert_not_awaited()
        db.get_community_by_topic_id.assert_not_awaited()
        db.set_notifications_muted.assert_not_awaited()

    async def test_empty_admin_list_and_missing_sender_fail_closed(self):
        from filters import IsAdmin
        from handlers.common import _require_admin
        config=cfg();config.ADMIN_IDS=[]
        self.assertFalse(await IsAdmin()(msg(),config))
        self.assertFalse(await _require_admin(cb(),config))
        message=msg();message.from_user=None
        self.assertFalse(await IsAdmin()(message,cfg()))

    async def test_bootstrap_state_disallows_old_callback_even_without_env(self):
        from handlers.editor import _load_authorized_post
        db=SimpleNamespace(bootstrap_mutation_allowed=AsyncMock(return_value=False),get_post_by_id=AsyncMock())
        same=cb()
        self.assertIsNone(await _load_authorized_post(same,db,cfg(),1))
        db.get_post_by_id.assert_not_awaited()

    async def test_concurrent_draft_reply_passes_captured_snapshot_and_rejects_stale(self):
        from handlers import editor
        state=SimpleNamespace(get_data=AsyncMock(return_value={"post_db_id":8,"topic_id":101,"prompt_id":99,
                               "expected_override_text":"Версия до правки"}),clear=AsyncMock())
        message=msg(topic=101);message.text="Новая версия";message.reply_to_message=SimpleNamespace(message_id=99)
        db=SimpleNamespace(set_post_draft_text=AsyncMock(return_value=False),get_post_by_id=AsyncMock())
        await editor.save_draft(message,state,db,cfg())
        db.set_post_draft_text.assert_awaited_once_with(8,"Новая версия",moderator_id=42,
                                                       expected_override_text="Версия до правки")
        db.get_post_by_id.assert_not_awaited()
        self.assertIn("черновик изменился",replies(message))

    async def test_custom_time_only_reply_to_current_prompt_can_schedule(self):
        from handlers import schedule
        from callbacks import ScheduleCallback
        state=SimpleNamespace(get_data=AsyncMock(return_value={"post_db_id":8,"chat_id":GROUP,
                             "topic_id":101,"prompt_id":99}),clear=AsyncMock())
        message=msg(topic=101);message.text="20:00";message.reply_to_message=None
        with patch.object(schedule,"_do_schedule",new=AsyncMock()) as apply:
            await schedule.handle_custom_time_input(message,state,object(),object(),cfg(),object())
            apply.assert_not_awaited()
            message.reply_to_message=SimpleNamespace(message_id=98)
            await schedule.handle_custom_time_input(message,state,object(),object(),cfg(),object())
            apply.assert_not_awaited()
            message.reply_to_message=SimpleNamespace(message_id=99)
            await schedule.handle_custom_time_input(message,state,object(),object(),cfg(),object())
            apply.assert_awaited_once()
            self.assertEqual(apply.await_args.args[3],8)
        state.clear.assert_awaited_once()

    async def test_old_delete_button_does_not_delete_directly(self):
        db=SimpleNamespace(get_scheduled_post_record=AsyncMock(return_value={"id":9,"channel_id":CHANNEL,"channel_message_id":15,"channel_message_ids":"[15]"}),
            create_manual_lifecycle_alert=AsyncMock(return_value=4))
        bot=SimpleNamespace(delete_message=AsyncMock())
        same=cb()
        await manual.handle_del_channel(same,DelChannelCallback(record_id=9),db,bot,cfg())
        self.assertIn("Подтвердите удаление",replies(same.message))
        bot.delete_message.assert_not_awaited()

    async def test_report_button_preview_enabled_only_in_selected_channel(self):
        from handlers import editor
        from callbacks import PreviewCallback
        config=cfg()
        config.SUBSCRIBER_CHANNEL_IDS=[CHANNEL]
        row={"id":9,"community_id":11,"vk_post_id":22,"post_type":"suggested","tg_topic_id":101,
             "content_json":json.dumps({"text":"Авторский текст"}),"override_text":None}
        db=SimpleNamespace(get_pending_scheduled_for_post=AsyncMock(return_value=[]),
            get_community=AsyncMock(return_value={"vk_id":11,"channel_id":CHANNEL}))
        same=msg(topic=101)
        with patch.object(editor,"analyze_post_quality",new=AsyncMock(return_value={})), \
                patch.object(editor,"send_channel_preview",new=AsyncMock(return_value=([1],None,False))) as preview:
            await editor._send_preview(same,db,config,row,object())
        markup=preview.await_args.kwargs["report_keyboard"]
        self.assertEqual(markup.inline_keyboard[0][0].callback_data,"subrep:preview")
        self.assertIn("неактивном режиме",replies(same))
        self.assertEqual(preview.await_args.args[1],GROUP)

class ReminderTests(unittest.IsolatedAsyncioTestCase):
    async def test_one_digest_each_day_and_shared_channel(self):
        keys=set()
        async def claim(key):
            if key in keys:
                return False
            keys.add(key);return True
        db=SimpleNamespace(
            get_reminder_policy=AsyncMock(return_value={"enabled":True,"waiting_hours":2,"evening_hour":20}),
            get_communities=AsyncMock(return_value=[{"vk_id":11,"name":"A","channel_id":CHANNEL},
                                                   {"vk_id":12,"name":"B","channel_id":CHANNEL}]),
            get_waiting_moderation_counts=AsyncMock(return_value=[{"community_id":11,"count":3}]),
            get_channel_schedule=AsyncMock(return_value=[]),claim_reminder=AsyncMock(side_effect=claim))
        bot=SimpleNamespace(send_message=AsyncMock())
        now=datetime(2026,12,25,20,0,tzinfo=timezone.utc)
        await send_due_reminders(bot,db,cfg(),now=now)
        await send_due_reminders(bot,db,cfg(),now=now)
        self.assertEqual(bot.send_message.await_count,2)
        for call in bot.send_message.await_args_list:
            self.assertEqual(call.kwargs["chat_id"],GROUP)
            self.assertTrue(call.kwargs["disable_notification"])
            self.assertNotIn("message_thread_id",call.kwargs)
        self.assertIn("A, B",bot.send_message.await_args_list[1].kwargs["text"])
        self.assertEqual(db.get_channel_schedule.await_count,2)

if __name__=="__main__":
    unittest.main()
