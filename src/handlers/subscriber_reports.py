"""Private subscriber reports and pseudonymous clarification dialogue."""
import logging

from aiogram import Bot, F, Router
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.filters import CommandStart, CommandObject, Filter
from aiogram.types import CallbackQuery, Message, InlineKeyboardButton, InlineKeyboardMarkup, ForceReply

from general_context import context_reply, topic_key, is_general_message
from public_subscriber import REASONS, find_report_publication, public_message_link, submit_report, selected
from report_dialog import (MAX_TEXT, save_prompt, get_prompt, clear_prompt, list_events, get_event,
    find_event_for_reporter, create_question, finish_question, answer_question, get_questions, find_reply_question)

router=Router()
logger=logging.getLogger(__name__)
SKIP='Без подробностей'


def _private(message,user):
    return bool(message and user and message.chat.type=='private' and message.chat.id==user.id)


def _admin(message,user,config):
    return bool(message and user and message.chat.id==config.GROUP_ID and user.id in config.ADMIN_IDS)


async def _verified_topic(db,config,event):
    if not event or not selected(config,event['channel_id'],'REPORTS'):
        return None
    community=await db.get_community(event['community_id'])
    if not community or community.get('channel_id')!=event['channel_id']:
        return None
    tid=event.get('tg_topic_id')
    if tid and tid in (community.get('published_topic_id'),community.get('suggested_topic_id')):
        return tid
    return None


async def _event_allowed(message,user,db,config,event):
    if not _admin(message,user,config):
        return False
    tid=await _verified_topic(db,config,event)
    return bool(tid and (is_general_message(message,config) or topic_key(message)==tid))


def _btn(label,action,number,page=0):
    return InlineKeyboardButton(text=label,callback_data=f'subdlg:{action}:{number}:{page}')


def _event_buttons(event,*,ask=True):
    rows=[[_btn('📖 История жалобы','view',event['id'])]]
    if ask and event.get('can_contact'):
        rows.append([_btn('💬 Уточнить детали','ask',event['id'])])
    link=public_message_link(event['channel_id'],event['channel_message_id'])
    if link:
        rows.append([InlineKeyboardButton(text='Открыть объявление',url=link)])
    return InlineKeyboardMarkup(inline_keyboard=rows)


async def _notify(bot,db,config,event,text):
    tid=await _verified_topic(db,config,event)
    if not tid:
        return  # remain visible through /reports, never guess a group's topic
    kwargs=dict(chat_id=config.GROUP_ID,text=text,parse_mode=None,disable_web_page_preview=True,
                reply_markup=_event_buttons(event))
    if tid!=1:
        kwargs['message_thread_id']=tid
    try:
        await bot.send_message(**kwargs)
    except Exception as exc:
        logger.warning('Report dialogue alert %s not confirmed: %s',event['id'],type(exc).__name__)


@router.message(F.chat.type=='private',CommandStart(deep_link=True))
async def subscriber_report_start(message: Message,command: CommandObject,db,config):
    arg=command.args or ''
    if not arg.startswith('rp_'):
        await message.answer('Откройте кнопку обратной связи под объявлением.')
        return
    token=arg[3:]
    record=await find_report_publication(db,config,token)
    if not record:
        await message.answer('Обратная связь по этому объявлению недоступна.')
        return
    if record.get('lifecycle_status')=='unavailable':
        await message.answer('Модератор отметил объявление как неактуальное. Новая жалоба не требуется.')
        return
    url=public_message_link(record['channel_id'],record['channel_message_id'])
    buttons=[[InlineKeyboardButton(text=label,callback_data=f'subrep:{token}:{reason}')] for reason,label in REASONS.items()]
    if url:
        buttons.append([InlineKeyboardButton(text='Открыть объявление',url=url)])
    await message.answer('Что не так с объявлением? Выберите причину, затем опишите проблему. '
        'Сообщение увидят только модераторы. Они смогут уточнить детали через этого бота; '
        'ваше имя и аккаунт не будут показаны модераторам или опубликованы в канале.',
        reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons))


@router.callback_query(F.data=='subrep:preview')
async def subscriber_preview_button(callback: CallbackQuery):
    await callback.answer('Только предпросмотр. Жалоба не отправляется.',show_alert=True)


