"""Conservative manual reconciliation of historical VK candidates.

The Bot API cannot search arbitrary historic forum messages. An operator must
check the exact topic and explicitly confirm each result. No automatic resend
or unchecked bulk action is exposed here.
"""
import json
import logging
import re
import secrets
import time
from datetime import datetime
from html import escape
from urllib.parse import parse_qs,urlsplit
from zoneinfo import ZoneInfo

from aiogram import Bot,Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State,StatesGroup
from aiogram.types import CallbackQuery,ForceReply,InlineKeyboardButton,Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import BootstrapCandidateCallback,BootstrapConfirmCallback,BootstrapListCallback
from config import Config
from database import Database
from filters import IsAdmin
from general_context import configured_community,context_reply,is_general_message,topic_key
from keyboards import get_schedule_keyboard,get_scheduled_badge
from tg_utils import safe_call

logger=logging.getLogger(__name__)
router=Router()
MSK=ZoneInfo("Europe/Moscow")
PAGE_SIZE=6
MAX_IDS=30
TTL=600
PREVIEW_TITLE="🔎 Сверка истории VK"
STATUS_MAP={
    "review":("bootstrap_review","Нужно сверить"),
    "deferred":("bootstrap_deferred","Отложены"),
    "skipped":("bootstrap_skipped","Пропущены"),
    "unlinked":("present_unlinked","Уже есть, без ID"),
}
_confirmations:dict[str,dict]={}


class BootstrapStates(StatesGroup):
    waiting_message_ids=State()


def _button(text,data):
    return InlineKeyboardButton(text=text,callback_data=data.pack())


def parse_message_ids(text:str, group_id:int, topic_id:int) -> list[int]:
    """Structurally validate positive message IDs or internal Telegram links.

    A plain ID or link without a thread is not evidence that the actual
    message exists. The moderator must still confirm the match manually.
    """
    group=str(group_id)
    if not group.startswith("-100") or not group[4:].isdigit() or topic_id<=1:
        raise ValueError("Некорректная рабочая группа или топик")
    pieces=[p for p in re.split(r"[,\s]+",text.strip()) if p]
    if not pieces or len(pieces)>MAX_IDS:
        raise ValueError(f"Укажите от 1 до {MAX_IDS} ID")
    ids=[]
    for token in pieces:
        if re.fullmatch(r"[0-9]+",token):
            raw=token
        else:
            parsed=urlsplit(token)
            if parsed.scheme!="https" or parsed.netloc!="t.me" or parsed.fragment:
                raise ValueError("Нужна внутренняя ссылка https://t.me/c/... или числовой ID")
            parts=parsed.path.strip("/").split("/")
            if len(parts) not in (3,4) or parts[0]!="c" or parts[1]!=group[4:]:
                raise ValueError("Ссылка относится к другой группе или имеет неверный вид")
            if len(parts)==4 and parts[2]!=str(topic_id):
                raise ValueError("Ссылка относится к другому топику")
            query=parse_qs(parsed.query,keep_blank_values=True)
            for key in ("thread","topic"):
                if key in query and query[key]!=[str(topic_id)]:
                    raise ValueError("Ссылка относится к другому топику")
            raw=parts[-1]
            if not re.fullmatch(r"[0-9]+",raw):
                raise ValueError("Неверный ID сообщения")
        value=int(raw)
        if not 0<value<=2_147_483_647 or value in ids:
            raise ValueError("ID сообщений должны быть положительными и разными")
        ids.append(value)
    return ids


def _msk(value):
    try:
        return datetime.fromtimestamp(int(value),MSK).strftime("%d.%m.%Y %H:%M МСК")
    except (ValueError,TypeError,OverflowError,OSError):
        return "дата не подтверждена"


def _vk_link(row):
    return f"https://vk.com/wall-{abs(int(row['community_id']))}_{int(row['vk_post_id'])}"


def _topic_link(config,row):
    group=str(config.GROUP_ID)
    topic=int(row["tg_topic_id"])
    return f"https://t.me/c/{group[4:]}/{topic}" if group.startswith("-100") and topic>1 else None


