"""Private moderator review queues. No public mutations except confirmed lifecycle actions."""
import json
import logging
from datetime import datetime
from html import escape

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import ModerationCallback, PreviewCallback, ReviewHubCallback, DelChannelCallback
from config import Config
from database import Database
from filters import IsAdmin
from general_context import context_reply, is_general_message, configured_community

router = Router()
logger = logging.getLogger(__name__)
PAGE = 6
SECTIONS = {
    "lifecycle": "🔄 Изменения источника",
    "life_uncertain": "⚠️ Неясный результат действия",
    "attention": "⚠️ Требуют внимания",
    "journal": "📒 Журнал модерации",
    "reports": "🚩 Жалобы подписчиков",
    "reports_done": "📒 Обработанные жалобы",
    "reminders": "🔔 Напоминания",
}
LIFE_KIND = {
    "deleted": "VK пометил запись удалённой", "source_deleted": "Запись удалена / недоступна",
    "edited": "Изменился текст записи VK", "source_unavailable": "Источник недоступен, причина неизвестна",
    "manual": "Ручной запрос удаления",
    "price_changed": "Изменилась цена", "text_changed": "Изменился текст",
    "changed": "Изменился источник", "source_changed": "Изменился источник",
}
ACTIONS = {"acknowledge": "Проверено, без изменений", "unavailable": "Отметить неактуальным (в канале, если безопасно)",
           "remove": "Удалить публикацию Telegram", "update": "Обновить публикацию Telegram"}


def button(label, section, action, record_id=0, page=0):
    return InlineKeyboardButton(text=label, callback_data=ReviewHubCallback(
        section=section, action=action, record_id=record_id, page=page).pack())


def _authorized(message, user, config):
    return bool(user and user.id in config.ADMIN_IDS and is_general_message(message, config))


def _fmt(ts, config):
    try:
        return datetime.fromtimestamp(int(ts), config.tz).strftime("%d.%m %H:%M")
    except (ValueError,TypeError,OverflowError):
        return "—"


def _obj(value):
    if isinstance(value, (dict,list)):
        return value
    try:
        return json.loads(value or "{}")
    except (ValueError,TypeError):
        return {}


def _excerpt(content):
    data = _obj(content)
    return str(data.get("text") or "") if isinstance(data,dict) else ""


def _short(text, limit=120):
    return text[:limit]+("…" if len(text)>limit else "")


def _ref(config,row):
    cid=row.get("community_id")
    vk=row.get("vk_post_id")
    out=[]
    if cid and vk:
        out.append(f'<a href="https://vk.com/wall-{abs(int(cid))}_{int(vk)}">VK #{int(vk)}</a>')
    tg=row.get("tg_message_id")
    if tg:
        group=str(config.GROUP_ID)
        if group.startswith("-100"):
            topic=row.get("tg_topic_id")
            path=f"{int(topic)}/{int(tg)}" if topic else str(int(tg))
            out.append(f'<a href="https://t.me/c/{group[4:]}/{path}">Модерация</a>')
    channel=row.get("channel_id")
    msg=row.get("channel_message_id")
    if channel and msg and str(channel).startswith("-100"):
        out.append(f'<a href="https://t.me/c/{str(channel)[4:]}/{int(msg)}">Канал</a>')
    return " · ".join(out)