@router.callback_query(F.data.startswith('subrep:'))
async def subscriber_report_callback(callback: CallbackQuery,bot: Bot,db,config):
    if not _private(callback.message,callback.from_user):
        await callback.answer('Откройте жалобу в личном чате с ботом.',show_alert=True)
        return
    parts=(callback.data or '').split(':')
    if len(parts)!=3 or parts[2] not in REASONS:
        await callback.answer('Недействительная кнопка.',show_alert=True)
        return
    _,token,reason=parts
    record=await find_report_publication(db,config,token)
    if not record or record.get('lifecycle_status')=='unavailable':
        await callback.answer('Обратная связь недоступна.',show_alert=True)
        return
    await callback.answer()
    prompt=await callback.message.answer(f'Причина: {REASONS[reason]}\n\nОпишите, почему жалуетесь, ответом на это сообщение (до {MAX_TEXT} символов). '
        f'Если не хотите уточнять, напишите «{SKIP}». Не указывайте лишние персональные данные.',
        reply_markup=ForceReply(input_field_placeholder='Опишите проблему'))
    await save_prompt(db,callback.message.chat.id,prompt.message_id,callback.from_user.id,'description',{'token':token,'reason':reason})
    try:
        await callback.message.edit_reply_markup(reply_markup=None)
    except Exception:
        pass


class ReportReply(Filter):
    async def __call__(self,message: Message,db,config):
        reply=message.reply_to_message
        user=message.from_user
        if not reply or not user or not (_private(message,user) or _admin(message,user,config)):
            return False
        if (message.text or '').startswith('/'):
            return False
        prompt=await get_prompt(db,message.chat.id,reply.message_id,user.id)
        if prompt:
            return {'report_prompt':prompt}
        if _private(message,user) and await find_reply_question(db,user.id,reply.message_id):
            return {'report_prompt':{'kind':'answer'}}
        return False


@router.message(ReportReply())
async def report_reply(message: Message,bot: Bot,db,config,report_prompt):
    text=(message.text or '').strip()
    if not text or len(text)>MAX_TEXT:
        await context_reply(message,f'Пожалуйста, ответьте текстом не длиннее {MAX_TEXT} символов на исходный вопрос.')
        return
    kind=report_prompt['kind']
    payload=report_prompt.get('payload',{})
    reply_id=message.reply_to_message.message_id
    uid=message.from_user.id
    if kind=='description' and _private(message,message.from_user):
        description='' if text.casefold()==SKIP.casefold() else text
        result,rid=await submit_report(db,config,payload['token'],uid,payload['reason'],description=description,contact=True)
        replies={'new':'Спасибо! Жалоба отправлена модераторам. Если нужны уточнения, бот пришлёт вопрос сюда.',
            'aggregated':'Спасибо! Ваше описание добавлено к жалобам на объявление.',
            'duplicate':'Вы уже отправили жалобу на это объявление.', 'closed':'Эта жалоба уже рассмотрена.',
            'unavailable':'Модератор отметил объявление как неактуальное.', 'invalid':'Обратная связь недоступна.',
            'limited':'Слишком много жалоб. Повторите позже.'}
        if result!='limited':
            await clear_prompt(db,message.chat.id,reply_id,uid)
        await message.answer(replies[result])
        if result in ('new','aggregated'):
            event=await find_event_for_reporter(db,rid,uid)
            if event:
                await _notify(bot,db,config,event,f"🚩 Жалоба №{rid} · сообщение #{event['id']}\nПричина: {REASONS[event['reason']]}\nОписание: {description or 'Без подробностей'}")
    elif kind=='question' and _admin(message,message.from_user,config):
        event=await get_event(db,payload['event_id'])
        if not await _event_allowed(message,message.from_user,db,config,event) or topic_key(message)!=payload['topic']:
            return
        question=await create_question(db,event['id'],uid,message.chat.id,reply_id,text)
        await clear_prompt(db,message.chat.id,reply_id,uid)
        if not question:
            await context_reply(message,'Запрос уже обработан, жалоба закрыта или достигнут лимит уточнений.')
            return
        link=public_message_link(event['channel_id'],event['channel_message_id'])
        try:
            sent=await bot.send_message(chat_id=question['reporter_id'],text=f"💬 Модератор уточняет жалобу №{event['case_id']}:\n{text}\n\n{link or ''}\nОтветьте на это сообщение.",
                parse_mode=None,disable_web_page_preview=True,reply_markup=ForceReply(input_field_placeholder='Ваш ответ'))
        except (TelegramBadRequest,TelegramForbiddenError):
            await finish_question(db,question['id'],'failed')
            await context_reply(message,'Пользователь не доступен для личных сообщений бота.')
        except Exception as exc:
            await finish_question(db,question['id'],'uncertain')
            logger.warning('Report question delivery uncertain: %s',type(exc).__name__)
            await context_reply(message,'Доставка вопроса не подтверждена. Автоматический повтор не выполнялся.')
        else:
            await finish_question(db,question['id'],'sent',sent.message_id)
            await context_reply(message,'✅ Вопрос отправлен подписчику. Ответ появится в топике объявления.')
    elif kind=='answer' and _private(message,message.from_user):
        result=await answer_question(db,uid,reply_id,text)
        if not result:
            await message.answer('Этот вопрос уже обработан или жалоба закрыта.')
            return
        await message.answer('Спасибо! Ответ передан модераторам.')
        event=await get_event(db,result['event_id'])
        if event:
            await _notify(bot,db,config,event,f"💬 Уточнение по жалобе №{event['case_id']} · сообщение #{event['id']}\n{text}")


