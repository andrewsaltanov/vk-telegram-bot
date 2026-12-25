"""
Scheduling flow: pick a time (preset or custom), persist an APScheduler job,
reschedule, cancel; bulk preview is implemented by the moderator UI.
"""
import json
import logging
from datetime import datetime, timedelta

from aiogram import Router, Bot
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, Message, ForceReply
from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler

from callbacks import (
    CancelCustomTimeCallback,
    CancelSchedCallback,
    RescheduleCallback,
    RetryPublishCallback,
    ScheduleCallback,
    SchedInfoCallback,
)
from config import Config
from database import Database, ScheduleConflict
from moderation_quality_warning import warn_about_quality
from filters import IsAdmin
from keyboards import get_schedule_keyboard, get_scheduled_badge
from schedule_board import refresh_schedule_board
from scheduler import execute_scheduled_post
from scheduler_plans import schedule_direct,sync_plan_ui
from schedule_policy import defaults,inside_window
from general_context import topic_key,context_reply
from tg_utils import safe_call

from .slot_picker import pickers, validate_picker, close_picker, open_picker, reservation_snapshot, hide_stale_picker
from .common import _notify, _require_admin, _channel_context, _post_context, _bootstrap_action_allowed

logger = logging.getLogger(__name__)
router = Router()


class ScheduleStates(StatesGroup):
    waiting_custom_time = State()


# ── Schedule callback ──────────────────────────────────────────────────────────

@router.callback_query(ScheduleCallback.filter())
async def handle_schedule_callback(
    callback: CallbackQuery,
    callback_data: ScheduleCallback,
    state: FSMContext,
    bot: Bot,
    db: Database,
    config: Config,
    scheduler: AsyncIOScheduler,
):
    if not await _require_admin(callback, config):
        return

    post_db_id = callback_data.post_db_id
    if not await _bootstrap_action_allowed(db,post_db_id,callback):
        return
    option = callback_data.option
    token=None
    picker=None
    if option.startswith("p") and "_" in option:
        token,choice=option[1:].split("_",1)
        picker=validate_picker(callback,post_db_id,token)
        if not picker:
            if token not in pickers:
                await hide_stale_picker(callback,post_db_id,db,config,bot)
            await callback.answer("Меню закрыто, устарело или открыто другим модератором. Откройте новый выбор времени из объявления.",show_alert=True)
            return
        if choice=="cancel":
            await callback.answer("Меню закрыто.")
            await close_picker(token,bot)
            return
        option="custom" if choice=="custom" else "at"+choice
        current=await db.get_pending_scheduled_for_post(post_db_id)
        if reservation_snapshot(current)!=picker["snapshot"]:
            await callback.answer("Расписание изменилось. Обновляю список.",show_alert=True)
            await _refresh_picker(callback.message,callback.from_user.id,post_db_id,token,db,config,bot)
            return
    elif (option.startswith("at") or option=="custom") and await hide_stale_picker(callback,post_db_id,db,config,bot):
        # Legacy unbound slot menus may predate another moderator's change.
        await callback.answer("Старое меню. Откройте новый выбор времени из объявления.",show_alert=True)
        return

    if option == "custom":
        post=await db.get_post_by_id(post_db_id)
        if not await _post_context(callback.message,db,config,post,allow_general=True):
            await callback.answer("Действие доступно в рабочем топике этого канала.",show_alert=True)
            if token:
                await close_picker(token,bot)
            return
        prompt=await context_reply(callback.message,
            "⏰ Ответьте на это сообщение временем публикации:\n"
            "<code>ЧЧ:ММ</code> — сегодня\n"
            "<code>ДД.ММ.ГГГГ ЧЧ:ММ</code> — конкретная дата\n\n"
            f"Часовой пояс: <b>{config.TIMEZONE}</b>\n/cancel — отмена.",
            parse_mode="HTML",
            reply_markup=ForceReply(selective=True,input_field_placeholder="ЧЧ:ММ"),
        )
        await state.set_state(ScheduleStates.waiting_custom_time)
        await state.set_data({"post_db_id":post_db_id,"chat_id":callback.message.chat.id,
                              "topic_id":topic_key(callback.message),"prompt_id":prompt.message_id,
                              "picker_token":token})
        if picker:
            picker["prompts"].add(prompt.message_id)
            picker["busy"]=False
        await callback.answer()
        return

    tz = config.tz
    now = datetime.now(tz)
    if option == "next":
        await state.clear()
        await _do_schedule(callback,db,scheduler,post_db_id,None,bot,config,state=state,action="next")
        return
    try:
        if option.startswith("at"):
            schedule_time = datetime.fromtimestamp(int(option[2:]),tz)
        else:
            minutes = int(option)
            delay = timedelta(seconds=30) if minutes == 0 else timedelta(minutes=minutes)
            schedule_time = now + delay
    except (ValueError,TypeError,OverflowError,OSError):
        await callback.answer("Неверное время",show_alert=True)
        if picker:
            picker["busy"]=False
        return
    if schedule_time <= now:
        await callback.answer("Время уже прошло, обновляю список.",show_alert=True)
        if token:
            await _refresh_picker(callback.message,callback.from_user.id,post_db_id,token,db,config,bot)
        return
    await state.clear()
    outcome=await _do_schedule(callback, db, scheduler, post_db_id, schedule_time, bot, config,
                       state=state,action="urgent" if option=="0" else "manual",
                       expected_reservation=picker["snapshot"] if picker else None)
    if token:
        if outcome in ("success","preview"):
            await close_picker(token,bot)
        elif outcome=="conflict":
            await _refresh_picker(callback.message,callback.from_user.id,post_db_id,token,db,config,bot)
        else:
            picker["busy"]=False


