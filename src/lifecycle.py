"""Bounded VK source-change monitoring and explicit moderator publication actions."""
import asyncio
import hashlib
import json
import logging
import time
from collections import defaultdict

from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError
from aiogram.types import InlineKeyboardMarkup, InlineKeyboardButton
from callbacks import ReviewHubCallback

from database import message_ids
from post_sender import build_channel_caption, MAX_TEXT, _rendered_units
from quality_review import extract_explicit_rent
from vk_client import VKClient

logger=logging.getLogger(__name__)


def _content(value):
    try:
        obj=json.loads(value or '{}')
        return obj if isinstance(obj,dict) else {}
    except (ValueError,TypeError):
        return {}


def source_text(content):
    return content.get('text') if isinstance(content.get('text'),str) else None


def _fingerprint(kind,old,new):
    return hashlib.sha256(json.dumps([kind,source_text(old),source_text(new)],ensure_ascii=False).encode()).hexdigest()


def _link(channel_id,msg_id):
    group=str(channel_id)
    if group.startswith('-100') and group[4:].isdigit() and msg_id:
        return f'https://t.me/c/{group[4:]}/{msg_id}'
    return None


def _price_line(old,new):
    left=extract_explicit_rent(old or '')
    right=extract_explicit_rent(new or '')
    if left and right and left['currency']==right['currency'] and left['unit']==right['unit'] and left['amount']!=right['amount']:
        return f"Цена: {left['display']} → {right['display']}\n"
    return ''


async def check_lifecycle_once(db,config,now=None):
    """Max 10 recent records per six-hour cycle, batched by community; no mutation of Telegram."""
    now=int(time.time() if now is None else now)
    if not getattr(config,'POLL_ENABLED',True):
        return
    interval=getattr(config,'LIFECYCLE_INTERVAL_SECONDS',21600)
    # Persist a quota window before calls. Restart loops cannot drain a full
    # backlog repeatedly against a shared VK user token.
    if not await db.claim_reminder(f'lifecycle:{interval}:{now//interval}'):
        return
    rows=await db.get_lifecycle_due(now,getattr(config,'LIFECYCLE_LOOKBACK_DAYS',14)*86400,
        getattr(config,'LIFECYCLE_INTERVAL_SECONDS',21600),getattr(config,'LIFECYCLE_MAX_RECORDS',10))
    batches=defaultdict(list)
    for row in rows:
        batches[row['community_id']].append(row)
    for cid,records in batches.items():
        comm=config.get_community_config(cid)
        if not comm or not comm.user_token or any(row['channel_id']!=comm.channel_id for row in records):
            for row in records:
                await db.record_lifecycle_observation(row['id'],now)
            continue
        try:
            async with VKClient(comm.token,user_token=comm.user_token) as vk:
                results=await vk.fetch_lifecycle_sources(cid,[row['vk_post_id'] for row in records])
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning('Lifecycle VK check failed (%s)',type(exc).__name__)
            results={}
        for row in records:
            status,raw=results.get(row['vk_post_id'],('unknown',None))
            old=_content(row.get('lifecycle_baseline_json') or row.get('source_content_json'))
            old_json=json.dumps(old,ensure_ascii=False,sort_keys=True)
            if status=='present' and raw is not None:
                fresh=VKClient.extract_post_content(raw)
                for key in ('post_link','author_link','community_name'):
                    fresh[key]=old.get(key,'')
                fresh_json=json.dumps(fresh,ensure_ascii=False,sort_keys=True)
                # Ignore signed URL churn; detect actual changed author text only.
                if source_text(old) is not None and source_text(fresh) is not None and source_text(old)!=source_text(fresh):
                    await db.record_lifecycle_observation(row['id'],now,'edited',old_json,fresh_json,_fingerprint('edited',old,fresh))
                else:
                    await db.record_lifecycle_observation(row['id'],now,new_content_json=fresh_json)
            elif status in ('deleted','missing') and row['post_type']=='published':
                # Successful empty response = unavailable, not proven deleted.
                kind='deleted' if status=='deleted' else 'source_unavailable'
                await db.record_lifecycle_observation(row['id'],now,kind,old_json,None,_fingerprint(kind,old,{}))
            else:
                # An approved/withdrawn suggestion can vanish under its old ID.
                await db.record_lifecycle_observation(row['id'],now)
        await asyncio.sleep(.2)


