
"""Date bootstrap exact cutoff, source-stop boundary and duplicate safeguards."""
import asyncio
import json
from pathlib import Path
import tempfile
import time
from types import SimpleNamespace
import unittest
from unittest.mock import AsyncMock,patch

from bootstrap import parse_cutoff,apply_verified_manifest
from config import Config,CommunityConfig
from database import Database
from poller import VKPoller

CUTOFF="2026-11-10T21:00:00+03:00"
STOP="2026-11-11T04:30:30+03:00"
CHECK="2026-11-11T04:30:00+03:00"
ATTEST="2026-11-11T04:31:10+03:00"
CUT=parse_cutoff(CUTOFF)
STOP_TS=parse_cutoff(STOP)
CHECK_TS=parse_cutoff(CHECK)


class FakeVK:
    def __init__(self,rows):
        self.rows=rows
        self.calls=[]
    async def get_wall_posts(self,cid,count=50,offset=0):
        self.calls.append(offset)
        return self.rows[offset:offset+count]
    get_suggested_posts=get_wall_posts
    async def post_exists(self,*args):
        return True


class BootstrapTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.tmp=tempfile.TemporaryDirectory()
        self.path=Path(self.tmp.name)/"test.db"
        self.db=Database(str(self.path))
        await self.db.connect()
        await self.db.upsert_community(123456789,"SPB","spb",-100111,101,103)
        await self.db.update_community_last_id(123456789,"published",9999999)
        await self.db.update_community_last_id(123456789,"suggested",8888888)
        self.cfg=Config("fake",-1001234567890,[7],
            [CommunityConfig(123456789,"SPB","fake",-100111)],
            DB_PATH=str(self.path),BOOTSTRAP_FROM=CUTOFF,OLD_BOT_STOPPED_AT=STOP,
            BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE=True,VK_CATCHUP_MAX_PAGES=2)
        self.bot=SimpleNamespace(send_message=AsyncMock(),delete_message=AsyncMock())
        self.poller=VKPoller(self.bot,self.db,self.cfg,None)

    async def asyncTearDown(self):
        await self.db.close()
        self.tmp.cleanup()

    async def init(self):
        return await self.db.initialize_bootstrap(self.cfg)

    async def discover(self,vk_id,date,lane="published"):
        topic_id=101 if lane=="published" else 103
        return await self.db.save_bootstrap_candidate(vk_id,123456789,lane,topic_id,
            json.dumps({"text":"test","photos":[]}),date)

    async def get(self,vk_id,lane="published"):
        return await self.db.get_post(vk_id,123456789,lane)

    @staticmethod
    def manifest(present=None,absent=None):
        return {"version":1,"group_id":-1001234567890,"cutoff_at":CUTOFF,"coverage_end":STOP,
                "old_instance_stopped_at":STOP,"topics":[
                    {"community_id":123456789,"post_type":"published","topic_id":101,"complete":False,
                     "confirmed_present":present or [],"confirmed_absent":absent or []},
                    {"community_id":123456789,"post_type":"suggested","topic_id":103,"complete":False,
                     "confirmed_present":[],"confirmed_absent":[]}]}

    @staticmethod
    def absence(vk_id,gap=True):
        return {"vk_post_id":vk_id,"verified":True,"proof":"operator_checked_exact_source_absent",
                "reason":"source_checked_absent","checked_at":CHECK,"vk_source_url":f"https://vk.com/wall-123456789_{vk_id}",
                "no_delivery_after_check_through_stop":gap,"operator_gap_attested_at":ATTEST}

    async def test_exact_moscow_cutoff_and_restart_boundaries(self):
        self.assertEqual(CUT,parse_cutoff("2026-11-10T18:00:00+00:00"))
        with self.assertRaises(ValueError):
            parse_cutoff("2026-11-10T21:00:00")
        state=await self.init()
        self.assertEqual(state["cutoff_ts"],CUT)
        self.assertEqual(state["safe_live_after"],STOP_TS)
        await self.discover(1,CUT-1)
        await self.discover(2,CUT)
        await self.discover(3,STOP_TS)
        await self.discover(4,STOP_TS+1)
        await self.discover(5,None)
        self.assertIsNone(await self.get(1))
        self.assertEqual((await self.get(2))["delivery_status"],"bootstrap_review")
        self.assertEqual((await self.get(3))["delivery_status"],"bootstrap_review")
        self.assertEqual((await self.get(4))["delivery_status"],"pending")
        self.assertEqual((await self.get(5))["bootstrap_resolution"],"missing_date")
        self.assertGreater((await self.get(2))["id"],1000000000)
        await self.db.close();self.db=Database(str(self.path));await self.db.connect()
        self.cfg.BOOTSTRAP_FROM="";self.cfg.OLD_BOT_STOPPED_AT="";self.cfg.BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE=False
        self.assertEqual((await self.init())["safe_live_after"],STOP_TS)
        await self.discover(2,CUT)
        self.assertEqual(len(await self.db.get_bootstrap_candidates()),3)
        self.cfg.BOOTSTRAP_FROM="2026-11-11T00:00:00+03:00"
        with self.assertRaises(ValueError):
            await self.init()

    async def test_without_exclusivity_all_candidates_staged(self):
        self.cfg.BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE=False
        self.cfg.OLD_BOT_STOPPED_AT=""
        await self.init()
        await self.discover(10,STOP_TS+1)
        self.assertEqual((await self.get(10))["delivery_status"],"bootstrap_review")
        self.assertEqual(await self.db.get_due_deliveries(),[])

    async def test_exact_absences_only_and_verified_present_dedup(self):
        await self.init()
        self.cfg.BOOTSTRAP_RELEASE_VERIFIED_ABSENT=True
        manifest=self.manifest(
            present=[{"vk_post_id":80130,"tg_message_ids":[4444,4445]}],
            absent=[self.absence(80136),self.absence(80139),self.absence(80140,False)],
        )
        result=await apply_verified_manifest(self.db,self.cfg,manifest)
        self.assertEqual(result["release_allowed"],2)
        for key in (80130,80136,80139,80140,80141):
            await self.discover(key,CHECK_TS-1)
        self.assertEqual((await self.get(80130))["delivery_status"],"sent")
        self.assertEqual(json.loads((await self.get(80130))["tg_message_ids"]),[4444,4445])
        self.assertEqual({r["vk_post_id"] for r in await self.db.get_due_deliveries()},{80136,80139})
        self.assertEqual((await self.get(80140))["delivery_status"],"bootstrap_review")
        self.assertEqual((await self.get(80141))["delivery_status"],"bootstrap_review")
        await apply_verified_manifest(self.db,self.cfg,manifest)
        await self.discover(80136,CHECK_TS-1)
        self.assertEqual(len(await self.db.get_due_deliveries()),2)

    async def test_absence_cannot_release_without_gate_or_valid_date(self):
        await self.init()
        manifest=self.manifest(absent=[self.absence(80136)])
        result=await apply_verified_manifest(self.db,self.cfg,manifest)
        self.assertEqual(result["release_allowed"],0)
        await self.discover(80136,CHECK_TS-1)
        self.assertEqual((await self.get(80136))["delivery_status"],"bootstrap_review")
        self.cfg.BOOTSTRAP_RELEASE_VERIFIED_ABSENT=True
        await apply_verified_manifest(self.db,self.cfg,manifest)
        self.assertEqual((await self.get(80136))["delivery_status"],"pending")
        other=self.manifest(absent=[self.absence(80139)])
        await apply_verified_manifest(self.db,self.cfg,other)
        await self.discover(80139,None)
        self.assertEqual((await self.get(80139))["delivery_status"],"bootstrap_review")

    async def test_manifest_wrong_topic_and_reused_message_refused(self):
        await self.init()
        with self.assertRaises(ValueError):
            await apply_verified_manifest(self.db,self.cfg,self.manifest(present=[
                {"vk_post_id":15,"tg_message_ids":[1]}, {"vk_post_id":16,"tg_message_ids":[1]}]))
        incomplete=self.manifest()
        incomplete["topics"].pop()
        with self.assertRaises(ValueError):
            await apply_verified_manifest(self.db,self.cfg,incomplete)
        self.assertEqual((await self.db.get_bootstrap_status())["counts"],{})

    async def test_review_snapshot_and_same_message_id_protection(self):
        await self.init()
        a=await self.discover(31,CUT+1)
        b=await self.discover(32,CUT+2)
        unknown=await self.discover(33,None)
        row=await self.db.get_post_by_id(a)
        snap={k:row[k] for k in ("delivery_status","bootstrap_resolved_at","bootstrap_resolution")}
        self.assertTrue(await self.db.resolve_bootstrap_candidate(a,"skip",7,expected_snapshot=snap))
        self.assertFalse(await self.db.resolve_bootstrap_candidate(a,"send",7,expected_snapshot=snap))
        self.assertTrue(await self.db.resolve_bootstrap_candidate(a,"restore",7))
        self.assertTrue(await self.db.resolve_bootstrap_candidate(a,"present",7,[700,701]))
        self.assertFalse(await self.db.resolve_bootstrap_candidate(b,"present",7,[700]))
        self.assertFalse(await self.db.resolve_bootstrap_candidate(unknown,"send",7))
        self.assertTrue(await self.db.resolve_bootstrap_candidate(b,"present_unlinked",7))
        self.assertEqual((await self.db.get_bootstrap_candidates(status="present_unlinked"))[0]["id"],b)
        self.assertTrue(await self.db.resolve_bootstrap_candidate(b,"present",7,[702]))
        self.assertEqual(await self.db.get_due_deliveries(),[])

    async def test_bounded_date_scan_ignores_old_watermark_and_resumes(self):
        await self.init()
        # First 125 rows deliberately newer than cutoff, IDs all below March watermark.
        rows=[{"id":i,"date":CUT+10+i,"text":"recent","from_id":-123456789} for i in range(125,0,-1)]
        rows.insert(0,{"id":999,"date":CUT-100,"text":"old pinned","is_pinned":True})
        rows.extend({"id":200+i,"date":CUT-1000-i,"text":"older"} for i in range(75))
        vk=FakeVK(rows)
        community=await self.db.get_community(123456789)
        with patch("poller.BETWEEN_WALL_TYPES_DELAY",0):
            await self.poller._poll_wall(vk,community,"published")
        lane=await self.db.get_bootstrap_lane(123456789,"published")
        self.assertEqual(lane["status"],"scanning")
        self.assertEqual(lane["next_offset"],80)
        self.assertEqual((await self.db.get_community(123456789))["last_post_id"],9999999)
        await self.db.close();self.db=Database(str(self.path));await self.db.connect();await self.init()
        self.poller=VKPoller(self.bot,self.db,self.cfg,None)
        with patch("poller.BETWEEN_WALL_TYPES_DELAY",0):
            for _ in range(6):
                await self.poller._poll_wall(vk,await self.db.get_community(123456789),"published")
                if (await self.db.get_bootstrap_lane(123456789,"published"))["status"]=="complete":
                    break
        self.assertEqual((await self.db.get_bootstrap_lane(123456789,"published"))["status"],"complete")
        self.assertEqual((await self.db.get_community(123456789))["last_post_id"],999)
        self.assertEqual(len(await self.db.get_bootstrap_candidates(limit=200)),125)
        self.assertEqual(await self.db.get_due_deliveries(),[])
        self.assertIn(80,vk.calls)

    async def test_long_poll_race_and_out_of_order_new_post(self):
        await self.init()
        community=await self.db.get_community(123456789)
        event={"id":123,"date":STOP_TS+1,"text":"fresh","from_id":-123456789}
        await self.poller.handle_new_published_post(123456789,event)
        vk=FakeVK([event,{"id":122,"date":CUT+5,"text":"history"},{"id":121,"date":CUT-1,"text":"old"}])
        with patch("poller.BETWEEN_WALL_TYPES_DELAY",0):
            await self.poller._poll_wall(vk,community,"published")
        self.assertEqual(len(await self.db.get_due_deliveries()),1)
        self.assertEqual((await self.get(122))["delivery_status"],"bootstrap_review")
        self.assertIsNone(await self.get(121))

    async def test_legacy_queues_are_not_replayed(self):
        post=await self.db.save_post_get_id(10,123456789,"published",101,"{}")
        record=await self.db.save_scheduled_post_record(post,-100111,"{}",False,int(time.time()))
        await self.init()
        self.assertEqual((await self.db.get_post_by_id(post))["delivery_status"],"bootstrap_review")
        self.assertEqual((await self.db.get_scheduled_post_record(record))["status"],"uncertain")
        self.assertFalse(await self.db.bootstrap_mutation_allowed(post))
        self.assertFalse(await self.db.reconcile_scheduled_delivery(record,"retry"))
        self.assertEqual(await self.db.get_due_deliveries(),[])
