"""Private-forum tools: ad preview, persistent text draft and calendar picker."""
import json
import logging
from datetime import datetime
from html import escape

from aiogram import Bot, Router
from aiogram.filters import Command
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.types import CallbackQuery, ForceReply, Message

from callbacks import (
    CalendarCallback,
    EditDraftCallback,
    PreviewCallback,
    ResetDraftCallback,
)
from config import Config
from general_context import context_reply, is_general_message, topic_key, configured_community, safe_callback_record_id
from database import Database
from filters import IsAdmin
from keyboards import get_calendar_keyboard, get_preview_keyboard
from post_sender import send_channel_preview, build_continuation_messages, _telegram_units
from quality_review import analyze_post_quality
from ux_utils import effective_post_content, channel_policy, format_policy, policy_free_slots

from .common import _require_admin, _bootstrap_action_allowed
from schedule_board import refresh_schedule_board
from tg_utils import safe_call

logger = logging.getLogger(__name__)
router = Router()


class DraftStates(StatesGroup):
    waiting_text = State()


async def _load_authorized_post(
    callback: CallbackQuery, db: Database, config: Config, post_id: int,
) -> dict | None:
    if not await _require_admin(callback, config):
        return None
    if not callback.message or callback.message.chat.id != config.GROUP_ID:
        await callback.answer("⛔️ Доступно только в рабочей группе.", show_alert=True)
        return None
    if not safe_callback_record_id(config,post_id):
        await callback.answer("Старая кнопка недействительна после восстановления базы. Используйте /bootstrap для сверки.",show_alert=True)
        return None
    if not await _bootstrap_action_allowed(db,post_id,callback):
        return None
    post = await db.get_post_by_id(post_id)
    if not post or post.get("source_deleted"):
        await callback.answer("❌ Пост удалён или больше не найден.", show_alert=True)
        return None
    if is_general_message(callback.message,config):
        original=await db.get_community(post["community_id"])
        if not configured_community(config,original):
            await callback.answer("❌ Пост относится к неподключённому сообществу.",show_alert=True)
            return None
        return post
    if post.get("tg_topic_id") != getattr(callback.message, "message_thread_id", None):
        community = await db.get_community_by_topic_id(callback.message.message_thread_id)
        original = await db.get_community(post["community_id"])
        if not community or not original or not community.get("channel_id") or community["channel_id"] != original.get("channel_id"):
            await callback.answer("❌ Пост относится к другому каналу.", show_alert=True)
            return None
    return post


def _post_link(config: Config, post: dict, label: str) -> str:
    """Link to the matching post in the same private Telegram group, if available."""
    group = str(config.GROUP_ID)
    message_id = post.get("tg_message_id")
    if group.startswith("-100") and group[4:].isdigit() and isinstance(message_id, int):
        topic = post.get("tg_topic_id")
        path = f"{topic}/{message_id}" if isinstance(topic,int) and topic and topic!=message_id else str(message_id)
        return f'<a href="https://t.me/c/{group[4:]}/{path}">{escape(label)}</a>'
    return escape(label)


def _format_publication_history(info: dict | None, config: Config) -> str:
    info=info or {}
    parts=[]
    if info.get("sent_count"):
        sent=f"Подтверждённых публикаций: {int(info['sent_count'])}"
        if info.get("last_sent_at"):
            try:
                sent+=" · последняя "+datetime.fromtimestamp(info["last_sent_at"],config.tz).strftime("%d.%m %H:%M")
            except (TypeError,ValueError,OSError,OverflowError):
                pass
        parts.append(sent)
    if info.get("pending_count") or info.get("queued_count"):
        queued=f"В очереди: {int(info.get('pending_count') or info.get('queued_count'))}"
        if info.get("next_pending_at"):
            try:
                queued+=" · ближайшая "+datetime.fromtimestamp(info["next_pending_at"],config.tz).strftime("%d.%m %H:%M")
            except (TypeError,ValueError,OSError,OverflowError):
                pass
        parts.append(queued)
    if info.get("uncertain_count"):
        parts.append(f"Неясный результат: {int(info['uncertain_count'])} (проверьте /review)")
    if info.get("in_progress_count"):
        parts.append(f"Отправляется: {int(info['in_progress_count'])}")
    if info.get("manual_marked"):
        parts.append("Есть ручная отметка размещения, без подтверждения отправки ботом")
    return "; ".join(parts)


