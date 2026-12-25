"""Admin-only commands: monitoring status, publication queue, mute controls, help."""
import json
import logging
from datetime import datetime, timedelta
from html import escape

from aiogram import Router
from aiogram.filters import Command
from aiogram.types import InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import CancelSchedCallback
from config import Config
from general_context import context_reply, is_general_message, topic_key, configured_community
from database import Database
from filters import IsAdmin
from runtime_status import get_status

logger = logging.getLogger(__name__)
router = Router()


def _format_timestamp(value, config: Config) -> str:
    if value is None:
        return "—"
    if isinstance(value, datetime):
        return value.astimezone(config.tz).strftime("%d.%m %H:%M")
    try:
        return datetime.fromtimestamp(float(value), config.tz).strftime("%d.%m %H:%M")
    except (TypeError, ValueError, OSError, OverflowError):
        return "—"


def _status_lane(runtime: dict, prefix: str, config: Config) -> str:
    last_ok = runtime.get(f"{prefix}_ok_at")
    last_error = runtime.get(f"{prefix}_error_at")
    try:
        state = "🔴" if last_error and (not last_ok or last_error > last_ok) else "🟢" if last_ok else "⚪️"
        stale_after = {
            "long_poll": 180,
            "suggested": max(config.POLL_INTERVAL * 2, 300),
            "published": max(config.PUBLISHED_SAFETY_POLL_INTERVAL * 2, 300),
        }
        if state == "🟢" and datetime.now(config.tz).timestamp() - float(last_ok) > stale_after[prefix]:
            state = "🟡"
    except (TypeError, ValueError, AttributeError):
        state = "⚪️"
    return (
        f"{state} успешно: {_format_timestamp(last_ok, config)}; "
        f"ошибка: {_format_timestamp(last_error, config)}"
    )


_STATUS_LABELS = {
    "pending": "ожидает",
    "processing": "обрабатывается",
    "sending": "отправляется",
    "sent": "отправлено",
    "failed": "ошибка",
    "uncertain": "неясный результат",
    "cancelled": "отменено",
    "bootstrap_review": "сверка старых VK",
    "bootstrap_deferred": "сверка отложена",
    "bootstrap_skipped": "сверка пропущена",
}


def _format_counts(counts: dict) -> str:
    return ", ".join(
        f"{escape(_STATUS_LABELS.get(key, str(key)))}: {int(value)}"
        for key, value in counts.items()
    ) or "нет записей"


async def _reply_blocks(message: Message, blocks: list[str]):
    buf = ""
    for block in blocks:
        if buf and len(buf) + len(block) > 3500:
            await context_reply(message,buf, parse_mode="HTML")
            buf = ""
        buf += ("\n" if buf else "") + block
    if buf:
        await context_reply(message,buf, parse_mode="HTML")


