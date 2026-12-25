"""Daily VK → Telegram aggregate report in existing General.

Only statistics, never post payloads or credentials. Logical reports are keyed
by local cutoff date. Telegram send acknowledgements are durably checkpointed;
a crash or ambiguous response is NOT grounds to send the same report again.
"""
from __future__ import annotations

import asyncio
from collections import Counter
from dataclasses import dataclass
from datetime import date, datetime, time as wall_time, timedelta
import json
import logging
from pathlib import Path
import time
from typing import Callable

import aiosqlite
from aiogram.exceptions import (
    TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter,
    TelegramUnauthorizedError, TelegramNotFound,
)

from runtime_status import get_status

logger = logging.getLogger(__name__)
CHECK_SECONDS = 30
CATCHUP_SECONDS = 24 * 3600
MAX_ATTEMPTS = 5
MESSAGE_UNITS = 3600


@dataclass(frozen=True)
class ReportPeriod:
    report_key: str
    start: int
    end: int


def _cutoff(day: date, clock: wall_time, tz) -> int:
    # First occurrence on a DST fold; a nonexistent local wall time is
    # normalized forward by timestamp conversion. There is still one key/day.
    return int(datetime.combine(day, clock, tzinfo=tz).timestamp())


def latest_period(now: datetime, report_time: str) -> ReportPeriod | None:
    """Most recent logical due report, bounded to one report within 24 hours."""
    if now.tzinfo is None:
        raise ValueError("now must be timezone aware")
    if len(report_time) != 5 or report_time[2] != ":":
        raise ValueError("DAILY_REPORT_TIME must be HH:MM")
    clock = wall_time.fromisoformat(report_time)
    day = now.date()
    end = _cutoff(day, clock, now.tzinfo)
    if end > now.timestamp():
        day -= timedelta(days=1)
        end = _cutoff(day, clock, now.tzinfo)
    if now.timestamp() - end > CATCHUP_SECONDS:
        return None
    start = _cutoff(day - timedelta(days=1), clock, now.tzinfo)
    return ReportPeriod(day.isoformat(), start, end)


