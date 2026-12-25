"""Admin forum: interactive queue, moderation, policy, and confirmed schedule plans."""
import logging
import secrets
import time as wall_time
from datetime import datetime, timedelta
from html import escape

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import (
    BatchActionCallback, BatchToggleCallback, BoardActionCallback, BoardViewCallback,
    CalendarCallback, CancelSchedCallback, ChannelPolicyCallback, ModerationCallback,
    ModerationListCallback, PlanCallback, PreviewCallback, QueueActionCallback,
    ScheduleCallback, SwapCallback,
)
from config import Config
from general_context import context_reply, is_general_message, topic_key, configured_community, safe_callback_record_id
from database import Database, ScheduleConflict
from filters import IsAdmin
from keyboards import get_moderation_badge, get_schedule_keyboard
from schedule_board import (
    STATUS, refresh_schedule_board, remember_board_view, render_board,
)
from tg_utils import safe_call
from ux_utils import channel_policy, effective_post_content, format_policy, parse_policy
from .common import _require_admin, _bootstrap_action_allowed
from .editor import _load_authorized_post, _post_link

logger = logging.getLogger(__name__)
router = Router()
PAGE_SIZE = 6
MAX_BATCH = 30
MAX_PLAN_CHANGES = 100
REJECT_REASONS = {"duplicate":"Дубликат / повтор","ad":"Реклама","invalid":"Неактуально / нет нужных данных","rules":"Нарушение правил","other":"Другое"}
MOD_LABEL = {
    "pending": "Новые", "approved": "Одобренные", "skip": "Пропущенные",
    "defer": "Отложенные", "reject": "Отклонённые",
    "scheduled": "В очереди", "sent": "Опубликованные",
}
_plans: dict[str, dict] = {}
_selected: dict[tuple[int,int], dict] = {}
_reject_checks: dict[str,dict] = {}


class PolicyStates(StatesGroup):
    waiting_policy = State()


def _button(text, data):
    return InlineKeyboardButton(text=text, callback_data=data.pack())


async def _community_from_message(message, db, config, community_id=None):
    if not message or message.chat.id != config.GROUP_ID:
        return None
    if is_general_message(message,config):
        if community_id is None:
            return None
        community=await db.get_community(community_id)
        return community if configured_community(config,community) else None
    community = await db.get_community_by_topic_id(message.message_thread_id)
    if not community or not community.get("channel_id"):
        return None
    if community_id is not None and community["vk_id"] != community_id:
        return None
    return community


async def _community_from_callback(callback, db, config, community_id=None):
    if not await _require_admin(callback,config):
        return None
    community = await _community_from_message(callback.message,db,config,community_id)
    if not community:
        await callback.answer("Откройте нужный топик сообщества.",show_alert=True)
    return community


def _timestamp(value):
    return int(value.timestamp()) if isinstance(value,datetime) else int(value)


def _fmt_time(value, config):
    if value is None:
        return "—"
    dt=datetime.fromtimestamp(value,config.tz)
    return dt.strftime("%d.%m %H:%M:%S" if dt.second else "%d.%m %H:%M")


def _post_summary(post):
    try:
        text = effective_post_content(post).get("text") or ""
        return " ".join(text.split())[:55] or "(без текста)"
    except (ValueError,TypeError,AttributeError):
        return "(текст недоступен)"


def _drop_expired():
    now=wall_time.time()
    for token in list(_plans):
        if _plans[token]["expires_at"] <= now:
            _plans.pop(token,None)
    for token in list(_reject_checks):
        if _reject_checks[token]["expires_at"]<=now:
            _reject_checks.pop(token,None)
    for key in list(_selected):
        if _selected[key]["expires_at"] <= now:
            _selected.pop(key,None)


def _selection(user_id, community_id):
    _drop_expired()
    key=(user_id,community_id)
    if key not in _selected:
        _selected[key]={"ids":set(),"expires_at":wall_time.time()+1800}
    _selected[key]["expires_at"]=wall_time.time()+1800
    return _selected[key]["ids"]


