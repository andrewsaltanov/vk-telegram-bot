import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import aiosqlite

from public_subscriber import (
    NAVIGATION_TEXT, init_subscriber_features, validate_subscriber_features,
    prepare_report_button, get_report_button, finalize_report_button,
    get_report_companion_ids, find_report_publication, submit_report,
    get_report_case, list_report_cases, resolve_report_case,
    mark_report_publication_removed, maintain_navigation, preview_report_button,
)
from post_sender import send_post_to_channel, send_channel_preview
from aiogram.types import BufferedInputFile

CID=-1001234567890


class SubscriberTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.temp=tempfile.TemporaryDirectory()
        self.db=SimpleNamespace(db_path=os.path.join(self.temp.name,"synthetic.db"))
        self.config=SimpleNamespace(SUBSCRIBER_CHANNEL_IDS=[CID], SUBSCRIBER_REPORTS_ENABLED=True,
            SUBSCRIBER_NAVIGATION_ENABLED=True, COMMUNITIES=[SimpleNamespace(channel_id=CID)])
        self.bot=SimpleNamespace(
            get_me=AsyncMock(return_value=SimpleNamespace(username="Example_bot",id=11)),
            get_chat=AsyncMock(return_value=SimpleNamespace(type="channel",pinned_message=None)),
            get_chat_member=AsyncMock(return_value=SimpleNamespace(status="administrator",can_edit_messages=True,can_post_messages=True)),
            send_message=AsyncMock(return_value=SimpleNamespace(message_id=500)),
            pin_chat_message=AsyncMock(),edit_message_text=AsyncMock())
        async with aiosqlite.connect(self.db.db_path) as c:
            await c.executescript("""CREATE TABLE posts(id INTEGER PRIMARY KEY,community_id INTEGER,tg_topic_id INTEGER,tg_message_id INTEGER);
            INSERT INTO posts VALUES(1,111,22,33);
            CREATE TABLE scheduled_channel_posts(id INTEGER PRIMARY KEY,channel_id INTEGER,status TEXT,channel_message_id INTEGER,post_id INTEGER,lifecycle_status TEXT DEFAULT 'active');""")
            await c.commit()
        await init_subscriber_features(self.db)

    async def asyncTearDown(self):
        self.temp.cleanup()

    async def record(self,rid=1,channel=CID,status="sent"):
        async with aiosqlite.connect(self.db.db_path) as c:
            await c.execute("INSERT INTO scheduled_channel_posts(id,channel_id,status,channel_message_id,post_id) VALUES(?,?,?,?,1)",(rid,channel,status,100+rid))
            await c.commit()
        markup=await prepare_report_button(self.bot,self.db,self.config,rid,channel)
        token=markup.inline_keyboard[0][0].url.split("rp_")[1] if markup else None
        return token

    async def test_report_origin_optin_dedup_case_resolution(self):
        token=await self.record()
        self.assertIsNone(await self.record(2,-10022222222))
        self.assertIsNone(await find_report_publication(self.db,self.config,"A"*22))
        self.assertEqual((await find_report_publication(self.db,self.config,token))["channel_message_id"],101)
        self.assertEqual(await submit_report(self.db,self.config,token,101,"outdated"),("new",1))
        self.assertEqual(await submit_report(self.db,self.config,token,101,"other"),("duplicate",1))
        self.assertEqual(await submit_report(self.db,self.config,token,102,"suspicious"),("aggregated",1))
        case=await get_report_case(self.db,1)
        self.assertEqual(case["reporter_count"],2)
        self.assertEqual(case["reasons"],{"outdated":1,"suspicious":1})
        self.assertEqual(len(await list_report_cases(self.db)),1)
        self.assertNotIn("reporter_id",case)
        self.assertTrue(await resolve_report_case(self.db,1,"reviewed",999))
        self.assertEqual(await submit_report(self.db,self.config,token,103,"other"),("closed",1))
        self.assertFalse(await resolve_report_case(self.db,1,"dismissed",999))
        self.assertEqual((await list_report_cases(self.db,"resolved"))[0]["resolution"],"reviewed")

    async def test_rate_limit_and_pseudonymous_storage(self):
        for rid in range(1,7):
            token=await self.record(rid)
            result,_=await submit_report(self.db,self.config,token,654321,"outdated",now=100000)
            self.assertEqual(result,"new" if rid<=5 else "limited")
        async with aiosqlite.connect(self.db.db_path) as c:
            async with c.execute("SELECT reporter_key FROM subscriber_report_events LIMIT 1") as cur:
                key=(await cur.fetchone())[0]
                self.assertEqual(len(key),64)
                self.assertNotEqual(key,"654321")

    async def test_companion_once_and_stale_record(self):
        token=await self.record()
        self.assertIsNotNone(await get_report_button(self.db,1))
        await finalize_report_button(self.bot,self.db,self.config,1,{"companion_needed":True})
        await finalize_report_button(self.bot,self.db,self.config,1,{"companion_needed":True})
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(await get_report_companion_ids(self.db,1),[500])
        await mark_report_publication_removed(self.db,1)
        self.assertIsNone(await get_report_button(self.db,1))
        self.assertIsNone(await find_report_publication(self.db,self.config,token))

    async def test_navigation_disabled_never_posts_or_pins(self):
        self.config.SUBSCRIBER_NAVIGATION_ENABLED=False
        await maintain_navigation(self.bot,self.db,self.config)
        await init_subscriber_features(self.db)
        await maintain_navigation(self.bot,self.db,self.config)
        self.bot.send_message.assert_not_awaited()
        self.bot.pin_chat_message.assert_not_awaited()
        self.bot.edit_message_text.assert_not_awaited()

    async def test_navigation_idempotent_restart(self):
        await validate_subscriber_features(self.bot,self.config)
        await maintain_navigation(self.bot,self.db,self.config)
        await maintain_navigation(self.bot,self.db,self.config)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs["text"],NAVIGATION_TEXT)
        self.bot.pin_chat_message.assert_awaited_once()
        self.bot.get_chat.return_value=SimpleNamespace(type="channel",pinned_message=SimpleNamespace(message_id=500))
        await init_subscriber_features(self.db)
        await maintain_navigation(self.bot,self.db,self.config)
        self.bot.send_message.assert_awaited_once()
        self.bot.pin_chat_message.assert_awaited_once()

    async def test_navigation_ambiguous_never_recreates(self):
        self.bot.send_message.side_effect=TimeoutError()
        await maintain_navigation(self.bot,self.db,self.config)
        await init_subscriber_features(self.db)
        await maintain_navigation(self.bot,self.db,self.config)
        self.bot.send_message.assert_awaited_once()
        self.bot.pin_chat_message.assert_not_awaited()

    async def test_permissions_fail_closed(self):
        self.bot.get_chat_member.return_value=SimpleNamespace(status="member")
        with self.assertRaises(ValueError):
            await validate_subscriber_features(self.bot,self.config)

    async def test_renderer_text_album_and_preview(self):
        await self.record()
        markup=await get_report_button(self.db,1)
        bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=1)),
            send_media_group=AsyncMock(return_value=[SimpleNamespace(message_id=2),SimpleNamespace(message_id=3)]),
            send_photo=AsyncMock(return_value=SimpleNamespace(message_id=4)))
        layout={}
        await send_post_to_channel(bot,CID,{"text":"Авторский текст"},report_keyboard=markup,subscriber_layout=layout)
        self.assertEqual(bot.send_message.await_args.kwargs["reply_markup"],markup)
        self.assertFalse(layout.get("companion_needed"))
        self.assertEqual(layout["report_anchor_id"],1)
        files=[BufferedInputFile(b"x",filename="x"),BufferedInputFile(b"y",filename="y")]
        with patch("post_sender._download_photos",AsyncMock(return_value=files)):
            bot.send_message.reset_mock()
            layout={}
            ids,_,_=await send_post_to_channel(bot,CID,{"text":"Авторский текст","photos":["x","y"]},
                report_keyboard=markup,subscriber_layout=layout)
            self.assertEqual(ids,[2,3])
            self.assertTrue(layout["companion_needed"])
            self.assertNotIn("report_anchor_id",layout)
            bot.send_message.assert_not_awaited()
            ids,_,_=await send_channel_preview(bot,-1009876543210,{"text":"Авторский текст","photos":["x","y"]},
                report_keyboard=preview_report_button())
            self.assertEqual(ids,[2,3,1])
            self.assertEqual(bot.send_message.await_args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data,"subrep:preview")

    async def test_report_anchor_single_photo_and_long_album(self):
        token=await self.record()
        markup=await get_report_button(self.db,1)
        bot=SimpleNamespace(send_message=AsyncMock(return_value=SimpleNamespace(message_id=7)),
            send_media_group=AsyncMock(return_value=[SimpleNamespace(message_id=2),SimpleNamespace(message_id=3)]),
            send_photo=AsyncMock(return_value=SimpleNamespace(message_id=4)))
        file=BufferedInputFile(b"x",filename="x")
        with patch("post_sender._download_photos",AsyncMock(return_value=[file])):
            layout={}
            await send_post_to_channel(bot,CID,{"text":"Текст","photos":["x"]},report_keyboard=markup,subscriber_layout=layout)
            self.assertEqual(layout["report_anchor_id"],4)
        with patch("post_sender._download_photos",AsyncMock(return_value=[file,file])):
            layout={}
            await send_post_to_channel(bot,CID,{"text":"Длинный текст "*200,"photos":["x","y"]},report_keyboard=markup,subscriber_layout=layout)
            self.assertEqual(layout["report_anchor_id"],7)
            self.assertFalse(layout.get("companion_needed"))
        layout={}
        await send_post_to_channel(bot,CID,{"text":"Текст"},subscriber_layout=layout)
        self.assertNotIn("report_anchor_id",layout)

    async def test_moderator_unavailable_prevents_stale_report(self):
        token=await self.record()
        async with aiosqlite.connect(self.db.db_path) as c:
            await c.execute("UPDATE scheduled_channel_posts SET lifecycle_status='unavailable' WHERE id=1")
            await c.commit()
        self.assertEqual((await find_report_publication(self.db,self.config,token))["lifecycle_status"],"unavailable")
        self.assertEqual(await submit_report(self.db,self.config,token,101,"other"),("unavailable",1))
        self.assertIsNone(await get_report_case(self.db,1))
