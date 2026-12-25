"""Offline-only, conservative Telegram history evidence for VK bootstrap.

No API calls, tokens, database writes or raw Telegram texts in the output.
Telegram exports can prove that a particular exact source is present, but a
missing link is not proof of absence. Never infer absence automatically.
"""
from __future__ import annotations

from datetime import datetime
import re
from urllib.parse import urlparse


DEFAULT_CUTOFF = "2026-12-24T21:00:00+03:00"
VERSION = 1
TOPIC_COUNT = 6
SOURCE_LABELS = {"Оригинал в VK", "Полный пост смотрите на стене в VK"}
SUPERGROUP_TYPES = {"private_supergroup", "public_supergroup", "supergroup"}
WALL_PATH = re.compile(r"/wall-([1-9]\d*)_([1-9]\d*)/?\Z")
DIRECT_TOPIC_FIELDS = ("message_thread_id", "topic_id", "reply_to_top_id", "reply_to_top_message_id")
AMBIGUOUS_REASONS = {
    "missing_source_link", "conflicting_source_links", "source_community_mismatch",
    "unverified_sender", "forwarded_message", "unknown_topic", "conflicting_topic",
    "missing_message_timestamp", "operator_ambiguous", "conflicting_media_group", "too_many_message_ids",
}


class HistoryEvidenceError(ValueError):
    """Contains metadata-only diagnostics, never raw exported content."""


def _positive(value, lower=1):
    return type(value) is int and value >= lower


def _group(value):
    return type(value) is int and value < -1_000_000_000_000


def _timestamp(value):
    if not isinstance(value, str):
        raise HistoryEvidenceError("Timestamp must be an offset-aware ISO date/time")
    try:
        dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if dt.tzinfo is None or dt.utcoffset() is None or dt.microsecond:
            raise ValueError
        return int(dt.timestamp())
    except (ValueError, OverflowError, OSError):
        raise HistoryEvidenceError("Invalid offset-aware ISO timestamp") from None


def _normalize_time(value):
    _timestamp(value)
    return datetime.fromisoformat(value.replace("Z", "+00:00")).isoformat()


def parse_bindings(data: dict) -> dict:
    """Exactly the six operator-verified pre-existing topics; no inferred IDs."""
    if not isinstance(data, dict) or not _group(data.get("group_id")):
        raise HistoryEvidenceError("Bindings require an exact negative Telegram supergroup ID")
    if data.get("attested_existing") is not True:
        raise HistoryEvidenceError("Bindings require attested_existing=true after verifying real group/topics")
    topics = data.get("topics")
    if not isinstance(topics, list) or len(topics) != TOPIC_COUNT:
        raise HistoryEvidenceError("Bindings must enumerate all six existing topics")
    seen_pairs, seen_ids = set(), set()
    normalized = []
    for row in topics:
        if not isinstance(row, dict):
            raise HistoryEvidenceError("Invalid topic binding row")
        cid, kind, tid = row.get("community_id"), row.get("post_type"), row.get("topic_id")
        if not _positive(cid, 2) or kind not in ("published", "suggested") or not _positive(tid, 2):
            raise HistoryEvidenceError("Invalid community/type/topic binding")
        if (cid, kind) in seen_pairs or tid in seen_ids:
            raise HistoryEvidenceError("Topic bindings must be one-to-one")
        seen_pairs.add((cid, kind))
        seen_ids.add(tid)
        normalized.append({"community_id": cid, "post_type": kind, "topic_id": tid})
    if len({c for c, k in seen_pairs}) != 3 or any(
        (c, k) not in seen_pairs for c in {c for c, _ in seen_pairs} for k in ("published", "suggested")
    ):
        raise HistoryEvidenceError("Bindings must contain published and suggested topics for each of three communities")
    bot_id = data.get("bot_user_id")
    if bot_id is not None and not _positive(bot_id):
        raise HistoryEvidenceError("Invalid attested bot user ID")
    return {"group_id": data["group_id"], "topics": normalized, "bot_user_id": bot_id}


