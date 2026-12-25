"""One durable control panel in the group's existing General topic.

The DB claim is saved before the non-idempotent Telegram send. Unknown send
results stay uncertain across restart and never silently create a second panel.
"""
import asyncio
import html
import logging

from aiogram.exceptions import TelegramBadRequest
from aiogram.types import InlineKeyboardButton
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import PanelActionCallback
from ux_utils import format_policy

logger=logging.getLogger(__name__)
PANEL_TITLE="🛠 Панель модерации"
_locks:dict[int,asyncio.Lock]={}


def _button(text,action):
    return InlineKeyboardButton(text=text,callback_data=PanelActionCallback(action=action).pack())


def panel_keyboard():
    kb=InlineKeyboardBuilder()
    kb.row(_button("📊 Статус","status"),_button("📋 Очередь","queue"))
    kb.row(_button("📅 Календарь","calendar"),_button("👥 Модерация","moderation"))
    kb.row(_button("⚙️ Настройки каналов","settings"),_button("⚠️ Проверить доставки","review"))
    kb.row(_button("🔎 Сверка истории VK","bootstrap"))
    kb.row(_button("⚠️ Требуют внимания","attention"),_button("🔄 Изменения источника","lifecycle"))
    kb.row(_button("🚩 Жалобы","reports"),_button("📒 Журнал","journal"))
    kb.row(_button("🔔 Напоминания","reminders"))
    kb.row(_button("❓ Команды","help"),_button("🔄 Обновить панель","refresh"))
    return kb.as_markup()


def panel_text(config):
    policy={
        "start_min":getattr(config,"PUBLISH_START_MIN",480),
        "end_min":getattr(config,"PUBLISH_END_MIN",1380),
        "interval_min":getattr(config,"PUBLISH_INTERVAL_MIN",60),
    }
    text=[
        f"<b>{PANEL_TITLE}</b>",
        "Управление публикациями из General. Тема сообщества выбирается кнопками; "
        "очередь, календарь и модерация доступны прямо здесь.",
        "",
        "<b>Настройки бота</b>",
        f"Часовой пояс: {html.escape(config.TIMEZONE)}",
        f"Окно по умолчанию: {format_policy(policy)} (можно изменить по каналу)",
        f"Сообществ: {len(getattr(config,'COMMUNITIES',[]) or [])}",
        f"Опрос VK: {'включён' if config.POLL_ENABLED else 'выключен'} · {config.POLL_INTERVAL} сек.",
        f"Сверка стены: {config.PUBLISHED_SAFETY_POLL_INTERVAL} сек.",
        f"Попыток доставки: {getattr(config,'DELIVERY_MAX_ATTEMPTS',5)}",
    ]
    if hasattr(config,"DAILY_REPORT_ENABLED"):
        text.append(
            f"Ежедневный отчёт: {'включён' if config.DAILY_REPORT_ENABLED else 'выключен'}"
            + (f" · {html.escape(str(getattr(config,'DAILY_REPORT_TIME','')))}" if config.DAILY_REPORT_ENABLED else "")
        )
    text.extend([
        "",
        "<b>Команды</b>",
        "/status — состояние VK, доставки и очереди",
        "/queue — все запланированные публикации",
        "/calendar — занятые и свободные слоты",
        "/moderation — объявления и пакетный выбор",
        "/settings — окно и интервал канала",
        "/review — доставки для ручной проверки",
        "/attention — объявления с сигналами для проверки",
        "/lifecycle — изменения и недоступность источников",
        "/reports — жалобы подписчиков · /journal — решения модераторов",
        "/reminders — настройки напоминаний",
        "/bootstrap — сверка исторических VK-объявлений без повторной отправки",
        "/resolve — подтвердить результат проверки",
        "/autoqueue — предпросмотр массового планирования",
        "/preview — предпросмотр ответом на объявление (или из модерации)",
        "/panel — обновить панель General",
        "/help — справка · /cancel — отменить ввод",
        "",
        "⚡ Срочная публикация и массовые изменения требуют подтверждения плана.",
    ])
    return "\n".join(text)