async def send_lifecycle_notifications(bot,db,config):
    for alert in await db.get_pending_lifecycle_notifications():
        comm=config.get_community_config(alert['community_id'])
        community=await db.get_community(alert['community_id'])
        key='published_topic_id' if alert['post_type']=='published' else 'suggested_topic_id'
        if (not comm or not community or comm.channel_id!=alert['channel_id'] or community.get(key)!=alert['tg_topic_id'] or not alert['tg_topic_id']):
            continue
        if not await db.claim_lifecycle_notification(alert['id']):
            continue
        old=source_text(_content(alert['old_content_json'])) or ''
        new=source_text(_content(alert['new_content_json']))
        heading={'edited':'✏️ Источник VK изменился','deleted':'⚠️ VK пометил исходный пост удалённым','source_unavailable':'⚠️ Источник VK недоступен; причина неизвестна'}.get(alert['kind'],'⚠️ Проверьте объявление')
        text=f"{heading} (#{alert['id']})\n"
        if new is not None:
            text+=_price_line(old,new)+f"Было: {old[:700]}\nСтало: {new[:700]}\n"
        url=_link(alert['channel_id'],alert['channel_message_id'])
        if url:
            text+=url+'\n'
        if alert['post_type']=='published':
            text+=f"https://vk.com/wall-{alert['community_id']}_{alert['vk_post_id']}\n"
        text+='Канал не изменён. Проверить и выбрать действие: /lifecycle.'
        source_link=_link(config.GROUP_ID,alert.get('tg_message_id'))
        if source_link:
            text+='\nТопик модерации: '+source_link
        markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='👁 Проверить изменение',callback_data=ReviewHubCallback(section='lifecycle',action='open',record_id=alert['id']).pack())]])
        try:
            await asyncio.wait_for(bot.send_message(chat_id=config.GROUP_ID,text=text,
                parse_mode=None,disable_web_page_preview=True,reply_markup=markup),timeout=10)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning('Lifecycle notification uncertain (%s)',type(exc).__name__)
            await db.finish_lifecycle_notification(alert['id'],'uncertain')
        else:
            await db.finish_lifecycle_notification(alert['id'],'sent')


async def lifecycle_loop(bot,db,config):
    while True:
        try:
            await check_lifecycle_once(db,config)
            await send_lifecycle_notifications(bot,db,config)
        except asyncio.CancelledError:
            raise
        except Exception as exc:
            logger.warning('Lifecycle cycle failed (%s)',type(exc).__name__)
        await asyncio.sleep(getattr(config,'LIFECYCLE_INTERVAL_SECONDS',21600))