def _quality_blocks(report: dict, post: dict, config: Config) -> list[str]:
    """Moderator-only evidence. Never pass any of these flags to the publisher."""
    blocks=[]
    if report.get("error"):
        blocks.append("⚠️ "+escape(str(report["error"])))
    history=_format_publication_history(report.get("prior_publication"),config)
    if history:
        blocks.append("⚠️ <b>История этого объявления:</b> "+escape(history))
    if report.get("current_price"):
        price=report["current_price"]
        blocks.append("Указанная автором цена: "+escape(str(price.get("display",""))))
    advertising=report.get("advertising") or []
    if advertising:
        blocks.append("⚠️ <b>Возможная реклама, проверьте вручную:</b>\n"+
                      "\n".join("• "+escape(str(reason)) for reason in advertising[:8]))
    matches=report.get("matches") or []
    if matches:
        try:
            original=json.loads(post.get("content_json") or "{}").get("text") or ""
        except (ValueError,TypeError,AttributeError):
            original=""
        source_excerpt=escape(str(original)[:180])
        blocks.append("<b>⚠️ Подозрительные совпадения / повторы</b> (только рекомендация модератору).\n"
                      + ("Начало исходного текста (без изменений):\n"+source_excerpt if original else "Исходный текст отсутствует."))
        for match in matches[:5]:
            lane="стена" if match.get("post_type")=="published" else "предложка"
            community=escape(str(match.get("community_name") or match.get("community_id") or ""))
            cid,vid=match.get("community_id"),match.get("vk_post_id")
            vk_label=escape(f"VK #{vid}")
            if isinstance(cid,int) and isinstance(vid,int):
                vk_label=f'<a href="https://vk.com/wall-{abs(cid)}_{vid}">{vk_label}</a>'
            original_link=_post_link(config,match,"Сообщение в Telegram") if match.get("tg_message_id") else ""
            reasons="; ".join(escape(str(reason)) for reason in match.get("reasons",[])[:6])
            lines=[f"• <b>{community} · {lane}</b> • {vk_label}"+(" · "+original_link if original_link else "")]
            date_value=match.get("source_date") or match.get("created_at")
            if date_value:
                try:
                    date_label="Дата VK" if match.get("source_date") else "Сохранён"
                    lines.append(date_label+": "+datetime.fromtimestamp(date_value,config.tz).strftime("%d.%m.%Y %H:%M"))
                except (TypeError,ValueError,OSError,OverflowError):
                    pass
            if reasons:
                lines.append(reasons)
            changed=match.get("price_change")
            if changed:
                old=escape(str((changed.get("old") or {}).get("display","")))
                new=escape(str((changed.get("new") or {}).get("display","")))
                if changed.get("order_known",False):
                    basis=" (по времени получения, а не дате VK)" if changed.get("basis")=="received_at" else ""
                    lines.append(f"Возможное изменение цены: <b>{old} → {new}</b>."+basis)
                else:
                    lines.append(f"Указанные цены различаются: <b>{old} ↔ {new}</b>; порядок не подтверждён.")
            previous=_format_publication_history(match.get("prior_publication"),config)
            if previous:
                lines.append(escape(previous))
            excerpt=match.get("text_excerpt") or ""
            if excerpt:
                lines.append("Начало сравниваемого текста (без изменений):\n"+escape(excerpt))
            blocks.append("\n".join(lines))
    if not matches and not advertising and not history and not report.get("error"):
        blocks.append("Проверка сохранённых объявлений: явных сигналов не найдено. Это не гарантия отсутствия дублей.")
    return blocks