def is_actual_panel_message(message,bot):
    """Only allow manual adoption of an actual message from this bot's panel."""
    if not message or not getattr(message,"from_user",None):
        return False
    if message.from_user.id!=bot.id or not (message.text or "").startswith(PANEL_TITLE):
        return False
    markup=getattr(message,"reply_markup",None)
    expected=PanelActionCallback(action="refresh").pack()
    return bool(markup and any(
        button.callback_data==expected
        for row in markup.inline_keyboard for button in row
    ))


async def _pin(bot,group_id,message_id):
    try:
        await bot.pin_chat_message(chat_id=group_id,message_id=message_id,disable_notification=True)
    except Exception:
        # A pin failure is not a reason to create a second panel.
        logger.warning("General panel %s could not be pinned",message_id)
        return False
    return True


async def refresh_general_panel(bot,db,config):
    """Create once, edit/re-pin known message, or await explicit recovery."""
    group_id=config.GROUP_ID
    lock=_locks.setdefault(group_id,asyncio.Lock())
    async with lock:
        state=await db.get_general_panel_state(group_id)
        text,markup=panel_text(config),panel_keyboard()
        if state and state.get("status")=="ready":
            message_id=state.get("message_id")
            if not message_id:
                await db.mark_general_panel_uncertain(group_id)
                return "uncertain"
            try:
                await bot.edit_message_text(
                    chat_id=group_id,message_id=message_id,text=text,
                    parse_mode="HTML",reply_markup=markup,disable_web_page_preview=True,
                )
            except TelegramBadRequest as exc:
                err=str(exc).lower()
                if "message is not modified" in err:
                    return "ready" if await _pin(bot,group_id,message_id) else "pin_failed"
                if "message to edit not found" in err or "message_id_invalid" in err:
                    if not await db.mark_general_panel_missing(group_id,message_id):
                        return "busy"
                    # The old panel was explicitly missing. A durable new claim
                    # below arbitrates competing recoveries.
                else:
                    logger.warning("General panel edit failed; retained stored message ID")
                    return "error"
            except Exception:
                logger.warning("General panel edit failed; retained stored message ID")
                return "error"
            else:
                return "ready" if await _pin(bot,group_id,message_id) else "pin_failed"
        elif state and state.get("status") in ("sending","uncertain"):
            return "uncertain" if state["status"]=="uncertain" else "busy"

        if not await db.claim_general_panel(group_id):
            return "busy"
        try:
            # General already exists. Do not send a thread ID or create a topic.
            sent=await bot.send_message(
                chat_id=group_id,text=text,parse_mode="HTML",reply_markup=markup,
                disable_notification=True,disable_web_page_preview=True,
            )
        except Exception:
            logger.warning("General panel send result unknown; manual reconciliation required")
            await db.mark_general_panel_uncertain(group_id)
            return "uncertain"
        try:
            saved=await db.save_general_panel_message(group_id,sent.message_id)
            if saved is False:
                raise RuntimeError("Panel receipt claim changed")
        except Exception:
            # The Telegram send succeeded; never retry based on a DB write
            # failure. Re-read state in case commit succeeded before exception.
            try:
                current=await db.get_general_panel_state(group_id)
                if (current and current.get("status")=="ready"
                    and current.get("message_id")==sent.message_id):
                    return "ready" if await _pin(bot,group_id,sent.message_id) else "pin_failed"
                await db.mark_general_panel_uncertain(group_id)
            except Exception:
                logger.warning("Could not reconcile General panel receipt; retain durable sending claim")
            return "uncertain"
        return "ready" if await _pin(bot,group_id,sent.message_id) else "pin_failed"


async def general_panel_loop(bot,db,config):
    """Repair real deletion/unpin periodically; never publish another uncertain panel."""
    while True:
        await asyncio.sleep(300)
        try:
            await refresh_general_panel(bot,db,config)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.warning("General panel refresh failed; will check again")
