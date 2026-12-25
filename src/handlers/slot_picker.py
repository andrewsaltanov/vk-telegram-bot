"""Ephemeral slot menus, bound to the moderator and exact message they opened."""
import asyncio
import logging
import secrets
from datetime import datetime

from callbacks import ScheduleCallback
from general_context import context_reply, topic_key
from keyboards import get_calendar_keyboard
from ux_utils import channel_policy, format_policy, policy_free_slots

logger = logging.getLogger(__name__)
TTL = 600
pickers = {}


def reservation_snapshot(rows):
    return tuple(sorted((r["id"], r["schedule_time"]) for r in rows))


async def _remove(bot, chat_id, message_id):
    try:
        await bot.delete_message(chat_id=chat_id, message_id=message_id)
    except Exception:
        try:
            await bot.edit_message_reply_markup(chat_id=chat_id, message_id=message_id, reply_markup=None)
        except Exception:
            logger.warning("Could not remove temporary scheduling message %s", message_id)


async def close_picker(token, bot):
    item = pickers.pop(token, None)
    if not item:
        return
    task = item.get("expiry")
    if task and task is not asyncio.current_task():
        task.cancel()
    for mid in {item["message_id"], *item.get("prompts", set())}:
        await _remove(bot, item["chat_id"], mid)


async def _expire(token, bot):
    await asyncio.sleep(TTL)
    # A click already being processed owns cleanup after its DB result.
    # Do not expire its menu halfway through a committed reservation.
    for _ in range(60):
        if token not in pickers or not pickers[token]["busy"]:
            break
        await asyncio.sleep(1)
    await close_picker(token, bot)


async def open_picker(message, user_id, post, db, config, bot, *, detached=False):
    community = await db.get_community(post["community_id"])
    if not community or not community.get("channel_id"):
        await context_reply(message, "Канал не настроен.")
        return None
    current = await db.get_pending_scheduled_for_post(post["id"])
    reserved = await db.get_reserved_for_channel(community["channel_id"])
    policy = await channel_policy(db, config, community["channel_id"])
    slots = policy_free_slots(datetime.now(config.tz), reserved, policy, days=3, limit=12,
                              exclude_record_ids={r["id"] for r in current})
    token = secrets.token_hex(6)
    text=f"📅 {format_policy(policy)} ({config.TIMEZONE}). " + (
        "Выберите время. Слот будет перепроверен." if slots else
        "Нет свободных слотов на 3 суток; можно ввести своё время.")
    markup=get_calendar_keyboard(post["id"],slots,token=token)
    if detached:
        destination={"chat_id":message.chat.id}
        if topic_key(message)!=1:
            destination["message_thread_id"]=topic_key(message)
        sent=await bot.send_message(**destination,text=text,reply_markup=markup,parse_mode=None)
    else:
        sent=await context_reply(message,text,reply_markup=markup,parse_mode=None)
    # Do not ever reuse a pre-existing canonical message as the temporary ID.
    if sent.message_id==getattr(message,"message_id",None) or sent.message_id==post.get("tg_message_id"):
        raise RuntimeError("Temporary picker ID overlaps canonical message")
    item = {"post_id":post["id"],"chat_id":message.chat.id,"topic":topic_key(message),
            "user_id":user_id,"message_id":sent.message_id,"snapshot":reservation_snapshot(current),
            "prompts":set(),"busy":False}
    pickers[token] = item
    item["expiry"] = asyncio.create_task(_expire(token,bot))
    return token


def validate_picker(callback, post_id, token):
    item = pickers.get(token)
    if not item or not callback.message:
        return None
    if (item["post_id"] != post_id or item["user_id"] != callback.from_user.id
            or item["chat_id"] != callback.message.chat.id or item["topic"] != topic_key(callback.message)
            or item["message_id"] != callback.message.message_id or item["busy"]):
        return None
    item["busy"] = True
    return item

async def hide_stale_picker(callback, post_id, db, config, bot):
    """Recognize only a bot-owned old menu; never delete a post/board/action message."""
    m=callback.message
    if not m or m.chat.id!=config.GROUP_ID:
        return False
    sender=getattr(m,"from_user",None)
    text=getattr(m,"text",None) or ""
    if not sender or sender.id!=getattr(bot,"id",None) or not text.startswith("📅 "):
        return False
    if not ("Слот будет перепроверен." in text or "Нет свободных слотов на 3 суток;" in text):
        return False
    markup=getattr(m,"reply_markup",None)
    if not markup:
        return False
    try:
        options=[ScheduleCallback.unpack(b.callback_data) for row in markup.inline_keyboard for b in row]
    except (ValueError,TypeError):
        return False
    if not options or any(x.post_db_id!=post_id or not (
            x.option=="custom" or x.option.startswith("at") or x.option.startswith("p")) for x in options):
        return False
    post=await db.get_post_by_id(post_id)
    if not post or m.message_id==post.get("tg_message_id"):
        return False
    try:
        await m.edit_reply_markup(reply_markup=None)
    except Exception:
        logger.warning("Could not hide expired slot picker %s",m.message_id)
    return True