async def _list(message,db,config,section,page=0):
    page=max(0,page)
    kb=InlineKeyboardBuilder()
    lines=[f"<b>{SECTIONS[section]}</b>"]
    if section=="reminders":
        p=await db.get_reminder_policy()
        enabled=bool(p["enabled"])
        lines += [
            f"Состояние: {'включены' if enabled else 'выключены'}",
            f"Ожидание модерации: {p['waiting_hours']} ч.",
            f"Проверка завтрашней очереди: {int(p['evening_hour']):02d}:00 ({escape(config.TIMEZONE)})",
            "Не больше одного сообщения каждого типа в день. Только General, без звука.",
        ]
        kb.row(button("Выключить" if enabled else "Включить",section,"toggle"))
        kb.row(*(button(f"{h} ч.",section,"waiting",h) for h in (1,2,4,8)))
        kb.row(*(button(f"{h}:00",section,"evening",h) for h in (18,19,20,21,22)))
    else:
        if section in ("lifecycle","life_uncertain"):
            rows=await db.get_lifecycle_alerts(status="open" if section=="lifecycle" else "uncertain",limit=PAGE+1,offset=page*PAGE)
            other="life_uncertain" if section=="lifecycle" else "lifecycle"
            kb.row(button("Неясные результаты" if other=="life_uncertain" else "Открытые сигналы",other,"list"))
        elif section=="attention":
            rows=await db.get_attention_posts(status="open",limit=PAGE+1,offset=page*PAGE)
        elif section=="journal":
            rows=await db.get_moderation_journal(limit=PAGE+1,offset=page*PAGE)
            if page==0 and hasattr(db,"get_moderation_stats"):
                counts=await db.get_moderation_stats()
                if counts:
                    labels={"moderate":"Решения","schedule":"Планирование","cancel":"Отмены","manual_sent":"Ручные публикации",
                            "attention_acknowledge":"Проверки внимания","lifecycle_claim":"Действия по источнику","lifecycle_resolved":"Завершённые действия"}
                    lines.append("<b>Сводка по журналу за всё время:</b>")
                    for event,count in counts.items():
                        if isinstance(count,dict):
                            lines.append(escape(event)+": "+escape(", ".join(f"{r}: {n}" for r,n in count.items())))
                        else:
                            lines.append(f"• {escape(labels.get(event,event))}: {int(count)}")
        elif section in ("reports","reports_done"):
            from public_subscriber import list_report_cases
            rows=await list_report_cases(db,status="open" if section=="reports" else "resolved",limit=PAGE+1,offset=page*PAGE)
            other="reports_done" if section=="reports" else "reports"
            kb.row(button("Обработанные" if other=="reports_done" else "Открытые",other,"list"))
        else:
            return
        if not rows:
            lines.append("Список пуст.")
        for row in rows[:PAGE]:
            rid=int(row.get("id") or row["post_id"])
            if section in ("lifecycle","life_uncertain"):
                label=LIFE_KIND.get(row.get("kind"),str(row.get("kind") or "Изменение"))
                summary=_short(_excerpt(row.get("new_content_json") or row.get("old_content_json")))
            elif section=="attention":
                label="Проверить объявление"
                summary=_short(_excerpt(row.get("content_json")))
            elif section=="journal":
                label=f"{row.get('event','—')} · админ #{row.get('moderator_id') or 'система'}"
                details=_obj(row.get("details"))
                transition=f"{row.get('old_status') or '—'} → {row.get('new_status') or '—'}"
                summary=transition+(" · "+_short(str(details["reason"])) if isinstance(details,dict) and details.get("reason") else "")
            else:
                label="Жалоба · проверка"
                summary=f"Сигналов: {row.get('reporter_count',row.get('count',1))}"
            lines.append(f"\n#{rid} · {escape(label)} · {_fmt(row.get('created_at'),config)}"+
                         (f"\n{escape(summary)}" if summary else "")+
                         (f"\n{_ref(config,row)}" if _ref(config,row) else ""))
            if section!="journal":
                kb.row(button(f"Открыть #{rid}",section,"open",rid,page))
            elif row.get("post_id"):
                kb.row(InlineKeyboardButton(text=f"История #{row['post_id']}",
                    callback_data=ModerationCallback(post_db_id=row["post_id"],action="history").pack()))
        nav=[]
        if page:
            nav.append(button("◀",section,"list",page=page-1))
        if len(rows)>PAGE:
            nav.append(button("▶",section,"list",page=page+1))
        if nav:
            kb.row(*nav)
    kb.row(button("🔄 Обновить",section,"list",page=page))
    await context_reply(message,"\n".join(lines),parse_mode="HTML",reply_markup=kb.as_markup(),
                        disable_web_page_preview=True)


async def show_section(message,db,config,section,page=0):
    if section in SECTIONS and is_general_message(message,config):
        await _list(message,db,config,section,page)


