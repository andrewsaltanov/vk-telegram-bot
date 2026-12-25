"""Manual-placement badges (for oversized posts) and channel-message deletion."""
import logging
from datetime import datetime

from aiogram import Router, Bot
from aiogram.exceptions import TelegramBadRequest
from aiogram.types import CallbackQuery, InlineKeyboardButton, InlineKeyboardMarkup

from callbacks import DeleteConfirmCallback, DelChannelCallback, ManualDoneCallback, ManualInfoCallback, UndoManualCallback
from config import Config
from database import Database, message_ids
from keyboards import get_manual_post_keyboard, get_manually_placed_badge
from tg_utils import safe_call
from general_context import context_reply

from .common import _require_admin,_channel_context,_post_context,_bootstrap_action_allowed

logger = logging.getLogger(__name__)
router = Router()


@router.callback_query(ManualDoneCallback.filter())
async def handle_manual_done(
    callback: CallbackQuery,
    callback_data: ManualDoneCallback,
    db: Database,
    bot: Bot,
    config: Config,
):
    if not await _require_admin(callback, config):
        return

    if not await _bootstrap_action_allowed(db,callback_data.post_db_id,callback):
        return
    post = await db.get_post_by_id(callback_data.post_db_id)
    if not post:
        await callback.answer("❌ Пост не найден", show_alert=True)
        return

    if not await _post_context(callback.message,db,config,post):
        await callback.answer("Действие доступно в рабочем топике канала.",show_alert=True)
        return
    if not await db.mark_manual_moderation(callback_data.post_db_id,callback.from_user.id):
        await callback.answer("Нельзя отметить: пост уже опубликован или находится в очереди.",show_alert=True)
        return
    tz = config.tz
    unix_ts = int(datetime.now(tz).timestamp())
    time_str = datetime.fromtimestamp(unix_ts, tz=tz).strftime("%d.%m.%Y %H:%M")

    await callback.answer(f"✅ Отмечен как размещённый вручную {time_str}", show_alert=True)

    tg_msg_id = post.get("tg_message_id")
    topic_id = post.get("tg_topic_id")

    if tg_msg_id:
        await safe_call(
            bot.edit_message_reply_markup(
                chat_id=config.GROUP_ID,
                message_id=tg_msg_id,
                reply_markup=get_manually_placed_badge(callback_data.post_db_id, unix_ts, config.TIMEZONE),
            ),
            logger,
            f"Could not update keyboard for post {callback_data.post_db_id}",
        )

@router.callback_query(UndoManualCallback.filter())
async def handle_undo_manual(
    callback: CallbackQuery,
    callback_data: UndoManualCallback,
    db: Database,
    bot: Bot,
    config: Config,
):
    if not await _require_admin(callback, config):
        return

    if not await _bootstrap_action_allowed(db,callback_data.post_db_id,callback):
        return
    post = await db.get_post_by_id(callback_data.post_db_id)
    if not post:
        await callback.answer("❌ Пост не найден", show_alert=True)
        return

    if not await _post_context(callback.message,db,config,post):
        await callback.answer("Действие доступно в рабочем топике канала.",show_alert=True)
        return
    if not await db.mark_manual_moderation(callback_data.post_db_id,callback.from_user.id,undo=True):
        await callback.answer("Нельзя отменить: запись уже изменилась или публикация выполнена ботом.",show_alert=True)
        return
    tg_msg_id = post.get("tg_message_id")
    await callback.answer("↩️ Отметка отменена", show_alert=True)

    if tg_msg_id:
        await safe_call(
            bot.edit_message_reply_markup(
                chat_id=config.GROUP_ID,
                message_id=tg_msg_id,
                reply_markup=get_manual_post_keyboard(callback_data.post_db_id),
            ),
            logger,
            f"Could not restore keyboard for post {callback_data.post_db_id}",
        )

