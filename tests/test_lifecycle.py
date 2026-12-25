"""Offline lifecycle and moderator state regression coverage."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, patch

from aiogram.types import InlineKeyboardMarkup,InlineKeyboardButton
from config import Config,CommunityConfig
from database import Database
from lifecycle import check_lifecycle_once,apply_lifecycle_action,send_lifecycle_notifications
from public_subscriber import init_subscriber_features
from vk_client import VKClient


class LifecycleTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.db=Database(str(Path(self.tmp.name)/'test.db'))
        await self.db.connect()
        await init_subscriber_features(self.db)
        await self.db.upsert_community(1,'Test','fake',-100111,11,12)
        self.config=Config('fake',-100222,[7],[CommunityConfig(1,'Test','fake',-100111,'fake-user')])
        self.bot=SimpleNamespace(send_message=AsyncMock(),edit_message_text=AsyncMock(),edit_message_reply_markup=AsyncMock(return_value=True),delete_message=AsyncMock(return_value=True))
        self.now=int(time.time())
        self.old={'text':'Сдам квартиру. Цена аренды: 30000 ₽/мес','photos':[]}
        self.new={'text':'Сдам квартиру. Цена аренды: 35000 ₽/мес','photos':[]}

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def make(self,vk_id=10,lane='published',layout='single_text',ids=(101,)):
        topic=11 if lane=='published' else 12
        content=json.dumps(self.old,ensure_ascii=False)
        pid=await self.db.save_post_get_id(vk_id,1,lane,topic,content)
        await self.db.claim_post_delivery(pid,topic)
        await self.db.save_post_message_ids(pid,[50+vk_id])
        await self.db.set_post_delivery(pid,'sent')
        sid=await self.db.save_scheduled_post_record(pid,-100111,content,lane=='suggested',self.now)
        await self.db.claim_scheduled_post(sid)
        await self.db.begin_scheduled_send(sid)
        await self.db.save_channel_message_ids(sid,list(ids))
        await self.db.mark_scheduled_post_sent(sid)
        await self.db.initialize_lifecycle_record(sid,content,layout)
        return pid,sid

    def mock_vk(self,results):
        instance=SimpleNamespace(fetch_lifecycle_sources=AsyncMock(return_value=results))
        cls=SimpleNamespace(__aenter__=AsyncMock(return_value=instance),__aexit__=AsyncMock())
        # MagicMock class supplies async context-manager special methods.
        from unittest.mock import MagicMock
        fake=MagicMock(); fake.return_value.__aenter__.return_value=instance
        return patch('lifecycle.VKClient',fake),instance

    async def observe(self,results,now=None):
        fake,instance=self.mock_vk(results)
        with fake,patch('lifecycle.VKClient.extract_post_content',side_effect=VKClient.extract_post_content):
            await check_lifecycle_once(self.db,self.config,self.now if now is None else now)
        return instance

    async def test_source_edit_notification_dedup_never_public_mutates(self):
        p,s=await self.make()
        raw={'id':10,'owner_id':-1,'text':self.new['text']}
        vk=await self.observe({10:('present',raw)})
        vk.fetch_lifecycle_sources.assert_awaited_once_with(1,[10])
        alerts=await self.db.get_lifecycle_alerts()
        self.assertEqual(len(alerts),1)
        self.assertEqual(alerts[0]['kind'],'edited')
        self.assertEqual(json.loads(alerts[0]['old_content_json'])['text'],self.old['text'])
        self.assertEqual(json.loads(alerts[0]['new_content_json'])['text'],self.new['text'])
        await send_lifecycle_notifications(self.bot,self.db,self.config)
        await send_lifecycle_notifications(self.bot,self.db,self.config)
        self.bot.send_message.assert_awaited_once()
        self.assertEqual(self.bot.send_message.await_args.kwargs['chat_id'],self.config.GROUP_ID)
        self.assertIn('30 000',self.bot.send_message.await_args.kwargs['text'])
        self.assertIn('35 000',self.bot.send_message.await_args.kwargs['text'])
        self.bot.edit_message_text.assert_not_awaited(); self.bot.delete_message.assert_not_awaited()
        same=await self.observe({10:('present',raw)},self.now+1)
        same.fetch_lifecycle_sources.assert_not_awaited()
        await self.observe({10:('present',raw)},self.now+21601)
        self.assertEqual(len(await self.db.get_lifecycle_alerts()),1)
        self.assertEqual(json.loads((await self.db.get_post_by_id(p))['content_json']),self.old)
        self.assertEqual(json.loads((await self.db.get_scheduled_post_record(s))['content_json']),self.old)

    async def test_suggested_missing_not_deletion_unknown_published_not_explicit(self):
        await self.make(10,'suggested'); await self.make(20,'published',ids=(102,))
        await self.observe({10:('missing',None),20:('missing',None)})
        alerts=await self.db.get_lifecycle_alerts()
        self.assertEqual([(a['vk_post_id'],a['kind']) for a in alerts],[(20,'source_unavailable')])
        self.bot.delete_message.assert_not_awaited()

    async def test_explicit_update_rechecks_source_and_preserves_history(self):
        p,s=await self.make()
        raw={'id':10,'owner_id':-1,'text':self.new['text']}
        await self.observe({10:('present',raw)})
        a=(await self.db.get_lifecycle_alerts())[0]
        fake,_=self.mock_vk({10:('present',raw)})
        with fake,patch('lifecycle.VKClient.extract_post_content',side_effect=VKClient.extract_post_content):
            result=await apply_lifecycle_action(self.bot,self.db,self.config,a['id'],'update',7)
        self.assertEqual(result['status'],'resolved')
        self.bot.edit_message_text.assert_awaited_once()
        self.assertEqual(self.bot.edit_message_text.await_args.kwargs['chat_id'],-100111)
        self.assertIn('35000',self.bot.edit_message_text.await_args.kwargs['text'])
        self.assertEqual(json.loads((await self.db.get_post_by_id(p))['content_json']),self.old)
        self.assertEqual((await self.db.get_scheduled_post_record(s))['status'],'sent')
        self.assertEqual((await self.db.get_lifecycle_alert(a['id']))['moderator_id'],7)
        with self.assertRaises(ValueError):
            await apply_lifecycle_action(self.bot,self.db,self.config,a['id'],'update',7)
        self.bot.edit_message_text.assert_awaited_once()

    async def test_explicit_unavailable_marks_verified_button_only_original_text_unchanged(self):
        p,s=await self.make()
        await self.db.initialize_lifecycle_record(s,json.dumps(self.old),'single_text',101)
        aid=await self.db.create_manual_lifecycle_alert(s,7)
        old_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='Сообщить',url='https://t.me/fakebot?start=opaque')]])
        with patch('public_subscriber.get_report_button',new=AsyncMock(return_value=old_markup)):
            res=await apply_lifecycle_action(self.bot,self.db,self.config,aid,'unavailable',7)
        self.assertEqual(res['status'],'resolved'); self.assertTrue(res['public_marker'])
        self.bot.edit_message_reply_markup.assert_awaited_once()
        args=self.bot.edit_message_reply_markup.await_args.kwargs
        self.assertEqual(args['message_id'],101); self.assertEqual(args['chat_id'],-100111)
        button=args['reply_markup'].inline_keyboard[0][0]
        self.assertEqual(button.text,'❌ Неактуально'); self.assertEqual(button.url,'https://t.me/fakebot?start=opaque')
        self.bot.edit_message_text.assert_not_awaited(); self.bot.delete_message.assert_not_awaited()
        self.assertEqual(json.loads((await self.db.get_scheduled_post_record(s))['content_json']),self.old)
        self.assertEqual((await self.db.get_scheduled_post_record(s))['lifecycle_status'],'unavailable')

    async def test_unavailable_without_verified_button_marks_internal_only(self):
        p,s=await self.make(layout=None)
        aid=await self.db.create_manual_lifecycle_alert(s,7)
        res=await apply_lifecycle_action(self.bot,self.db,self.config,aid,'unavailable',7)
        self.assertEqual(res['status'],'resolved'); self.assertFalse(res['public_marker'])
        self.assertIn('только в журнале',res['message'])
        self.bot.edit_message_reply_markup.assert_not_awaited(); self.bot.send_message.assert_not_awaited()

    async def test_partial_delete_uncertain_and_restart_no_repeat(self):
        p,s=await self.make(layout='complete_media',ids=(101,102,103))
        aid=await self.db.create_manual_lifecycle_alert(s,7)
        self.bot.delete_message.side_effect=[True,TimeoutError()]
        result=await apply_lifecycle_action(self.bot,self.db,self.config,aid,'remove',7)
        self.assertEqual(result['status'],'uncertain')
        row=await self.db.get_lifecycle_alert(aid)
        self.assertEqual(json.loads(row['removed_ids']),[101])
        await self.db.recover_deliveries()
        self.assertIsNone(await self.db.create_manual_lifecycle_alert(s,7))
        self.assertEqual(self.bot.delete_message.await_count,2)
        self.assertEqual((await self.db.get_scheduled_post_record(s))['status'],'sent')

    async def test_legacy_or_album_update_fail_closed_and_claim_race(self):
        p,s=await self.make(layout=None)
        aid=await self.db.create_manual_lifecycle_alert(s,7)
        res=await apply_lifecycle_action(self.bot,self.db,self.config,aid,'remove',7)
        self.assertEqual(res['status'],'republish_required')
        self.bot.delete_message.assert_not_awaited()
        claims=await asyncio.gather(self.db.claim_lifecycle_action(aid,'acknowledge',7),self.db.claim_lifecycle_action(aid,'unavailable',8))
        self.assertEqual(claims.count(True),1)
        await self.db.recover_deliveries()
        self.assertEqual((await self.db.get_lifecycle_alert(aid))['status'],'uncertain')

    async def test_attention_rejection_reminders_atomic_and_audited(self):
        content=json.dumps(self.old)
        p=await self.db.save_post_get_id(11,1,'suggested',12,content)
        await self.db.claim_post_delivery(p,12); await self.db.save_post_message_ids(p,[99]); await self.db.set_post_delivery(p,'sent')
        self.assertTrue(await self.db.save_attention_flags(p,['Возможная реклама']))
        self.assertEqual(len(await self.db.get_attention_posts()),1)
        self.assertTrue(await self.db.resolve_attention(p,7))
        self.assertFalse(await self.db.save_attention_flags(p,['Возможная реклама']))
        self.assertEqual(await self.db.get_attention_posts(),[])
        self.assertTrue(await self.db.set_moderation(p,'reject',7,reason='реклама'))
        self.assertEqual((await self.db.get_moderation_stats())['Причины отказов']['реклама'],1)
        claims=await asyncio.gather(*(self.db.claim_reminder('digest:test') for _ in range(3)))
        self.assertEqual(claims.count(True),1)
        self.assertEqual(await self.db.get_reminder_policy(),{'enabled':True,'waiting_hours':2,'evening_hour':20})
        self.assertTrue(await self.db.set_reminder_policy(False,4,21))
        self.assertFalse((await self.db.get_reminder_policy())['enabled'])

    async def test_backwards_schema_history_migrates_without_layout_guess(self):
        path=str(Path(self.tmp.name)/'legacy.db')
        previous=Database._MIGRATIONS[:next(i for i,m in enumerate(Database._MIGRATIONS) if 'ADD COLUMN attention_flags' in m)]
        with patch.object(Database,'_MIGRATIONS',previous):
            old=Database(path); await old.connect()
            await old.upsert_community(1,'Test','fake',-100111,11,12)
            pid=await old.save_post_get_id(10,1,'published',11,json.dumps(self.old))
            await old.claim_post_delivery(pid,11); await old.save_post_message_ids(pid,[55]); await old.set_post_delivery(pid,'sent')
            rid=await old.save_scheduled_post_record(pid,-100111,json.dumps(self.old),False,self.now)
            await old.claim_scheduled_post(rid); await old.begin_scheduled_send(rid); await old.save_channel_message_ids(rid,[777]); await old.mark_scheduled_post_sent(rid)
            await old.close()
        upgraded=Database(path); await upgraded.connect()
        try:
            record=await upgraded.get_scheduled_post_record(rid)
            self.assertEqual(record['status'],'sent')
            self.assertEqual(record['channel_message_id'],777)
            self.assertIsNone(record['lifecycle_layout'])
            self.assertEqual((await upgraded.get_post_by_id(pid))['attention_status'],'clear')
            self.assertEqual((await upgraded.get_community(1))['published_topic_id'],11)
        finally:
            await upgraded.close()

    async def test_exact_vk_batch_and_deleted_only_flag(self):
        async with VKClient('fake','fake') as vk:
            with patch.object(vk,'_call',new=AsyncMock(return_value=[{'id':10,'owner_id':-1,'is_deleted':1},{'id':11,'owner_id':-1,'text':'ok'},{'id':12,'owner_id':-999,'text':'wrong owner'}])) as api:
                rows=await vk.fetch_lifecycle_sources(1,[10,11,12,13])
        self.assertEqual(rows[10],('deleted',None)); self.assertEqual(rows[11][0],'present')
        self.assertEqual(rows[12],('missing',None)); self.assertEqual(rows[13],('missing',None))
        api.assert_awaited_once()


if __name__=='__main__':
    unittest.main()