async def _detail(message,db,config,section,rid):
    kb=InlineKeyboardBuilder()
    if section in ("lifecycle","life_uncertain"):
        row=await db.get_lifecycle_alert(rid)
        expected="open" if section=="lifecycle" else "uncertain"
        if not row or row.get("status")!=expected:
            await context_reply(message,"Сигнал уже обработан или отсутствует.")
            return
        lines=[f"<b>{SECTIONS[section]} · #{rid}</b>",escape(LIFE_KIND.get(row.get("kind"),str(row.get("kind") or "Изменение"))),_ref(config,row),
               "Публичная запись не меняется автоматически."]
        # Show the changed portion even when it is below the first 900 chars.
        old_text=_excerpt(row.get("old_content_json"))
        new_text=_excerpt(row.get("new_content_json"))
        if old_text and new_text and old_text!=new_text:
            from quality_review import extract_explicit_rent
            left,right=extract_explicit_rent(old_text),extract_explicit_rent(new_text)
            if (left and right and left["currency"]==right["currency"] and
                left["unit"]==right["unit"] and left["amount"]!=right["amount"]):
                lines.append(f"<b>Цена:</b> {escape(left['display'])} → {escape(right['display'])}")
            common=0
            for a,b in zip(old_text,new_text):
                if a!=b:
                    break
                common+=1
            if common>=600:
                lines.append(f"<b>Фрагмент изменения (с позиции {common+1}):</b>\n"
                             f"Ранее: {escape(_short(old_text[max(0,common-80):],300))}\n"
                             f"Теперь: {escape(_short(new_text[max(0,common-80):],300))}")
        for key,label in (("old_content_json","Ранее"),("new_content_json","Теперь")):
            data=_obj(row.get(key))
            raw=_excerpt(data)
            lines.append(f"<b>{label} (без редактирования, до 900 символов):</b>\n"+
                         (escape(_short(raw,900)) if raw else "(текст недоступен)")+
                         (f"\nФото: {len(data.get('photos') or [])}" if isinstance(data,dict) else ""))
        if section=="life_uncertain":
            lines.append("Результат действия не подтверждён. Проверьте канал вручную; повторная отправка или удаление заблокированы.")
        else:
            for action,label in ACTIONS.items():
                if action=="update" and (row.get("kind")!="edited" or not row.get("new_content_json")):
                    continue
                kb.row(button(label,section,"ask_"+action,rid))
            if row.get("kind")=="edited" and row.get("lifecycle_layout")!="single_text":
                lines.append("Для альбомов и прежних публикаций обновление может потребовать отдельного ручного размещения.")
    elif section=="attention":
        row=await db.get_post_by_id(rid)
        if not row or row.get("attention_status")!="open":
            await context_reply(message,"Сигнал уже обработан или отсутствует.")
            return
        flags=_obj(row.get("attention_flags"))
        lines=[f"<b>{SECTIONS[section]} · #{rid}</b>",_ref(config,row),
               "Решение принимает модератор; автоматического отклонения нет.",
               escape(_short(_excerpt(row.get("content_json")),900)),
               "\n".join("• "+escape(_short(str(f),200)) for f in flags[:4]) if isinstance(flags,list) else escape(_short(str(flags),600))]
        kb.row(InlineKeyboardButton(text="👁 Сравнить / предпросмотр",
                    callback_data=PreviewCallback(post_db_id=rid).pack()))
        kb.row(InlineKeyboardButton(text="Открыть действия объявления",
                    callback_data=ModerationCallback(post_db_id=rid,action="open").pack()))
        kb.row(button("✓ Проверено, убрать из внимания",section,"ack",rid))
    elif section in ("reports","reports_done"):
        from public_subscriber import get_report_case
        row=await get_report_case(db,rid)
        expected="open" if section=="reports" else "resolved"
        if not row or row.get("status")!=expected:
            await context_reply(message,"Жалоба уже обработана или отсутствует.")
            return
        lines=[f"<b>{SECTIONS[section]} · #{rid}</b>",_ref(config,row),
               "Причины: "+escape(", ".join(f"{ {'outdated':'неактуально','suspicious':'подозрительное','other':'другое'}.get(k,k)}: {v}" for k,v in (row.get("reasons") or {}).items())),
               f"Сигналов: {row.get('reporter_count',row.get('count',1))}",
               "Публичная публикация не меняется автоматически. Проверьте факты."]
        kb.row(InlineKeyboardButton(text="📖 Описания и переписка подписчиков",callback_data=f"subdlg:list:{rid}:0"))
        if section=="reports_done":
            lines.append(f"Решение: { {'reviewed':'Проверено','dismissed':'Отклонено'}.get(row.get('resolution'),'—')} · админ #{row.get('moderator_id') or '—'} · {_fmt(row.get('resolved_at'),config)}")
        else:
            for action,label in (("reviewed","Проверено"),("dismissed","Отклонить жалобу")):
                kb.row(button(label,section,"ask_"+action,rid))
            if row.get("channel_message_id"):
                kb.row(InlineKeyboardButton(text="Запросить удаление публикации",
                    callback_data=DelChannelCallback(record_id=rid).pack()))
    else:
        return
    kb.row(button("◀ К списку",section,"list"))
    await context_reply(message,"\n".join(x for x in lines if x),parse_mode="HTML",
                        disable_web_page_preview=True,reply_markup=kb.as_markup())


