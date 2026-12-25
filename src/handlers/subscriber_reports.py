"""Private deep-link entry point for subscriber reports; no public actions."""
import logging

from aiogram import Bot, F, Router
from aiogram.filters import CommandStart, CommandObject
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup

from public_subscriber import (
    REASONS, find_report_publication, get_report_case, public_message_link, submit_report,
)

router=Router()
logger=logging.getLogger(__name__)


@router.message(F.chat.type=="private", CommandStart(deep_link=True))
async def subscriber_report_start(message: Message,command: CommandObject,db,config):
    arg=command.args or ""
    if not arg.startswith("rp_"):
        await message.answer("Откройте кнопку обратной связи под объявлением.")
        return
    token=arg[3:]
    record=await find_report_publication(db,config,token)
    if not record:
        await message.answer("Обратная связь по этому объявлению недоступна.")
        return
    if record.get("lifecycle_status") == "unavailable":
        await message.answer("Модератор отметил объявление как неактуальное. Новая жалоба не требуется.")
        return
    url=public_message_link(record["channel_id"],record["channel_message_id"])
    buttons=[[InlineKeyboardButton(text=label,callback_data=f"subrep:{token}:{reason}")]
             for reason,label in REASONS.items()]
    if url:
        buttons.append([InlineKeyboardButton(text="Открыть объявление",url=url)])
    await message.answer(
        "Что не так с объявлением? Отметьте причину. Жалобу увидит модератор; "
        "она не удаляет объявление автоматически. Ваше имя не публикуется.",
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data=="subrep:preview")
async def subscriber_preview_button(callback: CallbackQuery):
    await callback.answer("Только предпросмотр. Жалоба не отправляется.",show_alert=True)


@router.callback_query(F.data.startswith("subrep:"))
async def subscriber_report_callback(callback: CallbackQuery,bot: Bot,db,config):
    if not callback.message or callback.message.chat.type!="private" or callback.message.chat.id!=callback.from_user.id:
        await callback.answer("Откройте жалобу в личном чате с ботом.",show_alert=True)
        return
    parts=(callback.data or "").split(":")
    if len(parts)!=3:
        await callback.answer("Недействительная кнопка.",show_alert=True)
        return
    _,token,reason=parts
    result,rid=await submit_report(db,config,token,callback.from_user.id,reason)
    replies={
        "new":"Спасибо, модераторы получат жалобу.",
        "aggregated":"Спасибо, жалоба добавлена к проверке.",
        "duplicate":"Ваш голос по этому объявлению уже учтён.",
        "closed":"Эта жалоба уже рассмотрена.",
        "unavailable":"Модератор отметил объявление как неактуальное.",
        "invalid":"Обратная связь по этому объявлению недоступна.",
        "limited":"Слишком много жалоб. Повторите позже.",
    }
    await callback.answer(replies[result],show_alert=True)
    if result in {"new","aggregated","duplicate","closed","invalid","unavailable"}:
        try:
            await callback.message.edit_reply_markup(reply_markup=None)
        except Exception:
            pass
    if result=="new":
        # One notification per newly opened case. No reporter ID or name.
        # Failed alerts leave the durable case visible in the moderation UI.
        case=await get_report_case(db,rid)
        if not case:
            return
        text=f"🚩 Жалоба подписчика: {REASONS[reason]}\nПроверка №{rid}. Откройте /reports в General рабочей группы."
        link=public_message_link(case["channel_id"],case["channel_message_id"])
        if link:
            text+="\n"+link
        kwargs={"chat_id":config.GROUP_ID,"text":text,"disable_web_page_preview":True}
        if case["tg_topic_id"] not in (None,1):
            kwargs["message_thread_id"]=case["tg_topic_id"]
        try:
            await bot.send_message(**kwargs)
        except Exception as exc:
            logger.warning("Subscriber report alert %s not confirmed: %s",rid,type(exc).__name__)