@router.callback_query(F.data.startswith('subdlg:'))
async def report_dialog_callback(callback: CallbackQuery,db,config):
    message=callback.message
    user=callback.from_user
    if not _admin(message,user,config):
        await callback.answer('Только модераторы рабочей группы.',show_alert=True)
        return
    try:
        _,action,number,page=(callback.data or '').split(':')
        number,page=int(number),max(0,int(page))
    except ValueError:
        await callback.answer('Недействительная кнопка.',show_alert=True)
        return
    if action=='list':
        if not is_general_message(message,config):
            await callback.answer('Список доступен в General.',show_alert=True)
            return
        await callback.answer()
        entries=await list_events(db,number,limit=7,offset=page*6)
        rows=[[_btn(f"#{e['id']} · {REASONS.get(e['reason'],'Другое')}",'view',e['id'])] for e in entries[:6]]
        nav=[]
        if page:
            nav.append(_btn('◀','list',number,page-1))
        if len(entries)>6:
            nav.append(_btn('▶','list',number,page+1))
        if nav:
            rows.append(nav)
        await context_reply(message,f'Описания жалоб по объявлению №{number} · стр. {page+1}',reply_markup=InlineKeyboardMarkup(inline_keyboard=rows) if rows else None)
        return
    event=await get_event(db,number)
    if not await _event_allowed(message,user,db,config,event):
        await callback.answer('Жалоба недоступна в этом топике.',show_alert=True)
        return
    if action=='ask':
        if not event['can_contact']:
            await callback.answer('Жалоба закрыта или пользователь не доступен для уточнений.',show_alert=True)
            return
        await callback.answer()
        prompt=await context_reply(message,f"Напишите вопрос для подписчика по жалобе №{event['case_id']} (сообщение #{number}) ответом на это сообщение. До {MAX_TEXT} символов. Вопрос будет отправлен ему лично.",parse_mode=None)
        await save_prompt(db,message.chat.id,prompt.message_id,user.id,'question',{'event_id':number,'topic':topic_key(message)})
    elif action=='view':
        await callback.answer()
        questions=await get_questions(db,number,limit=2,offset=max(0,page-1))
        lines=[f"🚩 Жалоба №{event['case_id']} · сообщение #{number}",f"Причина: {REASONS.get(event['reason'],'Другое')}"]
        if page==0:
            lines.append('Описание: '+(event['description'] or 'Без подробностей'))
        if questions:
            q=questions[0]
            # Keep each Telegram message safely below 4096 UTF-16 units even for emoji-rich text.
            if page==0:
                lines.append('Есть уточнения. Откройте переписку кнопкой ниже.')
            else:
                lines.append('Вопрос: '+q['question'])
                if q['answer']:
                    await context_reply(message,'\n'.join(lines),parse_mode=None,disable_web_page_preview=True)
                    lines=['Ответ подписчика: '+q['answer']]
                else:
                    lines.append('Ответ: '+{'sent':'Ожидается','failed':'Не доставлен','uncertain':'Доставка не подтверждена','sending':'Отправляется'}.get(q['status'],'Нет ответа'))
        buttons=[]
        if event['can_contact']:
            buttons.append([_btn('💬 Уточнить детали','ask',number)])
        nav=[]
        if page:
            nav.append(_btn('◀','view',number,page-1))
        if (page==0 and questions) or (page and len(questions)>1):
            nav.append(_btn('Переписка ▶' if page==0 else '▶','view',number,page+1))
        if nav:
            buttons.append(nav)
        await context_reply(message,'\n'.join(lines),parse_mode=None,disable_web_page_preview=True,
                            reply_markup=InlineKeyboardMarkup(inline_keyboard=buttons) if buttons else None)
    else:
        await callback.answer('Недействительная кнопка.',show_alert=True)
