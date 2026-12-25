"""Interactive, pinned per-community schedule, mirrored in both forum topics."""
import asyncio
import html
import json
import logging
from datetime import datetime, timedelta, time

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import BoardActionCallback, BoardViewCallback, ChannelPolicyCallback, QueueActionCallback, ModerationListCallback
from tg_utils import safe_call
from ux_utils import channel_policy, format_policy, policy_free_slots

logger = logging.getLogger(__name__)
_bot: Bot | None = None
_db = None
_config = None
_views: dict[tuple[int, int], tuple[int, int]] = {}
_locks: dict[int, asyncio.Lock] = {}
PAGE_SIZE = 8
STATUS = {
    "pending": "⏰ В очереди",
    "processing": "⚙️ Обработка",
    "sending": "📤 Отправка",
    "sent": "✅ Опубликован",
    "failed": "⚠️ Ошибка",
    "uncertain": "❔ Проверить",
    "cancelled": "❌ Отменён",
}
_BOARD_TOPICS = (
    ("published_topic_id", "schedule_board_msg_id", "set_schedule_board_msg_id"),
    ("suggested_topic_id", "suggested_board_msg_id", "set_suggested_board_msg_id"),
)


def init(bot, db, config):
    global _bot, _db, _config
    _bot, _db, _config = bot, db, config


def remember_board_view(community_id: int, topic_id: int, day: int, page: int):
    _views[(community_id, topic_id)] = (day, page)


def _internal_chat_path(chat_id):
    value=str(chat_id)
    return value[4:] if value.startswith("-100") and value[4:].isdigit() and int(value[4:])>0 else None


def _positive_id(value):
    return type(value) is int and value>0


def _schedule_row_link(row, community, config):
    """Use only confirmed receipt IDs and current channel/topic bindings.

    Archived/deleted or incomplete rows keep their original readable labels.
    No links to a stale test topic, an unconfirmed channel send, or a removed ad.
    """
    if row.get("community_id")!=community.get("vk_id") or row.get("channel_id")!=community.get("channel_id"):
        return None
    if row.get("status")=="sent":
        if row.get("lifecycle_status") in ("removed","unavailable"):
            return None
        chat=_internal_chat_path(row.get("channel_id"))
        mid=row.get("channel_message_id")
        if not _positive_id(mid):
            try:
                ids=json.loads(row.get("channel_message_ids") or "[]")
                mid=ids[0] if isinstance(ids,list) and ids else None
            except (TypeError,ValueError):mid=None
        return f"https://t.me/c/{chat}/{mid}" if chat and _positive_id(mid) else None
    if row.get("status") not in ("pending","processing","sending","failed","uncertain"):
        return None
    if row.get("source_deleted") or row.get("source_delivery_status")!="sent":
        return None
    if getattr(config,"BOOTSTRAP_FROM","") and (not _positive_id(row.get("post_id")) or row["post_id"]<1000000000):
        return None
    field={"published":"published_topic_id","suggested":"suggested_topic_id"}.get(row.get("post_type"))
    topic=row.get("tg_topic_id");mid=row.get("tg_message_id")
    if (not field or topic!=community.get(field) or not _positive_id(topic) or not _positive_id(mid)):
        return None
    chat=_internal_chat_path(getattr(config,"GROUP_ID",None))
    if not chat:return None
    path=f"{topic}/{mid}" if topic!=mid else str(mid)
    return f"https://t.me/c/{chat}/{path}"