def _content(row):
    try:
        content=json.loads(row.get("content_json") or "{}")
        return content if isinstance(content,dict) else {}
    except (ValueError,TypeError):
        return {}


def _status(row):
    if row.get("delivery_status")=="sent" and row.get("bootstrap_resolution")=="present_unlinked":
        return "unlinked"
    return next((k for k,(v,_) in STATUS_MAP.items() if v==row.get("delivery_status")),None)


def _prune():
    now=time.time()
    for token in list(_confirmations):
        if _confirmations[token]["expires"]<=now:
            _confirmations.pop(token,None)


def _is_admin(user,config):
    return bool(user and user.id in config.ADMIN_IDS)


async def _scope(message,db,config):
    if not message or message.chat.id!=config.GROUP_ID:
        return None
    if is_general_message(message,config):
        return (None,None)
    topic=getattr(message,"message_thread_id",None)
    community=await db.get_community_by_topic_id(topic)
    if not configured_community(config,community):
        return None
    return (community["vk_id"],topic)


async def _candidate(message,db,config,post_id,allow_bound=False):
    scope=await _scope(message,db,config)
    if scope is None:
        return None,None
    row=await db.get_post_by_id(post_id)
    if not row or row.get("source_deleted"):
        return None,None
    community=await db.get_community(row["community_id"])
    if not configured_community(config,community):
        return None,None
    expected=community.get("published_topic_id" if row["post_type"]=="published" else "suggested_topic_id")
    if not expected or row.get("tg_topic_id")!=expected:
        return None,None
    if scope[1] is not None and (scope[0]!=row["community_id"] or scope[1]!=expected):
        return None,None
    if _status(row) is None:
        if not allow_bound or row.get("delivery_status")!="sent" or row.get("bootstrap_resolution") not in ("present","present_linked","present_manifest"):
            return None,None
    return row,community


def _detail_header(row,community,config):
    lane="стена" if row["post_type"]=="published" else "предложка"
    link=_topic_link(config,row)
    topic=f'<a href="{link}">Открыть нужный топик #{row["tg_topic_id"]}</a>' if link else f"Топик #{row['tg_topic_id']}"
    return [
        f"<b>{PREVIEW_TITLE} #{row['id']}</b>",
        f"Сообщество: {escape(community['name'])} · {lane}",
        f"Дата исходного поста: {_msk(row.get('source_date'))}",
        f'<a href="{_vk_link(row)}">Оригинал VK #{row["vk_post_id"]}</a> • {topic}',
    ]


async def send_bootstrap_list(message,db,config,status="review",page=0,edit=False):
    scope=await _scope(message,db,config)
    if scope is None:
        await context_reply(message,"Сверка доступна в General или соответствующем рабочем топике.")
        return
    if status not in STATUS_MAP:
        status="review"
    page=max(0,page)
    db_status,label=STATUS_MAP[status]
    rows=await db.get_bootstrap_candidates(
        community_id=scope[0],topic_id=scope[1],status=db_status,
        limit=PAGE_SIZE+1,offset=page*PAGE_SIZE,
    )
    kb=InlineKeyboardBuilder()
    for statuses in (("review","deferred"),("skipped","unlinked")):
        kb.row(*[_button(("• " if k==status else "")+STATUS_MAP[k][1],
                         BootstrapListCallback(status=k,page=0)) for k in statuses])
    lines=[
        f"<b>{PREVIEW_TITLE}</b> • {escape(label)}, стр. {page+1}",
        "Это список проверки, не публикации в топики. Для каждого объявления сначала "
        "откройте его целевой топик и найдите совпадение вручную.",
    ]
    boot=await db.get_bootstrap_status()
    if boot.get("enabled"):
        lanes=boot.get("lanes",[])
        done=sum(l.get("status")=="complete" for l in lanes)
        lines.append(f"Граница истории: {_msk(boot.get('cutoff_ts'))}; сканирование лент {done}/{len(lanes)}.")
    if not rows:
        lines.append("Нет объявлений на этой странице.")
    for row in rows[:PAGE_SIZE]:
        community=await db.get_community(row["community_id"])
        if not configured_community(config,community):
            continue
        lane="стена" if row["post_type"]=="published" else "предложка"
        text=" ".join(str(_content(row).get("text") or "").split())[:65] or "(без текста)"
        lines.append(f"#{row['id']} • {escape(community['name'][:70])} • {lane} • {_msk(row.get('source_date'))}\n{escape(text)}")
        kb.row(_button(f"🔎 Проверить #{row['id']}",BootstrapCandidateCallback(post_db_id=row["id"],action="open")))
    nav=[]
    if page:
        nav.append(_button("◀",BootstrapListCallback(status=status,page=page-1)))
    if len(rows)>PAGE_SIZE:
        nav.append(_button("▶",BootstrapListCallback(status=status,page=page+1)))
    if nav:
        kb.row(*nav)
    if edit:
        try:
            await message.edit_text("\n".join(lines),parse_mode="HTML",reply_markup=kb.as_markup(),
                                    disable_web_page_preview=True)
        except TelegramBadRequest as exc:
            if "message is not modified" not in str(exc).lower():
                raise
    else:
        await context_reply(message,"\n".join(lines),parse_mode="HTML",reply_markup=kb.as_markup(),
                            disable_web_page_preview=True)


