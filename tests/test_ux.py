"""Regression tests for the publication UX, no VK or Telegram network calls."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

# Avoid loading the real project .env merely to import handler modules.
with patch("dotenv.load_dotenv"):
    from handlers import admin, editor, schedule
    from callbacks import CalendarCallback, PreviewCallback, ScheduleCallback
    from keyboards import get_schedule_keyboard

from ux_utils import effective_post_content, find_possible_duplicates, free_slots


GROUP_ID = -1001234567890


def post(**kwargs):
    base = {
        "id": 10, "vk_post_id": 100, "community_id": 5,
        "post_type": "suggested", "tg_topic_id": 15, "tg_message_id": 20,
        "content_json": json.dumps({
            "text": "Сдаётся уютная студия рядом с метро, без посредников, на длительный срок, 35000 рублей.",
            "photos": ["https://example.test/photo.jpg?exp=1"],
        }),
        "override_text": None,
        "created_at": 1,
    }
    base.update(kwargs)
    return base


def config():
    return SimpleNamespace(
        GROUP_ID=GROUP_ID, ADMIN_IDS=[42], tz=timezone.utc, TIMEZONE="UTC", POLL_ENABLED=True,
        POLL_INTERVAL=1200, PUBLISHED_SAFETY_POLL_INTERVAL=14400,
    )


def fake_message(**kwargs):
    attrs = {
        "chat": SimpleNamespace(id=GROUP_ID), "message_thread_id": 15,
        "text": None, "reply_to_message": None, "from_user": SimpleNamespace(id=42),
        "reply": AsyncMock(return_value=SimpleNamespace(message_id=500)),
    }
    attrs.update(kwargs)
    return SimpleNamespace(**attrs)


def fake_callback(**kwargs):
    attrs = {
        "message": fake_message(), "from_user": SimpleNamespace(id=42), "answer": AsyncMock(),
    }
    attrs.update(kwargs)
    return SimpleNamespace(**attrs)


def fake_db():
    match = post(id=11, vk_post_id=140, post_type="published")
    return SimpleNamespace(
        get_post_by_id=AsyncMock(return_value=post()),
        get_posts_by_community=AsyncMock(return_value=[match]),
        get_pending_scheduled_for_post=AsyncMock(return_value=[]),
        set_post_draft_text=AsyncMock(return_value=True),
        get_pending_for_channel=AsyncMock(return_value=[]),
        get_reserved_for_channel=AsyncMock(return_value=[]),
        get_channel_policy=AsyncMock(return_value=None),
        get_community=AsyncMock(return_value={"name": "Сообщество", "channel_id": -100123}),
        reconcile_post_delivery=AsyncMock(return_value=True),
        reconcile_scheduled_delivery=AsyncMock(return_value=True),
    )


class HelpersTest(unittest.TestCase):
    def test_edit_is_overlay_not_mutation(self):
        item = post(override_text="Отредактированное объявление")
        original = item["content_json"]
        rendered = effective_post_content(item)
        self.assertEqual(rendered["text"], "Отредактированное объявление")
        self.assertTrue(rendered["editor_override"])
        self.assertEqual(item["content_json"], original)
        self.assertEqual(rendered["photos"], json.loads(original)["photos"])

    def test_duplicate_cross_type_and_different_vk_id(self):
        original = post()
        similar = post(id=11, vk_post_id=777, post_type="published")
        unrelated = post(
            id=12, vk_post_id=778, post_type="published",
            content_json=json.dumps({"text": "Ищу соседей для комнаты в Новосибирске, район вокзала."}),
        )
        same_type = post(id=13, vk_post_id=779, community_id=5)
        wrong_group = post(id=14, vk_post_id=780, post_type="published", community_id=6)
        matches = find_possible_duplicates(original, [similar, unrelated, same_type, wrong_group])
        self.assertEqual([(r["vk_post_id"], score) for r, score in matches], [(777, 1)])

    def test_similar_price_edit_detected(self):
        item = post()
        edited = json.loads(item["content_json"])
        edited["text"] = edited["text"].replace("35000", "34000")
        candidate = post(id=11, post_type="published", vk_post_id=550, content_json=json.dumps(edited))
        self.assertGreater(find_possible_duplicates(item, [candidate])[0][1], 0.88)

    def test_short_boilerplate_not_reported(self):
        brief = {"text": "Сдам квартиру"}
        self.assertEqual(
            find_possible_duplicates(
                post(content_json=json.dumps(brief)),
                [post(id=11, post_type="published", content_json=json.dumps(brief))],
            ), [],
        )

    def test_calendar_excludes_conflicts_and_current_record(self):
        now = datetime(2026, 12, 25, 10, 5, tzinfo=timezone.utc)
        booked = [
            {"id": 1, "schedule_time": int((now + timedelta(minutes=55)).timestamp())},
            {"id": 2, "schedule_time": int((now + timedelta(minutes=115)).timestamp())},
        ]
        slots = free_slots(now, booked, days=1, limit=4, exclude_record_ids={1})
        self.assertEqual([s.strftime("%H:%M") for s in slots], ["10:30", "11:00", "11:30", "12:30"])
        self.assertTrue(all(abs(slot.timestamp() - booked[1]["schedule_time"]) >= 1800 for slot in slots))

    def test_keyboard_keeps_old_actions(self):
        callbacks = [b.callback_data for row in get_schedule_keyboard(10).inline_keyboard for b in row]
        self.assertIn(PreviewCallback(post_db_id=10).pack(), callbacks)
        self.assertIn(CalendarCallback(post_db_id=10).pack(), callbacks)
        self.assertIn(ScheduleCallback(post_db_id=10, option="0").pack(), callbacks)


class HandlerTest(unittest.IsolatedAsyncioTestCase):
    async def test_preview_in_forum_shows_likely_duplicate_without_publish(self):
        cb = fake_callback()
        db = fake_db()
        fake_report={"matches":[{"post_id":11,"vk_post_id":140,"community_id":5,
                       "community_name":"Тест","post_type":"published",
                       "reasons":["Совпадает исходный текст"],"text_excerpt":"Сдаётся уютная студия"}],"advertising":[]}
        bot=object()
        with patch.object(editor,"analyze_post_quality",new=AsyncMock(return_value=fake_report)), \
             patch.object(editor,"send_channel_preview",new=AsyncMock(return_value=([1,2],None,False))) as preview:
            await editor.preview_ad(cb, PreviewCallback(post_db_id=10), db, config(), bot)
        cb.answer.assert_awaited_once()
        replies = [c.args[0] for c in cb.message.reply.await_args_list]
        self.assertTrue(any("Подозрительные совпадения" in body and "VK #140" in body for body in replies))
        self.assertTrue(any("Сдаётся уютная студия" in body for body in replies))
        self.assertEqual(preview.await_args.args[1],GROUP_ID)
        self.assertEqual(preview.await_args.args[2],json.loads(post()["content_json"]))
        db.set_post_draft_text.assert_not_awaited()

    async def test_preview_outside_forum_returns_without_fetching(self):
        cb = fake_callback(message=fake_message(chat=SimpleNamespace(id=123)))
        db = fake_db()
        await editor.preview_ad(cb, PreviewCallback(post_db_id=10), db, config())
        cb.answer.assert_awaited_once()
        db.get_post_by_id.assert_not_awaited()
        cb.message.reply.assert_not_awaited()

    async def test_edit_only_captures_reply_to_prompt(self):
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"post_db_id": 10, "topic_id": 15, "prompt_id": 500}),
            clear=AsyncMock(),
        )
        db = fake_db()
        msg = fake_message(text="Не ответ на запрос редактора")
        await editor.save_draft(msg, state, db, config())
        db.set_post_draft_text.assert_not_awaited()
        state.clear.assert_not_awaited()
        msg.reply_to_message = SimpleNamespace(message_id=500)
        await editor.save_draft(msg, state, db, config())
        db.set_post_draft_text.assert_awaited_once_with(10, msg.text, moderator_id=42)
        state.clear.assert_awaited_once()

    async def test_edit_race_cannot_change_scheduled_post(self):
        state = SimpleNamespace(
            get_data=AsyncMock(return_value={"post_db_id": 10, "topic_id": 15, "prompt_id": 500}),
            clear=AsyncMock(),
        )
        db = fake_db()
        db.set_post_draft_text.return_value = False
        msg = fake_message(text="Правка", reply_to_message=SimpleNamespace(message_id=500))
        await editor.save_draft(msg, state, db, config())
        self.assertIn("Правка сейчас недоступна", msg.reply.await_args.args[0])

    async def test_calendar_button_encodes_absolute_time(self):
        cb = fake_callback()
        db = fake_db()
        from handlers.slot_picker import pickers,close_picker
        bot=SimpleNamespace(delete_message=AsyncMock(),edit_message_reply_markup=AsyncMock())
        await editor.show_calendar_picker(cb, CalendarCallback(post_db_id=10), db, config(),bot)
        markup = cb.message.reply.await_args.kwargs["reply_markup"]
        first = ScheduleCallback.unpack(markup.inline_keyboard[0][0].callback_data)
        self.assertEqual(first.post_db_id, 10)
        self.assertTrue(first.option.startswith("p"))
        token,ts=first.option[1:].split("_",1)
        self.assertGreater(int(ts), int(datetime.now(timezone.utc).timestamp()))
        self.assertIn(token,pickers)
        await close_picker(token,bot)

    async def test_absolute_calendar_callback_uses_exact_time_and_rejects_stale(self):
        cb = fake_callback()
        db = fake_db()
        state = SimpleNamespace(clear=AsyncMock(), get_state=AsyncMock(return_value=None))
        future = int((datetime.now(timezone.utc) + timedelta(hours=2)).timestamp())
        scheduler, bot = object(), object()
        with patch.object(schedule, "_do_schedule", new=AsyncMock()) as run:
            await schedule.handle_schedule_callback(
                cb, ScheduleCallback(post_db_id=10, option=f"at{future}"),
                state, bot, db, config(), scheduler,
            )
            run.assert_awaited_once()
            self.assertEqual(int(run.await_args.args[4].timestamp()), future)
            run.reset_mock()
            await schedule.handle_schedule_callback(
                cb, ScheduleCallback(post_db_id=10, option="at1"),
                state, bot, db, config(), scheduler,
            )
            run.assert_not_awaited()

    async def test_review_paginated_and_displays_known_message_ids(self):
        db = fake_db()
        db.get_review_deliveries = AsyncMock(return_value=[
            {"id": 31, "vk_post_id": 300, "status": "uncertain", "tg_topic_id": 15,
             "tg_message_ids": "[111,222]"},
        ])
        msg = fake_message(text="/review inbound 2")
        await admin.cmd_review(msg, db, config())
        db.get_review_deliveries.assert_awaited_once_with("inbound", limit=21, offset=20)
        text = msg.reply.await_args.args[0]
        self.assertIn("111, 222", text)
        self.assertIn("inbound 31", text)

    async def test_resolve_retry_requires_explicit_confirmation(self):
        db = fake_db()
        msg = fake_message(text="/resolve inbound 10 retry")
        await admin.cmd_resolve(msg, db, config())
        db.reconcile_post_delivery.assert_not_awaited()
        self.assertIn("CONFIRM", msg.reply.await_args.args[0])
        msg.text = "/resolve inbound 10 retry CONFIRM"
        await admin.cmd_resolve(msg, db, config())
        db.reconcile_post_delivery.assert_awaited_once_with(10, "retry", None)

    async def test_resolve_sent_records_all_message_ids(self):
        db = fake_db()
        msg = fake_message(text="/resolve scheduled 10 sent 111,222")
        await admin.cmd_resolve(msg, db, config())
        db.reconcile_scheduled_delivery.assert_awaited_once_with(10, "sent", [111, 222], moderator_id=42)

    async def test_resolve_sent_rejects_missing_or_duplicate_ids(self):
        db = fake_db()
        for text in ("/resolve inbound 10 sent", "/resolve inbound 10 sent 111,111"):
            msg = fake_message(text=text)
            await admin.cmd_resolve(msg, db, config())
        db.reconcile_post_delivery.assert_not_awaited()

    async def test_status_escapes_community_name_and_reports_uncertain(self):
        db = SimpleNamespace(
            get_communities=AsyncMock(return_value=[{"vk_id": 5, "name": "A < B"}]),
            get_all_pending_with_community=AsyncMock(return_value=[]),
            get_delivery_stats=AsyncMock(return_value={"inbound": {"uncertain": 1}}),
            get_pending_suggested_count=AsyncMock(return_value=0),
            get_published_count_since=AsyncMock(return_value=1),
        )
        msg = fake_message()
        with patch.object(admin, "get_status", return_value={"long_poll_state": "connected", "long_poll_ok_at": 1}):
            await admin.cmd_status(msg, db, config())
        text = msg.reply.await_args.args[0]
        self.assertIn("A &lt; B", text)
        self.assertIn("неясный результат: 1", text)
        self.assertIn("/review", text)


if __name__ == "__main__":
    unittest.main()
