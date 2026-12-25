"""Opt-in public housing navigation and private subscriber feedback.

All decisions remain with a moderator. Never infer that an advertisement is
invalid or delete it on the basis of subscriber feedback.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import re
import secrets
import time

import aiosqlite
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup

from vk_hashtags import VK_SERVICE_TAGS

logger = logging.getLogger(__name__)
REPORT_LABEL = "Неактуально / пожаловаться"
REASONS = {"outdated": "Неактуально", "suspicious": "Подозрительное", "other": "Другое"}
TOKEN_PATTERN = re.compile(r"[A-Za-z0-9_-]{22}")
USERNAME_PATTERN = re.compile(r"[A-Za-z0-9_]{5,32}")
REPORT_LIMIT_HOUR = 5
REPORT_LIMIT_DAY = 15
NAVIGATION_INTERVAL = 300
NAVIGATION_REPIN_INTERVAL = 86400
NAVIGATION_TEXT = (
    "🏠 Навигация по объявлениям\n\n"
    "Нажмите на нужный хэштег или введите его в поиске этого канала. "
    "Хэштеги встречаются в объявлениях, где их указал автор.\n\n"
    "Сниму жильё:\n"
    "#сниму_гнездышко #сниму_гнездышко_комната #сниму_гнездышко_студия "
    "#сниму_гнездышко_1шка #сниму_гнездышко_2шка #сниму_гнездышко_3шка "
    "#сниму_гнездышко_4шка #сниму_гнездышко_дети #сниму_гнездышко_питомец\n\n"
    "Сдаю жильё:\n"
    "#сдаю_гнездышко #сдаю_гнездышко_комната #сдаю_гнездышко_студия "
    "#сдаю_гнездышко_1шка #сдаю_гнездышко_2шка #сдаю_гнездышко_3шка "
    "#сдаю_гнездышко_питомец #сдаю_гнездышко_дети\n\n"
    "Соседи и другое:\n"
    "#подселение_гнездышко #компаньон_гнездышко #сосед_гнездышко "
    "#доверительноеуправление #проверено"
)
assert set(re.findall(r"#\w+", NAVIGATION_TEXT)) == VK_SERVICE_TAGS


def selected(config, channel_id, feature):
    return channel_id in getattr(config, "SUBSCRIBER_CHANNEL_IDS", []) and bool(
        getattr(config, f"SUBSCRIBER_{feature}_ENABLED", True))


async def _row(conn, sql, args=()):
    async with conn.execute(sql, args) as cur:
        result = await cur.fetchone()
        return dict(result) if result else None


async def init_subscriber_features(db):
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        await conn.executescript("""
        CREATE TABLE IF NOT EXISTS subscriber_navigation (
          channel_id INTEGER PRIMARY KEY, message_id INTEGER, status TEXT NOT NULL,
          text TEXT, pinned INTEGER NOT NULL DEFAULT 0, updated_at INTEGER NOT NULL
        );
        CREATE TABLE IF NOT EXISTS subscriber_publications (
          record_id INTEGER PRIMARY KEY, channel_id INTEGER NOT NULL, token TEXT UNIQUE NOT NULL,
          bot_username TEXT NOT NULL, companion_id INTEGER, companion_status TEXT DEFAULT 'none',
          removed INTEGER NOT NULL DEFAULT 0
        );
        CREATE TABLE IF NOT EXISTS subscriber_report_cases (
          id INTEGER PRIMARY KEY, status TEXT NOT NULL DEFAULT 'open', created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL, resolved_at INTEGER, moderator_id INTEGER, resolution TEXT
        );
        CREATE TABLE IF NOT EXISTS subscriber_report_events (
          id INTEGER PRIMARY KEY, case_id INTEGER NOT NULL, reporter_key TEXT NOT NULL,
          reason TEXT NOT NULL, created_at INTEGER NOT NULL, UNIQUE(case_id, reporter_key)
        );
        CREATE INDEX IF NOT EXISTS subscriber_report_rate ON subscriber_report_events(reporter_key,created_at);
        CREATE TABLE IF NOT EXISTS subscriber_secrets (key TEXT PRIMARY KEY,value TEXT NOT NULL);
        CREATE TABLE IF NOT EXISTS subscriber_report_details (
          event_id INTEGER PRIMARY KEY, reporter_id INTEGER, description TEXT NOT NULL DEFAULT ''
        );
        CREATE TABLE IF NOT EXISTS subscriber_report_prompts (
          chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, user_id INTEGER NOT NULL,
          kind TEXT NOT NULL, payload TEXT NOT NULL, created_at INTEGER NOT NULL,
          PRIMARY KEY(chat_id,message_id)
        );
        CREATE TABLE IF NOT EXISTS subscriber_report_questions (
          id INTEGER PRIMARY KEY, event_id INTEGER NOT NULL, moderator_id INTEGER NOT NULL,
          prompt_chat_id INTEGER NOT NULL, prompt_message_id INTEGER NOT NULL,
          question TEXT NOT NULL, status TEXT NOT NULL, question_message_id INTEGER,
          answer TEXT, created_at INTEGER NOT NULL, answered_at INTEGER,
          UNIQUE(prompt_chat_id,prompt_message_id)
        );
        CREATE INDEX IF NOT EXISTS subscriber_questions_event ON subscriber_report_questions(event_id,id);
        UPDATE subscriber_report_questions SET status='uncertain' WHERE status='sending';
        DELETE FROM subscriber_report_prompts WHERE created_at<strftime('%s','now')-86400;
        UPDATE subscriber_report_details SET reporter_id=NULL WHERE event_id IN (
          SELECT e.id FROM subscriber_report_events e JOIN subscriber_report_cases c ON c.id=e.case_id WHERE c.status!='open'
        );
        UPDATE subscriber_navigation SET status='uncertain' WHERE status='sending';
        UPDATE subscriber_navigation SET pinned=0 WHERE status='sent';
        UPDATE subscriber_publications SET companion_status='uncertain' WHERE companion_status='sending';
        """)
        await conn.execute("INSERT OR IGNORE INTO subscriber_secrets(key,value) VALUES('reporter_hmac',?)",
            (secrets.token_hex(32),))
        await conn.commit()


def _keyboard(username, token):
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=REPORT_LABEL, url=f"https://t.me/{username}?start=rp_{token}"
    )]])


def preview_report_button():
    return InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text=REPORT_LABEL, callback_data="subrep:preview"
    )]])


async def validate_subscriber_features(bot, config):
    ids = set(getattr(config, "SUBSCRIBER_CHANNEL_IDS", []))
    if not ids or not any(selected(config,c,f) for c in ids for f in ("NAVIGATION","REPORTS")):
        return
    me = await bot.get_me()
    if not USERNAME_PATTERN.fullmatch(me.username or ""):
        raise ValueError("Subscriber features require a bot username")
    mapped = {c.channel_id for c in config.COMMUNITIES}
    if not ids <= mapped:
        raise ValueError("Subscriber channels must be explicitly configured publication channels")
    for channel_id in ids:
        chat = await bot.get_chat(channel_id)
        member = await bot.get_chat_member(channel_id, me.id)
        admin = member.status in {"administrator", "creator"}
        can_post = member.status == "creator" or getattr(member,"can_post_messages",False)
        can_edit = member.status == "creator" or getattr(member,"can_edit_messages",False)
        if chat.type != "channel" or not admin or not can_post or not can_edit:
            raise ValueError(f"Subscriber channel {channel_id} requires bot post/edit administrator rights")


async def prepare_report_button(bot, db, config, record_id, channel_id):
    if not selected(config, channel_id, "REPORTS"):
        return None
    me = await bot.get_me()
    if not USERNAME_PATTERN.fullmatch(me.username or ""):
        return None
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory = aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        record = await _row(conn,"SELECT channel_id,status FROM scheduled_channel_posts WHERE id=?",(record_id,))
        if not record or record["channel_id"] != channel_id or record["status"] not in {"sending","sent"}:
            return None
        await conn.execute(
            "INSERT OR IGNORE INTO subscriber_publications(record_id,channel_id,token,bot_username) VALUES(?,?,?,?)",
            (record_id,channel_id,secrets.token_urlsafe(16),me.username))
        row = await _row(conn,"SELECT * FROM subscriber_publications WHERE record_id=?",(record_id,))
        await conn.commit()
        if row and row["channel_id"] == channel_id and not row["removed"] and row["bot_username"] == me.username:
            return _keyboard(row["bot_username"],row["token"])
    return None


async def get_report_button(db,record_id):
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        row=await _row(conn,"SELECT * FROM subscriber_publications WHERE record_id=? AND removed=0",(record_id,))
    return _keyboard(row["bot_username"],row["token"]) if row else None


async def get_report_companion_ids(db,record_id):
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        row=await _row(conn,"SELECT companion_id FROM subscriber_publications WHERE record_id=?",(record_id,))
    return [row["companion_id"]] if row and row["companion_id"] else []


async def mark_report_publication_removed(db,record_id):
    now=int(time.time())
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        await conn.execute("UPDATE subscriber_publications SET removed=1 WHERE record_id=?",(record_id,))
        await conn.execute("""UPDATE subscriber_report_cases SET status='resolved',resolved_at=?,updated_at=?,
            resolution='publication_removed' WHERE id=? AND status='open'""",(now,now,record_id))
        await conn.execute("UPDATE subscriber_report_details SET reporter_id=NULL WHERE event_id IN (SELECT id FROM subscriber_report_events WHERE case_id=?)",(record_id,))
        await conn.commit()


async def finalize_report_button(bot,db,config,record_id,layout):
    if not layout.get("companion_needed"):
        return
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        row=await _row(conn,"""SELECT sp.*,s.channel_message_id FROM subscriber_publications sp
          JOIN scheduled_channel_posts s ON s.id=sp.record_id AND s.channel_id=sp.channel_id
          WHERE sp.record_id=? AND s.status='sent' AND sp.removed=0 AND sp.companion_status='none'""",(record_id,))
        if not row or not row["channel_message_id"] or not selected(config,row["channel_id"],"REPORTS"):
            return
        await conn.execute("UPDATE subscriber_publications SET companion_status='sending' WHERE record_id=?",(record_id,))
        await conn.commit()
    try:
        msg=await bot.send_message(chat_id=row["channel_id"],text="Обратная связь по объявлению",
            reply_to_message_id=row["channel_message_id"],disable_notification=True,
            reply_markup=_keyboard(row["bot_username"],row["token"]))
    except Exception as exc:
        logger.warning("Subscriber companion delivery unconfirmed for %s: %s",record_id,type(exc).__name__)
        async with aiosqlite.connect(db.db_path, timeout=10) as conn:
            await conn.execute("UPDATE subscriber_publications SET companion_status='uncertain' WHERE record_id=?",(record_id,))
            await conn.commit()
        return
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        await conn.execute("UPDATE subscriber_publications SET companion_id=?,companion_status='sent' WHERE record_id=?",
            (msg.message_id,record_id))
        current=await _row(conn,"SELECT removed FROM subscriber_publications WHERE record_id=?",(record_id,))
        await conn.commit()
    # If moderator already confirmed removal while the companion was in flight,
    # honor that existing deliberate action; retain receipt for audit/retry.
    if current and current["removed"]:
        try:
            await bot.delete_message(chat_id=row["channel_id"],message_id=msg.message_id)
        except Exception as exc:
            logger.warning("Removed publication %s companion cleanup not confirmed: %s",record_id,type(exc).__name__)


async def find_report_publication(db,config,token):
    if not TOKEN_PATTERN.fullmatch(token):
        return None
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        row=await _row(conn,"""SELECT sp.record_id,sp.channel_id,s.channel_message_id,s.post_id,p.community_id,p.tg_topic_id,p.tg_message_id,s.lifecycle_status
          FROM subscriber_publications sp JOIN scheduled_channel_posts s ON s.id=sp.record_id AND s.channel_id=sp.channel_id
          JOIN posts p ON p.id=s.post_id
          WHERE sp.token=? AND sp.removed=0 AND s.status='sent' AND s.channel_message_id>0 AND s.lifecycle_status IN ('active','unavailable')""",(token,))
    return row if row and selected(config,row["channel_id"],"REPORTS") else None


async def submit_report(db,config,token,reporter_id,reason,*,now=None,description=None,contact=False):
    if reason not in REASONS or reporter_id <= 0 or not TOKEN_PATTERN.fullmatch(token):
        return "invalid",None
    if description is not None and (not isinstance(description,str) or len(description)>1500):
        return "invalid",None
    now=int(time.time()) if now is None else int(now)
    async with aiosqlite.connect(db.db_path, timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        row=await _row(conn,"""SELECT sp.record_id,sp.channel_id,s.lifecycle_status FROM subscriber_publications sp
          JOIN scheduled_channel_posts s ON s.id=sp.record_id AND s.channel_id=sp.channel_id
          WHERE sp.token=? AND sp.removed=0 AND s.status='sent' AND s.channel_message_id>0 AND s.lifecycle_status IN ('active','unavailable')""",(token,))
        if not row or not selected(config,row["channel_id"],"REPORTS"):
            return "invalid",None
        rid=row["record_id"]
        if row["lifecycle_status"] == "unavailable":
            return "unavailable",rid
        key=await _row(conn,"SELECT value FROM subscriber_secrets WHERE key='reporter_hmac'")
        if not key:
            return "invalid",None
        reporter_key=hmac.new(bytes.fromhex(key["value"]),str(reporter_id).encode(),hashlib.sha256).hexdigest()
        case=await _row(conn,"SELECT status FROM subscriber_report_cases WHERE id=?",(rid,))
        if case and case["status"]!="open":
            return "closed",rid
        duplicate=await _row(conn,"SELECT id FROM subscriber_report_events WHERE case_id=? AND reporter_key=?",(rid,reporter_key))
        if duplicate:
            return "duplicate",rid
        rate=await _row(conn,"""SELECT COUNT(*) AS day,SUM(CASE WHEN created_at>=? THEN 1 ELSE 0 END) AS hour
            FROM subscriber_report_events WHERE reporter_key=? AND created_at>=?""",(now-3600,reporter_key,now-86400))
        if rate["day"]>=REPORT_LIMIT_DAY or (rate["hour"] or 0)>=REPORT_LIMIT_HOUR:
            return "limited",None
        await conn.execute("INSERT OR IGNORE INTO subscriber_report_cases(id,created_at,updated_at) VALUES(?,?,?)",(rid,now,now))
        async with conn.execute("INSERT INTO subscriber_report_events(case_id,reporter_key,reason,created_at) VALUES(?,?,?,?)",(rid,reporter_key,reason,now)) as cur:
            event_id=cur.lastrowid
        if contact or description is not None:
            await conn.execute("INSERT INTO subscriber_report_details(event_id,reporter_id,description) VALUES(?,?,?)",
                (event_id,reporter_id if contact else None,description or ''))
        await conn.execute("UPDATE subscriber_report_cases SET updated_at=? WHERE id=?",(now,rid))
        await conn.commit()
    return ("aggregated" if case else "new"),rid


_CASE_SELECT="""SELECT c.*,s.channel_id,s.channel_message_id,s.post_id,p.community_id,p.tg_topic_id,p.tg_message_id
 FROM subscriber_report_cases c JOIN scheduled_channel_posts s ON s.id=c.id JOIN posts p ON p.id=s.post_id"""


async def _case_details(conn,row):
    async with conn.execute("SELECT reason,COUNT(*) AS n FROM subscriber_report_events WHERE case_id=? GROUP BY reason",(row["id"],)) as cur:
        row["reasons"]={r["reason"]:r["n"] for r in await cur.fetchall()}
    row["reporter_count"]=sum(row["reasons"].values())
    return row


async def list_report_cases(db,status="open",limit=10,offset=0):
    async with aiosqlite.connect(db.db_path,timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        async with conn.execute(_CASE_SELECT+" WHERE c.status=? ORDER BY c.updated_at DESC,c.id DESC LIMIT ? OFFSET ?",
                (status,min(100,max(1,limit)),max(0,offset))) as cur:
            rows=[dict(r) for r in await cur.fetchall()]
        return [await _case_details(conn,r) for r in rows]


async def get_report_case(db,id):
    async with aiosqlite.connect(db.db_path,timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        row=await _row(conn,_CASE_SELECT+" WHERE c.id=?",(id,))
        return await _case_details(conn,row) if row else None


async def resolve_report_case(db,id,action,moderator_id):
    if action not in {"dismissed","reviewed"} or moderator_id<=0:
        return False
    now=int(time.time())
    async with aiosqlite.connect(db.db_path,timeout=10) as conn:
        async with conn.execute("""UPDATE subscriber_report_cases SET status='resolved',resolution=?,moderator_id=?,
             resolved_at=?,updated_at=? WHERE id=? AND status='open'""",(action,moderator_id,now,now,id)) as cur:
            changed=cur.rowcount==1
        if changed:
            await conn.execute("UPDATE subscriber_report_details SET reporter_id=NULL WHERE event_id IN (SELECT id FROM subscriber_report_events WHERE case_id=?)",(id,))
        await conn.commit()
    return changed


def public_message_link(channel_id,message_id):
    if not str(channel_id).startswith("-100") or message_id<=0:
        return None
    return f"https://t.me/c/{str(channel_id)[4:]}/{message_id}"


async def maintain_navigation(bot,db,config):
    for channel_id in getattr(config,"SUBSCRIBER_CHANNEL_IDS",[]):
        if not selected(config,channel_id,"NAVIGATION"):
            continue
        try:
            await _maintain_one_navigation(bot,db,channel_id)
        except Exception as exc:
            logger.warning("Navigation maintenance channel %s: %s",channel_id,type(exc).__name__)


async def _maintain_one_navigation(bot,db,channel_id):
    now=int(time.time())
    async with aiosqlite.connect(db.db_path,timeout=10) as conn:
        conn.row_factory=aiosqlite.Row
        await conn.execute("BEGIN IMMEDIATE")
        row=await _row(conn,"SELECT * FROM subscriber_navigation WHERE channel_id=?",(channel_id,))
        if row and row["status"] in {"sending","uncertain"}:
            return  # never resend an ambiguous creation
        if not row:
            await conn.execute("INSERT INTO subscriber_navigation(channel_id,status,updated_at) VALUES(?,'sending',?)",(channel_id,now))
        await conn.commit()
    if not row:
        try:
            msg=await bot.send_message(chat_id=channel_id,text=NAVIGATION_TEXT,
                disable_notification=True,disable_web_page_preview=True)
        except Exception:
            async with aiosqlite.connect(db.db_path,timeout=10) as conn:
                await conn.execute("UPDATE subscriber_navigation SET status='uncertain',updated_at=? WHERE channel_id=?",(now,channel_id))
                await conn.commit()
            raise
        async with aiosqlite.connect(db.db_path,timeout=10) as conn:
            await conn.execute("UPDATE subscriber_navigation SET message_id=?,status='sent',text=?,updated_at=? WHERE channel_id=?",
                (msg.message_id,NAVIGATION_TEXT,now,channel_id))
            await conn.commit()
        row={"message_id":msg.message_id,"text":NAVIGATION_TEXT,"pinned":0,"updated_at":now}
    mid=row["message_id"]
    # Re-edit only when recorded text changed. On definitive missing-message
    # response, no old message exists to duplicate; reset for next maintenance.
    if row["text"] != NAVIGATION_TEXT:
        try:
            await bot.edit_message_text(chat_id=channel_id,message_id=mid,text=NAVIGATION_TEXT,
                disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "message to edit not found" in str(exc).lower():
                await _forget_missing_navigation(db,channel_id,mid)
                return
            if "message is not modified" not in str(exc).lower():
                raise
        async with aiosqlite.connect(db.db_path,timeout=10) as conn:
            await conn.execute("UPDATE subscriber_navigation SET text=?,updated_at=? WHERE channel_id=? AND message_id=?",
                (NAVIGATION_TEXT,now,channel_id,mid))
            await conn.commit()
    if not row["pinned"] or now-row["updated_at"]>=NAVIGATION_REPIN_INTERVAL:
        try:
            chat=await bot.get_chat(channel_id)
            pinned=getattr(chat,"pinned_message",None)
            if not pinned or pinned.message_id!=mid:
                await bot.pin_chat_message(chat_id=channel_id,message_id=mid,disable_notification=True)
        except TelegramBadRequest as exc:
            if "message to pin not found" in str(exc).lower():
                await _forget_missing_navigation(db,channel_id,mid)
                return
            if "already pinned" not in str(exc).lower():
                raise
        async with aiosqlite.connect(db.db_path,timeout=10) as conn:
            await conn.execute("UPDATE subscriber_navigation SET pinned=1,updated_at=? WHERE channel_id=? AND message_id=?",
                (now,channel_id,mid))
            await conn.commit()


async def _forget_missing_navigation(db,channel_id,mid):
    async with aiosqlite.connect(db.db_path,timeout=10) as conn:
        await conn.execute("DELETE FROM subscriber_navigation WHERE channel_id=? AND message_id=?",(channel_id,mid))
        await conn.commit()


async def subscriber_maintenance_loop(bot,db,config):
    while True:
        await maintain_navigation(bot,db,config)
        await asyncio.sleep(NAVIGATION_INTERVAL)
