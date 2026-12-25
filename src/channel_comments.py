"""Deliver complete overflow for both VK lanes in the confirmed linked discussion.

The automatic-forward mirror is matched durably to the original channel
message. If no mirror arrives, the continuation stays in the database with a
moderator alert; never send an orphan standalone discussion message.
"""
import asyncio
import logging
import time
from typing import Optional

from aiogram import Bot
from aiogram.types import Message, MessageOriginChannel

from config import Config
from database import Database
from post_sender import build_continuation_messages, build_legacy_continuation_messages
from tg_utils import safe_call
from tracked_send import SAFE_REJECTION

logger = logging.getLogger(__name__)

PENDING_TIMEOUT_SECONDS = 15 * 60
FULL_TEXT_PREFIX = "\x00vk-full-text-v1\x00"

# channel_id -> linked discussion group chat_id
_linked_chat_cache: dict[int, int] = {}


async def _get_linked_chat_id(bot: Bot, channel_id: int) -> Optional[int]:
    if channel_id in _linked_chat_cache:
        return _linked_chat_cache[channel_id]
    chat = await safe_call(
        bot.get_chat(channel_id), logger, f"Could not fetch chat {channel_id}"
    )
    linked_id = getattr(chat, "linked_chat_id", None) if chat else None
    if linked_id:
        _linked_chat_cache[channel_id] = linked_id
    return linked_id


async def queue_continuation(
    db: Database, channel_id: int, channel_msg_id: int, continuation_text: str
):
    """Persist the lossless continuation before finalizing a channel send."""
    await db.create_pending_continuation(channel_id, channel_msg_id, FULL_TEXT_PREFIX+continuation_text)


def _forward_origin(message: Message) -> Optional[tuple[int, int]]:
    """(channel_id, original_message_id) for a channel post auto-forwarded
    into its discussion group, or None for anything else."""
    origin = message.forward_origin
    if isinstance(origin, MessageOriginChannel):
        return origin.chat.id, origin.message_id
    if message.forward_from_chat and message.forward_from_message_id:
        return message.forward_from_chat.id, message.forward_from_message_id
    return None


async def handle_forwarded_channel_post(message: Message, db: Database):
    """No-op unless this forward matches a continuation we're waiting on."""
    if not message.is_automatic_forward:
        return
    origin = _forward_origin(message)
    if origin is None:
        return
    channel_id, channel_msg_id = origin

    # The automatic forward may arrive before the channel send response is
    # stored. Keep the correlation durable so the worker can recover it.
    await db.record_forward(channel_id,channel_msg_id,message.chat.id,message.message_id)
    pending = await db.get_pending_continuation(channel_id, channel_msg_id)
    if not pending:
        return

    await _send_continuation(message.bot, message.chat.id, message.message_id, pending, db)


async def _send_continuation(
    bot: Bot, chat_id: int, reply_to_message_id: Optional[int], pending: dict, db: Database
):
    if not await db.claim_continuation(pending["id"],expected_next_chunk=pending.get("next_chunk",0)):
        return
    text=pending["continuation_text"]
    chunks=(build_continuation_messages(text[len(FULL_TEXT_PREFIX):]) if text.startswith(FULL_TEXT_PREFIX)
            else build_legacy_continuation_messages(text))
    start = pending.get("next_chunk",0)
    try:
        for index, chunk in enumerate(chunks[start:],start=start):
            await bot.send_message(
                chat_id=chat_id,text=chunk,parse_mode="HTML",
                reply_to_message_id=reply_to_message_id,disable_web_page_preview=True,
            )
            await db.record_continuation_chunk(pending["id"],index+1)
        await db.mark_continuation_sent(pending["id"])
    except asyncio.CancelledError:
        raise
    except SAFE_REJECTION:
        # A known rejection can retry from the last confirmed chunk.
        await db.reset_continuation_pending(pending["id"])
        logger.warning("Continuation %s rejected; retry pending",pending["id"])
    except Exception:
        await db.mark_continuation_uncertain(pending["id"])
        logger.warning("Continuation %s uncertain; refusing duplicate send",pending["id"])


async def flush_stale_continuations(bot: Bot, db: Database, config: Config):
    """Deliver confirmed replies; retain unresolved continuations for review."""
    ready = await db.get_ready_continuations()
    handled = {r["id"] for r in ready}
    for row in ready:
        await _send_continuation(bot,row["chat_id"],row["message_id"],row,db)
    cutoff = int(time.time()) - PENDING_TIMEOUT_SECONDS
    for row in await db.get_stale_pending_continuations(cutoff):
        if row["id"] in handled:
            continue
        # No confirmed reply anchor. A standalone discussion message would
        # lose its association with the listing and can confuse subscribers.
        if await db.claim_continuation(row["id"],require_unmapped=True):
            await db.mark_continuation_failed(row["id"])
            await _notify_continuation_failed(bot,db,config,row["channel_id"])



async def _notify_continuation_failed(bot: Bot, db: Database, config: Config, channel_id: int):
    community = await db.get_community_by_channel_id(channel_id)
    if not community or not community.get("published_topic_id"):
        return
    await safe_call(
        bot.send_message(
            chat_id=config.GROUP_ID,
            text=(
                "⚠️ Продолжение объявления сохранено, но не отправлено: "
                f"нет подтверждённого сообщения в обсуждении канала «{community.get('name', channel_id)}». "
                "Проверьте связь обсуждения с каналом; отдельное сообщение без привязки не отправлялось."
            ),
            message_thread_id=community["published_topic_id"],
        ),
        logger,
        f"Could not send continuation-failure notice for channel {channel_id}",
    )

async def continuation_loop(bot: Bot, db: Database, config: Config):
    """Run independently even when VK polling is disabled."""
    while True:
        try:
            await flush_stale_continuations(bot,db,config)
            await db.prune_forwarded_posts()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Continuation cycle failed")
        await asyncio.sleep(30)
