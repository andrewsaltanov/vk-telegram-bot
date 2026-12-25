"""Offline synthetic validation tests for Telegram Desktop/history evidence."""
from copy import deepcopy
import json
from pathlib import Path
import tempfile
import unittest

from bootstrap_history import (
    DEFAULT_CUTOFF, HistoryEvidenceError, parse_bindings, new_manifest,
    build_from_export, validate_operator_manifest, summarize,
)

GROUP = -1001234567890
BOT = 123456
END = "2026-12-25T04:32:07+03:00"
CHECKED = "2026-12-25T04:31:37+03:00"
TOPICS = [
    {"community_id": cid, "post_type": kind, "topic_id": tid}
    for cid, a, b in ((100, 11, 12), (200, 21, 22), (300, 31, 32))
    for kind, tid in (("published", a), ("suggested", b))
]


def bindings():
    return parse_bindings({
        "group_id": GROUP, "bot_user_id": BOT, "attested_existing": True, "topics": deepcopy(TOPICS),
    })


def entity(cid=100, pid=999, label="Оригинал в VK", href=None):
    return {"type":"text_link","text":label,
            "href":href if href is not None else f"https://vk.com/wall-{cid}_{pid}"}


def msg(mid, topic=None, *, source=None, sender=BOT, **extras):
    row={"id":mid,"type":"message","from_id":f"user{sender}",
         "date_unixtime":"1798149601","text": "PRIVATE_POST_BODY"}
    # Timestamp must fall between the specified cutoff and covered end.
    row["date_unixtime"] = "1798149601"
    if topic is not None:
        row["topic_id"]=topic
    if source is not None:
        row["text_entities"]=source
    row.update(extras)
    return row


def export(*messages, group=GROUP):
    return {"id":-group-1_000_000_000_000,"type":"private_supergroup","messages":list(messages)}