@router.message(Command("status"), IsAdmin())
async def cmd_status(message: Message, db: Database, config: Config):
    if message.chat.id != config.GROUP_ID:
        return
    communities = await db.get_communities()
    if not communities:
        await context_reply(message,"Сообщества не настроены.")
        return

    tz = config.tz
    week_ago = int((datetime.now(tz) - timedelta(days=7)).timestamp())
    all_pending = await db.get_all_pending_with_community()
    stats = await db.get_delivery_stats()
    blocks = [
        "<b>Мониторинг сообществ</b>",
        f"Опрос VK: {'включён' if config.POLL_ENABLED else 'выключен'}; "
        "Long Poll работает независимо.",
        "Входящие: " + _format_counts(stats.get("inbound", {})),
        "Публикации: " + _format_counts(stats.get("scheduled", {})),
        "Продолжения: " + _format_counts(stats.get("continuations", {})),
    ]
    blocks.append(
        "⚠️ Ошибки или неясные результаты требуют проверки: /review" if any(
            stats.get(key, {}).get(status, 0)
            for key in ("inbound", "scheduled") for status in ("uncertain", "failed")
        ) else "Нет доставок для ручной проверки."
    )
    count_legacy=getattr(db,"count_legacy_review_deliveries",None)
    if callable(count_legacy):
        archive=await count_legacy()
        if isinstance(archive,dict) and sum(archive.values()):
            blocks.append(f"📁 В архиве миграции: {archive.get('inbound',0)} входящих и {archive.get('scheduled',0)} публикаций (не требуют повторной отправки).")
    if getattr(config,"BOOTSTRAP_FROM","") or any(
        key.startswith("bootstrap_") for key in stats.get("inbound",{})
    ):
        from .bootstrap import _msk
        boot=await db.get_bootstrap_status()
        if boot.get("enabled"):
            lanes=boot.get("lanes",[])
            done=sum(l.get("status")=="complete" for l in lanes)
            counts=boot.get("counts",{})
            blocks.append(
                f"🔎 История VK с {_msk(boot.get('cutoff_ts'))}: "
                f"проверено лент {done}/{len(lanes)}; ждут ручной сверки {counts.get('bootstrap_review',0)}, "
                f"отложено {counts.get('bootstrap_deferred',0)}, конфликтов {boot.get('conflicts',0)}. /bootstrap"
            )
    for c in communities:
        community_id = c["vk_id"]
        runtime = get_status(community_id)
        suggested_count = await db.get_pending_suggested_count(community_id)
        published_week = await db.get_published_count_since(community_id, week_ago)
        community_pending = [
            r for r in all_pending if r["community_id"] == community_id
        ]
        if community_pending:
            next_ts = min(r["schedule_time"] for r in community_pending)
            sched_str = f"{len(community_pending)} пост(ов), ближайший: {_format_timestamp(next_ts, config)}"
        else:
            sched_str = "нет"
        lp_state = escape(str(runtime.get("long_poll_state") or "нет данных")[:100])
        blocks.append(
            f"\n🔹 <b>{escape(c['name'])}</b>\n"
            f"Long Poll ({lp_state}): {_status_lane(runtime, 'long_poll', config)}\n"
            f"Предложка: {_status_lane(runtime, 'suggested', config)}\n"
            f"Сверка стены: {_status_lane(runtime, 'published', config)}\n"
            f"Последний VK ID: {c.get('last_post_id', 0)}; предложек ожидает: {suggested_count}\n"
            f"Запланировано: {sched_str}; опубликовано за 7 дней: {published_week}"
        )
    await _reply_blocks(message, blocks)


@router.message(Command("queue"), IsAdmin())
async def cmd_queue(message: Message, db: Database, config: Config):
    if message.chat.id != config.GROUP_ID:
        return
    records = await db.get_all_pending_with_community()
    if not records:
        await context_reply(message,"📅 Запланированных публикаций нет.")
        return
    tz = config.tz
    page_size = 15
    for start in range(0, len(records), page_size):
        builder = InlineKeyboardBuilder()
        page = start // page_size + 1
        total = (len(records) + page_size - 1) // page_size
        lines = [f"📅 <b>Запланированные публикации</b> ({page}/{total}, всего {len(records)})\n"]
        for r in records[start:start + page_size]:
            t = datetime.fromtimestamp(r["schedule_time"], tz).strftime("%d.%m %H:%M")
            try:
                text = json.loads(r["content_json"]).get("text", "").strip()
            except (json.JSONDecodeError, TypeError, AttributeError):
                text = ""
            preview = escape(text[:50] + ("…" if len(text) > 50 else ""))
            community = escape(r["community_name"])
            lines.append(f"• <b>{community}</b> — {t}")
            if preview:
                lines.append(f"  {preview}")
            builder.row(
                InlineKeyboardButton(
                    text=f"❌ Отменить {t}",
                    callback_data=CancelSchedCallback(record_id=r["id"]).pack(),
                )
            )
        await context_reply(message,
            "\n".join(lines), parse_mode="HTML", reply_markup=builder.as_markup(),
        )


@router.message(Command("review"), IsAdmin())
async def cmd_review(message: Message, db: Database, config: Config):
    if message.chat.id != config.GROUP_ID:
        return
    args = (message.text or "").split()[1:]
    await show_review(message,db,config,args)


