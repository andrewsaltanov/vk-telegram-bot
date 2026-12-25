
"""Fail-closed topic migration tests: temporary SQLite + exclusively fake Bot API."""
import asyncio
import json
from pathlib import Path
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,MagicMock,patch
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import SendMessage

from config import Config,CommunityConfig
from database import Database
from topic_bindings import plan_bindings,preflight_database,TopicBindingError,read_db_metadata
from setup import setup_communities
from poller import VKPoller


def cfg(path,**overrides):
    defaults=dict(BOT_TOKEN="fake",GROUP_ID=-100333,ADMIN_IDS=[7],
                  COMMUNITIES=[CommunityConfig(123,"Test","fake",-100111)],
                  DB_PATH=str(path),LEGACY_FORUM_GROUP_ID=-100333)
    defaults.update(overrides)
    return Config(**defaults)


def fake_bot(config):
    async def get_chat(chat_id):
        return SimpleNamespace(id=chat_id,type="supergroup" if chat_id==config.GROUP_ID else "channel",
                               is_forum=chat_id==config.GROUP_ID)
    return SimpleNamespace(get_chat=AsyncMock(side_effect=get_chat),send_chat_action=AsyncMock(return_value=True),
                           send_message=AsyncMock(),create_forum_topic=AsyncMock(),
                           session=SimpleNamespace(close=AsyncMock()))


class StaticChecks(unittest.TestCase):
    def setUp(self):
        self.row={"vk_id":123,"name":"X","screen_name":"x","channel_id":-100111,
                  "published_topic_id":101,"suggested_topic_id":102,"last_post_id":999,"last_suggest_id":1000}
        self.config=cfg("/tmp/nonexistent")

    def test_legacy_requires_explicit_group_attestation(self):
        c=cfg("/tmp/nonexistent",LEGACY_FORUM_GROUP_ID=None)
        with self.assertRaises(TopicBindingError):
            plan_bindings(c,[self.row],None)
        plan=plan_bindings(self.config,[self.row],None)
        self.assertEqual(plan["proposed"][0]["last_post_id"],999)
        self.assertEqual(plan["proposed"][0]["published_topic_id"],101)

    def test_group_mismatch_cannot_be_overridden(self):
        with self.assertRaises(TopicBindingError):
            plan_bindings(self.config,[self.row],-100444)

    def test_channel_mismatch_requires_opt_in_and_no_active_queue(self):
        row=dict(self.row,channel_id=-100222)
        with self.assertRaises(TopicBindingError):
            plan_bindings(self.config,[row],None)
        c=cfg("/tmp/nonexistent",ALLOW_CHANNEL_REBIND=True)
        with self.assertRaises(TopicBindingError):
            plan_bindings(c,[row],None,{123:1})
        plan=plan_bindings(c,[row],None)
        self.assertEqual(plan["proposed"][0]["channel_id"],-100111)
        self.assertEqual(plan["proposed"][0]["last_suggest_id"],1000)

    def test_missing_and_conflicting_topic_ids_never_guessed(self):
        with self.assertRaises(TopicBindingError):
            plan_bindings(self.config,[dict(self.row,published_topic_id=None)],None)
        c=cfg("/tmp/nonexistent",ALLOW_NEW_TOPIC_BINDINGS=True,
              COMMUNITIES=[CommunityConfig(123,"Test","fake",-100111,published_topic_id=111,suggested_topic_id=112)])
        with self.assertRaises(TopicBindingError):
            plan_bindings(c,[self.row],None)
        plan=plan_bindings(c,[],None)
        self.assertEqual((plan["proposed"][0]["published_topic_id"],plan["proposed"][0]["suggested_topic_id"]),(111,112))
        with self.assertRaises(TopicBindingError):
            plan_bindings(self.config,[dict(self.row,published_topic_id=102)],None)

    def test_wrong_pending_topic_refuses_startup(self):
        with self.assertRaises(TopicBindingError):
            plan_bindings(self.config,[self.row],None,pending_posts=[{"id":7,"community_id":123,"post_type":"suggested","tg_topic_id":99}])

    def test_wrong_active_schedule_route_blocks_even_matching_community(self):
        with self.assertRaises(TopicBindingError):
            plan_bindings(self.config,[self.row],None,pending_posts=[{"id":7,"kind":"schedule","community_id":123,"channel_id":-100555}])



class BindingTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"db.sqlite"
        self.db=Database(str(self.path))
        await self.db.connect()
        await self.db.upsert_community(123,"Test","test",-100222,101,102)
        await self.db.update_community_last_id(123,"published",999)
        await self.db.update_community_last_id(123,"suggested",888)
        self.cfg=cfg(self.path,ALLOW_CHANNEL_REBIND=True)
        self.bot=fake_bot(self.cfg)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def test_setup_probes_exact_ids_and_preserves_history(self):
        pid=await self.db.save_post_get_id(10,123,"published",101,"{}")
        await self.db.claim_post_delivery(pid,101)
        await self.db.save_post_message_ids(pid,[55])
        await self.db.set_post_delivery(pid,"sent")
        # A legacy historical sent schedule remains associated with original target.
        rid=await self.db.save_scheduled_post_record(pid,-100222,"{}",False,999)
        await self.db.claim_scheduled_post(rid)
        await self.db.begin_scheduled_send(rid)
        await self.db.mark_scheduled_post_sent(rid)
        await setup_communities(self.bot,self.db,self.cfg)
        row=await self.db.get_community(123)
        self.assertEqual((row["published_topic_id"],row["suggested_topic_id"],row["last_post_id"],row["last_suggest_id"]),(101,102,999,888))
        self.assertEqual(row["channel_id"],-100111)
        self.assertEqual(await self.db.get_forum_group_id(),self.cfg.GROUP_ID)
        self.assertEqual((await self.db.get_scheduled_post_record(rid))["channel_id"],-100222)
        self.assertEqual([x.kwargs["message_thread_id"] for x in self.bot.send_chat_action.await_args_list],[101,102])
        self.bot.create_forum_topic.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()
        self.cfg.ALLOW_CHANNEL_REBIND=False
        self.cfg.LEGACY_FORUM_GROUP_ID=None
        await setup_communities(self.bot,self.db,self.cfg) # repeat is idempotent
        self.bot.create_forum_topic.assert_not_awaited()

    async def test_missing_topic_fails_before_mapping_mutation(self):
        self.bot.send_chat_action.side_effect=[True,TelegramBadRequest(SendMessage(chat_id=-100333,text="x"),"message thread not found")]
        with self.assertRaises(TopicBindingError):
            await setup_communities(self.bot,self.db,self.cfg)
        row=await self.db.get_community(123)
        self.assertEqual(row["channel_id"],-100222)
        self.assertEqual(row["suggested_topic_id"],102)
        self.assertIsNone(await self.db.get_forum_group_id())
        self.bot.create_forum_topic.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_ambiguous_probe_fails_closed(self):
        self.bot.send_chat_action.side_effect=TimeoutError()
        with self.assertRaises(TopicBindingError):
            await setup_communities(self.bot,self.db,self.cfg)
        self.assertIsNone(await self.db.get_forum_group_id())
        self.bot.create_forum_topic.assert_not_awaited()

    async def test_startup_static_failure_before_bot_or_database_created(self):
        import main
        invalid=cfg(Path(self.tmp.name)/"missing.db",LEGACY_FORUM_GROUP_ID=None)
        with patch.object(main,"load_config",return_value=invalid),patch.object(main,"Bot") as bot,patch.object(main,"Database") as database:
            with self.assertRaises(TopicBindingError):
                await main.main()
        bot.assert_not_called();database.assert_not_called()
        self.assertFalse(Path(invalid.DB_PATH).exists())

    async def test_runtime_thread_error_never_erases_mapping_or_recreates(self):
        pid=await self.db.save_post_get_id(901,123,"published",101,json.dumps({"text":"test"}))
        poller=VKPoller(self.bot,self.db,self.cfg,None)
        exception=TelegramBadRequest(SendMessage(chat_id=-100333,text="x"),"message thread not found")
        with patch("poller.send_vk_post_to_topic",side_effect=exception):
            await poller._deliver_post(await self.db.get_post_by_id(pid))
        self.assertEqual((await self.db.get_community(123))["published_topic_id"],101)
        self.assertEqual((await self.db.get_post_by_id(pid))["delivery_status"],"failed")
        another=await self.db.save_post_get_id(902,123,"published",101,json.dumps({"text":"test"}))
        with patch("poller.send_vk_post_to_topic",new=AsyncMock()) as send:
            await poller._deliver_post(await self.db.get_post_by_id(another))
            send.assert_not_awaited()
        self.bot.create_forum_topic.assert_not_awaited()
        self.bot.send_message.assert_not_awaited()

    async def test_initial_zero_watermark_defaults_no_replay(self):
        await self.db._change("UPDATE communities SET last_post_id=0 WHERE vk_id=123")
        poller=VKPoller(self.bot,self.db,self.cfg,None)
        vk=SimpleNamespace(get_wall_posts=AsyncMock(return_value=[{"id":101,"date":1,"text":"historical"}]),get_suggested_posts=AsyncMock(),
                           post_exists=AsyncMock(return_value=True))
        await poller._poll_wall(vk,await self.db.get_community(123),"published")
        self.assertEqual((await self.db.get_community(123))["last_post_id"],101)
        self.assertEqual(await self.db.get_due_deliveries(),[])

    async def test_panel_claim_recovery_and_adopt_cas(self):
        group=self.cfg.GROUP_ID
        a,b=await asyncio.gather(self.db.claim_general_panel(group),self.db.claim_general_panel(group))
        self.assertEqual(sum((a,b)),1)
        await self.db.recover_deliveries()
        self.assertEqual((await self.db.get_general_panel_state(group))["status"],"uncertain")
        self.assertFalse(await self.db.claim_general_panel(group))
        self.assertTrue(await self.db.adopt_general_panel_message(group,123))
        self.assertFalse(await self.db.adopt_general_panel_message(group,124))
        self.assertTrue(await self.db.mark_general_panel_missing(group,123))
        self.assertTrue(await self.db.claim_general_panel(group))
        self.assertTrue(await self.db.save_general_panel_message(group,124))
        self.assertEqual((await self.db.get_general_panel_state(group))["message_id"],124)

    async def test_offline_preflight_only_reads_closed_db(self):
        await self.db.close()
        before=self.path.read_bytes()
        plan=preflight_database(self.cfg,self.path)
        self.assertEqual(plan["proposed"][0]["published_topic_id"],101)
        self.assertEqual(self.path.read_bytes(),before)
        await self.db.connect()