async def _show_detail(message,row,community,config):
    content=_content(row)
    status=_status(row)
    lines=_detail_header(row,community,config)
    lines.append("⚠️ Это справочная карточка для сверки, не повторная публикация.")
    text=str(content.get("text") or "").strip()
    if text:
        lines.append("<b>Текст VK:</b>\n"+escape(text[:2200])+("…" if len(text)>2200 else ""))
    else:
        lines.append("Текст отсутствует.")
    lines.append(
        f"Вложения: фото {len(content.get('photos') or [])}, видео {len(content.get('videos') or [])}, "
        f"ссылки {len(content.get('links') or [])}, документы {len(content.get('docs') or [])}."
    )
    lines.append("Проверяется только наличие в указанном рабочем топике, не факт публикации в Telegram-канале.")
    kb=InlineKeyboardBuilder()
    pid=row["id"]
    if status in ("review","unlinked"):
        kb.row(_button("✅ Есть — привязать сообщение",BootstrapCandidateCallback(post_db_id=pid,action="present")))
    if status=="review":
        kb.row(_button("✅ Есть, ID неизвестен",BootstrapCandidateCallback(post_db_id=pid,action="present_unlinked")))
        if row.get("source_date") is not None and row.get("bootstrap_resolution")!="before_cutoff":
            kb.row(_button("📤 Проверил: нет в топике",BootstrapCandidateCallback(post_db_id=pid,action="send")))
        else:
            lines.append("Дата VK не подтверждена: отправка до проверки даты недоступна.")
        kb.row(
            _button("⏳ Отложить",BootstrapCandidateCallback(post_db_id=pid,action="defer")),
            _button("⏭ Пропустить",BootstrapCandidateCallback(post_db_id=pid,action="skip")),
        )
    elif status in ("deferred","skipped"):
        if row.get("bootstrap_resolution")=="before_cutoff":
            lines.append("Объявление опубликовано до заданной даты; не будет отправлено.")
        else:
            kb.row(_button("↩️ Вернуть на сверку",BootstrapCandidateCallback(post_db_id=pid,action="restore")))
    kb.row(_button("📋 Список",BootstrapListCallback(status=status or "review",page=0)))
    await context_reply(message,"\n".join(lines),parse_mode="HTML",reply_markup=kb.as_markup(),
                        disable_web_page_preview=True)