@router.message(Command("attention","lifecycle","journal","reports","reminders"),IsAdmin())
async def review_command(message: Message,db: Database,config: Config):
    if not message.from_user or message.from_user.id not in config.ADMIN_IDS or message.chat.id!=config.GROUP_ID:
        return
    if not is_general_message(message,config):
        await context_reply(message,"Этот сводный список доступен в General рабочей группы через панель.")
        return
    section=(message.text or "").split()[0].split("@")[0][1:]
    await show_section(message,db,config,section)


@router.callback_query(ReviewHubCallback.filter())
async def review_action(callback: CallbackQuery,callback_data: ReviewHubCallback,db: Database,config: Config,bot: Bot):
    if not _authorized(callback.message,callback.from_user,config):
        await callback.answer("⛔ Только администраторы в General.",show_alert=True)
        return
    section,action,rid=callback_data.section,callback_data.action,callback_data.record_id
    if section not in SECTIONS:
        await callback.answer("Неизвестный раздел.",show_alert=True)
        return
    await callback.answer()
    m=callback.message
    try:
        if action=="list":
            await _list(m,db,config,section,callback_data.page)
        elif action=="open":
            await _detail(m,db,config,section,rid)
        elif section=="reminders" and action in ("toggle","waiting","evening"):
            p=await db.get_reminder_policy()
            if action=="toggle":
                p["enabled"]=not p["enabled"]
            elif action=="waiting" and rid in (1,2,4,8):
                p["waiting_hours"]=rid
            elif action=="evening" and rid in (18,19,20,21,22):
                p["evening_hour"]=rid
            else:
                return
            await db.set_reminder_policy(p["enabled"],p["waiting_hours"],p["evening_hour"])
            await _list(m,db,config,section)
        elif section=="attention" and action=="ack":
            ok=await db.resolve_attention(rid,callback.from_user.id,action="acknowledge")
            await context_reply(m,"Сигнал проверен; статус объявления не изменён." if ok else "Сигнал уже обработан.")
        elif action.startswith("ask_") and section in ("lifecycle","reports"):
            selected=action[4:]
            allowed=ACTIONS if section=="lifecycle" else {"reviewed":"Проверено","dismissed":"Отклонить жалобу"}
            if selected not in allowed:
                return
            kb=InlineKeyboardBuilder()
            kb.row(button("Да, подтвердить",section,"do_"+selected,rid),
                   button("Отмена",section,"open",rid))
            await context_reply(m,f"Подтвердите действие для #{rid}: {allowed[selected]}. "+
                                ("Метка появится на проверенной кнопке объявления, если это безопасно; иначе запись только во внутреннем журнале. Авторский текст не меняется." if section=="lifecycle" and selected=="unavailable" else "Действие может изменить публичную публикацию Telegram." if section=="lifecycle" and selected in ("remove","update") else "Изменение фиксируется в журнале."),
                                reply_markup=kb.as_markup())
        elif action.startswith("do_") and section in ("lifecycle","reports"):
            selected=action[3:]
            if section=="lifecycle" and selected in ACTIONS:
                from lifecycle import apply_lifecycle_action
                result=await apply_lifecycle_action(bot,db,config,rid,selected,callback.from_user.id,expected_status="open")
                status=result.get("status") if isinstance(result,dict) else None
                text=result.get("message") if isinstance(result,dict) else None
                if not text:
                    text="Действие обработано. Проверьте запись журнала и состояние публикации." if status=="resolved" else "Результат не подтверждён. Проверьте канал вручную; повтор не выполнялся."
                await context_reply(m,text,parse_mode=None)
            elif section=="reports" and selected in ("reviewed","dismissed"):
                from public_subscriber import resolve_report_case
                ok=await resolve_report_case(db,rid,selected,callback.from_user.id)
                await context_reply(m,"Жалоба обработана." if ok else "Жалоба уже обработана.")
    except ValueError as exc:
        await context_reply(m,"Действие недоступно: "+_short(str(exc),300),parse_mode=None)
    except Exception as exc:
        logger.warning("Moderator review action failed: %s",type(exc).__name__)
        await context_reply(m,"Не удалось проверить результат. Повторите просмотр списка, не повторяйте публичное действие вслепую.")