class ReportStore:
    """Independent durable state, using a separate SQLite connection per write."""

    def __init__(self, path: str):
        self.path = path

    async def initialize(self) -> None:
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS daily_report_state (
                    report_key TEXT PRIMARY KEY,
                    period_start INTEGER NOT NULL,
                    period_end INTEGER NOT NULL,
                    status TEXT NOT NULL DEFAULT 'pending'
                        CHECK(status IN ('pending','sending','sent','failed','uncertain')),
                    attempts INTEGER NOT NULL DEFAULT 0,
                    next_retry_at INTEGER NOT NULL DEFAULT 0,
                    payload_json TEXT,
                    next_part INTEGER NOT NULL DEFAULT 0,
                    message_ids TEXT NOT NULL DEFAULT '[]',
                    updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now'))
                )
            """)
            # A stopped process could have sent the request but failed to save
            # Telegram's answer. Do not retry such a report automatically.
            # If every part was checkpointed, however, we know it completed.
            await conn.commit()
            conn.row_factory = aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                "SELECT report_key,payload_json,next_part,message_ids FROM daily_report_state WHERE status='sending'"
            ) as cur:
                sending = await cur.fetchall()
            uncertain = 0
            for row in sending:
                status = "uncertain"
                try:
                    parts, ids = json.loads(row["payload_json"]), json.loads(row["message_ids"])
                    if (isinstance(parts, list) and parts and isinstance(ids, list)
                            and len(parts) == len(ids) == row["next_part"]
                            and all(type(msg_id) is int and msg_id > 0 for msg_id in ids)):
                        status = "sent"
                except (ValueError, TypeError):
                    pass
                uncertain += status == "uncertain"
                await conn.execute("""
                    UPDATE daily_report_state
                    SET status=?,payload_json=NULL,updated_at=strftime('%s','now')
                    WHERE report_key=? AND status='sending'
                """, (status, row["report_key"]))
            await conn.commit()
            if uncertain:
                logger.warning("Recovered %s unconfirmed daily report(s); not resending", uncertain)

    async def get(self, key: str) -> dict | None:
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            conn.row_factory = aiosqlite.Row
            async with conn.execute(
                "SELECT * FROM daily_report_state WHERE report_key=?", (key,)
            ) as cur:
                row = await cur.fetchone()
            return dict(row) if row else None

    async def prepare(self, period: ReportPeriod, parts: list[str]) -> None:
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            await conn.execute("""
                INSERT OR IGNORE INTO daily_report_state
                (report_key,period_start,period_end,payload_json)
                VALUES (?,?,?,?)
            """, (period.report_key, period.start, period.end, json.dumps(parts, ensure_ascii=False)))
            await conn.commit()

    async def expire_older(self, cutoff: int) -> None:
        """A newer due report supersedes an earlier safe-to-retry pending one."""
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            await conn.execute("""
                UPDATE daily_report_state
                SET status='failed',payload_json=NULL,updated_at=strftime('%s','now')
                WHERE status='pending' AND period_end<?
            """, (cutoff,))
            await conn.commit()

    async def claim(self, key: str, now: int) -> dict | None:
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            conn.row_factory = aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("""
                UPDATE daily_report_state
                SET status='sending',attempts=attempts+1,updated_at=strftime('%s','now')
                WHERE report_key=? AND status='pending' AND next_retry_at<=?
            """, (key, now)) as cur:
                claimed = cur.rowcount == 1
            if not claimed:
                await conn.commit()
                return None
            async with conn.execute(
                "SELECT * FROM daily_report_state WHERE report_key=?", (key,)
            ) as cur:
                row = await cur.fetchone()
            await conn.commit()
            return dict(row)

    async def checkpoint(self, key: str, part: int, ids: list[int]) -> None:
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            async with conn.execute("""
                UPDATE daily_report_state
                SET next_part=?,message_ids=?,updated_at=strftime('%s','now')
                WHERE report_key=? AND status='sending' AND next_part=?
            """, (part + 1, json.dumps(ids), key, part)) as cur:
                if cur.rowcount != 1:
                    raise RuntimeError("daily report checkpoint changed")
            await conn.commit()

    async def finish(self, key: str, status: str, next_retry_at: int = 0) -> None:
        if status not in ("pending", "sent", "failed", "uncertain"):
            raise ValueError("invalid report state")
        async with aiosqlite.connect(self.path, timeout=10) as conn:
            await conn.execute("""
                UPDATE daily_report_state
                SET status=?,next_retry_at=?,
                    payload_json=CASE WHEN ?='pending' THEN payload_json ELSE NULL END,
                    updated_at=strftime('%s','now')
                WHERE report_key=? AND status='sending'
            """, (status, next_retry_at, status, key))
            await conn.commit()


def _empty_community(name: str, configured: bool) -> dict:
    return {"name": name, "configured": configured, "received": Counter(),
            "sent": 0, "reconciled": 0, "queue": Counter(),
            "overdue": 0, "next": None, "moderation": Counter(),
            "inbound_errors": Counter()}


async def collect_statistics(db, config, period: ReportPeriod, now: datetime) -> dict:
    """Read SQL aggregates from one consistent, read-only snapshot."""
    path = Path(db.db_path).resolve(strict=True)
    by_id = {}
    configured_ids = {c.group_id for c in config.COMMUNITIES}
    configured_names = {c.group_id: c.name for c in config.COMMUNITIES}
    now_ts = int(now.timestamp())

    def row_for(cid):
        return by_id.setdefault(cid, _empty_community(
            configured_names.get(cid, f"VK #{cid}"), cid in configured_ids
        ))

    async with aiosqlite.connect(
        path.as_uri() + "?mode=ro", uri=True, timeout=10
    ) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN")
        async with conn.execute("SELECT vk_id,name FROM communities ORDER BY vk_id") as cur:
            for row in await cur.fetchall():
                name = configured_names.get(row["vk_id"], row["name"])
                by_id[row["vk_id"]] = _empty_community(name, row["vk_id"] in configured_ids)
        for cid in configured_ids:
            row_for(cid)

        # Count persisted VK discoveries, not VK API requests or Telegram
        # messages in an album. Include source_deleted records in history.
        async with conn.execute("""
            SELECT community_id,post_type,COUNT(*) AS n FROM posts
            WHERE created_at>=? AND created_at<?
            GROUP BY community_id,post_type
        """, (period.start, period.end)) as cur:
            for r in await cur.fetchall():
                row_for(r["community_id"])["received"][r["post_type"]] += r["n"]

        # Use the actual recorded publication timestamp, never schedule_time.
        # A manual /resolve sent stores the time of manual confirmation instead
        # of the unknown real send time, so separate those confirmations.
        async with conn.execute("""
            SELECT p.community_id,
                   CASE WHEN EXISTS(
                       SELECT 1 FROM moderation_events AS e
                       WHERE e.post_id=p.id AND e.event='resolve_sent'
                         AND json_extract(CASE WHEN json_valid(e.details)
                                               THEN e.details ELSE '{}' END,'$.record_id')=s.id
                   ) THEN 1 ELSE 0 END AS reconciled,
                   COUNT(*) AS n
            FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
            WHERE s.status='sent' AND s.sent_at>=? AND s.sent_at<?
            GROUP BY p.community_id,reconciled
        """, (period.start, period.end)) as cur:
            for r in await cur.fetchall():
                row_for(r["community_id"])["reconciled" if r["reconciled"] else "sent"] += r["n"]

        async with conn.execute("""
            SELECT p.community_id,s.status,COUNT(*) AS n,
                   SUM(CASE WHEN s.status='pending' AND s.schedule_time<? THEN 1 ELSE 0 END) AS overdue,
                   MIN(CASE WHEN s.status='pending' AND s.schedule_time>=? THEN s.schedule_time END) AS next
            FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
            WHERE s.status IN ('pending','processing','sending','failed','uncertain')
            GROUP BY p.community_id,s.status
        """, (now_ts, now_ts)) as cur:
            for r in await cur.fetchall():
                entry = row_for(r["community_id"])
                entry["queue"][r["status"]] += r["n"]
                entry["overdue"] += r["overdue"]
                if r["next"] is not None:
                    entry["next"] = min(entry["next"], r["next"]) if entry["next"] is not None else r["next"]

        async with conn.execute("""
            SELECT community_id,moderation_status,COUNT(*) AS n FROM posts
            WHERE source_deleted=0 AND delivery_status='sent'
              AND moderation_status IN ('pending','approved','skip','defer','reject')
            GROUP BY community_id,moderation_status
        """) as cur:
            for r in await cur.fetchall():
                row_for(r["community_id"])["moderation"][r["moderation_status"]] += r["n"]

        async with conn.execute("""
            SELECT community_id,delivery_status,COUNT(*) AS n FROM posts
            WHERE source_deleted=0 AND delivery_status IN ('pending','sending','failed','uncertain')
            GROUP BY community_id,delivery_status
        """) as cur:
            for r in await cur.fetchall():
                row_for(r["community_id"])["inbound_errors"][r["delivery_status"]] += r["n"]

        async with conn.execute("""
            SELECT status,COUNT(*) AS n FROM pending_comment_continuations
            WHERE status IN ('pending','sending','failed','uncertain') GROUP BY status
        """) as cur:
            continuations = Counter({r["status"]: r["n"] for r in await cur.fetchall()})
        await conn.rollback()

    # Preserve totals for historical/removed communities that still have
    # relevant rows, but do not clutter the report with idle removed groups.
    communities = [
        (cid, e) for cid, e in by_id.items()
        if e["configured"] or e["received"] or e["sent"] or e["reconciled"] or
           e["queue"] or e["moderation"] or e["inbound_errors"]
    ]
    communities.sort(key=lambda item: (not item[1]["configured"], str(item[1]["name"]).casefold(), item[0]))
    return {"communities": communities, "continuations": continuations, "snapshot_at": now_ts}


def _status_lane(state: dict, stream: str, now: int, max_age: int, enabled: bool = True) -> str:
    if not enabled:
        return "выкл"
    ok = state.get(f"{stream}_ok_at")
    error = state.get(f"{stream}_error_at")
    if error is not None and (ok is None or error >= ok):
        # Long Poll state reflects the last observation, including events in
        # the same second as a previous failure.
        if stream != "long_poll" or state.get("long_poll_state") != "connected":
            return "ошибка"
    if ok is None:
        return "н/д"
    if now - ok > max_age or ok > now + 5:
        return "давно"
    return "OK"


def _vk_status(config, cid: int, now: int, read_status: Callable[[int], dict]) -> tuple[str, str, str]:
    state = read_status(cid)
    poll = config.POLL_ENABLED
    return (
        _status_lane(state, "long_poll", now, 150),
        _status_lane(state, "suggested", now, max(300, config.POLL_INTERVAL * 2 + 120), poll),
        _status_lane(state, "published", now, max(300, config.PUBLISHED_SAFETY_POLL_INTERVAL * 2 + 120), poll),
    )


def _u16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def _parts(lines: list[str], key: str) -> list[str]:
    chunks, current = [], ""
    for line in lines:
        if current and _u16(current) + _u16(line) + 1 > MESSAGE_UNITS:
            chunks.append(current)
            current = ""
        current += ("\n" if current else "") + line
    if current:
        chunks.append(current)
    if len(chunks) > 1:
        for i in range(1, len(chunks)):
            chunks[i] = f"📊 Отчёт {key} — продолжение {i + 1}/{len(chunks)}\n" + chunks[i]
    return chunks


def render_report(
    stats: dict, config, period: ReportPeriod, *,
    previous_status: str | None = None,
    read_status: Callable[[int], dict] = get_status,
) -> list[str]:
    """Build bounded plain-text messages without raw post content or tokens."""
    def fmt(ts):
        return datetime.fromtimestamp(ts, config.tz).strftime("%d.%m.%Y %H:%M") if ts is not None else "нет"

    totals = _empty_community("", False)
    vk_counts = [Counter(), Counter(), Counter()]
    blocks = []
    for cid, row in stats["communities"]:
        for field in ("received", "queue", "moderation", "inbound_errors"):
            totals[field].update(row[field])
        for field in ("sent", "reconciled", "overdue"):
            totals[field] += row[field]
        if row["next"] is not None:
            totals["next"] = min(totals["next"], row["next"]) if totals["next"] is not None else row["next"]
        if row["configured"]:
            vk = _vk_status(config, cid, stats["snapshot_at"], read_status)
            for summary, lane in zip(vk_counts, vk):
                summary[lane] += 1
            vk_line = f"VK: LP {vk[0]} · предложка {vk[1]} · сверка {vk[2]}"
        else:
            vk_line = "VK: сообщество больше не настроено"
        name = " ".join(str(row["name"] or f"VK #{cid}").split())[:100]
        mods = row["moderation"]
        queue = row["queue"]
        inbound = row["inbound_errors"]
        blocks.extend([
            "",
            f"• {name}",
            f"  VK: стена {row['received']['published']}, предложка {row['received']['suggested']} · "
            f"канал: {row['sent']}" + (f" (+{row['reconciled']} подтверждено вручную)" if row["reconciled"] else ""),
            f"  Очередь: {queue['pending']} · следующий {fmt(row['next'])} · просрочено {row['overdue']}",
            f"  Модерация: новые {mods['pending']}, одобрено {mods['approved']}, "
            f"отложено {mods['defer']}, пропущено {mods['skip']}, отклонено {mods['reject']}",
            f"  Ошибка / неясно: входящие {inbound['failed']}/{inbound['uncertain']}, "
            f"канал {queue['failed']}/{queue['uncertain']} · {vk_line}",
        ])
    received, queue = totals["received"], totals["queue"]
    mods, inbound = totals["moderation"], totals["inbound_errors"]
    continuations = stats["continuations"]

    lines = [
        "📊 Ежедневный отчёт VK → Telegram",
        f"Период: {fmt(period.start)} — {fmt(period.end)} ({config.TIMEZONE}).",
        "Период включает начало, но не конец; события после отсечки — в следующем отчёте.",
        f"Получено из VK: {sum(received.values())} (стена {received['published']}, предложка {received['suggested']}).",
        f"Опубликовано ботом в каналах: {totals['sent']}.",
        f"Подтверждено вручную: {totals['reconciled']} (время подтверждения, не отправки).",
        "Счётчик публикаций использует sent_at; отметка старых мигрированных записей могла быть приблизительной.",
        "",
        f"📅 Состояние очереди и модерации на {fmt(stats['snapshot_at'])}:",
        f"Ожидает публикации: {queue['pending']} · выполняется: {queue['processing'] + queue['sending']} · просрочено: {totals['overdue']}.",
        f"Ближайшая будущая публикация: {fmt(totals['next'])}.",
        f"Модерация: новые {mods['pending']}, одобрено {mods['approved']}, отложено {mods['defer']}, "
        f"пропущено {mods['skip']}, отклонено {mods['reject']}.",
        f"Входящая доставка: ожидает {inbound['pending']}, выполняется {inbound['sending']}.",
        f"Ошибки / неясные результаты: входящие {inbound['failed']}/{inbound['uncertain']}, "
        f"каналы {queue['failed']}/{queue['uncertain']}, комментарии {continuations['failed']}/{continuations['uncertain']}.",
        f"Продолжения комментариев в очереди: {continuations['pending'] + continuations['sending']}.",
        "",
        "📡 VK, последнее наблюдение (с текущего запуска бота):",
    ]

    def summary(counter: Counter) -> str:
        return ", ".join(f"{key} {counter[key]}" for key in ("OK", "ошибка", "давно", "н/д", "выкл") if counter[key]) or "нет"
    for label, counter in zip(("Long Poll", "Предложка", "Сверка стены"), vk_counts):
        lines.append(f"{label}: {summary(counter)}.")
    if previous_status in ("failed", "uncertain"):
        lines.append(f"⚠️ Предыдущий отчёт {'не подтверждён' if previous_status == 'uncertain' else 'не доставлен полностью'}; автоматического повтора не было.")
    if blocks:
        lines.extend(["", "По сообществам:"] + blocks)
    else:
        lines.append("Нет сообществ с данными.")
    return _parts(lines, period.report_key)


async def report_once(bot, db, config, store: ReportStore, *, now: datetime | None = None) -> str | None:
    """Execute only the latest due report, safe with retries and restart."""
    if not config.DAILY_REPORT_ENABLED:
        return None
    now = datetime.now(config.tz) if now is None else now
    period = latest_period(now, config.DAILY_REPORT_TIME)
    if period is None:
        return None
    now_ts = int(now.timestamp())
    row = await store.get(period.report_key)
    if row and row["status"] != "pending":
        return row["status"]
    if row and row["next_retry_at"] > now_ts:
        return "pending"

    if not row:
        # A changed configuration time still uses the previous persisted cutoff
        # when available, preventing overlap or a gap at the time change.
        previous_key = (date.fromisoformat(period.report_key) - timedelta(days=1)).isoformat()
        previous = await store.get(previous_key)
        if previous and period.end - 48 * 3600 <= previous["period_end"] < period.end:
            period = ReportPeriod(period.report_key, previous["period_end"], period.end)
        await store.expire_older(period.end)
        if previous:
            previous = await store.get(previous_key)  # may have just expired
        stats = await collect_statistics(db, config, period, now)
        parts = render_report(stats, config, period, previous_status=previous["status"] if previous else None)
        await store.prepare(period, parts)

    claimed = await store.claim(period.report_key, now_ts)
    if not claimed:
        return None

    # A safe API rejection may be retried from the exact already persisted
    # chunk, never from a fresh snapshot or previously confirmed chunk.
    try:
        parts = json.loads(claimed["payload_json"])
        ids = json.loads(claimed["message_ids"])
        start = claimed["next_part"]
        if not isinstance(parts, list) or not parts or not all(isinstance(p, str) and p for p in parts):
            raise ValueError("invalid report payload")
        if not isinstance(ids, list) or not 0 <= start <= len(parts) or len(ids) != start:
            raise ValueError("invalid report checkpoint")
    except (ValueError, TypeError, KeyError):
        await store.finish(period.report_key, "failed")
        logger.error("Corrupted persisted daily report %s", period.report_key)
        return "failed"

    for i in range(start, len(parts)):
        try:
            # General is not a custom topic: omit message_thread_id. Explicit
            # None parse mode disables the bot's default HTML formatter.
            message = await bot.send_message(
                chat_id=config.GROUP_ID, text=parts[i], parse_mode=None,
            )
        except asyncio.CancelledError:
            raise
        except TelegramRetryAfter as exc:
            delay = max(30, int(exc.retry_after) + 1)
            retry_at = max(now_ts, int(time.time())) + delay
            if claimed["attempts"] < MAX_ATTEMPTS and retry_at <= claimed["period_end"] + CATCHUP_SECONDS:
                await store.finish(period.report_key, "pending", retry_at)
                logger.warning("Daily report %s rate-limited; retrying only unconfirmed part", period.report_key)
                return "pending"
            await store.finish(period.report_key, "failed")
            return "failed"
        except (TelegramBadRequest, TelegramForbiddenError, TelegramUnauthorizedError, TelegramNotFound) as exc:
            await store.finish(period.report_key, "failed")
            logger.error("Daily report %s rejected: %s", period.report_key, type(exc).__name__)
            return "failed"
        except Exception as exc:
            await store.finish(period.report_key, "uncertain")
            logger.warning("Daily report %s unconfirmed (%s); not resending", period.report_key, type(exc).__name__)
            return "uncertain"

        # Errors persisting a confirmed response are ambiguous, not retryable.
        try:
            msg_id = message.message_id
            if type(msg_id) is not int or msg_id <= 0:
                raise ValueError("invalid Telegram acknowledgement")
            ids.append(msg_id)
            await store.checkpoint(period.report_key, i, ids)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            await store.finish(period.report_key, "uncertain")
            logger.warning("Daily report %s checkpoint failed (%s); not resending", period.report_key, type(exc).__name__)
            return "uncertain"

    await store.finish(period.report_key, "sent")
    logger.info("Daily report %s completed (%s message(s))", period.report_key, len(ids))
    return "sent"


async def daily_report_loop(bot, db, config) -> None:
    """Process supervisor task; a DB/API transient issue does not kill the bot."""
    if not config.DAILY_REPORT_ENABLED:
        return
    store = ReportStore(db.db_path)
    initialized = False
    while True:
        try:
            if not initialized:
                await store.initialize()
                initialized = True
            await report_once(bot, db, config, store)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            # Never log the exception message: some networking exceptions
            # embed request fragments or URLs.
            logger.warning("Daily report cycle failed (%s)", type(exc).__name__)
        await asyncio.sleep(CHECK_SECONDS)
