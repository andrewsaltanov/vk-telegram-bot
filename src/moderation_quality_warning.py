"""Best-effort quality notifications inside the existing moderation forum only."""
import asyncio
import logging

from aiogram.types import InlineKeyboardButton, InlineKeyboardMarkup, ReplyParameters

from callbacks import PreviewCallback

logger = logging.getLogger(__name__)


async def warn_about_quality(bot, db, config, post_id: int, *, before_schedule: bool = False) -> bool:
    """Never modify an ad, delivery record, channel or scheduling decision.

    This is deliberately separate from tracked delivery. A failed advisory, including
    a timeout or temporary analyzer failure, is not retried and cannot cause an
    already-confirmed Telegram post to be resent.
    """
    try:
        post = await db.get_post_by_id(post_id)
        if (not post or post.get("source_deleted") or post.get("delivery_status") != "sent"
                or not post.get("tg_message_id") or not post.get("tg_topic_id")):
            return False
        community = await db.get_community(post["community_id"])
        configured = config.get_community_config(post["community_id"])
        if not community or not configured or community.get("channel_id") != configured.channel_id:
            return False
        key = "published_topic_id" if post["post_type"] == "published" else "suggested_topic_id"
        if community.get(key) != post["tg_topic_id"]:
            return False
        # Lazy import keeps the worker independent of the optional analyzer.
        from quality_review import review_post, format_review_warning
        result = await asyncio.wait_for(review_post(db, config, post), timeout=5)
        # Persist only concise moderator-facing flags, never author contact values.
        if not result.get('error'):
            import json
            flags=[]
            if result.get('matches'):
                flags.append('Возможный дубль / похожее объявление')
            if any(m.get('price_change') for m in result.get('matches',[])):
                flags.append('Возможно изменилась явно указанная цена')
            if result.get('advertising'):
                flags.append('Возможная реклама')
            prior=result.get('prior_publication') or {}
            if prior.get('sent_count') or prior.get('manual_marked') or prior.get('uncertain_count'):
                flags.append('Повторное размещение / требуется сверка истории')
            try:
                from quality_review import _contact_keys
                content=json.loads(post.get('content_json') or '{}')
                if not content.get('author_link') and not _contact_keys(content,content.get('text') or ''):
                    flags.append('Не найдены явные контакты автора')
            except (ImportError,ValueError,TypeError,AttributeError):
                pass
            await db.save_attention_flags(post_id,flags)
        warning = format_review_warning(result)
        if not warning:
            return False
        heading = "⚠️ Перед планированием: проверьте вручную" if before_schedule else "⚠️ Обратите внимание: проверьте вручную"
        await asyncio.wait_for(bot.send_message(
            chat_id=config.GROUP_ID,
            message_thread_id=post["tg_topic_id"],
            reply_parameters=ReplyParameters(message_id=post["tg_message_id"], allow_sending_without_reply=True),
            text=f"{heading}\n{warning}",
            parse_mode=None,
            disable_web_page_preview=True,
            reply_markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
                text="🔎 Сравнить / предпросмотр",
                callback_data=PreviewCallback(post_db_id=post_id).pack(),
            )]]),
        ), timeout=5)
        return True
    except Exception as exc:
        logger.warning("Quality advisory omitted for post %s (%s)",post_id,type(exc).__name__)
        return False