async def _send_preview(message: Message, db: Database, config: Config, post: dict, bot: Bot | None = None):
    # This is intentionally a moderation-group operation only. No configured
    # channel ID and no scheduler/history write are passed to the preview sender.
    if message.chat.id!=config.GROUP_ID:
        return
    try:
        content=effective_post_content(post)
        pending=await db.get_pending_scheduled_for_post(post["id"])
        # If already queued, use its persisted publication snapshot, not an
        # independently reconstructed draft. VK may still be refreshed at send time.
        if pending and pending[0].get("content_json"):
            queued=json.loads(pending[0]["content_json"])
            if not isinstance(queued,dict):
                raise ValueError("Invalid queued payload")
            content=queued
    except (ValueError,TypeError):
        await context_reply(message,"❌ Сохранённое содержимое поста повреждено.")
        return
    is_suggested=bool(pending[0].get("is_suggested")) if pending and "is_suggested" in pending[0] else post["post_type"]=="suggested"
    edited=bool(content.get("editor_override")) or post.get("override_text") is not None
    photos=content.get("photos") or []
    report_markup=None
    # Use the configured publication channel only for read-only layout discovery;
    # all preview messages still go to the moderation forum.
    lookup=getattr(config,"get_community_config",None)
    configured=lookup(post["community_id"]) if lookup else None
    channel_id=getattr(configured,"channel_id",None)
    if not lookup and getattr(config,"SUBSCRIBER_CHANNEL_IDS",[]):
        # Legacy/testing config adapters still derive the report preview target
        # from the saved binding, as before.
        community=await db.get_community(post["community_id"])
        channel_id=community.get("channel_id") if community else None
    if pending and pending[0].get("channel_id")!=channel_id:
        channel_id=None
    if getattr(config,"SUBSCRIBER_CHANNEL_IDS",[]):
        from public_subscriber import preview_report_button, selected
        if selected(config,channel_id,"REPORTS"):
            report_markup=preview_report_button()
    try:
        report=await analyze_post_quality(db,config,post)
    except Exception as exc:
        logger.warning("Quality analysis unavailable for preview: %s",type(exc).__name__)
        report={"error":"Не удалось выполнить автоматическую сверку; проверьте вручную."}

    header=[
        "<b>👁 Предпросмотр будущей публикации — только для модераторов</b>",
        "Авторский текст: "+("ручной черновик администратора" if edited else "оригинал VK; только согласованные служебные хэштеги адаптируются при отправке"),
        "Ниже — тот же формат, фотографии и сообщения, которые использует отправщик в канал. "
        "Служебные кнопки предпросмотра в канал не попадут. "+
        ("Публичная кнопка жалобы показана в безопасном неактивном режиме." if report_markup else "Для этого канала публичная кнопка жалобы выключена."),
        "Предпросмотр показывает сохранённый снимок; перед публикацией VK-данные и доступность фото могут измениться.",
    ]
    if pending:
        header.append("⏰ Используется снимок ожидающей публикации.")
    if len(photos)>10:
        header.append("Первые 10 фото входят в альбом по текущим ограничениям отправителя.")
    blocks=header+_quality_blocks(report,post,config)
    buffer=""
    for block in blocks:
        if buffer and len(buffer)+len(block)>3300:
            await context_reply(message,buffer,parse_mode="HTML",disable_web_page_preview=True)
            buffer=""
        buffer+=("\n" if buffer else "")+block
    await context_reply(message,buffer,parse_mode="HTML",reply_markup=get_preview_keyboard(post["id"],edited),
                        disable_web_page_preview=True)

    transport=bot or getattr(message,"bot",None)
    if transport is None:
        await context_reply(message,"⚠️ Не удалось запустить точный предпросмотр. Ничего не отправлено в канал.")
        return
    try:
        ids,continuation,photos_failed=await send_channel_preview(
            transport,config.GROUP_ID,content,is_suggested,
            message_thread_id=getattr(message,"message_thread_id",None),
            **({"report_keyboard":report_markup} if report_markup else {}),
            **({"target_channel_id":channel_id} if channel_id else {}),
        )
        if not ids:
            raise RuntimeError("No preview messages")
        if continuation:
            await context_reply(message,"<b>💬 Предпросмотр продолжения в связанном обсуждении</b>\n"
                                "Ниже — точные сообщения, которые бот отправит в комментарии к публикации. "
                                "Это только демонстрация в модерационном топике.",
                                parse_mode="HTML",disable_web_page_preview=True)
            for chunk in build_continuation_messages(continuation):
                await context_reply(message,chunk,parse_mode="HTML",disable_web_page_preview=True)
        if photos_failed:
            await context_reply(message,"⚠️ При предпросмотре часть или все фото не загрузились. Показан фактический вариант отправки для текущей доступности.")
        await context_reply(message,"✅ Конец предпросмотра. В канал ничего не опубликовано.")
    except Exception as exc:
        logger.warning("Moderator preview incomplete: %s",type(exc).__name__)
        await context_reply(message,"⚠️ Предпросмотр доставлен не полностью. Повторите после проверки доступности. В канал ничего не опубликовано.")