async def _refresh_picker(message,user_id,post_id,token,db,config,bot):
    post=await db.get_post_by_id(post_id)
    try:
        if post and not post.get("source_deleted"):
            await open_picker(message,user_id,post,db,config,bot,detached=True)
    finally:
        await close_picker(token,bot)


@router.callback_query(CancelCustomTimeCallback.filter())
async def handle_cancel_custom_time(
    callback: CallbackQuery,
    callback_data: CancelCustomTimeCallback,
    state: FSMContext,
    config: Config,
    bot: Bot | None = None,
):
    if not await _require_admin(callback, config):
        return
    data=await state.get_data()
    if (not callback.message or callback.message.chat.id!=config.GROUP_ID
            or data.get("chat_id")!=callback.message.chat.id
            or data.get("topic_id")!=topic_key(callback.message)
            or data.get("post_db_id")!=callback_data.post_db_id
            or data.get("prompt_id")!=callback.message.message_id):
        await callback.answer("Старое подтверждение. Для отмены текущего ввода используйте /cancel.",show_alert=True)
        return
    await state.clear()
    if data.get("picker_token") and bot:
        await close_picker(data["picker_token"],bot)
    else:
        await callback.message.edit_reply_markup(reply_markup=None)
    await callback.answer("Отменено")


@router.message(Command("cancel"), IsAdmin())
async def cmd_cancel(message: Message, state: FSMContext, bot: Bot | None = None):
    if await state.get_state() is None:
        await context_reply(message,"ℹ️ Нечего отменять.")
        return
    data=await state.get_data()
    await state.clear()
    if data.get("picker_token") and bot:
        await close_picker(data["picker_token"],bot)
    await context_reply(message,"❌ Ввод времени отменён.")


def _not_a_command(message: Message) -> bool:
    return not (message.text or "").startswith("/")