async def show_review(message,db,config,args=()):
    """Render first or selected review page without requiring command text."""
    categories = ["inbound", "scheduled"]
    if args and args[0]=="bootstrap":
        try:
            page=int(args[1])-1 if len(args)>1 else 0
            if page<0 or len(args)>2:
                raise ValueError
        except ValueError:
            await context_reply(message,"Использование: /review bootstrap [страница]")
            return
        from .bootstrap import send_bootstrap_list
        await send_bootstrap_list(message,db,config,"review",page)
        return
    if args and args[0] not in categories:
        await context_reply(message,"Использование: /review [inbound|scheduled|bootstrap] [страница]")
        return
    try:
        page = int(args[1]) if len(args) > 1 else 1
        if page < 1 or len(args) > 2:
            raise ValueError
    except ValueError:
        await context_reply(message,"Номер страницы должен быть целым положительным числом.")
        return
    categories = [args[0]] if args else categories
    page_size = 20
    lines = ["<b>⚠️ Доставки, которые нужно проверить вручную</b>"]
    for category in categories:
        rows = await db.get_review_deliveries(
            category, limit=page_size + 1, offset=(page - 1) * page_size,
        )
        label = "Входящие в топик" if category == "inbound" else "Публикации в канал"
        lines.append(f"\n<b>{label}</b> • страница {page}" if rows else f"\n<b>{label}:</b> записей на этой странице нет.")
        for r in rows[:page_size]:
            status = escape(str(r.get("status", "неизвестно")))
            if category == "inbound":
                details = f"VK #{r.get('vk_post_id')} · топик #{r.get('tg_topic_id')}"
            else:
                details = f"канал {r.get('channel_id')} · {_format_timestamp(r.get('schedule_time'), config)}"
            lines.append(f"• <code>{category} {r['id']}</code> — {status}, {escape(details)}")
            ids_key = "tg_message_ids" if category == "inbound" else "channel_message_ids"
            try:
                known = json.loads(r.get(ids_key) or "[]")
                known = [str(x) for x in known if isinstance(x, int) and x > 0]
            except (TypeError, ValueError):
                known = []
            if known:
                lines.append("  Уже известные Telegram ID: " + ", ".join(known[:20]))
        if len(rows) > page_size:
            lines.append(f"Следующая страница: /review {category} {page + 1}")
    count_legacy=getattr(db,"count_legacy_review_deliveries",None)
    if callable(count_legacy):
        archive=await count_legacy()
        if isinstance(archive,dict) and sum(archive.values()):
            lines.append(f"\n📁 Архив миграции: {archive.get('inbound',0)} входящих, {archive.get('scheduled',0)} публикаций. Старая история сохранена, повторная отправка заблокирована.")
    lines.append(
        "\nСначала откройте нужный топик/канал и проверьте наличие объявления. "
        "Затем: <code>/resolve inbound 123 sent 456,457</code> (все Telegram ID) "
        "или <code>/resolve scheduled 123 retry CONFIRM</code> (только если уверены, что ничего не отправлено). "
        "Для отмены запланированной записи: <code>/resolve scheduled 123 cancel</code>. "
        "Сверка исторических VK-постов отдельно: /bootstrap."
    )
    await _reply_blocks(message, lines)


