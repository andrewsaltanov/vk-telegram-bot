"""Admin controls in the existing General topic, without switching topics."""
import logging
from html import escape

from aiogram import Bot, Router
from aiogram.exceptions import TelegramBadRequest
from aiogram.filters import BaseFilter, Command
from aiogram.types import CallbackQuery, InlineKeyboardButton, Message
from aiogram.utils.keyboard import InlineKeyboardBuilder

from callbacks import PanelActionCallback, PanelSelectCallback, PanelCommunityCallback
from config import Config
from database import Database
from filters import IsAdmin
from general_context import configured_community, context_reply, is_general_message
from general_panel import is_actual_panel_message, refresh_general_panel
from schedule_board import render_board
from . import admin, bootstrap, editor, moderator, review_hub

logger=logging.getLogger(__name__)
router=Router()
PAGE_SIZE=8


class IsGeneral(BaseFilter):
    async def __call__(self,message: Message,config: Config)->bool:
        return is_general_message(message,config)


def _button(text,data):
    return InlineKeyboardButton(text=text,callback_data=data.pack())


def _action_details(action):
    if action in ("queue","settings"):
        return action,None
    if action=="calendar":
        return "calendar",3
    if action.startswith("calendar") and action[8:].isdigit() and 1<=int(action[8:])<=7:
        return "calendar",int(action[8:])
    if action=="moderation":
        return "moderation","pending"
    if action.startswith("mod_") and action[4:] in moderator.MOD_LABEL:
        return "moderation",action[4:]
    return None,None


async def _authorized(callback,config):
    if (callback.from_user.id not in config.ADMIN_IDS or
        not is_general_message(callback.message,config)):
        await callback.answer("⛔️ Панель доступна администраторам в General рабочей группы.",show_alert=True)
        return False
    return True