# Commands (e.g. /status) must not be swallowed as an invalid time string
# while this FSM state is active — only plain text is treated as a time entry.
@router.message(ScheduleStates.waiting_custom_time, _not_a_command, IsAdmin())
async def handle_custom_time_input(
    message: Message,
    state: FSMContext,
    bot: Bot,
    db: Database,
    config: Config,
    scheduler: AsyncIOScheduler,
):
    text = (message.text or "").strip()
    data = await state.get_data()
    post_db_id = data.get("post_db_id")
    if (message.chat.id!=config.GROUP_ID or data.get("chat_id")!=message.chat.id
            or data.get("topic_id")!=topic_key(message) or not data.get("prompt_id")
            or getattr(message.reply_to_message,"message_id",None)!=data["prompt_id"]):
        return
    token=data.get("picker_token")
    picker=pickers.get(token) if token else None
    if token and (not picker or picker["busy"] or picker["user_id"]!=message.from_user.id
                  or picker["chat_id"]!=message.chat.id or picker["topic"]!=topic_key(message)
                  or data["prompt_id"] not in picker["prompts"]):
        await state.clear()
        await context_reply(message,"Меню закрыто или истекло. Откройте новое.")
        return
    tz = config.tz
    now = datetime.now(tz)

    schedule_time: datetime | None = None
    try:
        if len(text) <= 5:
            t = datetime.strptime(text, "%H:%M")
            schedule_time = now.replace(hour=t.hour, minute=t.minute, second=0, microsecond=0)
            if schedule_time <= now:
                schedule_time += timedelta(days=1)
        else:
            naive = datetime.strptime(text, "%d.%m.%Y %H:%M")
            schedule_time = naive.replace(tzinfo=tz)
    except ValueError:
        await context_reply(message,
            "❌ Неверный формат. Используйте:\n"
            "<code>ЧЧ:ММ</code> или <code>ДД.ММ.ГГГГ ЧЧ:ММ</code>",
            parse_mode="HTML",
        )
        return

    if schedule_time <= now:
        await context_reply(message,"❌ Время должно быть в будущем!")
        return

    if picker:
        picker["busy"]=True
    await state.clear()
    outcome=await _do_schedule(message, db, scheduler, post_db_id, schedule_time, bot, config,state=state,
                               **({"expected_reservation":picker["snapshot"]} if picker else {}))
    if token:
        if outcome in ("success","preview"):
            await close_picker(token,bot)
        else:
            await _refresh_picker(message,message.from_user.id,post_db_id,token,db,config,bot)


# ── Core scheduling logic ──────────────────────────────────────────────────────

async def _do_schedule(
    event: CallbackQuery | Message,
    db: Database,
    scheduler: AsyncIOScheduler,
    post_db_id: int,
    schedule_time: datetime | None,
    bot: Bot,
    config: Config,
    *,
    state=None,
    action="manual",
    expected_reservation=None,
):
    post = await db.get_post_by_id(post_db_id)
    if not post or post.get("source_deleted"):
        await _notify(event, "❌ Пост удалён или не найден", alert=True)
        return
    community=await db.get_community(post["community_id"])
    channel_id=community["channel_id"] if community else 0
    if not channel_id:
        await _notify(event,"❌ Канал для этого сообщества не настроен",alert=True)
        return
    message=event.message if isinstance(event,CallbackQuery) else event
    configured=config.get_community_config(post["community_id"])
    if not configured or configured.channel_id!=channel_id or not await _channel_context(message,db,config,channel_id,allow_general=True):
        await _notify(event,"❌ Действие доступно в рабочем топике этого канала.",alert=True)
        return
    target_time=int(schedule_time.timestamp()) if schedule_time else None
    policy=await db.get_channel_policy(channel_id) or defaults(config)
    if action=="urgent":
        from .moderator import preview_urgent
        await preview_urgent(event,db,config,state,post_db_id,channel_id,target_time)
        return
    if action=="manual" and not inside_window(target_time,policy,config.tz):
        from .moderator import preview_manual
        await preview_manual(event,db,config,state,post_db_id,channel_id,target_time)
        return "preview"

    # Advisory only; this read-only check never mutates the queue or original content.
    # Run before direct scheduling and isolate analyzer/notification failures.
    quality_warning = await warn_about_quality(bot,db,config,post_db_id,before_schedule=True)
    try:
        result=await schedule_direct(db,scheduler,config,channel_id,action,post_db_id,event.from_user.id,target_time,
                                     **({"expected_reservation":expected_reservation} if expected_reservation is not None else {}))
        slot=datetime.fromtimestamp(result[0]["schedule_time"],config.tz).strftime("%d.%m.%Y %H:%M")
        note = "\n⚠️ Проверьте предупреждение в исходном топике. Расписание можно отменить." if quality_warning else ""
        try:
            await _notify(event,f"✅ Запланировано на {slot}{note}",alert=True)
        except Exception:
            logger.warning("Schedule committed but confirmation notification failed")
        try:
            await sync_plan_ui(bot,db,config,result)
        except Exception:
            logger.exception("Could not refresh UI after committed schedule")
        return "success"
    except ScheduleConflict as exc:
        await _notify(event,f"❌ {exc}",alert=True)
        return "conflict"
    except Exception as exc:
        logger.error("Schedule error: %s",type(exc).__name__)
        await _notify(event,"❌ Ошибка планирования. Проверьте /queue.",alert=True)