def new_manifest(bindings: dict, cutoff: str, coverage_end: str, *, coverage_start: str | None=None) -> dict:
    cutoff, coverage_end = _normalize_time(cutoff), _normalize_time(coverage_end)
    start = _normalize_time(coverage_start or cutoff)
    if not _timestamp(cutoff) <= _timestamp(start) <= _timestamp(coverage_end):
        raise HistoryEvidenceError("Invalid coverage interval; cutoff <= coverage_start <= coverage_end required")
    if _timestamp(coverage_end) <= _timestamp(cutoff):
        raise HistoryEvidenceError("Coverage must end after bootstrap cutoff")
    return {
        "version": VERSION, "group_id": bindings["group_id"], "cutoff_at": cutoff,
        "coverage_end": coverage_end, "topics": [
            {
                **topic, "coverage_start": start, "coverage_end": coverage_end,
                "complete": False, "confirmed_present": [], "confirmed_absent": [],
                "ambiguous": [],
            } for topic in bindings["topics"]
        ], "unassigned_ambiguous": [],
    }


def _bot_sender(msg, bot_user_id):
    return msg.get("from_id") == f"user{bot_user_id}" or (
        type(msg.get("from_id")) is int and msg["from_id"] == bot_user_id
    )


def _message_time(msg):
    raw = msg.get("date_unixtime")
    if type(raw) is int and raw > 0:
        return raw
    if isinstance(raw, str) and raw.isascii() and raw.isdigit() and int(raw) > 0:
        return int(raw)
    try:
        return _timestamp(msg.get("date"))
    except HistoryEvidenceError:
        return None


def _source_link(href):
    if not isinstance(href, str):
        return None
    try:
        url = urlparse(href)
        if (url.scheme != "https" or url.netloc not in ("vk.com", "www.vk.com", "m.vk.com")
                or url.params or url.query or url.fragment):
            return None
        match = WALL_PATH.fullmatch(url.path)
        return tuple(map(int, match.groups())) if match else None
    except (ValueError, OverflowError):
        return None


def _source_links(msg):
    """Only our bot's exact labelled source-link entities; no raw text URLs."""
    links, invalid_label = set(), False
    for collection in (msg.get("text"), msg.get("text_entities"), msg.get("caption_entities")):
        if not isinstance(collection, list):
            continue
        for entity in collection:
            if not isinstance(entity, dict) or entity.get("type") != "text_link":
                continue
            if entity.get("text") not in SOURCE_LABELS:
                continue
            pair = _source_link(entity.get("href") or entity.get("url"))
            if pair:
                links.add(pair)
            else:
                invalid_label = True
    return links, invalid_label


def _forwarded(msg):
    # A forwarded/copied source footer is not proof of original bot delivery.
    return any(msg.get(key) for key in ("forwarded_from", "forwarded_from_id", "forwarded_from_chat", "forward_origin"))


def _match_export_chat(data, group_id):
    """Telegram Desktop exposes internal positive supergroup IDs, not Bot API IDs."""
    if not isinstance(data, dict):
        raise HistoryEvidenceError("Expected a Telegram Desktop JSON object")
    if isinstance(data.get("messages"), list):
        candidates = [data]
    else:
        chats = data.get("chats")
        candidates = chats.get("list", []) if isinstance(chats, dict) else []
    if not isinstance(candidates, list):
        raise HistoryEvidenceError("Unsupported Telegram Desktop JSON")
    internal = -group_id - 1_000_000_000_000
    matched = [
        c for c in candidates if isinstance(c, dict) and type(c.get("id")) is int
        and c["id"] in (group_id, internal) and c.get("type") in SUPERGROUP_TYPES
        and isinstance(c.get("messages"), list)
    ]
    if len(matched) != 1:
        raise HistoryEvidenceError("Export does not uniquely identify the attested existing Telegram supergroup")
    return matched[0]["messages"]


def _grouped_id(msg):
    values = set()
    for key in ("grouped_id", "media_group_id"):
        value = msg.get(key)
        if type(value) is int and value > 0:
            values.add(str(value))
        elif isinstance(value, str) and value.isascii() and value.isdigit() and int(value) > 0:
            values.add(str(int(value)))
    return next(iter(values)) if len(values) == 1 else None


