
"""Validate and reuse an existing Telegram forum; never create topics implicitly."""
import logging
from config import Config
from database import Database
from topic_bindings import TopicBindingError,plan_bindings,TOPIC_FIELDS

logger=logging.getLogger(__name__)


async def verify_existing_topic(bot,chat_id,thread_id):
    """Bot API cannot enumerate arbitrary forum topics. A typing action probes
    the exact stored ID without sending a Telegram message. Unknown errors
    are NOT interpreted as missing/permission to create.
    """
    try:
        ok=await bot.send_chat_action(chat_id=chat_id,action="typing",message_thread_id=thread_id)
    except Exception as exc:
        # Never echo bot token-bearing HTTP error payloads.
        raise TopicBindingError(
            f"Не удалось подтвердить topic ID {thread_id} в GROUP_ID={chat_id} ({type(exc).__name__}). "
            "Проверьте существующий топик и права бота вручную. Создание/изменение топиков отключено."
        ) from None
    if ok is not True:
        raise TopicBindingError(f"Telegram не подтвердил topic ID {thread_id}; запуск остановлен.")


async def setup_communities(bot,db: Database,config: Config):
    """Prevalidate all local mappings, then probe only those exact existing IDs.

    Manual binding is an explicit opt-in to a known existing topic. This code
    has no create_forum_topic path at all, including after a deleted topic.
    """
    rows,group,active,pending=await db.get_topic_binding_metadata()
    plan=plan_bindings(config,rows,group,active,pending)
    try:
        chat=await bot.get_chat(config.GROUP_ID)
    except Exception as exc:
        raise TopicBindingError(
            f"Не удалось подтвердить GROUP_ID={config.GROUP_ID} ({type(exc).__name__}). Проверьте доступ бота."
        ) from None
    if getattr(chat,"id",None)!=config.GROUP_ID or getattr(chat,"type",None)!="supergroup" or not getattr(chat,"is_forum",False):
        raise TopicBindingError(f"GROUP_ID={config.GROUP_ID} не подтверждён как нужная существующая супергруппа-форум.")
    for row in plan["proposed"]:
        for field in TOPIC_FIELDS:
            await verify_existing_topic(bot,config.GROUP_ID,row[field])
        logger.info("ВК %s: подтверждены существующие topic ID %s/%s; watermark %s/%s",
            row["vk_id"],row["published_topic_id"],row["suggested_topic_id"],row["last_post_id"],row["last_suggest_id"])
    # Channel IDs are separately verified as existing publication targets before
    # explicit rebind is written. Bot API does not expose a link between VK and
    # Telegram channel; the operator's checked config provides that association.
    for channel_id in sorted({r["channel_id"] for r in plan["proposed"]}):
        try:
            channel=await bot.get_chat(channel_id)
        except Exception as exc:
            raise TopicBindingError(f"Не удалось подтвердить канал {channel_id} ({type(exc).__name__}); запуск остановлен.") from None
        if getattr(channel,"id",None)!=channel_id or getattr(channel,"type",None)!="channel":
            raise TopicBindingError(f"channel_id={channel_id} не подтверждён как Telegram-канал.")
    await db.apply_forum_binding_plan(plan)
    logger.info("Все Telegram-привязки подтверждены; новые топики не создавались.")