# ── Scheduled badge callback ──────────────────────────────────────────────────

@router.callback_query(SchedInfoCallback.filter())
async def handle_scheduled_info(
    callback: CallbackQuery,
    callback_data: SchedInfoCallback,
    config: Config,
):
    tz = config.tz
    dt = datetime.fromtimestamp(callback_data.unix_ts, tz=tz)
    time_str = dt.strftime("%d.%m.%Y %H:%M")
    await callback.answer(
        f"Запланировано на {time_str} ({config.TIMEZONE})",
        show_alert=True,
    )


# ── Cancel scheduled publication ─────────────────────────────────────────────

@router.callback_query(CancelSchedCallback.filter())
async def handle_cancel_sched(
    callback: CallbackQuery,
    callback_data: CancelSchedCallback,
    db: Database,
    config: Config,
    scheduler: AsyncIOScheduler,
    bot: Bot,
):
    if not await _require_admin(callback, config):
        return

    if not await _bootstrap_action_allowed(db,callback_data.record_id,callback):
        return
    record = await db.get_scheduled_post_record(callback_data.record_id)
    if not record or record["status"] != "pending":
        await callback.answer("Публикация уже не активна", show_alert=True)
        return
    if not await _channel_context(callback.message,db,config,record["channel_id"],allow_general=True):
        await callback.answer("Действие доступно в рабочей группе этого канала.",show_alert=True)
        return
    if not await db.cancel_schedule_for_moderator(callback_data.record_id,callback.from_user.id):
        await callback.answer("Публикация уже начала выполняться",show_alert=True)
        return
    job_id = record.get("job_id")
    if job_id:
        try:
            scheduler.remove_job(job_id)
        except JobLookupError:
            pass
    await callback.answer("Публикация отменена",show_alert=True)
    post=await db.get_post_by_id(record["post_id"])
    if post and post.get("tg_message_id"):
        await safe_call(bot.edit_message_reply_markup(
            chat_id=config.GROUP_ID,message_id=post["tg_message_id"],
            reply_markup=get_schedule_keyboard(record["post_id"]),
        ),logger,"Could not restore original post keyboard after cancel")
    for community in await db.get_communities():
        if community["channel_id"]==record["channel_id"]:
            await safe_call(refresh_schedule_board(community["vk_id"]),logger,"Could not refresh schedule board after cancel")


# ── Retry a failed publication ───────────────────────────────────────────────

@router.callback_query(RetryPublishCallback.filter())
async def handle_retry_publish(
    callback: CallbackQuery,
    callback_data: RetryPublishCallback,
    db: Database,
    config: Config,
):
    if not await _require_admin(callback, config):
        return

    if not await _bootstrap_action_allowed(db,callback_data.record_id,callback):
        return
    record = await db.get_scheduled_post_record(callback_data.record_id)
    if not record or record["status"] != "failed":
        await callback.answer("Публикация уже не в статусе ошибки", show_alert=True)
        return

    if not await _channel_context(callback.message,db,config,record["channel_id"],allow_general=True):
        await callback.answer("Действие доступно в рабочей группе этого канала.",show_alert=True)
        return
    if not await db.reset_scheduled_post_pending(callback_data.record_id,callback.from_user.id):
        await callback.answer("Публикация уже обрабатывается или требует ручной проверки",show_alert=True)
        return
    await callback.answer("🔁 Повторяем публикацию…")
    await execute_scheduled_post(callback_data.record_id)


# ── Reschedule ───────────────────────────────────────────────────────────────

@router.callback_query(RescheduleCallback.filter())
async def handle_reschedule(
    callback: CallbackQuery,
    callback_data: RescheduleCallback,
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

    if not await _post_context(callback.message,db,config,post,allow_general=True):
        await callback.answer("Действие доступно в рабочей группе этого канала.",show_alert=True)
        return
    record=await db.get_scheduled_post_record(callback_data.record_id)
    if not record or record["post_id"]!=post["id"] or record["status"]!="pending":
        await callback.answer("Эта запись уже изменилась. Откройте текущую очередь.",show_alert=True)
        return
    await callback.answer("Выберите новое время.")
    await open_picker(callback.message,callback.from_user.id,post,db,config,bot)


# Bulk planning is registered in handlers/moderator.py and always requires confirmation.