class BootstrapHistoryTests(unittest.TestCase):
    def setUp(self):
        self.b=bindings()
        self.stamp=str(int(__import__("datetime").datetime.fromisoformat(DEFAULT_CUTOFF).timestamp())+1)

    def m(self,*args,**kwargs):
        kwargs.setdefault("date_unixtime",self.stamp)
        return msg(*args,**kwargs)

    def test_exact_bot_source_and_album_chain_only(self):
        messages=[
            {"id":11,"type":"service","action":"topic_created"},
            self.m(1001,reply_to_message_id=11,source=[entity(pid=900)], grouped_id="700"),
            self.m(1002,reply_to_message_id=1001,grouped_id="700",photo="PRIVATE_PATH"),
            self.m(1003,11,source=[entity(pid=901,label="Полный пост смотрите на стене в VK")]),
            self.m(1004,11,source=[{"type":"link","text":"https://vk.com/wall-100_902"}]),
            self.m(1005,11,source=[entity(pid=903)],sender=777),
            self.m(1006,11,source=[entity(cid=200,pid=904)]),
            self.m(1007,12,source=[{"type":"text_link","text":"Ссылка на автора поста в VK","href":"https://vk.com/id123"}]),
            self.m(1008,11,source=[entity(pid=905)],forwarded_from="PRIVATE_FORWARD_NAME"),
            self.m(1009,source=[entity(pid=906)]),
            self.m(1010,11,source=[entity(pid=907)],message_thread_id=12),
            self.m(1011,11,source=[entity(pid=908)],date_unixtime="1"),
        ]
        result=build_from_export(export(*messages),self.b,DEFAULT_CUTOFF,END)
        top=result["topics"][0]
        self.assertEqual([(r["vk_post_id"],r["tg_message_ids"]) for r in top["confirmed_present"]],
                         [(900,[1001,1002]),(901,[1003])])
        reasons={r["reason"] for r in top["ambiguous"]}
        self.assertTrue({"missing_source_link","unverified_sender","source_community_mismatch","forwarded_message"}<=reasons)
        self.assertEqual(result["topics"][1]["ambiguous"][0]["reason"],"missing_source_link")
        self.assertEqual(len(result["unassigned_ambiguous"]),2)
        self.assertFalse(any(t["complete"] or t["confirmed_absent"] for t in result["topics"]))
        serialized=json.dumps(result)
        self.assertNotIn("PRIVATE_",serialized)
        self.assertNotIn("evil.example",serialized)
        self.assertIn("https://vk.com/wall-100_900",serialized)

    def test_wrong_group_or_incomplete_bindings_refused(self):
        with self.assertRaises(HistoryEvidenceError):
            build_from_export(export(self.m(1001,11,source=[entity()]),group=GROUP-1),self.b,DEFAULT_CUTOFF,END)
        with self.assertRaises(HistoryEvidenceError):
            parse_bindings({"group_id":GROUP,"attested_existing":True,"topics":TOPICS[:-1]})
        altered=deepcopy(TOPICS)
        altered[1]["topic_id"]=altered[0]["topic_id"]
        with self.assertRaises(HistoryEvidenceError):
            parse_bindings({"group_id":GROUP,"attested_existing":True,"topics":altered})

    def test_multiple_exact_links_or_conflicting_album_do_not_confirm(self):
        messages=[
            self.m(1001,11,source=[entity(pid=900),entity(pid=901)]),
            self.m(1002,11,source=[entity(pid=902)],grouped_id="77"),
            self.m(1003,11,source=[entity(pid=903)],grouped_id="77"),
            self.m(1004,11,source=[entity(pid=904,href="https://vk.com.evil.example/wall-100_904")]),
            self.m(1005,11,source=[entity(pid=905)],date_unixtime=None,date="2026-12-25T04:00:00"),
        ]
        result=build_from_export(export(*messages),self.b,DEFAULT_CUTOFF,END)
        self.assertEqual(result["topics"][0]["confirmed_present"],[])
        self.assertTrue({"conflicting_source_links","conflicting_media_group","missing_message_timestamp"}
                        <= {r["reason"] for r in result["topics"][0]["ambiguous"]})

    def test_empty_export_never_proves_absence(self):
        result=build_from_export(export(),self.b,DEFAULT_CUTOFF,END)
        self.assertFalse(any(t["complete"] or t["confirmed_absent"] for t in result["topics"]))
        self.assertFalse(summarize(result)["auto_send_from_inferred_absence"])

    def test_operator_verified_positive_and_exact_absence_with_gap(self):
        raw=new_manifest(self.b,DEFAULT_CUTOFF,END)
        top=raw["topics"][0]
        top["confirmed_present"]=[{"vk_post_id":800,"tg_message_ids":[991,992],"verified":True}]
        raw["old_instance_stopped_at"]=END
        top["confirmed_absent"]=[{
            "vk_post_id":801,"verified":True,"proof":"operator_checked_exact_source_absent",
            "reason":"source_checked_absent","checked_at":CHECKED,
            "coverage_start":DEFAULT_CUTOFF,"coverage_end":CHECKED,
        }]
        result=validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END,trust_operator=True)
        self.assertFalse(result["topics"][0]["complete"])
        self.assertFalse(result["topics"][0]["confirmed_absent"][0]["eligible_for_release"])
        raw["topics"][0]["confirmed_absent"][0]["no_delivery_after_check_through_stop"]=True
        result=validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END,trust_operator=True)
        absence=result["topics"][0]["confirmed_absent"][0]
        self.assertTrue(absence["eligible_for_release"])
        self.assertTrue(absence["verified"])
        self.assertTrue(absence["no_delivery_after_check_through_stop"])
        self.assertEqual(absence["vk_source_url"],"https://vk.com/wall-100_801")

    def test_operator_unattested_wrong_coverage_and_conflicts_refused(self):
        raw=new_manifest(self.b,DEFAULT_CUTOFF,END)
        row={"vk_post_id":900,"tg_message_ids":[991],"verified":True}
        raw["topics"][0]["confirmed_present"]=[row]
        with self.assertRaises(HistoryEvidenceError):
            validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END)
        raw["topics"][1]["confirmed_present"]=[{"vk_post_id":901,"tg_message_ids":[991],"verified":True}]
        with self.assertRaises(HistoryEvidenceError):
            validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END,trust_operator=True)
        raw["topics"][1]["confirmed_present"]=[]
        raw["topics"][0]["confirmed_absent"]=[{"vk_post_id":901,"verified":True,"proof":"inferred_absent"}]
        with self.assertRaises(HistoryEvidenceError):
            validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END,trust_operator=True)
        raw["topics"][0]["confirmed_absent"]=[]
        raw["topics"][0]["coverage_start"]="2026-12-24T20:59:59+03:00"
        with self.assertRaises(HistoryEvidenceError):
            validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END,trust_operator=True)

    def test_no_exact_absence_in_suggested_topic(self):
        raw=new_manifest(self.b,DEFAULT_CUTOFF,END)
        raw["topics"][1]["confirmed_absent"]=[{
            "vk_post_id":901,"verified":True,"proof":"operator_checked_exact_source_absent",
            "reason":"source_checked_absent","checked_at":CHECKED,
            "coverage_start":DEFAULT_CUTOFF,"coverage_end":CHECKED,
        }]
        with self.assertRaises(HistoryEvidenceError):
            validate_operator_manifest(raw,self.b,DEFAULT_CUTOFF,END,trust_operator=True)


if __name__ == "__main__":
    unittest.main()
