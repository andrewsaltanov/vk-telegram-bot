"""Shared helpers used across handler modules."""
from aiogram.types import CallbackQuery, Message
from general_context import context_reply

from config import Config


def _is_admin(user_id: int, config: Config) -> bool:
    # Empty ADMIN_IDS = unrestricted (open bot). Set ADMIN_IDS in .env to restrict.
    return not config.ADMIN_IDS or user_id in config.ADMIN_IDS


async def _require_admin(callback: CallbackQuery, config: Config) -> bool:
    """Check admin access for a callback query; alert and return False if denied."""
    if _is_admin(callback.from_user.id, config):
        return True
    await callback.answer("⛔️ Нет доступа", show_alert=True)
    return False


async def _notify(event: CallbackQuery | Message, text: str, alert: bool = False):
    if isinstance(event, CallbackQuery):
        await event.answer(text, show_alert=alert)
    else:
        await context_reply(event,text)


async def _channel_context(message,db,config,channel_id,allow_general=False) -> bool:
    """A working-group topic may act only on posts bound to its channel."""
    if not message or getattr(getattr(message,"chat",None),"id",None)!=config.GROUP_ID:
        return False
    topic_id=getattr(message,"message_thread_id",None)
    if allow_general and topic_id in (None,1):
        return True
    community=await db.get_community_by_topic_id(topic_id)
    return bool(community and community["channel_id"]==channel_id)


async def _post_context(message,db,config,post,allow_general=False) -> bool:
    community=await db.get_community(post["community_id"]) if post else None
    return bool(community and await _channel_context(message,db,config,community["channel_id"],allow_general))


async def _bootstrap_action_allowed(db,record_id,callback) -> bool:
    """Old messages may contain IDs from a lost DB; never apply to new work."""
    checker=getattr(db,"bootstrap_mutation_allowed",None)
    if checker is not None and not await checker(record_id):
        await callback.answer("Кнопка прежнего бота недействительна. Используйте /bootstrap или новую панель.",show_alert=True)
        return False
    return True