async def render_board(db, config, community: dict, day: int = 0, page: int = 0):
    """Render a bounded page, always re-reading live DB state."""
    day = 1 if day == 1 else 0
    now = datetime.now(config.tz)
    chosen = now.date() + timedelta(days=day)
    start = datetime.combine(chosen, time.min, tzinfo=config.tz)
    end = datetime.combine(chosen + timedelta(days=1), time.min, tzinfo=config.tz)
    channel = community["channel_id"]
    policy = await channel_policy(db, config, channel)
    all_rows = await db.get_channel_schedule(channel, int(start.timestamp()), int(end.timestamp()))
    # Cancelled history consumes no slot. Keep it visible as a total, not
    # endless rows after a series of reschedules.
    rows = [r for r in all_rows if r.get("status") != "cancelled"]
    rows.sort(key=lambda r: (r["schedule_time"], r["id"]))
    pages = max(1, (len(rows) + PAGE_SIZE - 1) // PAGE_SIZE)
    page = max(0, min(page, pages - 1))
    records = rows[page * PAGE_SIZE:(page + 1) * PAGE_SIZE]
    reserved = await db.get_reserved_for_channel(channel)
    free = [
        slot for slot in policy_free_slots(now, reserved, policy, days=3)
        if slot.date() == chosen
    ]
    cid = community["vk_id"]
    builder = InlineKeyboardBuilder()
    builder.row(
        InlineKeyboardButton(text=("• " if day == 0 else "") + "Сегодня", callback_data=BoardViewCallback(community_id=cid,day=0,page=0).pack()),
        InlineKeyboardButton(text=("• " if day == 1 else "") + "Завтра", callback_data=BoardViewCallback(community_id=cid,day=1,page=0).pack()),
        InlineKeyboardButton(text="🔄", callback_data=BoardViewCallback(community_id=cid,day=day,page=page).pack()),
    )
    lines = [
        f"📅 <b>{html.escape(community['name'][:120])} — {'сегодня' if day == 0 else 'завтра'}, {chosen.strftime('%d.%m')}</b>",
        f"Окно: {format_policy(policy)}",
        f"Записей: {len(rows)} · стр. {page + 1}/{pages}",
        "",
    ]
    if not records:
        lines.append("Публикаций на этот день нет.")
    for row in records:
        t = datetime.fromtimestamp(row["schedule_time"], config.tz).strftime("%H:%M")
        status = STATUS.get(row.get("status"), "• " + html.escape(str(row.get("status"))))
        try:
            preview = json.loads(row.get("content_json") or "{}").get("text") or ""
            preview = " ".join(preview.split())[:55]
        except (ValueError, TypeError, AttributeError):
            preview = ""
        label=f"#{row['id']}"+(f" — {html.escape(preview)}" if preview else "")
        link=_schedule_row_link(row,community,config)
        if link:label=f'<a href="{link}">{label}</a>'
        lines.append(f"{t} · {status} · {label}")
        builder.row(InlineKeyboardButton(
            text=f"{t} · #{row['id']} • Открыть",
            callback_data=QueueActionCallback(record_id=row["id"],action="open").pack(),
        ))
    if pages > 1:
        nav = []
        if page > 0:
            nav.append(InlineKeyboardButton(text="◀",callback_data=BoardViewCallback(community_id=cid,day=day,page=page-1).pack()))
        if page + 1 < pages:
            nav.append(InlineKeyboardButton(text="▶",callback_data=BoardViewCallback(community_id=cid,day=day,page=page+1).pack()))
        if nav:
            builder.row(*nav)
    lines += [
        "",
        "🟩 Свободно: " + (", ".join(t.strftime("%H:%M") for t in free[:16]) or "нет")
        + (f" (+{len(free)-16}, /calendar)" if len(free) > 16 else ""),
    ]
    builder.row(
        InlineKeyboardButton(text="👥 Модерация",callback_data=ModerationListCallback(community_id=cid,status="pending",page=0).pack()),
        InlineKeyboardButton(text="⚙️ Настройки",callback_data=ChannelPolicyCallback(community_id=cid,action="show").pack()),
    )
    builder.row(InlineKeyboardButton(
        text="↪️ Уплотнить очередь (предпросмотр)",
        callback_data=BoardActionCallback(community_id=cid,action="compact").pack(),
    ))
    return "\n".join(lines), builder.as_markup(), page


async def refresh_schedule_board(community_vk_id: int) -> None:
    if _bot is None or _db is None or _config is None:
        return
    lock = _locks.setdefault(community_vk_id, asyncio.Lock())
    async with lock:
        community = await _db.get_community(community_vk_id)
        if not community or not community.get("channel_id"):
            return
        for topic_key, msg_id_key, setter_name in _BOARD_TOPICS:
            topic_id = community.get(topic_key)
            if not topic_id:
                continue
            day, page = _views.get((community_vk_id,topic_id), (0,0))
            board_text, markup, page = await render_board(_db,_config,community,day,page)
            remember_board_view(community_vk_id,topic_id,day,page)
            await _refresh_board_message(
                community_vk_id,topic_id,community.get(msg_id_key),
                board_text,markup,getattr(_db,setter_name),
            )


async def _refresh_board_message(community_vk_id,topic_id,board_msg_id,board_text,markup,save_msg_id):
    if board_msg_id:
        try:
            await _bot.edit_message_text(
                chat_id=_config.GROUP_ID,message_id=board_msg_id,
                text=board_text,parse_mode="HTML",reply_markup=markup,
                disable_web_page_preview=True,
            )
        except TelegramBadRequest as e:
            err = str(e).lower()
            if "message to edit not found" in err or "message_id_invalid" in err:
                await save_msg_id(community_vk_id,None)
            elif "message is not modified" in err:
                await _pin_board_message(board_msg_id)
                return
            else:
                logger.warning("Could not edit schedule board %s",board_msg_id)
                return
        except Exception:
            logger.warning("Could not edit schedule board %s",board_msg_id)
            return
        else:
            await _pin_board_message(board_msg_id)
            return
    try:
        msg = await _bot.send_message(
            chat_id=_config.GROUP_ID,message_thread_id=topic_id,text=board_text,
            parse_mode="HTML",reply_markup=markup,disable_notification=True,
            disable_web_page_preview=True,
        )
        await save_msg_id(community_vk_id,msg.message_id)
        await _pin_board_message(msg.message_id)
    except Exception:
        logger.warning("Could not send schedule board to topic %s",topic_id)


async def _pin_board_message(message_id: int):
    await safe_call(
        _bot.pin_chat_message(chat_id=_config.GROUP_ID,message_id=message_id,disable_notification=True),
        logger,"Could not pin schedule board",
    )