@router.callback_query(PreviewCallback.filter())
async def preview_ad(
    callback: CallbackQuery, callback_data: PreviewCallback, db: Database, config: Config, bot: Bot | None = None,
):
    post = await _load_authorized_post(callback, db, config, callback_data.post_db_id)
    if post is None:
        return
    await callback.answer()
    await _send_preview(callback.message, db, config, post, bot)


@router.message(Command("preview"), IsAdmin())
async def preview_existing_post(message: Message, db: Database, config: Config, bot: Bot | None = None):
    """Enable preview of posts created before the new inline buttons existed."""
    if message.chat.id != config.GROUP_ID:
        return
    original = message.reply_to_message
    if not original:
        await context_reply(message,"Ответьте командой /preview на исходное сообщение с объявлением.")
        return
    community = await db.get_community_by_topic_id(message.message_thread_id)
    if not community:
        await context_reply(message,"Команда доступна в топике сообщества.")
        return
    post_type = "suggested" if community["suggested_topic_id"] == message.message_thread_id else "published"
    posts = await db.get_posts_by_community(community["vk_id"], post_type)
    def contains_message(row):
        if row.get("tg_message_id") == original.message_id:
            return True
        try:
            return original.message_id in (json.loads(row.get("tg_message_ids") or "[]") or [])
        except (ValueError, TypeError):
            return False
    post = next((p for p in posts if contains_message(p)), None)
    if not post or post.get("source_deleted"):
        await context_reply(message,"Пост удалён или не найден. Ответьте на сообщение, где расположена клавиатура публикации.")
        return
    await _send_preview(message, db, config, post, bot)


@router.callback_query(EditDraftCallback.filter())
async def edit_draft(
    callback: CallbackQuery, callback_data: EditDraftCallback, state: FSMContext,
    db: Database, config: Config,
):
    post = await _load_authorized_post(callback, db, config, callback_data.post_db_id)
    if post is None:
        return
    await callback.answer()
    prompt = await context_reply(callback.message,
        "✏️ Ответьте на это сообщение новым текстом объявления (до 4096 символов). "
        "Фото и ссылки останутся прежними. Изменения сохранятся только в боте, "
        "оригинал VK и уже опубликованный пост в канале не изменятся.\n/cancel — отмена.",
        reply_markup=ForceReply(selective=True, input_field_placeholder="Новый текст объявления"),
        parse_mode=None,
    )
    await state.set_state(DraftStates.waiting_text)
    await state.set_data({
        "post_db_id": post["id"],
        "topic_id": topic_key(callback.message),
        "prompt_id": prompt.message_id,
        "expected_override_text":post.get("override_text"),
    })


@router.message(DraftStates.waiting_text, Command("cancel"), IsAdmin())
async def cancel_edit(message: Message, state: FSMContext):
    await state.clear()
    await context_reply(message,"❌ Редактирование отменено; сохранённый текст не изменился.")


def _not_a_command(message: Message) -> bool:
    return not (message.text or "").startswith("/")


@router.message(DraftStates.waiting_text, _not_a_command, IsAdmin())
async def save_draft(
    message: Message, state: FSMContext, db: Database, config: Config, bot: Bot | None = None,
):
    data = await state.get_data()
    # Do not silently use unrelated messages in another thread or ordinary
    # discussion as a new draft. Require an actual reply to the edit prompt.
    if message.chat.id != config.GROUP_ID or topic_key(message) != data.get("topic_id"):
        return
    if getattr(message.reply_to_message, "message_id", None) != data.get("prompt_id"):
        return
    text = message.text or ""
    if not text.strip() or _telegram_units(text) > 4096:
        await context_reply(message,"❌ Нужен непустой текст длиной до 4096 символов.")
        return
    post_id = data.get("post_db_id")
    expected={"expected_override_text":data["expected_override_text"]} if "expected_override_text" in data else {}
    if not await db.set_post_draft_text(post_id,text,moderator_id=message.from_user.id,**expected):
        await state.clear()
        await context_reply(message,"❌ Пост или черновик изменился, отправляется или требует ручной проверки. Правка сейчас недоступна. Откройте свежий предпросмотр.")
        return
    await state.clear()
    await context_reply(message,"✅ Черновик сохранён. Оригинал VK не изменился.")
    fresh = await db.get_post_by_id(post_id)
    if fresh:
        await safe_call(refresh_schedule_board(fresh["community_id"]),logger,"Refresh draft board")
        await _send_preview(message, db, config, fresh, bot)