@router.message(Command("resolve"), IsAdmin())
async def cmd_resolve(message: Message, db: Database, config: Config):
    if message.chat.id != config.GROUP_ID:
        return
    args = (message.text or "").split()[1:]
    usage = (
        "Использование: /resolve inbound|scheduled ID sent ID[,ID...]\n"
        "или /resolve inbound|scheduled ID retry CONFIRM (только после проверки, "
        "что объявление отсутствует в Telegram)\n"
        "или /resolve scheduled ID cancel."
    )
    try:
        category, raw_id, action = args[:3]
        record_id = int(raw_id)
        if category not in ("inbound", "scheduled") or record_id <= 0:
            raise ValueError
        msg_ids = None
        if action == "sent":
            if len(args) != 4:
                raise ValueError
            msg_ids = [int(raw) for raw in args[3].split(",")]
            if len(msg_ids) > 50 or any(v <= 0 for v in msg_ids) or len(set(msg_ids)) != len(msg_ids):
                raise ValueError
        elif action == "retry":
            if len(args) != 4 or args[3] != "CONFIRM":
                await context_reply(message,
                    "⚠️ Повтор при неясном результате может создать дубль. "
                    "Проверьте канал или топик вручную. Если объявления точно нет, "
                    f"введите /resolve {category} {record_id} retry CONFIRM.",
                    parse_mode=None,
                )
                return
        elif action == "cancel":
            if category != "scheduled" or len(args) != 3:
                raise ValueError
        else:
            raise ValueError
    except (ValueError, TypeError):
        await context_reply(message,usage, parse_mode=None)
        return
    if category == "inbound":
        success = await db.reconcile_post_delivery(record_id, action, msg_ids)
    else:
        success = await db.reconcile_scheduled_delivery(record_id, action, msg_ids, moderator_id=message.from_user.id)
    if not success:
        await context_reply(message,"Не удалось изменить запись: она уже обработана, не существует или статус изменился.")
        return
    await context_reply(message,"✅ Результат проверки сохранён." + (
        " Входящая доставка вернулась в очередь." if category == "inbound" and action == "retry" else ""
    ))
    if category == "scheduled" and action == "retry":
        # Explicit admin decision to retry; scheduler atomically claims the row.
        from scheduler import execute_scheduled_post
        await execute_scheduled_post(record_id)


@router.message(Command("mute"), IsAdmin())
async def cmd_mute(message: Message, db: Database, config: Config):
    await _set_mute(message, db, config, muted=True)


@router.message(Command("unmute"), IsAdmin())
async def cmd_unmute(message: Message, db: Database, config: Config):
    await _set_mute(message, db, config, muted=False)


async def _set_mute(message: Message, db: Database, config: Config, muted: bool):
    if message.chat.id!=config.GROUP_ID:
        return
    topic_id = message.message_thread_id
    action = "отключены" if muted else "включены"

    if topic_id not in (None,1):
        community = await db.get_community_by_topic_id(topic_id)
        if community:
            await db.set_notifications_muted(community["vk_id"], muted)
            await context_reply(message,
                f"{'🔕' if muted else '🔔'} Уведомления о публикации "
                f"<b>{action}</b> для «{escape(community['name'])}».",
                parse_mode="HTML",
            )
            return
        await context_reply(message,"❌ Этот топик не привязан к сообществу.")
        return

    # General chat — show current states
    communities = await db.get_communities()
    lines = ["ℹ️ Не в топике сообщества. Текущие настройки:\n"]
    for c in communities:
        state = "🔕 выкл" if c.get("notifications_muted") else "🔔 вкл"
        lines.append(f"• {escape(c['name'])}: уведомления {state}")
    await context_reply(message,"\n".join(lines))


@router.message(Command("help"), IsAdmin())
async def cmd_help(message: Message):
    await context_reply(message,
        "<b>Команды бота:</b>\n\n"
        "/status — состояние мониторинга\n"
        "/queue — очередь запланированных публикаций\n"
        "/calendar [1–7] — свободные слоты в топике\n"
        "/preview — предпросмотр (ответом на сообщение объявления)\n"
        "/review — доставки для ручной проверки\n"
        "/attention — сигналы для модерации · /lifecycle — изменения VK\n"
        "/reports — жалобы · /journal — решения · /reminders — напоминания\n"
        "/bootstrap — сверить исторические VK-объявления\n"
        "/resolve — зафиксировать проверенный результат доставки\n"
        "/autoqueue [ЧЧ:ММ [интервал]] — массовое планирование с подтверждением\n"
        "/moderation — списки модерации и выбор пачки объявлений\n"
        "/settings [08:00 23:00 60] — окно и интервал канала\n"
        "/mute — отключить уведомления о публикации (в топике)\n"
        "/unmute — включить уведомления о публикации (в топике)\n"
        "/cancel — отменить ввод времени или редактирование\n"
        "/panel — открыть или обновить панель в General\n"
        "/help — эта справка\n\n"
        "<b>Планирование поста:</b>\n"
        "«В очередь» подберёт ближайший свободный слот. «Сейчас» покажет план срочной вставки и сдвигов. "
        "«Выбрать время» — календарь; «Редактировать» — предпросмотр текста и возможных дублей.",
        parse_mode="HTML",
    )
