"""Pure helpers for ad drafts, possible duplicates and publication slots."""
import json
import re
import unicodedata
from datetime import datetime, timedelta
from difflib import SequenceMatcher
from typing import Iterable
from urllib.parse import urlsplit

MIN_GAP_SECONDS = 30 * 60
SLOT_MINUTES = 30
MAX_DUPLICATE_CANDIDATES = 300


def effective_post_content(post: dict) -> dict:
    """Return a copy, with the moderator's local draft text if one exists."""
    content = json.loads(post.get("content_json") or "{}")
    if not isinstance(content, dict):
        raise ValueError("Invalid post content")
    if post.get("override_text") is not None:
        content["text"] = post["override_text"]
        content["editor_override"] = True
    return content


def _canonical_text(text: str) -> str:
    text = unicodedata.normalize("NFKC", text).casefold().replace("ё", "е")
    return " ".join(re.findall(r"\w+", text))[:2500]


def _photos(content: dict) -> set[str]:
    result = set()
    for url in content.get("photos", []) or []:
        if not isinstance(url, str):
            continue
        try:
            parts = urlsplit(url)
        except ValueError:
            continue
        # Ignore expiring query parameters but retain the host and image path.
        if parts.hostname and parts.path:
            result.add(parts.hostname + parts.path)
    return result


def find_possible_duplicates(
    post: dict, candidates: Iterable[dict], limit: int = 3,
) -> list[tuple[dict, float]]:
    """Suggest likely same ad across VK wall and proposal queue. Never mutate rows.

    Compare the canonical original VK text, not the moderator's edited draft,
    and optionally use matching photos to support a weaker text similarity.
    Keep the search bounded to recent local rows; no VK API calls.
    """
    try:
        current = json.loads(post.get("content_json") or "{}")
        text = _canonical_text(current.get("text") or "")
        photos = _photos(current)
    except (ValueError, TypeError, AttributeError):
        return []
    if len(text) < 35 or len(text.split()) < 6:
        return []
    reverse_type = {"suggested": "published", "published": "suggested"}.get(post.get("post_type"))
    if not reverse_type:
        return []
    rows = sorted(
        (
            c for c in candidates
            if c.get("post_type") == reverse_type
            and c.get("community_id") == post.get("community_id")
            and not c.get("source_deleted")
            and c.get("id") != post.get("id")
        ),
        key=lambda c: (c.get("created_at") or 0, c.get("id") or 0), reverse=True,
    )[:MAX_DUPLICATE_CANDIDATES]
    matches = []
    left_tokens = text.split()
    left = set(left_tokens)
    for candidate in rows:
        try:
            other = json.loads(candidate.get("content_json") or "{}")
            right_text = _canonical_text(other.get("text") or "")
            right_tokens = right_text.split()
            right = set(right_tokens)
            if len(right_text) < 35 or len(right) < 6:
                continue
            overlap = len(left & right) / len(left | right)
            if overlap < 0.45:
                continue
            # Token-level comparison bounds CPU cost even for very repetitive
            # 2,500-character adverts and preserves similarity after tiny edits.
            score = 1.0 if text == right_text else SequenceMatcher(
                None, left_tokens, right_tokens, autojunk=True,
            ).ratio()
            same_photo = bool(photos & _photos(other))
            if score >= 0.88 or (same_photo and score >= 0.70 and overlap >= 0.55):
                matches.append((candidate, score))
        except (TypeError, ValueError, AttributeError):
            continue
    return sorted(matches, key=lambda match: match[1], reverse=True)[:max(0, limit)]


def free_slots(
    now: datetime, records: Iterable[dict],
    days: int = 3, limit: int | None = None,
    exclude_record_ids: Iterable[int] = (),
) -> list[datetime]:
    """Future 30-minute grid slots, >=30 minutes from any other publication.

    Uses timestamp arithmetic for elapsed time (including DST), while the
    first candidate is aligned to the configured local wall clock.
    """
    if now.tzinfo is None:
        raise ValueError("An aware datetime is required")
    if days <= 0 or (limit is not None and limit <= 0):
        return []
    exclude = set(exclude_record_ids)
    busy = [
        int(row["schedule_time"]) for row in records
        if row.get("id") not in exclude
        and row.get("schedule_time") is not None
    ]
    first = now.replace(second=0, microsecond=0)
    first += timedelta(minutes=SLOT_MINUTES - first.minute % SLOT_MINUTES)
    # Timestamp starts next valid instant at DST boundaries.
    t = first.timestamp()
    end = now.timestamp() + min(days, 31) * 86400
    result = []
    while t <= end:
        if t > now.timestamp() and all(abs(t - b) >= MIN_GAP_SECONDS for b in busy):
            result.append(datetime.fromtimestamp(t, tz=now.tzinfo))
            if limit is not None and len(result) >= limit:
                break
        t += SLOT_MINUTES * 60
    return result


async def channel_policy(db, config, channel_id: int) -> dict:
    """Channel policy, with explicit production defaults."""
    saved = await db.get_channel_policy(channel_id)
    return saved or {
        "start_min": getattr(config, "PUBLISH_START_MIN", 480),
        "end_min": getattr(config, "PUBLISH_END_MIN", 1380),
        "interval_min": getattr(config, "PUBLISH_INTERVAL_MIN", 60),
    }


def format_clock(minutes: int) -> str:
    return f"{minutes // 60:02d}:{minutes % 60:02d}"


def format_policy(policy: dict) -> str:
    return (
        f"{format_clock(policy['start_min'])}–{format_clock(policy['end_min'])}; "
        f"интервал {policy['interval_min']} мин."
    )


def parse_policy(text: str) -> dict:
    pieces = text.split()
    if len(pieces) != 3:
        raise ValueError("Expected HH:MM HH:MM interval")
    start, end = [datetime.strptime(part, "%H:%M") for part in pieces[:2]]
    start_min, end_min = start.hour * 60 + start.minute, end.hour * 60 + end.minute
    interval = int(pieces[2])
    if not (0 <= start_min < end_min <= 1439 and 15 <= interval <= 1440):
        raise ValueError("Invalid publication policy")
    return {"start_min": start_min, "end_min": end_min, "interval_min": interval}


def policy_free_slots(
    now: datetime, records: Iterable[dict], policy: dict, days: int = 3,
    limit: int | None = None, exclude_record_ids: Iterable[int] = (),
) -> list[datetime]:
    """Policy-aligned candidate grid, future only. DB still revalidates."""
    if now.tzinfo is None:
        raise ValueError("An aware datetime is required")
    if days <= 0 or (limit is not None and limit <= 0):
        return []
    excluded = set(exclude_record_ids)
    busy = [
        int(row["schedule_time"]) for row in records
        if row.get("id") not in excluded and row.get("schedule_time") is not None
    ]
    gap = policy["interval_min"] * 60
    result = []
    end = now.timestamp() + min(days, 31) * 86400
    for d in range(min(days, 31) + 2):
        day = (now + timedelta(days=d)).date()
        for minute in range(policy["start_min"], policy["end_min"] + 1, policy["interval_min"]):
            local = datetime(day.year, day.month, day.day, minute // 60, minute % 60, tzinfo=now.tzinfo)
            stamp = local.timestamp()
            # Skip nonexistent wall-clock times in DST-changing zones.
            if datetime.fromtimestamp(stamp, now.tzinfo).replace(tzinfo=None) != local.replace(tzinfo=None):
                continue
            if now.timestamp() < stamp <= end and all(abs(stamp - b) >= gap for b in busy):
                result.append(local)
                if limit is not None and len(result) >= limit:
                    return result
    return result