async def apply_lifecycle_action(bot,db,config,alert_id,action,moderator_id,expected_status='open'):
    """Apply only an authorized explicit preview decision; no automatic retries."""
    alert=await db.get_lifecycle_alert(alert_id)
    if not alert or (config.ADMIN_IDS and moderator_id not in config.ADMIN_IDS):
        raise ValueError('Нет доступа или запись не найдена.')
    comm=config.get_community_config(alert['community_id'])
    if not comm or comm.channel_id!=alert['channel_id'] or not await db.bootstrap_mutation_allowed(alert['record_id']):
        raise ValueError('Историческая или неподтверждённая привязка канала.')
    if alert['status']!=expected_status or expected_status!='open':
        raise ValueError('Состояние изменилось. Откройте свежий список.')
    content=_content(alert['new_content_json'])
    markup=None
    marker_anchor=None
    marker_status='internal_only'
    ids=[]
    if action=='update':
        if alert['kind']!='edited' or alert['lifecycle_layout']!='single_text' or content.get('photos') or not content or source_text(content) is None:
            return {'status':'republish_required','message':'Безопасная правка невозможна: фото, длинная или историческая запись. Проверьте канал; при необходимости снимите и разместите заново вручную.'}
        body,remainder=build_channel_caption(content,MAX_TEXT,bool(alert['is_suggested']))
        full,_=build_channel_caption(content,999999,bool(alert['is_suggested']))
        ids=message_ids(alert,'channel_message_ids','channel_message_id')
        if remainder or _rendered_units(full)>MAX_TEXT or len(ids)!=1:
            return {'status':'republish_required','message':'Изменился формат публикации. Требуется отдельная ручная перепубликация.'}
        # Re-read the exact source after confirmation but before any public
        # mutation. A newer VK edit must be shown in a new preview, not applied.
        try:
            async with VKClient(comm.token,user_token=comm.user_token) as vk:
                current=await vk.fetch_lifecycle_sources(alert['community_id'],[alert['vk_post_id']])
            status,raw=current.get(alert['vk_post_id'],('unknown',None))
            if status!='present' or source_text(VKClient.extract_post_content(raw or {}))!=source_text(content):
                return {'status':'republish_required','message':'Источник изменился или недоступен. Проверьте свежую версию; канал не изменён.'}
        except Exception:
            return {'status':'republish_required','message':'Не удалось проверить актуальный источник. Канал не изменён.'}
        try:
            from public_subscriber import get_report_button
            if alert.get('lifecycle_report_anchor_id')==ids[0]:
                markup=await get_report_button(db,alert['record_id'])
                if markup is None:
                    return {'status':'republish_required','message':'Не удалось восстановить исходную кнопку. Правка не выполнена.'}
        except ImportError:
            if alert['channel_id'] in getattr(config,'SUBSCRIBER_CHANNEL_IDS',[]):
                return {'status':'republish_required','message':'Не удалось проверить кнопку обращения. Правка не выполнена.'}
    elif action=='unavailable':
        # Only a persisted receipt of the actual button-bearing message (or
        # confirmed album companion) permits public marker modification.
        try:
            from public_subscriber import get_report_button,get_report_companion_ids
            anchor=alert.get('lifecycle_report_anchor_id')
            companions=await get_report_companion_ids(db,alert['record_id'])
            if anchor not in message_ids(alert,'channel_message_ids','channel_message_id'):
                anchor=None
            if not anchor and len(companions)==1:
                anchor=companions[0]
            existing=await get_report_button(db,alert['record_id']) if anchor else None
            if existing and len(existing.inline_keyboard)==1 and len(existing.inline_keyboard[0])==1 and existing.inline_keyboard[0][0].url:
                original_button=existing.inline_keyboard[0][0]
                marker_anchor=anchor
                markup=InlineKeyboardMarkup(inline_keyboard=[[InlineKeyboardButton(text='❌ Неактуально',url=original_button.url)]])
        except Exception as exc:
            logger.warning('No verified public marker anchor for %s (%s)',alert['record_id'],type(exc).__name__)
    elif action=='remove':
        # Old DB knows only an anchor, not whether an album or continuation existed.
        if alert['lifecycle_layout'] not in ('single_text','complete_media') or not alert.get('channel_message_ids') or not json.loads(alert['channel_message_ids']):
            return {'status':'republish_required','message':'Нет проверенного полного списка сообщений старой публикации. Удалите её вручную после проверки канала.'}
        ids=message_ids(alert,'channel_message_ids','channel_message_id')
        try:
            from public_subscriber import get_report_companion_ids
            ids=list(dict.fromkeys(ids+await get_report_companion_ids(db,alert['record_id'])))
        except ImportError:
            if alert['channel_id'] in getattr(config,'SUBSCRIBER_CHANNEL_IDS',[]):
                return {'status':'republish_required','message':'Не удалось проверить связанные сообщения. Удаление не выполнено.'}
    if not await db.claim_lifecycle_action(alert_id,action,moderator_id,expected_status):
        raise ValueError('Это действие уже выполняется или запись изменилась.')
    try:
        if action=='update':
            try:
                await bot.edit_message_text(chat_id=alert['channel_id'],message_id=ids[0],text=body,parse_mode='HTML',disable_web_page_preview=True,reply_markup=markup)
            except TelegramBadRequest as exc:
                if 'message is not modified' not in str(exc).lower():
                    raise
        elif action=='unavailable' and marker_anchor:
            try:
                result=await bot.edit_message_reply_markup(chat_id=alert['channel_id'],message_id=marker_anchor,reply_markup=markup)
                if not result:
                    raise RuntimeError('No confirmed public marker')
                marker_status='public_marker'
            except TelegramBadRequest as exc:
                if 'message is not modified' in str(exc).lower():
                    marker_status='public_marker'
                else:
                    marker_status='internal_only_public_rejected'
            except TelegramForbiddenError:
                marker_status='internal_only_public_rejected'
        elif action=='remove':
            for mid in ids:
                try:
                    ok=await bot.delete_message(chat_id=alert['channel_id'],message_id=mid)
                    if ok is not True:
                        raise RuntimeError('No confirmed deletion')
                except TelegramBadRequest as exc:
                    if 'message to delete not found' not in str(exc).lower():
                        raise
                if not await db.record_lifecycle_removed_id(alert_id,mid):
                    raise RuntimeError('Could not persist deletion receipt')
            try:
                from public_subscriber import mark_report_publication_removed
                await mark_report_publication_removed(db,alert['record_id'])
            except ImportError:
                pass
        if not await db.finish_lifecycle_action(alert_id,'resolved',new_content_json=json.dumps(content,ensure_ascii=False) if action=='update' else None,error=marker_status if action=='unavailable' else None):
            raise RuntimeError('Could not persist confirmed action')
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        await db.finish_lifecycle_action(alert_id,'uncertain',error=type(exc).__name__)
        return {'status':'uncertain','message':'Результат действия не подтверждён. Проверьте канал вручную; повтор автоматически не выполняется.'}
    if action=='unavailable':
        return {'status':'resolved','message':('Публикация помечена «Неактуально» в канале и журнале. Исходный текст не изменён.' if marker_status=='public_marker' else 'Публикация отмечена неактуальной только в журнале. Безопасно подтвердить публичную кнопку не удалось; проверьте канал вручную.'),'public_marker':marker_status=='public_marker'}
    return {'status':'resolved','message':{'acknowledge':'Проверка отмечена. Канал не изменён.','unavailable':'Публикация отмечена неактуальной во внутреннем журнале. Канал не изменён.','update':'Текст публикации обновлён из VK.','remove':'Подтверждённые сообщения публикации удалены.'}[action]}