async def _send_plan_preview(message, db, config, community, user_id, action, **kwargs):
    # Write operations are not performed by this function: even instant "now"
    # and bulk scheduling require the specific plan to be confirmed.
    from scheduler_plans import preview_plan
    try:
        plan=await preview_plan(db,config,community["channel_id"],action,**kwargs)
    except ScheduleConflict as e:
        await context_reply(message,"⚠️ " + str(e),parse_mode=None)
        return
    changes=plan.get("changes",[])
    if not changes:
        await context_reply(message,"Ничего менять не нужно.")
        return
    if len(changes)>MAX_PLAN_CHANGES:
        await context_reply(message,"Слишком много изменений для одной операции. Выберите более узкую группу.")
        return
    # Retain exactly the service's snapshot, never reconstruct a different
    # plan at confirmation. Confirmation is bound to the same admin/topic.
    _drop_expired()
    if len(_plans)>=256:
        await context_reply(message,"Слишком много открытых предпросмотров. Подождите несколько минут.")
        return
    token=secrets.token_hex(8)
    expires=min(float(plan["expires_at"]),wall_time.time()+600)
    if action in ("urgent","manual","move"):
        expires=min(expires,min(c["new_time"] for c in changes))
    _plans[token]={
        "plan":plan,"user_id":user_id,"community_id":community["vk_id"],
        "chat_id":message.chat.id,"topic_id":topic_key(message),
        "expires_at":expires,
    }
    names={"urgent":"Срочная публикация и сдвиг очереди","bulk":"Массовое планирование",
           "swap":"Обмен временем","move":"Перенос","compact":"Уплотнение очереди",
           "manual":"Публикация вне стандартного окна"}
    lines=[f"<b>{names.get(action,'Изменения расписания')}</b>",
           f"Затронуто записей: {len(changes)}. До подтверждения ничего не изменится."]
    for change in changes:
        post=await db.get_post_by_id(change["post_id"])
        snippet=escape(_post_summary(post) if post else "")
        lines.append(
            f"• #{change['post_id']} {snippet} — {_fmt_time(change.get('old_time'),config)} → "
            f"<b>{_fmt_time(change['new_time'],config)}</b>"
        )
    lines.append(f"Проверьте изменения. Подтвердите до {_fmt_time(expires,config)} ({escape(config.TIMEZONE)}).")
    keyboard=InlineKeyboardBuilder()
    keyboard.row(
        _button("✅ Подтвердить",PlanCallback(token=token,action="apply")),
        _button("❌ Отмена",PlanCallback(token=token,action="cancel")),
    )
    text=""
    for line in lines:
        if text and len(text)+len(line)>3400:
            await context_reply(message,text,parse_mode="HTML")
            text=""
        text+=("\n" if text else "")+line
    await context_reply(message,text,parse_mode="HTML",reply_markup=keyboard.as_markup())