async def _confirm_card(message,row,community,config,user_id,action,msg_ids=None):
    status=_status(row)
    allowed={
        "review":{"present","present_unlinked","send","defer","skip"},
        "unlinked":{"present"},
        "deferred":{"restore"},
        "skipped":{"restore"},
    }
    if row.get("bootstrap_resolution")=="before_cutoff" or (action=="send" and row.get("source_date") is None):
        await context_reply(message,"Отправка недоступна: дата VK не подтверждена или раньше заданной даты.")
        return
    if action not in allowed.get(status,set()):
        await context_reply(message,"Статус уже изменился. Откройте свежий список /bootstrap.")
        return
    _prune()
    if len(_confirmations)>=256:
        await context_reply(message,"Слишком много открытых подтверждений. Повторите позже.")
        return
    token=secrets.token_hex(8)
    _confirmations[token]={"post_id":row["id"],"user_id":user_id,"group_id":config.GROUP_ID,
                           "topic_key":topic_key(message),"action":action,"ids":msg_ids,
                           "expires":time.time()+TTL,
                           "expected":{key:row.get(key) for key in ("delivery_status","bootstrap_resolution","bootstrap_resolved_at","source_date","tg_topic_id","content_json")}}
    lines=_detail_header(row,community,config)
    if action=="present":
        lines.append("Подтвердите: найденное объявление точно совпадает с VK записью в указанном топике.")
        lines.append("ID: <code>"+",".join(str(v) for v in msg_ids or [])+"</code>. Первый ID — основное сообщение с кнопками.")
        lines.append("Для ссылок проверена группа и явно указанный топик; числовой ID сам по себе не подтверждает совпадение. Бот не может самостоятельно читать старую историю Telegram и не отправит это объявление повторно.")
    elif action=="present_unlinked":
        lines.append("Подтвердите, что объявление уже видно в нужном топике. ID неизвестен: бот не отправит его повторно и не будет придумывать ссылку.")
    elif action=="send":
        lines.append("⚠️ Подтвердите, что вы вручную проверили именно этот топик и объявления там нет. После подтверждения бот поставит его в обычную очередь доставки. Если совпадение уже есть, возникнет дубль.")
    elif action=="skip":
        lines.append("Пропустить объявление без отправки? Оно останется в списке пропущенных, можно вернуть на сверку.")
    elif action=="defer":
        lines.append("Отложить на час? Автоматической отправки не будет; запись доступна в списке отложенных.")
    elif action=="restore":
        lines.append("Вернуть на ручную сверку? Отправка не начнётся до отдельного подтверждения.")
    kb=InlineKeyboardBuilder()
    kb.row(
        _button("✅ Подтвердить",BootstrapConfirmCallback(token=token,action="apply")),
        _button("❌ Отмена",BootstrapConfirmCallback(token=token,action="cancel")),
    )
    await context_reply(message,"\n".join(lines),parse_mode="HTML",reply_markup=kb.as_markup(),
                        disable_web_page_preview=True)


@router.callback_query(BootstrapListCallback.filter())
async def bootstrap_list(callback: CallbackQuery,callback_data: BootstrapListCallback,db: Database,config: Config):
    if not _is_admin(callback.from_user,config) or await _scope(callback.message,db,config) is None:
        await callback.answer("⛔️ Недоступно.",show_alert=True)
        return
    await callback.answer()
    await send_bootstrap_list(callback.message,db,config,callback_data.status,callback_data.page,edit=True)


@router.callback_query(BootstrapCandidateCallback.filter())
async def bootstrap_candidate(callback: CallbackQuery,callback_data: BootstrapCandidateCallback,
                              db: Database,config: Config,state: FSMContext):
    if not _is_admin(callback.from_user,config):
        await callback.answer("⛔️ Нет доступа.",show_alert=True)
        return
    row,community=await _candidate(callback.message,db,config,callback_data.post_db_id)
    if not row:
        await callback.answer("Запись недоступна или уже обработана.",show_alert=True)
        return
    action=callback_data.action
    if action=="open":
        await callback.answer()
        await _show_detail(callback.message,row,community,config)
        return
    if action=="present":
        if _status(row) not in ("review","unlinked"):
            await callback.answer("Сначала верните запись на сверку.",show_alert=True)
            return
        await callback.answer()
        prompt=await context_reply(callback.message,
            f"Ответьте на это сообщение ссылкой Telegram или числовым ID из топика #{row['tg_topic_id']}. "
            "Если объявление состоит из альбома/нескольких сообщений, первым укажите ID сообщения с клавиатурой, затем остальные известные ID через запятую. "
            f"Или откройте нужный топик и ответьте на найденное сообщение командой /bootstrap present {row['id']}.\n/cancel — отмена.",
            parse_mode=None,reply_markup=ForceReply(selective=True),
        )
        await state.set_state(BootstrapStates.waiting_message_ids)
        await state.set_data({"post_id":row["id"],"topic_key":topic_key(callback.message),"prompt_id":prompt.message_id})
        return
    if action not in ("present_unlinked","send","skip","defer","restore"):
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    await state.clear()
    await callback.answer()
    await _confirm_card(callback.message,row,community,config,callback.from_user.id,action)