def build_from_export(data: dict, bindings: dict, cutoff: str, coverage_end: str, *,
                      coverage_start: str | None=None) -> dict:
    """Return exact positive evidence, always incomplete; unknown remains review."""
    if not _positive(bindings.get("bot_user_id")):
        raise HistoryEvidenceError("Export parsing requires a separately verified bot_user_id")
    manifest = new_manifest(bindings, cutoff, coverage_end, coverage_start=coverage_start)
    messages = _match_export_chat(data, bindings["group_id"])
    by_message = {}
    for msg in messages:
        if not isinstance(msg, dict) or not _positive(msg.get("id")):
            raise HistoryEvidenceError("Export contains a message without a valid ID")
        mid = msg["id"]
        if mid in by_message:
            raise HistoryEvidenceError("Duplicate Telegram message ID in export")
        by_message[mid] = msg

    topic_map = {t["topic_id"]: t for t in manifest["topics"]}
    topic_ids = set(topic_map)
    lower = _timestamp(coverage_start or cutoff)
    upper = _timestamp(coverage_end)
    bot_id = bindings["bot_user_id"]
    memo = {}

    def resolve(mid, path=frozenset()):
        if mid in path or len(path) >= 100:
            return None, "conflicting_topic"
        if mid in memo:
            return memo[mid]
        if mid in topic_ids:
            return mid, None
        msg = by_message.get(mid)
        if msg is None:
            return None, "unknown_topic"
        explicit = {msg[k] for k in DIRECT_TOPIC_FIELDS if _positive(msg.get(k))}
        if len(explicit) > 1:
            result = None, "conflicting_topic"
        elif any(k in msg and msg[k] is not None and not _positive(msg[k]) for k in DIRECT_TOPIC_FIELDS):
            result = None, "conflicting_topic"
        else:
            direct = next(iter(explicit)) if explicit else None
            linked = None
            reason = None
            # External quoted replies cannot establish forum membership.
            if _positive(msg.get("reply_to_message_id")) and not any(
                msg.get(k) for k in ("reply_to_peer_id", "reply_to_chat_id", "reply_to_external")
            ):
                linked, reason = resolve(msg["reply_to_message_id"], path | {mid})
            if reason == "conflicting_topic" or (linked is not None and direct is not None and linked != direct):
                result = None, "conflicting_topic"
            else:
                candidate = direct if direct is not None else linked
                result = (candidate, None) if candidate in topic_ids else (None, "unknown_topic")
        memo[mid] = result
        return result

    # For exact album IDs, only associate messages in the same explicitly
    # identified album from the verified bot, same topic, covered interval.
    # An album without such metadata stays anchor-only, never inferred.
    album_members = {}
    album_sources = {}
    positive = {}
    ambiguous = []

    for mid, msg in by_message.items():
        if msg.get("type") != "message":
            continue
        bot = _bot_sender(msg, bot_id)
        links, invalid_label = _source_links(msg)
        if not bot and not links:
            continue
        topic_id, topic_error = resolve(mid)
        stamp = _message_time(msg)
        if stamp is not None and not (lower <= stamp <= upper):
            continue
        if topic_id is None:
            if bot or links:
                manifest["unassigned_ambiguous"].append({
                    "tg_message_ids": [mid], "reason": topic_error or "unknown_topic"
                })
            continue
        top = topic_map[topic_id]
        group = _grouped_id(msg)
        album = (topic_id, group) if group else None
        if stamp is None:
            ambiguous.append((top, mid, "missing_message_timestamp", None, album))
            continue
        if not bot:
            ambiguous.append((top, mid, "unverified_sender", None, album))
            continue
        if _forwarded(msg):
            ambiguous.append((top, mid, "forwarded_message", None, album))
            continue
        if album:
            album_members.setdefault(album, []).append(mid)
        if len(links) != 1 or invalid_label:
            reason = "conflicting_source_links" if links or invalid_label else "missing_source_link"
            ambiguous.append((top, mid, reason, None, album))
            if album and links:
                album_sources.setdefault(album, set()).update(links)
            continue
        cid, vk_post_id = next(iter(links))
        if album:
            album_sources.setdefault(album, set()).add((cid, vk_post_id))
        if cid != top["community_id"]:
            ambiguous.append((top, mid, "source_community_mismatch", None, album))
            continue
        positive[mid] = (top, vk_post_id, stamp, album)

    # If multiple source IDs appear in one album, do not automatically
    # attribute any of its messages to one source. Explicit review is required.
    mapped_ids = set()
    rows_by_key = {}
    unsafe_by_album = {}
    for _, mid, reason, _, album in ambiguous:
        if album and reason != "missing_source_link":
            unsafe_by_album.setdefault(album,set()).add(mid)
    for mid, (top, vid, stamp, album) in positive.items():
        if album and len(album_sources.get(album, ())) != 1:
            ambiguous.append((top, mid, "conflicting_media_group", vid, album))
            continue
        ids = album_members.get(album, [mid])
        # Do not include an ambiguous album sibling with a conflicting or
        # invalid source label; safe non-caption siblings can be included.
        unsafe = unsafe_by_album.get(album,set())
        ids = sorted(set(ids) - unsafe)
        if mid not in ids:
            continue
        key = (top["topic_id"], vid)
        row = rows_by_key.get(key)
        if row is None:
            row = {
                "vk_post_id": vid, "tg_message_ids": [], "source": "telegram_export",
                "vk_source_url":f"https://vk.com/wall-{top['community_id']}_{vid}",
                "message_ids_complete": False, "tg_message_at": stamp,
            }
            rows_by_key[key] = row
            top["confirmed_present"].append(row)
        row["tg_message_ids"] = sorted(set(row["tg_message_ids"]) | set(ids))
        row["tg_message_at"] = min(row["tg_message_at"], stamp)
        mapped_ids.update(ids)

    for top in manifest["topics"]:
        for row in list(top["confirmed_present"]):
            if len(row["tg_message_ids"]) > 50:
                top["confirmed_present"].remove(row)
                for mid in row["tg_message_ids"]:
                    mapped_ids.discard(mid)
                    ambiguous.append((top,mid,"too_many_message_ids",row["vk_post_id"],None))
    seen_ambiguous = set()
    for top, mid, reason, vid, _ in ambiguous:
        if mid in mapped_ids or mid in seen_ambiguous:
            continue
        seen_ambiguous.add(mid)
        row = {"tg_message_ids": [mid], "reason": reason}
        if vid is not None:
            row["vk_post_id"] = vid
        top["ambiguous"].append(row)

    # A generic Desktop export cannot prove absence (deleted posts, incomplete
    # date filters, missing thread/reply metadata, and suggested author-only
    # footers). Even an empty valid export remains incomplete.
    return manifest