async def preview_urgent(callback,db,config,state,post_id,channel_id,target_time):
    """Compatibility entrypoint for old 'sched:<id>:0' callbacks."""
    post=await _load_authorized_post(callback,db,config,post_id)
    if not post:
        return
    community=await _community_from_message(
        callback.message,db,config,post["community_id"] if is_general_message(callback.message,config) else None)
    if not community or community["channel_id"] != channel_id:
        await callback.answer("Канал изменился. Откройте пост снова.",show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await _send_plan_preview(
        callback.message,db,config,community,callback.from_user.id,"urgent",
        post_ids=[post_id],target_time=_timestamp(target_time),override=True,
    )


async def preview_manual(event,db,config,state,post_id,channel_id,target_time):
    is_callback=isinstance(event,CallbackQuery)
    message=event.message if is_callback else event
    post=await db.get_post_by_id(post_id) if is_general_message(message,config) else None
    community=await _community_from_message(message,db,config,post["community_id"] if post else None)
    if not community or community["channel_id"]!=channel_id:
        if is_callback:
            await event.answer("Канал изменился.",show_alert=True)
        else:
            await context_reply(message,"Канал изменился.")
        return
    user_id=event.from_user.id
    if user_id not in config.ADMIN_IDS:
        return
    if state is not None:
        await state.clear()
    if is_callback:
        await event.answer()
    await _send_plan_preview(
        message,db,config,community,user_id,"manual",post_ids=[post_id],
        target_time=_timestamp(target_time),override=True,
    )


@router.callback_query(PlanCallback.filter())
async def confirm_plan(callback: CallbackQuery,callback_data: PlanCallback,db: Database,
                       config: Config,scheduler,bot: Bot):
    if not await _require_admin(callback,config) or not callback.message or callback.message.chat.id!=config.GROUP_ID:
        return
    _drop_expired()
    item=_plans.get(callback_data.token)
    if not item:
        await callback.answer("Предпросмотр истёк. Создайте новый.",show_alert=True)
        return
    community=await _community_from_message(callback.message,db,config,item["community_id"])
    if not community:
        await callback.answer("Сообщество больше не подключено.",show_alert=True)
        return
    if (item["user_id"]!=callback.from_user.id or item["community_id"]!=community["vk_id"]
        or item["chat_id"]!=callback.message.chat.id or item["topic_id"]!=topic_key(callback.message)):
        await callback.answer("Подтверждение доступно только создавшему его администратору.",show_alert=True)
        return
    if callback_data.action not in ("apply","cancel"):
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    # Prevent double taps and concurrent reuse; DB revalidates the snapshot.
    if _plans.pop(callback_data.token,None) is not item:
        await callback.answer("Подтверждение уже обработано. Откройте свежий план.",show_alert=True)
        return
    if callback_data.action=="cancel":
        await callback.answer("Отменено; очередь не изменена.")
        await safe_call(callback.message.edit_reply_markup(reply_markup=None),logger,"Remove cancelled plan buttons")
        return
    await callback.answer("Проверяю актуальность расписания…")
    from scheduler_plans import apply_plan,sync_plan_ui
    try:
        result=await apply_plan(db,scheduler,config,item["plan"],callback.from_user.id)
    except ScheduleConflict as e:
        await context_reply(callback.message,"⚠️ План не применён: "+str(e)+"\nОткройте новый предпросмотр.",parse_mode=None)
        return
    await safe_call(callback.message.edit_reply_markup(reply_markup=None),logger,"Remove confirmed plan buttons")
    await context_reply(callback.message,f"✅ Расписание обновлено. Изменено записей: {len(result)}.")
    await safe_call(sync_plan_ui(bot,db,config,result),logger,"Refresh schedule boards and post badges")
    if item["plan"].get("action")=="bulk":
        _selected.pop((callback.from_user.id,community["vk_id"]),None)


@router.callback_query(BoardViewCallback.filter())
async def board_view(callback: CallbackQuery,callback_data: BoardViewCallback,db: Database,config: Config):
    community=await _community_from_callback(callback,db,config,callback_data.community_id)
    if not community:
        return
    body,markup,page=await render_board(db,config,community,callback_data.day,callback_data.page)
    if not is_general_message(callback.message,config):
        remember_board_view(community["vk_id"],callback.message.message_thread_id,callback_data.day,page)
    await callback.answer()
    try:
        await callback.message.edit_text(body,reply_markup=markup,parse_mode="HTML",disable_web_page_preview=True)
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


@router.callback_query(BoardActionCallback.filter())
async def board_action(callback: CallbackQuery,callback_data: BoardActionCallback,db: Database,config: Config):
    community=await _community_from_callback(callback,db,config,callback_data.community_id)
    if not community:
        return
    if callback_data.action!="compact":
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    await callback.answer()
    await _send_plan_preview(callback.message,db,config,community,callback.from_user.id,"compact")


async def _get_queue_record(callback,db,config,record_id):
    if not await _require_admin(callback,config) or not callback.message or callback.message.chat.id!=config.GROUP_ID:
        return None,None
    if not safe_callback_record_id(config,record_id):
        await callback.answer("Старая кнопка очереди недействительна. Откройте свежую очередь.",show_alert=True)
        return None,None
    if not await _bootstrap_action_allowed(db,record_id,callback):
        return None,None
    record=await db.get_scheduled_post_record(record_id)
    if not record:
        await callback.answer("Запись не найдена.",show_alert=True)
        return None,None
    if is_general_message(callback.message,config):
        post=await db.get_post_by_id(record["post_id"])
        community=await _community_from_message(callback.message,db,config,post["community_id"] if post else None)
    else:
        community=await _community_from_message(callback.message,db,config)
    if not community or record["channel_id"]!=community["channel_id"]:
        await callback.answer("Запись не найдена в этом канале.",show_alert=True)
        return None,None
    return record,community


@router.callback_query(QueueActionCallback.filter())
async def queue_action(callback: CallbackQuery,callback_data: QueueActionCallback,db: Database,config: Config):
    record,community=await _get_queue_record(callback,db,config,callback_data.record_id)
    if not record:
        return
    if callback_data.action=="swap":
        if record["status"]!="pending":
            await callback.answer("Запись уже не ожидает публикации.",show_alert=True)
            return
        candidates=[
            r for r in await db.get_pending_for_channel(community["channel_id"]) if r["id"]!=record["id"]
        ][:12]
        if not candidates:
            await callback.answer("Нет другой ожидающей записи для обмена.",show_alert=True)
            return
        await callback.answer()
        kb=InlineKeyboardBuilder()
        for row in candidates:
            kb.row(_button(f"{_fmt_time(row['schedule_time'],config)} · #{row['id']}",
                           SwapCallback(first_record_id=record["id"],second_record_id=row["id"])))
        await context_reply(callback.message,"Выберите вторую публикацию. Затем проверьте план обмена.",reply_markup=kb.as_markup())
        return
    if callback_data.action!="open":
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    await callback.answer()
    post=await db.get_post_by_id(record["post_id"])
    kb=InlineKeyboardBuilder()
    lines=[f"📄 <b>Публикация #{record['id']}</b>",
           f"{_fmt_time(record['schedule_time'],config)} • {STATUS.get(record['status'],escape(record['status']))}"]
    if post:
        lines += [escape(_post_summary(post)),_post_link(config,post,"Открыть исходное сообщение")]
        kb.row(_button("👁 Предпросмотр / правка",PreviewCallback(post_db_id=post["id"])))
        if record["status"]=="pending":
            kb.row(
                _button("📅 Перенести",CalendarCallback(post_db_id=post["id"])),
                _button("⚡ Сейчас",ScheduleCallback(post_db_id=post["id"],option="0")),
            )
            kb.row(
                _button("🔁 Обменять",QueueActionCallback(record_id=record["id"],action="swap")),
                _button("❌ Отменить",CancelSchedCallback(record_id=record["id"])),
            )
    await context_reply(callback.message,"\n".join(lines),parse_mode="HTML",reply_markup=kb.as_markup(),
                                 disable_web_page_preview=True)


@router.callback_query(SwapCallback.filter())
async def swap_preview(callback: CallbackQuery,callback_data: SwapCallback,db: Database,config: Config):
    first,community=await _get_queue_record(callback,db,config,callback_data.first_record_id)
    if not first:
        return
    second=await db.get_scheduled_post_record(callback_data.second_record_id)
    if not second or second["channel_id"]!=community["channel_id"] or second["id"]==first["id"]:
        await callback.answer("Вторая публикация не найдена в канале.",show_alert=True)
        return
    await callback.answer()
    await _send_plan_preview(callback.message,db,config,community,callback.from_user.id,"swap",
                             record_ids=[first["id"],second["id"]])


@router.callback_query(ModerationCallback.filter())
async def moderate_post(callback: CallbackQuery,callback_data: ModerationCallback,db: Database,config: Config,bot: Bot):
    post=await _load_authorized_post(callback,db,config,callback_data.post_db_id)
    if not post:
        return
    action=callback_data.action
    if action=="history":
        await callback.answer()
        events=await db.get_moderation_events(post["id"],limit=15)
        lines=[f"<b>История объявления #{post['id']}</b>"]
        for e in events:
            import json
            try:
                details=json.loads(e.get("details") or "{}")
                reason=details.get("reason") if isinstance(details,dict) else None
            except (TypeError,ValueError):
                reason=None
            lines.append(f"{_fmt_time(e['created_at'],config)} · {escape(str(e['event']))} · "
                         f"{escape(str(e.get('old_status') or '—'))} → {escape(str(e.get('new_status') or '—'))} "
                         f"· админ #{e.get('moderator_id')}" + (f" · {escape(str(reason))}" if reason else ""))
        await context_reply(callback.message,"\n".join(lines) if events else "История пока пуста.",parse_mode="HTML")
        return
    if action=="open":
        await callback.answer()
        status=post.get("moderation_status") or "pending"
        kb=InlineKeyboardBuilder()
        if status in ("skip","reject","defer"):
            kb.attach(InlineKeyboardBuilder.from_markup(get_moderation_badge(post["id"],status)))
        elif status in ("pending","approved"):
            kb.attach(InlineKeyboardBuilder.from_markup(get_schedule_keyboard(post["id"])))
        else:
            kb.row(_button("👁 Предпросмотр",PreviewCallback(post_db_id=post["id"])))
        kb.row(_button("🕘 История",ModerationCallback(post_db_id=post["id"],action="history")))
        if status=="pending":
            kb.row(_button("⏳ Отложить на час",ModerationCallback(post_db_id=post["id"],action="defer")))
        await context_reply(callback.message,
            f"<b>Объявление #{post['id']} • {escape(MOD_LABEL.get(status,status))}</b>\n"
            f"{escape(_post_summary(post))}\n{_post_link(config,post,'Открыть оригинал')}",
            reply_markup=kb.as_markup(),parse_mode="HTML",disable_web_page_preview=True,
        )
        return
    if action=="reject":
        await callback.answer()
        _drop_expired()
        if len(_reject_checks)>=256:
            await context_reply(callback.message,"Слишком много открытых подтверждений. Попробуйте позже.")
            return
        token=secrets.token_hex(8)
        _reject_checks[token]={"post_id":post["id"],"user_id":callback.from_user.id,
            "chat_id":callback.message.chat.id,"topic_id":topic_key(callback.message),
            "expected_moderation_status":post.get("moderation_status") or "pending",
            "expected_moderated_at":post.get("moderated_at"),"expires_at":wall_time.time()+300}
        kb=InlineKeyboardBuilder()
        for code,label in REJECT_REASONS.items():
            kb.row(_button(label,ModerationCallback(post_db_id=post["id"],action="r"+token+"_"+code)))
        kb.row(_button("Отмена",ModerationCallback(post_db_id=post["id"],action="r"+token+"_cancel")))
        await context_reply(callback.message,"Почему отклоняем объявление? Причина сохранится в журнале. Оригинал VK не удаляется. Выбор действует 5 минут.",
                            reply_markup=kb.as_markup())
        return
    reason=None
    expectation={}
    if action.startswith("r") and "_" in action and action!="restore":
        _drop_expired()
        prefix,code=action.split("_",1)
        item=_reject_checks.get(prefix[1:])
        if (not item or item["post_id"]!=post["id"] or item["user_id"]!=callback.from_user.id
                or item["chat_id"]!=callback.message.chat.id or item["topic_id"]!=topic_key(callback.message)):
            await callback.answer("Подтверждение устарело или принадлежит другому администратору. Откройте объявление заново.",show_alert=True)
            return
        if code=="cancel":
            _reject_checks.pop(prefix[1:],None)
            await callback.answer("Отменено.")
            return
        reason=REJECT_REASONS.get(code)
        if not reason:
            await callback.answer("Неизвестная причина.",show_alert=True)
            return
        _reject_checks.pop(prefix[1:],None)
        expectation={k:item[k] for k in ("expected_moderation_status","expected_moderated_at")}
    status="reject" if reason else {"skip":"skip","defer":"defer","restore":"pending"}.get(action)
    if not status:
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    until=int(wall_time.time()+3600) if status=="defer" else None
    if not await db.set_moderation(post["id"],status,callback.from_user.id,defer_until=until,**({"reason":reason,**expectation} if reason else {})):
        await callback.answer("Состояние объявления изменилось или публикация уже активна; откройте объявление заново.",show_alert=True)
        return
    markup=get_schedule_keyboard(post["id"]) if status=="pending" else get_moderation_badge(post["id"],status)
    if post.get("tg_message_id"):
        await safe_call(bot.edit_message_reply_markup(chat_id=config.GROUP_ID,message_id=post["tg_message_id"],reply_markup=markup),
                        logger,"Update moderated post badge")
    await callback.answer("Статус изменён только в боте. Оригинал VK не удалён.")


async def _moderation_page(db,config,community,user_id,status,page):
    if status not in MOD_LABEL:
        status="pending"
    page=max(0,page)
    cid=community["vk_id"]
    rows=await db.get_moderation_posts(cid,status,limit=PAGE_SIZE+1,offset=page*PAGE_SIZE)
    selected=_selection(user_id,cid)
    kb=InlineKeyboardBuilder()
    for statuses in (("pending","approved","defer"),("skip","reject"),("scheduled","sent")):
        kb.row(*[
            _button(("• " if key==status else "")+MOD_LABEL[key],
                    ModerationListCallback(community_id=cid,status=key,page=0))
            for key in statuses
        ])
    lines=[f"👥 <b>Модерация: {escape(community['name'])}</b>",
           f"{MOD_LABEL[status]} · стр. {page+1} · выбрано {len(selected)}"]
    if not rows:
        lines.append("Нет объявлений на этой странице.")
    for row in rows[:PAGE_SIZE]:
        pid=row["id"]
        lines.append(f"#{pid} · {escape(_post_summary(row))}")
        buttons=[_button(f"Открыть #{pid}",ModerationCallback(post_db_id=pid,action="open"))]
        if status in ("pending","approved"):
            buttons.append(_button("☑️ Выбран" if pid in selected else "⬜ Выбрать",
                                   BatchToggleCallback(community_id=cid,post_db_id=pid,page=page,status=status)))
        kb.row(*buttons)
    nav=[]
    if page>0:
        nav.append(_button("◀",ModerationListCallback(community_id=cid,status=status,page=page-1)))
    if len(rows)>PAGE_SIZE:
        nav.append(_button("▶",ModerationListCallback(community_id=cid,status=status,page=page+1)))
    if nav:
        kb.row(*nav)
    if selected:
        kb.row(_button(f"✅ В очередь ({len(selected)}) — проверить",BatchActionCallback(community_id=cid,action="queue")),
               _button("Сбросить",BatchActionCallback(community_id=cid,action="clear")))
    return "\n".join(lines),kb.as_markup()


@router.message(Command("moderation"),IsAdmin())
async def moderation_command(message: Message,db: Database,config: Config):
    community=await _community_from_message(message,db,config)
    if not community:
        await context_reply(message,"Откройте топик сообщества и введите /moderation.")
        return
    parts=(message.text or "").split()
    status=parts[1] if len(parts)>1 else "pending"
    body,markup=await _moderation_page(db,config,community,message.from_user.id,status,0)
    await context_reply(message,body,reply_markup=markup,parse_mode="HTML")


@router.callback_query(ModerationListCallback.filter())
async def moderation_list(callback: CallbackQuery,callback_data: ModerationListCallback,db: Database,config: Config):
    community=await _community_from_callback(callback,db,config,callback_data.community_id)
    if not community:
        return
    body,markup=await _moderation_page(db,config,community,callback.from_user.id,callback_data.status,callback_data.page)
    await callback.answer()
    # Board button opens a separate moderation panel (never replaces pinned board).
    if callback.message.message_id in (community.get("schedule_board_msg_id"),community.get("suggested_board_msg_id")):
        await context_reply(callback.message,body,reply_markup=markup,parse_mode="HTML")
    else:
        try:
            await callback.message.edit_text(body,reply_markup=markup,parse_mode="HTML")
        except TelegramBadRequest as e:
            if "message is not modified" not in str(e).lower():
                raise


@router.callback_query(BatchToggleCallback.filter())
async def choose_batch_post(callback: CallbackQuery,callback_data: BatchToggleCallback,db: Database,config: Config):
    community=await _community_from_callback(callback,db,config,callback_data.community_id)
    if not community:
        return
    post=await db.get_post_by_id(callback_data.post_db_id)
    if not post or post["community_id"]!=community["vk_id"] or post.get("source_deleted"):
        await callback.answer("Объявление уже недоступно.",show_alert=True)
        return
    ids=_selection(callback.from_user.id,community["vk_id"])
    pid=post["id"]
    if pid in ids:
        ids.remove(pid)
    elif (post.get("moderation_status") or "pending") not in ("pending","approved"):
        await callback.answer("Объявление уже обработано.",show_alert=True)
        return
    elif len(ids)>=MAX_BATCH:
        await callback.answer(f"Максимум {MAX_BATCH} объявлений за операцию.",show_alert=True)
        return
    else:
        ids.add(pid)
    status=callback_data.status if callback_data.status in ("pending","approved") else "pending"
    body,markup=await _moderation_page(db,config,community,callback.from_user.id,status,callback_data.page)
    await callback.answer()
    try:
        await callback.message.edit_text(body,reply_markup=markup,parse_mode="HTML")
    except TelegramBadRequest as e:
        if "message is not modified" not in str(e).lower():
            raise


@router.callback_query(BatchActionCallback.filter())
async def batch_action(callback: CallbackQuery,callback_data: BatchActionCallback,db: Database,config: Config):
    community=await _community_from_callback(callback,db,config,callback_data.community_id)
    if not community:
        return
    selected=_selection(callback.from_user.id,community["vk_id"])
    if callback_data.action=="clear":
        selected.clear()
        body,markup=await _moderation_page(db,config,community,callback.from_user.id,"pending",0)
        await callback.answer("Выбор сброшен")
        await callback.message.edit_text(body,reply_markup=markup,parse_mode="HTML")
        return
    if callback_data.action!="queue" or not selected:
        await callback.answer("Нет выбранных объявлений.",show_alert=True)
        return
    await callback.answer()
    await _send_plan_preview(callback.message,db,config,community,callback.from_user.id,"bulk",post_ids=sorted(selected))


@router.message(Command("autoqueue"),IsAdmin())
async def autoqueue_command(message: Message,db: Database,config: Config):
    community=await _community_from_message(message,db,config)
    if not community:
        await context_reply(message,"Команда доступна в топике сообщества.")
        return
    policy=await channel_policy(db,config,community["channel_id"])
    parts=(message.text or "").split()[1:]
    earliest=None
    if parts:
        try:
            if len(parts) not in (1,2):
                raise ValueError
            t=datetime.strptime(parts[0],"%H:%M")
            now=datetime.now(config.tz)
            dt=now.replace(hour=t.hour,minute=t.minute,second=0,microsecond=0)
            if dt<=now:
                dt+=timedelta(days=1)
            earliest=int(dt.timestamp())
            if len(parts)==2 and int(parts[1])!=policy["interval_min"]:
                await context_reply(message,f"Интервал канала — {policy['interval_min']} мин. Измените /settings, затем повторите.",parse_mode=None)
                return
        except ValueError:
            await context_reply(message,"Использование: /autoqueue [ЧЧ:ММ [интервал]]",parse_mode=None)
            return
    posts=await db.get_unscheduled_posts_for_topic(message.message_thread_id)
    ids=[p["id"] for p in posts if (p.get("moderation_status") or "pending") in ("pending","approved")]
    if not ids:
        await context_reply(message,"Нет новых объявлений для планирования.")
        return
    if len(ids)>MAX_BATCH:
        await context_reply(message,f"Найдено {len(ids)} объявлений. Выберите до {MAX_BATCH} через /moderation.")
        return
    await _send_plan_preview(message,db,config,community,message.from_user.id,"bulk",post_ids=ids,earliest=earliest)


async def _show_settings(message,db,config,community):
    policy=await channel_policy(db,config,community["channel_id"])
    kb=InlineKeyboardBuilder()
    kb.row(_button("✏️ Изменить",ChannelPolicyCallback(community_id=community["vk_id"],action="edit")))
    await context_reply(message,
        f"⚙️ <b>{escape(community['name'])}</b>\nОкно и интервал: {format_policy(policy)} ({escape(config.TIMEZONE)}).\n"
        "Настройки применяются к новым публикациям. Существующая очередь не сдвигается автоматически.",
        reply_markup=kb.as_markup(),parse_mode="HTML",
    )


async def _save_policy(message,db,config,community,text):
    try:
        policy=parse_policy(text)
        result=await db.set_channel_policy(community["channel_id"],policy["start_min"],policy["end_min"],policy["interval_min"],moderator_id=message.from_user.id)
        if result is False:
            raise ValueError
    except (ValueError,ScheduleConflict):
        await context_reply(message,"Неверные параметры. Введите, например: 08:00 23:00 60.",parse_mode=None)
        return False
    await context_reply(message,f"✅ Сохранено: {format_policy(policy)}. Существующие публикации не изменены.",parse_mode=None)
    for c in await db.get_communities():
        if c.get("channel_id")==community["channel_id"]:
            await safe_call(refresh_schedule_board(c["vk_id"]),logger,"Refresh board after policy settings")
    return True


@router.message(Command("settings"),IsAdmin())
async def settings_command(message: Message,db: Database,config: Config,state: FSMContext):
    community=await _community_from_message(message,db,config)
    if not community:
        await context_reply(message,"Настройки доступны внутри топика сообщества.")
        return
    raw=(message.text or "").split(maxsplit=1)
    if len(raw)==2:
        if await _save_policy(message,db,config,community,raw[1]):
            await state.clear()
    else:
        await _show_settings(message,db,config,community)


@router.callback_query(ChannelPolicyCallback.filter())
async def policy_callback(callback: CallbackQuery,callback_data: ChannelPolicyCallback,db: Database,config: Config,state: FSMContext):
    community=await _community_from_callback(callback,db,config,callback_data.community_id)
    if not community:
        return
    if callback_data.action=="show":
        await callback.answer()
        await _show_settings(callback.message,db,config,community)
    elif callback_data.action=="edit":
        await callback.answer()
        prompt=await context_reply(callback.message,
            "Ответьте на это сообщение: начало, конец, интервал в минутах.\nПример: 08:00 23:00 60\n/cancel — отмена.",
            reply_markup=ForceReply(selective=True),parse_mode=None,
        )
        await state.set_state(PolicyStates.waiting_policy)
        await state.set_data({"community_id":community["vk_id"],"topic_id":topic_key(callback.message),"prompt_id":prompt.message_id})
    else:
        await callback.answer("Неизвестное действие.",show_alert=True)


@router.message(PolicyStates.waiting_policy,Command("cancel"),IsAdmin())
async def cancel_policy(message: Message,state: FSMContext):
    await state.clear()
    await context_reply(message,"Настройки не изменены.")


@router.message(PolicyStates.waiting_policy,lambda m:not (m.text or "").startswith("/"),IsAdmin())
async def save_policy_reply(message: Message,db: Database,config: Config,state: FSMContext):
    info=await state.get_data()
    community=await _community_from_message(message,db,config,info.get("community_id"))
    if not community or topic_key(message)!=info.get("topic_id") or getattr(message.reply_to_message,"message_id",None)!=info.get("prompt_id"):
        return
    if await _save_policy(message,db,config,community,message.text or ""):
        await state.clear()
