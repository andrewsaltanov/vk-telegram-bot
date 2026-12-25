"""Final pre-deployment safety regressions; no external APIs or real DB writes."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock, MagicMock, patch

from config import Config,CommunityConfig
from database import Database
from instance_lock import exclusive_bot_instance
from poller import VKPoller
from long_poll import run_long_poll,_get_long_poll_session
from vk_client import VKClient


class BackendAuditTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/'test.db'
        self.db=Database(str(self.path)); await self.db.connect()
        await self.db.upsert_community(1,'Test','fake',-100111,11,12)
        self.cfg=Config('fake',-100222,[7],[CommunityConfig(1,'Test','fake',-100111,'fake-user')])
        self.content=json.dumps({'text':'test','photos':[]})

    async def asyncTearDown(self):
        await self.db.close(); self.tmp.cleanup()

    async def post(self,vk):
        return await self.db.save_post_get_id(vk,1,'published',11,self.content)

    async def mark_inbound_uncertain(self,pid,ids=()):
        await self.db.claim_post_delivery(pid,11)
        if ids:
            await self.db.save_post_message_ids(pid,list(ids))
        await self.db.set_post_delivery(pid,'uncertain')

    async def schedule_uncertain(self,pid,ids=()):
        rid=await self.db.save_scheduled_post_record(pid,-100111,self.content,False,int(time.time()))
        await self.db.claim_scheduled_post(rid); await self.db.begin_scheduled_send(rid)
        if ids:
            await self.db.save_channel_message_ids(rid,list(ids))
        await self.db.mark_scheduled_uncertain(rid)
        return rid

    async def test_process_lock_prevents_concurrent_recovery_then_releases(self):
        with exclusive_bot_instance(self.path):
            with self.assertRaises(RuntimeError):
                with exclusive_bot_instance(self.path):
                    self.fail('second writer acquired lock')
        with exclusive_bot_instance(self.path):
            pass

    async def test_inbound_receipt_reconciliation_unique_and_retains_partial_ids(self):
        a,b=await self.post(1),await self.post(2)
        await self.mark_inbound_uncertain(a,[72]); await self.mark_inbound_uncertain(b)
        self.assertFalse(await self.db.reconcile_post_delivery(a,'sent',[73]))
        self.assertFalse(await self.db.reconcile_post_delivery(b,'sent',[72]))
        self.assertFalse(await self.db.reconcile_post_delivery(b,'sent',[90,90]))
        self.assertTrue(await self.db.reconcile_post_delivery(a,'sent',[72,73]))
        self.assertFalse(await self.db.reconcile_post_delivery(b,'sent',[73]))
        self.assertTrue(await self.db.reconcile_post_delivery(b,'sent',[90]))

    async def test_scheduled_receipts_unique_with_partial_ids_and_atomic_race(self):
        a,b=await self.post(1),await self.post(2)
        one=await self.schedule_uncertain(a,[100]); two=await self.schedule_uncertain(b)
        self.assertFalse(await self.db.reconcile_scheduled_delivery(one,'sent',[101],moderator_id=7))
        self.assertFalse(await self.db.reconcile_scheduled_delivery(two,'sent',[100],moderator_id=7))
        result=await asyncio.gather(self.db.reconcile_scheduled_delivery(one,'sent',[100,101],moderator_id=7),self.db.reconcile_scheduled_delivery(two,'sent',[101],moderator_id=7))
        self.assertEqual(result.count(True),1)

    async def test_draft_compare_and_set_prevents_stale_admin_overwrite(self):
        p=await self.post(1)
        self.assertTrue(await self.db.set_post_draft_text(p,'first',expected_override_text=None))
        self.assertFalse(await self.db.set_post_draft_text(p,'stale',expected_override_text=None))
        self.assertTrue(await self.db.set_post_draft_text(p,'second',expected_override_text='first'))
        self.assertEqual((await self.db.get_post_by_id(p))['override_text'],'second')

    async def test_moderation_cas_and_bootstrap_snapshot_reject_changed_content(self):
        p=await self.post(1); await self.db.claim_post_delivery(p,11); await self.db.save_post_message_ids(p,[55]); await self.db.set_post_delivery(p,'sent')
        self.assertTrue(await self.db.set_moderation(p,'approved',7,expected_moderation_status='pending',expected_moderated_at=None))
        self.assertFalse(await self.db.set_moderation(p,'reject',8,reason='дубль',expected_moderation_status='pending',expected_moderated_at=None))
        self.cfg.BOOTSTRAP_FROM='2026-11-10T21:00:00+03:00'
        await self.db.initialize_bootstrap(self.cfg)
        q=await self.db.save_bootstrap_candidate(2,1,'published',11,self.content,int(time.time())-10)
        old=await self.db.get_post_by_id(q)
        snapshot={k:old[k] for k in ('delivery_status','bootstrap_resolved_at','bootstrap_resolution','source_date','content_json')}
        await self.db.save_bootstrap_candidate(2,1,'published',11,json.dumps({'text':'changed'}),old['source_date'])
        self.assertFalse(await self.db.resolve_bootstrap_candidate(q,'send',7,expected_snapshot=snapshot))

    async def test_deletion_batch_one_call_missing_not_deleted(self):
        a,b,c=await self.post(10),await self.post(11),await self.post(12)
        poller=VKPoller(SimpleNamespace(),self.db,self.cfg,None)
        vk=SimpleNamespace(fetch_lifecycle_sources=AsyncMock(return_value={10:('missing',None),11:('deleted',None)}))
        community=await self.db.get_community(1)
        with patch.object(poller,'_handle_deleted',new=AsyncMock()) as removed,patch('poller.asyncio.sleep',new=AsyncMock()):
            await poller._check_deletions(vk,community,'published',{9,12,15})
        vk.fetch_lifecycle_sources.assert_awaited_once_with(1,[10,11])
        removed.assert_awaited_once()
        self.assertEqual(removed.await_args.args[0]['id'],b)

    async def test_long_poll_malformed_reconnect_requests_catchup_and_filters_owner(self):
        fake_session=MagicMock()
        bad=MagicMock(); bad.__aenter__.return_value=SimpleNamespace(json=AsyncMock(return_value={'updates':None}))
        good=MagicMock(); good.__aenter__.return_value=SimpleNamespace(json=AsyncMock(return_value={'ts':'2','updates':[
            {'type':'wall_post_new','object':{'id':11,'owner_id':-2,'from_id':-1,'post_type':'post'}},
            {'type':'wall_post_new','object':{'id':12,'owner_id':-1,'from_id':-1,'post_type':'post'}},
        ]}))
        fake_session.get.side_effect=[bad,good,asyncio.CancelledError()]
        client=MagicMock(); client.return_value.__aenter__.return_value=fake_session
        poller=SimpleNamespace(request_published_catchup=MagicMock(),handle_new_published_post=AsyncMock())
        with patch('long_poll.aiohttp.ClientSession',client),patch('long_poll._get_long_poll_session',new=AsyncMock(side_effect=[{'server':'https://lp.example','key':'fake','ts':'1'},{'server':'https://lp.example','key':'fake','ts':'1'}])),patch('long_poll.asyncio.sleep',new=AsyncMock()):
            with self.assertRaises(asyncio.CancelledError):
                await run_long_poll(self.cfg.COMMUNITIES[0],poller)
        poller.request_published_catchup.assert_called_once_with(1)
        poller.handle_new_published_post.assert_awaited_once()
        self.assertEqual(poller.handle_new_published_post.await_args.args[1]['id'],12)

    async def test_long_poll_session_key_only_https(self):
        fake=MagicMock()
        fake.get.return_value.__aenter__.return_value=SimpleNamespace(json=AsyncMock(return_value={'response':{'server':'http://lp.example/path','key':'fake','ts':'1'}}))
        result=await _get_long_poll_session(fake,'fake',1)
        self.assertEqual(result['server'],'https://lp.example/path')

    async def test_vk_content_identity_mismatch_never_applied(self):
        async with VKClient('fake','fake') as vk:
            with patch.object(vk,'_call',new=AsyncMock(return_value=[{'id':9,'owner_id':-2,'text':'wrong source'}])):
                self.assertIsNone(await vk.fetch_post_data(1,9))
            with patch.object(vk,'_call',new=AsyncMock(return_value=[{'id':9,'owner_id':-1,'text':'right source'}])):
                self.assertEqual((await vk.fetch_post_data(1,9))['text'],'right source')


if __name__=='__main__':
    unittest.main()
