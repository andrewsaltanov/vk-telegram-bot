
"""Explicit date bootstrap and verified, source-level Telegram history evidence."""
from datetime import datetime
import json
from pathlib import Path
import time
from urllib.parse import urlparse

ID_BASE=1_000_000_000


def parse_cutoff(value):
    """An ISO 8601 timestamp with explicit timezone is required."""
    try:
        dt=datetime.fromisoformat(value)
    except (ValueError,TypeError):
        raise ValueError("Expected an ISO-8601 datetime with explicit UTC offset.") from None
    if dt.tzinfo is None or dt.utcoffset() is None:
        raise ValueError("An explicit UTC offset is required; local date alone is ambiguous.")
    return int(dt.timestamp())


def _positive(value):
    return type(value) is int and value>0


async def apply_verified_manifest(db,config,manifest):
    """Import exact confirmed IDs; never infer any absent item from export coverage."""
    state=await db.get_bootstrap_state()
    if not state:
        raise ValueError("History manifest requires an initialized date bootstrap.")
    if not isinstance(manifest,dict) or manifest.get("version")!=1 or manifest.get("group_id")!=config.GROUP_ID:
        raise ValueError("History manifest version/group differs from verified forum.")
    if parse_cutoff(manifest.get("cutoff_at"))!=state["cutoff_ts"]:
        raise ValueError("History manifest cutoff differs from persisted BOOTSTRAP_FROM.")
    coverage_end=parse_cutoff(manifest.get("coverage_end"))
    if not state["cutoff_ts"]<=coverage_end<=int(time.time())+5:
        raise ValueError("Invalid history coverage timestamp.")
    topics=manifest.get("topics")
    if not isinstance(topics,list):
        raise ValueError("History manifest topics must be a list.")
    communities={r["vk_id"]:r for r in await db.get_communities()}
    seen_topics=set()
    seen_keys=set()
    positive=[];absent=[]
    for topic in topics:
        if not isinstance(topic,dict):
            raise ValueError("Invalid manifest topic.")
        cid,lane,tid=(topic.get(k) for k in ("community_id","post_type","topic_id"))
        comm=communities.get(cid)
        field={"published":"published_topic_id","suggested":"suggested_topic_id"}.get(lane)
        if not comm or not field or comm[field]!=tid or (cid,lane) in seen_topics:
            raise ValueError("History manifest topic differs from verified existing binding.")
        seen_topics.add((cid,lane))
        for row in topic.get("confirmed_present",[]):
            if not isinstance(row,dict):
                raise ValueError("Invalid present evidence.")
            vk_id=row.get("vk_post_id");ids=row.get("tg_message_ids")
            if not _positive(vk_id) or not isinstance(ids,list) or not 1<=len(ids)<=50 or not all(_positive(x) for x in ids) or len(set(ids))!=len(ids):
                raise ValueError("Present evidence needs exact VK id and unique positive Telegram message IDs.")
            key=(cid,lane,vk_id)
            if key in seen_keys:
                raise ValueError("Repeated/conflicting source key in history manifest.")
            seen_keys.add(key)
            positive.append(dict(community_id=cid,post_type=lane,vk_post_id=vk_id,topic_id=tid,tg_message_ids=ids))
        for row in topic.get("confirmed_absent",[]):
            if not isinstance(row,dict) or not _positive(row.get("vk_post_id")):
                raise ValueError("Absent evidence requires exact VK key.")
            key=(cid,lane,row["vk_post_id"])
            if key in seen_keys:
                raise ValueError("Repeated/conflicting source key in history manifest.")
            seen_keys.add(key)
            # No inferred absences. A verified exact per-source check is necessary.
            if row.get("verified") is not True or not (
                row.get("reason")=="source_checked_absent" or row.get("proof")=="operator_checked_exact_source_absent"
            ):
                continue
            checked=parse_cutoff(row.get("checked_at"))
            if not state["cutoff_ts"]<=checked<=coverage_end:
                raise ValueError("Exact absence check is outside the verified period.")
            safe=state["safe_live_after"]
            gap_verified=False
            if row.get("no_delivery_after_check_through_stop") is True and safe is not None:
                attested=row.get("operator_gap_attested_at")
                if attested:
                    attested_ts=parse_cutoff(attested)
                    gap_verified=safe<=attested_ts<=int(time.time())+5
            supplied_url=row.get("vk_source_url") or row.get("source_url")
            if supplied_url:
                url=urlparse(supplied_url)
                if url.scheme!="https" or url.netloc not in ("vk.com","m.vk.com") or url.path!=f"/wall-{cid}_{row['vk_post_id']}":
                    raise ValueError("Exact absence source URL does not match VK key.")
            if lane!="published":
                # Suggested-post evidence cannot be inferred from public wall links.
                continue
            release=bool(getattr(config,"BOOTSTRAP_RELEASE_VERIFIED_ABSENT",False) and safe is not None
                         and (checked>=safe or gap_verified))
            # Flag is only meaningful with operator-confirmed exclusive source.
            if release and not getattr(config,"BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE",False):
                raise ValueError("Absence release requires explicit exclusive-source confirmation.")
            if manifest.get("old_instance_stopped_at"):
                stopped=parse_cutoff(manifest["old_instance_stopped_at"])
                if safe is not None and stopped!=safe:
                    raise ValueError("Manifest old-instance stop time differs from persisted safe boundary.")
            absent.append(dict(community_id=cid,post_type=lane,vk_post_id=row["vk_post_id"],topic_id=tid,
                               checked_at=checked,release_allowed=int(release)))
    expected={(cid,lane) for cid in communities for lane in ("published","suggested")}
    if seen_topics!=expected:
        raise ValueError("History manifest must declare every verified existing published/suggested topic; incomplete coverage is allowed but mappings cannot be omitted.")
    await db.import_bootstrap_history(positive,absent)
    return {"positive":len(positive),"absent":len(absent),"release_allowed":sum(r["release_allowed"] for r in absent)}


async def load_bootstrap_manifest(db,config):
    path=getattr(config,"BOOTSTRAP_HISTORY_MANIFEST","")
    if not path:
        return None
    with Path(path).open("r",encoding="utf-8") as f:
        manifest=json.load(f)
    return await apply_verified_manifest(db,config,manifest)