@router.message(BootstrapStates.waiting_message_ids,Command("cancel"),IsAdmin())
async def cancel_bootstrap_input(message: Message,state: FSMContext,config: Config):
    if message.chat.id!=config.GROUP_ID:
        return
    await state.clear()
    await context_reply(message,"Отменено; историческое объявление не отправлено.")


@router.message(BootstrapStates.waiting_message_ids,lambda m:not (m.text or "").startswith("/"),IsAdmin())
async def capture_bootstrap_link(message: Message,state: FSMContext,db: Database,config: Config):
    data=await state.get_data()
    if (message.chat.id!=config.GROUP_ID or topic_key(message)!=data.get("topic_key")
        or getattr(message.reply_to_message,"message_id",None)!=data.get("prompt_id")):
        return
    row,community=await _candidate(message,db,config,data.get("post_id"))
    if not row:
        await state.clear()
        await context_reply(message,"Запись уже обработана или недоступна.")
        return
    try:
        ids=parse_message_ids(message.text or "",config.GROUP_ID,row["tg_topic_id"])
    except ValueError as exc:
        await context_reply(message,"⚠️ "+str(exc)+". Попробуйте ещё раз.",parse_mode=None)
        return
    await state.clear()
    await _confirm_card(message,row,community,config,message.from_user.id,"present",ids)


@router.callback_query(BootstrapConfirmCallback.filter())
async def bootstrap_confirm(callback: CallbackQuery,callback_data: BootstrapConfirmCallback,
                            db: Database,config: Config):
    if not _is_admin(callback.from_user,config) or not callback.message or callback.message.chat.id!=config.GROUP_ID:
        await callback.answer("⛔️ Нет доступа.",show_alert=True)
        return
    _prune()
    item=_confirmations.get(callback_data.token)
    if not item:
        await callback.answer("Подтверждение истекло. Откройте /bootstrap заново.",show_alert=True)
        return
    if item["user_id"]!=callback.from_user.id or item["group_id"]!=callback.message.chat.id or item["topic_key"]!=topic_key(callback.message):
        await callback.answer("Подтверждение принадлежит другому администратору/топику.",show_alert=True)
        return
    if callback_data.action not in ("apply","cancel"):
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    _confirmations.pop(callback_data.token,None)
    if callback_data.action=="cancel":
        await callback.answer("Отменено; ничего не отправлено.")
        await safe_call(callback.message.edit_reply_markup(reply_markup=None),logger,"Remove bootstrap confirm buttons")
        return
    row,_=await _candidate(callback.message,db,config,item["post_id"])
    if not row or any(row.get(key)!=value for key,value in item["expected"].items()):
        await callback.answer("Запись изменилась. Откройте свежий список.",show_alert=True)
        return
    action=item["action"]
    result=await db.resolve_bootstrap_candidate(
        row["id"],action,callback.from_user.id,msg_ids=item["ids"],
        defer_until=int(time.time()+3600) if action=="defer" else None,
        expected_snapshot={key:item["expected"][key] for key in ("delivery_status","bootstrap_resolution","bootstrap_resolved_at","source_date","content_json")},
    )
    if not result:
        await callback.answer("Состояние изменилось. Ничего не отправлено повторно.",show_alert=True)
        return
    await callback.answer("Решение сохранено.")
    await safe_call(callback.message.edit_reply_markup(reply_markup=None),logger,"Remove bootstrap applied buttons")
    messages={
        "present":f"✅ Объявление привязано. Повторной доставки не будет. Для новых кнопок ответьте на привязанное основное сообщение в его топике: /bootstrap rebind {row['id']}.",
        "present_unlinked":"✅ Отмечено: уже есть без ID. Повторной доставки не будет; ID можно добавить позже через список «Уже есть, без ID».",
        "send":"✅ Проверенное отсутствующее объявление поставлено в очередь доставки в его топик.",
        "skip":"✅ Пропущено без отправки.",
        "defer":"⏳ Отложено; автоматической отправки не будет.",
        "restore":"✅ Возвращено на ручную сверку. Отправки нет.",
    }
    await context_reply(callback.message,messages[action],parse_mode=None)