@router.callback_query(ResetDraftCallback.filter())
async def reset_draft(
    callback: CallbackQuery, callback_data: ResetDraftCallback, db: Database, config: Config, bot: Bot | None = None,
):
    post = await _load_authorized_post(callback, db, config, callback_data.post_db_id)
    if post is None:
        return
    if not await db.set_post_draft_text(post["id"],None,moderator_id=callback.from_user.id,
                                        expected_override_text=post.get("override_text")):
        await callback.answer("Пост отправляется или требует ручной проверки.", show_alert=True)
        return
    await callback.answer("Оригинальный текст восстановлен.")
    fresh = await db.get_post_by_id(post["id"])
    if fresh:
        await safe_call(refresh_schedule_board(fresh["community_id"]),logger,"Refresh draft board")
        await _send_preview(callback.message, db, config, fresh, bot)


@router.callback_query(CalendarCallback.filter())
async def show_calendar_picker(
    callback: CallbackQuery, callback_data: CalendarCallback, db: Database, config: Config, bot: Bot | None = None,
):
    post = await _load_authorized_post(callback, db, config, callback_data.post_db_id)
    if post is None:
        return
    community = await db.get_community(post["community_id"])
    if not community or not community.get("channel_id"):
        await callback.answer("Канал не настроен.", show_alert=True)
        return
    await callback.answer()
    from .slot_picker import open_picker
    await open_picker(callback.message,callback.from_user.id,post,db,config,
                      bot or getattr(callback.message,"bot",None))


@router.message(Command("calendar"), IsAdmin())
async def calendar_command(message: Message, db: Database, config: Config):
    if message.chat.id != config.GROUP_ID:
        return
    community = await db.get_community_by_topic_id(message.message_thread_id)
    if not community or not community.get("channel_id"):
        await context_reply(message,"Откройте топик сообщества и введите /calendar.")
        return
    args = (message.text or "").split()[1:]
    try:
        days = int(args[0]) if args else 3
        if not 1 <= days <= 7 or len(args) > 1:
            raise ValueError
    except ValueError:
        await context_reply(message,"Использование: /calendar [1–7] — число ближайших суток.")
        return
    await send_calendar(message,db,config,community,days)


async def send_calendar(message,db,config,community,days=3):
    """Render a chosen community calendar, also usable from General."""
    pending = await db.get_reserved_for_channel(community["channel_id"])
    now = datetime.now(config.tz)
    policy = await channel_policy(db, config, community["channel_id"])
    slots = policy_free_slots(now, pending, policy, days=days)
    end_ts = now.timestamp() + days * 86400
    free_by_date: dict = {}
    busy_by_date: dict = {}
    for slot in slots:
        free_by_date.setdefault(slot.date(), []).append(slot.strftime("%H:%M"))
    for record in pending:
        t = record["schedule_time"]
        if now.timestamp() <= t <= end_ts:
            dt = datetime.fromtimestamp(t, config.tz)
            busy_by_date.setdefault(dt.date(), []).append(dt.strftime("%H:%M"))
    lines = [
        f"📅 <b>{escape(community['name'])}</b> • {escape(config.TIMEZONE)}",
        f"Расписание на следующие {days} сут. {format_policy(policy)}",
    ]
    dates = sorted(free_by_date.keys() | busy_by_date.keys())
    if not dates:
        lines.append("Свободных слотов нет.")
    for day in dates:
        lines.extend([
            "",
            day.strftime("<b>%d.%m.%Y</b>"),
            "Занято: " + (", ".join(busy_by_date.get(day, [])) or "нет"),
            "Свободно: " + (", ".join(free_by_date.get(day, [])) or "нет"),
        ])
    lines.append("Чтобы запланировать пост, нажмите «Выбрать время» под ним.")
    # Up to seven days can be longer than one Telegram message.
    buffer = ""
    for line in lines:
        if len(buffer) + len(line) > 3500:
            await context_reply(message,buffer, parse_mode="HTML")
            buffer = ""
        buffer += ("\n" if buffer else "") + line
    if buffer:
        await context_reply(message,buffer, parse_mode="HTML")