async def _selector_page(db,config,action,page):
    kind,_=_action_details(action)
    if kind is None:
        return "Неизвестное действие.",None
    labels={"queue":"очередь","calendar":"календарь","moderation":"модерацию","settings":"настройки канала"}
    communities=[
        c for c in await db.get_communities() if configured_community(config,c)
    ]
    communities.sort(key=lambda c:(c["name"].casefold(),c["vk_id"]))
    if not communities:
        return "Нет подключённых сообществ с настроенным каналом.",None
    pages=max(1,(len(communities)+PAGE_SIZE-1)//PAGE_SIZE)
    page=max(0,min(page,pages-1))
    kb=InlineKeyboardBuilder()
    for c in communities[page*PAGE_SIZE:(page+1)*PAGE_SIZE]:
        kb.row(_button(c["name"][:64],PanelCommunityCallback(action=action,community_id=c["vk_id"])))
    nav=[]
    if page:
        nav.append(_button("◀",PanelSelectCallback(action=action,page=page-1)))
    if page+1<pages:
        nav.append(_button("▶",PanelSelectCallback(action=action,page=page+1)))
    if nav:
        kb.row(*nav)
    return (f"📂 Выберите сообщество, чтобы открыть {labels[kind]} в General. "
            f"Страница {page+1}/{pages}."),kb.as_markup()


async def _show_selector(message,db,config,action):
    text,markup=await _selector_page(db,config,action,0)
    await context_reply(message,text,reply_markup=markup,parse_mode=None)


def _result_message(result):
    return {
        "ready":"✅ Панель General обновлена и закреплена.",
        "pin_failed":"Панель найдена, но закрепить её не удалось. Проверьте права бота.",
        "uncertain":"⚠️ Результат отправки панели неясен. Если видите её в General, ответьте на неё /panel adopt. Если проверили, что панели нет: /panel retry CONFIRM.",
        "busy":"Панель уже обрабатывается. Если статус не меняется, проверьте наличие панели; не создавайте дубликат.",
        "error":"Не удалось обновить существующую панель. Сохранённый ID не изменён; попробуйте позже.",
    }.get(result,"Не удалось проверить панель General.")


@router.message(Command("panel"),IsAdmin(),IsGeneral())
async def panel_command(message: Message,db: Database,config: Config,bot: Bot):
    if not is_general_message(message,config) or not message.from_user or message.from_user.id not in config.ADMIN_IDS:
        return
    args=(message.text or "").split()[1:]
    if args==["adopt"]:
        candidate=message.reply_to_message
        if not is_general_message(candidate,config) or not is_actual_panel_message(candidate,bot):
            await context_reply(message,"Ответьте /panel adopt именно на видимую панель модерации, отправленную этим ботом.")
            return
        state=await db.get_general_panel_state(config.GROUP_ID)
        if state and state.get("status")=="ready" and state.get("message_id")!=candidate.message_id:
            await context_reply(message,"Уже записана другая панель. Сначала обновите /panel; ID не перезаписан.")
            return
        if not await db.adopt_general_panel_message(config.GROUP_ID,candidate.message_id):
            await context_reply(message,"Не удалось принять ID панели; состояние изменилось. Повторите /panel.")
            return
    elif args==["retry","CONFIRM"]:
        if not await db.reset_general_panel_for_retry(config.GROUP_ID):
            await context_reply(message,"Повтор не разрешён для текущего состояния. Если панель уже известна, используйте /panel.")
            return
    elif args:
        await context_reply(message,"/panel — обновить; /panel adopt — ответом на существующую панель; "
                           "/panel retry CONFIRM — только после проверки, что панели в General действительно нет.")
        return
    result=await refresh_general_panel(bot,db,config)
    await context_reply(message,_result_message(result),parse_mode=None)


@router.callback_query(PanelActionCallback.filter())
async def panel_action(callback: CallbackQuery,callback_data: PanelActionCallback,db: Database,config: Config,bot: Bot):
    if not await _authorized(callback,config):
        return
    action=callback_data.action
    if action in review_hub.SECTIONS:
        await callback.answer()
        await review_hub.show_section(callback.message,db,config,action)
        return
    if action=="refresh":
        result=await refresh_general_panel(bot,db,config)
        await callback.answer("Панель обновлена." if result=="ready" else "Подробнее в General.",show_alert=result!="ready")
        if result!="ready":
            await context_reply(callback.message,_result_message(result),parse_mode=None)
        return
    if action in ("status","help","review","bootstrap"):
        await callback.answer()
        if action=="status":
            await admin.cmd_status(callback.message,db,config)
        elif action=="help":
            await admin.cmd_help(callback.message)
        elif action=="bootstrap":
            await bootstrap.send_bootstrap_list(callback.message,db,config)
        else:
            await admin.show_review(callback.message,db,config)
        return
    kind,_=_action_details(action)
    if kind is None:
        await callback.answer("Неизвестное действие.",show_alert=True)
        return
    await callback.answer()
    await _show_selector(callback.message,db,config,action)


@router.callback_query(PanelSelectCallback.filter())
async def panel_selection_page(callback: CallbackQuery,callback_data: PanelSelectCallback,db: Database,config: Config):
    if not await _authorized(callback,config):
        return
    text,markup=await _selector_page(db,config,callback_data.action,callback_data.page)
    await callback.answer()
    try:
        await callback.message.edit_text(text,reply_markup=markup,parse_mode=None)
    except TelegramBadRequest as exc:
        if "message is not modified" not in str(exc).lower():
            raise


@router.callback_query(PanelCommunityCallback.filter())
async def panel_community(callback: CallbackQuery,callback_data: PanelCommunityCallback,db: Database,config: Config):
    if not await _authorized(callback,config):
        return
    kind,value=_action_details(callback_data.action)
    community=await db.get_community(callback_data.community_id)
    if not kind or not configured_community(config,community):
        await callback.answer("Сообщество больше не подключено.",show_alert=True)
        return
    await callback.answer()
    message=callback.message
    if kind=="queue":
        text,markup,_=await render_board(db,config,community,day=0,page=0)
        await context_reply(message,text,reply_markup=markup,parse_mode="HTML",disable_web_page_preview=True)
    elif kind=="calendar":
        await editor.send_calendar(message,db,config,community,days=value)
    elif kind=="moderation":
        text,markup=await moderator._moderation_page(db,config,community,callback.from_user.id,value,0)
        await context_reply(message,text,reply_markup=markup,parse_mode="HTML")
    elif kind=="settings":
        await moderator._show_settings(message,db,config,community)


# These command filters match General only. The older topic-specific
# handlers (including /autoqueue with explicit interval) remain unchanged.
@router.message(Command("calendar"),IsAdmin(),IsGeneral())
async def panel_calendar_command(message: Message,db: Database,config: Config):
    args=(message.text or "").split()[1:]
    try:
        days=int(args[0]) if args else 3
        if not 1<=days<=7 or len(args)>1:
            raise ValueError
    except ValueError:
        await context_reply(message,"Использование: /calendar [1–7].")
        return
    await _show_selector(message,db,config,f"calendar{days}")


@router.message(Command("moderation"),IsAdmin(),IsGeneral())
async def panel_moderation_command(message: Message,db: Database,config: Config):
    args=(message.text or "").split()[1:]
    status=args[0] if args else "pending"
    if status not in moderator.MOD_LABEL or len(args)>1:
        await context_reply(message,"Выберите раздел модерации в меню сообщества.")
        status="pending"
    await _show_selector(message,db,config,f"mod_{status}")


@router.message(Command("settings"),IsAdmin(),IsGeneral())
async def panel_settings_command(message: Message,db: Database,config: Config):
    if len((message.text or "").split())>1:
        await context_reply(message,"Сначала выберите канал; окно и интервал можно изменить кнопкой «Изменить».")
    await _show_selector(message,db,config,"settings")


@router.message(Command("autoqueue"),IsAdmin(),IsGeneral())
async def panel_autoqueue_command(message: Message,db: Database,config: Config):
    if len((message.text or "").split())>1:
        await context_reply(message,"В General пакет выбирается из модерации по настройкам канала. "
                           "Своё время начала по-прежнему можно указать в топике командой /autoqueue.")
    await _show_selector(message,db,config,"moderation")