def _real_reply_in_topic(message,row,config):
    reply=getattr(message,"reply_to_message",None)
    if (not reply or message.chat.id!=config.GROUP_ID or
        getattr(message,"message_thread_id",None)!=row["tg_topic_id"] or
        getattr(reply.chat,"id",None)!=config.GROUP_ID):
        return None
    reply_topic=getattr(reply,"message_thread_id",None)
    if reply_topic is not None and reply_topic!=row["tg_topic_id"]:
        return None
    if str(getattr(reply,"text",None) or getattr(reply,"caption",None) or "").startswith(PREVIEW_TITLE):
        return None
    return reply


@router.message(Command("bootstrap"),IsAdmin())
async def bootstrap_command(message: Message,db: Database,config: Config,state: FSMContext,bot: Bot):
    if not _is_admin(message.from_user,config) or await _scope(message,db,config) is None:
        return
    args=(message.text or "").split()[1:]
    if args and args[0] in ("present","rebind"):
        try:
            if len(args)!=2:
                raise ValueError
            post_id=int(args[1])
            if post_id<=0:
                raise ValueError
        except ValueError:
            await context_reply(message,"Используйте /bootstrap present ID или /bootstrap rebind ID ответом на сообщение.")
            return
        row,community=await _candidate(message,db,config,post_id,allow_bound=args[0]=="rebind")
        reply=_real_reply_in_topic(message,row,config) if row else None
        if not reply:
            await context_reply(message,"Ответьте на найденное исходное сообщение именно в целевом рабочем топике; кандидат должен быть доступен.")
            return
        if args[0]=="present":
            if _status(row) not in ("review","unlinked"):
                await context_reply(message,"Сначала верните запись на ручную сверку.")
                return
            await state.clear()
            await _confirm_card(message,row,community,config,message.from_user.id,"present",[reply.message_id])
            return
        if (row.get("delivery_status")!="sent" or row.get("tg_message_id")!=reply.message_id
            or not reply.from_user or reply.from_user.id!=bot.id):
            await context_reply(message,"Обновить кнопки можно только на уже привязанном основном сообщении, отправленном этим ботом.")
            return
        pending=await db.get_pending_scheduled_for_post(row["id"])
        if pending:
            record=pending[0]
            markup=get_scheduled_badge(row["id"],record["schedule_time"],config.TIMEZONE,record_id=record["id"])
        else:
            markup=get_schedule_keyboard(row["id"])
        try:
            await bot.edit_message_reply_markup(chat_id=config.GROUP_ID,message_id=reply.message_id,reply_markup=markup)
        except TelegramBadRequest:
            await context_reply(message,"Не удалось обновить старые кнопки. Используйте /preview ответом на привязанное сообщение.")
            return
        await context_reply(message,"✅ Кнопки привязаны к новому ID. Объявление не отправлено повторно.")
        return
    status=args[0] if args else "review"
    try:
        page=int(args[1])-1 if len(args)>1 else 0
        if status not in STATUS_MAP or page<0 or len(args)>2:
            raise ValueError
    except ValueError:
        await context_reply(message,"/bootstrap [review|deferred|skipped|unlinked] [страница] — сверка истории.")
        return
    await send_bootstrap_list(message,db,config,status,page)