def _ids(value):
    if not isinstance(value, list) or not value or len(value) > 50 or any(
        not _positive(x) for x in value
    ) or len(set(value)) != len(value):
        raise HistoryEvidenceError("Telegram message IDs must be a nonempty distinct positive list (max 50)")
    return sorted(value)


def validate_operator_manifest(data, bindings, cutoff, coverage_end, *, trust_operator=False):
    """Validate/sanitize explicit evidence against exact group/topic/period.

    trust_operator is an explicit CLI attestation supplied by the person who
    reviewed these IDs. This validates metadata, not inaccessible live history.
    """
    if not isinstance(data, dict) or type(data.get("version")) is not int or data["version"] != VERSION:
        raise HistoryEvidenceError("Unsupported history manifest version")
    if data.get("group_id") != bindings["group_id"]:
        raise HistoryEvidenceError("Manifest group does not match verified bindings")
    if _timestamp(data.get("cutoff_at")) != _timestamp(cutoff) or _timestamp(data.get("coverage_end")) != _timestamp(coverage_end):
        raise HistoryEvidenceError("Manifest cutoff or coverage end differs from requested history interval")
    result = new_manifest(bindings, cutoff, coverage_end)
    stopped_at = data.get("old_instance_stopped_at")
    stopped_ts = None
    if stopped_at is not None:
        if not trust_operator:
            raise HistoryEvidenceError("Old-instance stop time requires operator confirmation")
        stopped_at = _normalize_time(stopped_at)
        stopped_ts = _timestamp(stopped_at)
        if not _timestamp(cutoff) <= stopped_ts <= _timestamp(coverage_end):
            raise HistoryEvidenceError("Old-instance stop time must lie inside the requested coverage")
        result["old_instance_stopped_at"] = stopped_at
    topics = data.get("topics")
    if not isinstance(topics, list) or len(topics) != TOPIC_COUNT:
        raise HistoryEvidenceError("Manifest must cover all six exact topic bindings")
    expected = {(t["community_id"],t["post_type"],t["topic_id"]): t for t in result["topics"]}
    seen = set()
    message_owner = {}
    ambiguous_ids = set()
    for topic in topics:
        if not isinstance(topic, dict):
            raise HistoryEvidenceError("Invalid manifest topic")
        if not _positive(topic.get("community_id"), 2) or not _positive(topic.get("topic_id"), 2):
            raise HistoryEvidenceError("Invalid manifest topic ID")
        key = (topic.get("community_id"),topic.get("post_type"),topic.get("topic_id"))
        if key not in expected or key in seen:
            raise HistoryEvidenceError("Manifest topic binding mismatch or duplicate")
        seen.add(key)
        output = expected[key]
        start = _normalize_time(topic.get("coverage_start"))
        end = _normalize_time(topic.get("coverage_end"))
        if not _timestamp(cutoff) <= _timestamp(start) <= _timestamp(end) <= _timestamp(coverage_end):
            raise HistoryEvidenceError("Topic coverage lies outside requested interval")
        output["coverage_start"],output["coverage_end"] = start,end
        complete = topic.get("complete", False)
        if type(complete) is not bool:
            raise HistoryEvidenceError("complete must be boolean")
        if complete and (
                not trust_operator or topic.get("coverage_proof") != "operator_verified_full_history"
                or _timestamp(start) != _timestamp(cutoff) or _timestamp(end) != _timestamp(coverage_end)
        ):
            raise HistoryEvidenceError("Complete coverage requires explicit verified full-history attestation")
        output["complete"] = complete
        if complete:
            output["coverage_proof"] = "operator_verified_full_history"
        present, absent, ambiguous = (topic.get(k, []) for k in (
            "confirmed_present", "confirmed_absent", "ambiguous"
        ))
        if not all(isinstance(v,list) for v in (present,absent,ambiguous)):
            raise HistoryEvidenceError("Manifest evidence lists must be arrays")
        positive_vk, absent_vk, uncertain_vk = set(), set(), set()
        for row in present:
            if not trust_operator or not isinstance(row, dict) or row.get("verified") is not True:
                raise HistoryEvidenceError("Every operator positive needs verified=true and explicit operator attestation")
            vid = row.get("vk_post_id")
            if not _positive(vid) or vid in positive_vk:
                raise HistoryEvidenceError("Invalid or duplicate confirmed VK post ID")
            positive_vk.add(vid)
            ids = _ids(row.get("tg_message_ids"))
            for mid in ids:
                if mid in message_owner:
                    raise HistoryEvidenceError("A Telegram message ID cannot prove multiple VK posts")
                message_owner[mid] = (key,vid)
            if row.get("vk_source_url") is not None and _source_link(row["vk_source_url"]) != (key[0],vid):
                raise HistoryEvidenceError("Explicit source URL does not match the confirmed VK ID")
            sanitized = {
                "vk_post_id":vid,"tg_message_ids":ids,"source":"operator_verified",
                "vk_source_url":f"https://vk.com/wall-{key[0]}_{vid}",
                "message_ids_complete":row.get("message_ids_complete") is True,
            }
            if row.get("tg_message_at") is not None:
                stamp = row["tg_message_at"]
                if not _positive(stamp) or not _timestamp(start)<=stamp<=_timestamp(end):
                    raise HistoryEvidenceError("Mapped Telegram message time lies outside topic coverage")
                sanitized["tg_message_at"] = stamp
            output["confirmed_present"].append(sanitized)
        for row in absent:
            # This is individual human verification of an EXACT published VK
            # source link, not proof inferred from missing export messages.
            # A source-date boundary alone is not proof that the old bot sent
            # nothing after this check. Preserve the 30-second/other gap
            # explicitly and require recheck or a separate verified attestation.
            if (not trust_operator or not isinstance(row,dict) or row.get("verified") is not True
                    or row.get("proof") != "operator_checked_exact_source_absent"
                    or row.get("reason") != "source_checked_absent"
                    or topic["post_type"] != "published"):
                raise HistoryEvidenceError("Absence requires an individually verified exact published VK link; not inference")
            vid = row.get("vk_post_id")
            if not _positive(vid) or vid in positive_vk or vid in absent_vk:
                raise HistoryEvidenceError("Invalid, conflicting or duplicate absent VK post ID")
            checked = _normalize_time(row.get("checked_at"))
            row_start = _normalize_time(row.get("coverage_start"))
            row_end = _normalize_time(row.get("coverage_end"))
            checked_ts = _timestamp(checked)
            if (_timestamp(row_start) != _timestamp(cutoff) or _timestamp(start) != _timestamp(cutoff)
                    or _timestamp(row_end) != checked_ts or not _timestamp(start) <= checked_ts <= _timestamp(end)):
                raise HistoryEvidenceError("Exact-source absence check must cover cutoff through checked_at within topic coverage")
            gap_attested = row.get("no_delivery_after_check_through_stop", False)
            if type(gap_attested) is not bool:
                raise HistoryEvidenceError("Post-check gap attestation must be boolean")
            if gap_attested and stopped_ts is None:
                raise HistoryEvidenceError("Post-check gap attestation requires the confirmed old-instance stop time")
            if row.get("vk_source_url") is not None and _source_link(row["vk_source_url"]) != (key[0],vid):
                raise HistoryEvidenceError("Explicit source URL does not match the checked absent VK ID")
            gap_attested_at = row.get("operator_gap_attested_at")
            if gap_attested_at is not None:
                if not gap_attested or _timestamp(gap_attested_at) < max(checked_ts, stopped_ts):
                    raise HistoryEvidenceError("Gap attestation timestamp must follow the check and confirmed stop")
                gap_attested_at = _normalize_time(gap_attested_at)
            absent_vk.add(vid)
            sanitized = {
                "vk_post_id":vid,"verified":True,"proof":"operator_checked_exact_source_absent",
                "vk_source_url":f"https://vk.com/wall-{key[0]}_{vid}",
                "reason":"source_checked_absent","checked_at":checked,
                "coverage_start":row_start,"coverage_end":row_end,
                "eligible_for_release": stopped_ts is not None and
                     (checked_ts >= stopped_ts or gap_attested),
            }
            if gap_attested:
                sanitized["no_delivery_after_check_through_stop"] = True
            if gap_attested_at is not None:
                sanitized["operator_gap_attested_at"] = gap_attested_at
            output["confirmed_absent"].append(sanitized)
        for row in ambiguous:
            if not isinstance(row, dict) or row.get("reason") not in AMBIGUOUS_REASONS:
                raise HistoryEvidenceError("Unknown ambiguity reason")
            sanitized = {"reason":row["reason"]}
            if row.get("tg_message_ids"):
                ids = _ids(row["tg_message_ids"])
                if any(mid in ambiguous_ids for mid in ids):
                    raise HistoryEvidenceError("Duplicate ambiguous Telegram ID")
                ambiguous_ids.update(ids)
                sanitized["tg_message_ids"] = ids
            if row.get("vk_post_id") is not None:
                vid = row["vk_post_id"]
                if not _positive(vid) or vid in absent_vk:
                    raise HistoryEvidenceError("Ambiguous VK ID conflicts with verified absence")
                uncertain_vk.add(vid)
                sanitized["vk_post_id"] = vid
            output["ambiguous"].append(sanitized)
        if complete and output["ambiguous"]:
            raise HistoryEvidenceError("Unresolved ambiguous messages prevent a complete-history absence claim")
    extras = data.get("unassigned_ambiguous", [])
    if not isinstance(extras, list):
        raise HistoryEvidenceError("Invalid unassigned ambiguity list")
    for row in extras:
        if not isinstance(row, dict) or row.get("reason") not in AMBIGUOUS_REASONS:
            raise HistoryEvidenceError("Unknown unassigned ambiguity reason")
        ids = _ids(row.get("tg_message_ids"))
        if any(mid in ambiguous_ids for mid in ids):
            raise HistoryEvidenceError("Duplicate ambiguous Telegram ID")
        ambiguous_ids.update(ids)
        result["unassigned_ambiguous"].append({"tg_message_ids":ids,"reason":row["reason"]})
    if ambiguous_ids.intersection(message_owner):
        raise HistoryEvidenceError("Telegram message cannot be both confirmed and ambiguous")
    if extras and any(t["complete"] for t in result["topics"]):
        raise HistoryEvidenceError("Unassigned ambiguous messages prevent complete-history absence claims")
    return result


def summarize(manifest):
    return {
        "group_id":manifest["group_id"],"cutoff_at":manifest["cutoff_at"],
        "coverage_end":manifest["coverage_end"],"topics":[
            {"community_id":t["community_id"],"post_type":t["post_type"],"topic_id":t["topic_id"],
             "confirmed_present":len(t["confirmed_present"]),
             "confirmed_absent":len(t["confirmed_absent"]),"ambiguous":len(t["ambiguous"]),
             "complete":t["complete"],
             "explicit_absence_eligible":sum(r.get("eligible_for_release") is True for r in t["confirmed_absent"])} for t in manifest["topics"]
        ],"unassigned_ambiguous":len(manifest.get("unassigned_ambiguous", [])),
        "auto_send_from_inferred_absence":False,
        "eligible_exact_absence_requires_explicit_runtime_release":True,
    }