@router.callback_query(ManualInfoCallback.filter())
async def handle_manual_info(
    callback: CallbackQuery,
    callback_data: ManualInfoCallback,
    config: Config,
):
    tz = config.tz
    dt = datetime.fromtimestamp(callback_data.unix_ts, tz=tz)
    time_str = dt.strftime("%d.%m.%Y %H:%M")
    await callback.answer(
        f"Размещён вручную {time_str} ({config.TIMEZONE})",
        show_alert=True,
    )


# ── Delete from channel ───────────────────────────────────────────────────────

@router.callback_query(DelChannelCallback.filter())
async def handle_del_channel(
    callback: CallbackQuery,
    callback_data: DelChannelCallback,
    db: Database,
    bot: Bot,
    config: Config,
):
    if not await _require_admin(callback, config):
        return

    if not await _bootstrap_action_allowed(db,callback_data.record_id,callback):
        return
    record = await db.get_scheduled_post_record(callback_data.record_id)
    if not record:
        await callback.answer("Запись не найдена", show_alert=True)
        return
    if not await _channel_context(callback.message,db,config,record["channel_id"],allow_general=True):
        await callback.answer("Действие доступно в рабочей группе этого канала.",show_alert=True)
        return
    ids = message_ids(record,"channel_message_ids","channel_message_id")
    if not ids:
        await callback.answer("Нет подтверждённых сообщений для удаления",show_alert=True)
        return
    alert_id=await db.create_manual_lifecycle_alert(record["id"],callback.from_user.id)
    if not alert_id:
        await callback.answer("Удаление недоступно для текущего состояния.",show_alert=True)
        return
    await callback.answer()
    kb=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(
        text="Да, удалить из канала",callback_data=DeleteConfirmCallback(
            record_id=record["id"],alert_id=alert_id).pack())]])
    await context_reply(callback.message,
        f"Подтвердите удаление публикации #{record['id']} из Telegram. "
        f"Подтверждённых сообщений: {len(ids)}. Оригинал VK не удаляется. "
        "Если передумали, не нажимайте подтверждение.",reply_markup=kb)


@router.callback_query(DeleteConfirmCallback.filter())
async def confirm_del_channel(callback: CallbackQuery,callback_data: DeleteConfirmCallback,
                              db: Database,bot: Bot,config: Config):
    if not await _require_admin(callback,config):
        return
    if not await _bootstrap_action_allowed(db,callback_data.record_id,callback):
        return
    record=await db.get_scheduled_post_record(callback_data.record_id)
    alert=await db.get_lifecycle_alert(callback_data.alert_id)
    if not record or not alert or alert.get("record_id")!=record["id"]:
        await callback.answer("Запись не найдена или устарела.",show_alert=True)
        return
    if not await _channel_context(callback.message,db,config,record["channel_id"],allow_general=True):
        await callback.answer("Действие доступно в рабочей группе этого канала.",show_alert=True)
        return
    await callback.answer()
    try:
        from lifecycle import apply_lifecycle_action
        result=await apply_lifecycle_action(bot,db,config,callback_data.alert_id,"remove",
                                            callback.from_user.id,expected_status="open")
        status=result.get("status")
        if status=="resolved":
            await context_reply(callback.message,result.get("message") or "Действие зарегистрировано. Проверьте канал и журнал.",parse_mode=None)
        elif status=="uncertain":
            await context_reply(callback.message,"Результат удаления не подтверждён. Не повторяйте вслепую, проверьте канал.")
        else:
            await context_reply(callback.message,"Удаление не подтверждено; проверьте состояние в /lifecycle.")
    except ValueError:
        await context_reply(callback.message,"Удаление не выполнено: состояние изменилось или формат не позволяет безопасное удаление.")
    except Exception:
        logger.warning("Manual channel deletion result not confirmed")
        await context_reply(callback.message,"Результат не подтверждён. Проверьте канал, прежде чем повторять.")
