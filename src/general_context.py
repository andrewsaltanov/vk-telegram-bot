"""Recognize Telegram's existing General topic without creating a forum topic."""
from aiogram.types import ReplyParameters


def is_general_message(message, config) -> bool:
    return bool(
        message and getattr(getattr(message,"chat",None),"id",None) == config.GROUP_ID
        and getattr(message, "message_thread_id", None) in (None, 1)
    )


def topic_key(message):
    """General can be represented as absent thread ID or Telegram's ID 1."""
    value=getattr(message,"message_thread_id",None)
    return 1 if value in (None,1) else value


async def context_reply(message,text,**kwargs):
    """Omit message_thread_id for General replies, preserve existing topic replies.

    Telegram's General topic does not require the separate topic thread argument.
    Real Message objects have a bound bot; offline fakes simply use reply().
    """
    if (getattr(message,"message_thread_id",None) in (None,1)
        and getattr(getattr(message,"chat",None),"type",None)=="supergroup"
        and getattr(message,"bot",None) is not None):
        return await message.bot.send_message(
            chat_id=message.chat.id,text=text,
            reply_parameters=ReplyParameters(message_id=message.message_id,allow_sending_without_reply=True),
            **kwargs,
        )
    return await message.reply(text,**kwargs)


def configured_community(config, community: dict | None) -> bool:
    if not community or not community.get("channel_id"):
        return False
    configured=getattr(config,"COMMUNITIES",None)
    return configured is None or any(
        item.group_id==community["vk_id"] and item.channel_id==community["channel_id"]
        for item in configured
    )


def safe_callback_record_id(config,record_id: int) -> bool:
    """Fresh bootstrap IDs are deliberately isolated from lost DB's buttons."""
    return not getattr(config,"BOOTSTRAP_FROM","") or record_id>=1_000_000_000
