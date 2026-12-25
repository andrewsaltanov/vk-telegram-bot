"""
APScheduler setup.

Jobs survive bot restarts: every scheduled post is saved to DB (status='pending').
On startup, reload_pending_jobs() re-adds all pending DB records into the in-memory
scheduler. If the run_date is already past, the post is sent immediately.
"""
import asyncio
import json
import logging
import time
from datetime import datetime

from apscheduler.schedulers.asyncio import AsyncIOScheduler
from apscheduler.jobstores.memory import MemoryJobStore

import channel_comments
from keyboards import get_failed_publish_keyboard, get_published_notification_keyboard
from post_sender import send_post_to_channel
from tg_utils import safe_call
from vk_client import VKClient
from tracked_send import TrackedSender, SAFE_REJECTION

logger = logging.getLogger(__name__)

# Module-level references injected by main.py via init()
_bot = None
_db = None
_config = None
_refresh_board_fn = None
_active_tasks = set()
# The duration of the API upload is not part of the planned slot. Wait
# briefly for the actual interval rather than labelling a known no-send as uncertain.
MAX_SPACING_WAIT_SECONDS=15*60
SPACING_RECHECK_SECONDS=2


def init(bot, db, config, refresh_board_fn=None):
    global _bot, _db, _config, _refresh_board_fn
    _bot, _db, _config = bot, db, config
    _refresh_board_fn = refresh_board_fn


def create_scheduler(timezone: str) -> AsyncIOScheduler:
    return AsyncIOScheduler(
        jobstores={"default": MemoryJobStore()},
        job_defaults={"misfire_grace_time": None},
        timezone=timezone,
    )


# ── VK content pre-flight check ───────────────────────────────────────────────

async def _check_vk_content(
    record_id: int,
    post_id: int,
    community_id: int,
    vk_post_id: int,
    saved_content: dict,
    is_suggested: bool,
) -> tuple:
    """
    Fetches current VK content and compares with saved.
    Returns: (content_to_use, content_was_updated, post_was_deleted)
    Fail-open: on any error, returns saved_content unchanged.

    A suggested post can vanish from VK not because it was withdrawn, but
    because it was approved and moved onto the public wall under a different
    post id — querying its original suggested-post id then looks identical to
    a deletion. Since we can't tell the two apart from this API alone, a
    missing/deleted suggested post is never cancelled — we just publish the
    content we already captured.
    """
    if _config is None:
        return saved_content, False, False

    comm_cfg = _config.get_community_config(community_id)
    if not comm_cfg:
        return saved_content, False, False

    try:
        async with VKClient(comm_cfg.token, user_token=comm_cfg.user_token) as vk:
            post_data = await vk.fetch_post_data(community_id, vk_post_id)

        if post_data is None:
            # API error — fail-open, use saved content
            logger.warning(
                f"VK API error fetching post {vk_post_id} for record {record_id} — using saved content"
            )
            return saved_content, False, False

        if post_data == {}:
            if is_suggested:
                # Likely approved onto the wall under a different id, not deleted.
                return saved_content, False, False
            # Post was deleted from VK
            return saved_content, False, True

        # Post exists — extract fresh content and compare text
        fresh_content = VKClient.extract_post_content(post_data)
        # Preserve metadata fields added at send time
        for key in ("post_link", "author_link", "community_name"):
            fresh_content[key] = saved_content.get(key, "")

        # Canonical VK data remains separate from an editor's explicit draft.
        canonical_json = json.dumps(fresh_content, ensure_ascii=False)
        await _db.update_post_content_json(post_id, canonical_json)
        if saved_content.get("editor_override"):
            fresh_content["text"] = saved_content.get("text", "")
            fresh_content["editor_override"] = True
        if fresh_content != saved_content:
            await _db.update_scheduled_post_content_json(record_id, json.dumps(fresh_content, ensure_ascii=False))
            logger.info("VK post %s content changed — updated record %s", vk_post_id, record_id)
            return fresh_content, True, False

        return saved_content, False, False

    except Exception as e:
        logger.warning(f"Error checking VK content for record {record_id}: {e}")
        return saved_content, False, False


# ── Job function ──────────────────────────────────────────────────────────────

async def execute_scheduled_post(record_id: int):
    task=asyncio.current_task()
    _active_tasks.add(task)
    try:
        await _execute_scheduled_post(record_id)
    finally:
        _active_tasks.discard(task)


async def cancel_active_deliveries():
    tasks=[t for t in _active_tasks if t is not asyncio.current_task()]
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks,return_exceptions=True)


async def _await_scheduled_send_slot(record_id,record,*,wait_limit=MAX_SPACING_WAIT_SECONDS):
    """Never enter sending until the atomic real-delivery spacing guard allows it.

    Keep status processing while waiting: no Telegram operation has begun,
    so restart recovery can safely return it to pending. A true unknown
    external send remains separate and is never automatically retried.
    """
    deadline=time.monotonic()+max(0,wait_limit)
    logged=False
    while True:
        if record.get("policy_start_min") is not None and not record.get("manual_override"):
            from schedule_policy import inside_window
            now=int(time.time())
            policy={"start_min":record["policy_start_min"],"end_min":record["policy_end_min"],
                    "interval_min":record["policy_interval_seconds"]//60}
            if now-record["schedule_time"]>60 and not inside_window(now,policy,_config.tz):
                return "quiet_window"
        if await _db.begin_scheduled_send(record_id):
            return "started"
        current=await _db.get_scheduled_post_record(record_id)
        if not current or current["status"]!="processing":
            return "gone"
        fresh_post=await _db.get_post_by_id(record["post_id"])
        if not fresh_post or fresh_post.get("source_deleted"):
            await _db.mark_scheduled_post_cancelled(record_id)
            return "gone"
        remaining=deadline-time.monotonic()
        if remaining<=0:
            return "blocked"
        if not logged:
            logger.info("Scheduled record %s waiting for confirmed channel delivery interval",record_id)
            logged=True
        await asyncio.sleep(min(SPACING_RECHECK_SECONDS,remaining))


async def _execute_scheduled_post(record_id: int):
    """Claim the durable record before doing any external work."""
    if _bot is None or _db is None:
        logger.error("Scheduler not initialised — bot/db missing")
        return
    if not await _db.claim_scheduled_post(record_id):
        return
    record = await _db.get_scheduled_post_record(record_id)
    if not record:
        return
    orig_post = None
    content_was_updated = False
    tracker = None
    subscriber_layout={}
    try:
        # Downtime may make ads obsolete. Do not silently publish stale jobs.
        max_overdue = getattr(_config, "MAX_OVERDUE_SECONDS", 86400)
        if datetime.now().timestamp() - record["schedule_time"] > max_overdue:
            await _db.mark_scheduled_uncertain(record_id)
            logger.warning("Scheduled record %s overdue; review required",record_id)
            return
        content = json.loads(record["content_json"])
        orig_post = await _db.get_post_by_id(record["post_id"])
        if not orig_post or orig_post.get("source_deleted"):
            await _db.mark_scheduled_post_cancelled(record_id)
            return
        content, content_was_updated, post_deleted = await _check_vk_content(
            record_id=record_id,post_id=record["post_id"],community_id=orig_post["community_id"],
            vk_post_id=orig_post["vk_post_id"],saved_content=content,is_suggested=bool(record["is_suggested"]),
        )
        if post_deleted:
            await _db.mark_scheduled_post_cancelled(record_id)
            await safe_call(_bot.send_message(
                chat_id=_config.GROUP_ID,text="🚫 Публикация отменена — пост удалён на VK",
                message_thread_id=orig_post.get("tg_topic_id"),reply_to_message_id=orig_post.get("tg_message_id"),
            ),logger,"Could not send deletion notice")
            if _refresh_board_fn:
                await safe_call(_refresh_board_fn(orig_post["community_id"]),logger,"Could not refresh schedule board")
            return

        # Exact slot boundaries need not match API receipt timestamps. Wait
        # for actual spacing instead of turning a two-second drift into a
        # false uncertain delivery. Recheck quiet hours throughout the wait.
        slot=await _await_scheduled_send_slot(record_id,record)
        if slot!="started":
            if slot in ("blocked","quiet_window"):
                # No external send was started; this is a known no-send, not
                # an ambiguous delivery. Keep it available for explicit retry.
                await _db.mark_scheduled_post_failed(record_id)
                reason="достигнут конец окна публикаций" if slot=="quiet_window" else "интервал/предыдущая отправка не освободились за 15 минут"
                logger.warning("Scheduled record %s not sent: %s",record_id,slot)
                kb=get_failed_publish_keyboard(record_id)
                if orig_post.get("tg_message_id"):
                    await safe_call(_bot.edit_message_reply_markup(chat_id=_config.GROUP_ID,message_id=orig_post["tg_message_id"],reply_markup=kb),logger,"Could not set retry keyboard")
                await safe_call(_bot.send_message(
                    chat_id=_config.GROUP_ID,text=f"⚠️ Публикация не отправлена: {reason}. Выберите другое свободное время или повторите.",
                    message_thread_id=orig_post.get("tg_topic_id"),reply_to_message_id=orig_post.get("tg_message_id"),reply_markup=kb,
                ),logger,"Could not send schedule-conflict alert")
                if _refresh_board_fn:
                    await safe_call(_refresh_board_fn(orig_post["community_id"]),logger,"Could not refresh schedule board")
            return
        tracker = TrackedSender(_bot, lambda ids: _db.save_channel_message_ids(record_id,ids))
        subscriber_kwargs={}
        if record['channel_id'] in getattr(_config,'SUBSCRIBER_CHANNEL_IDS',[]):
            try:
                from public_subscriber import prepare_report_button
                markup=await prepare_report_button(_bot,_db,_config,record_id,record['channel_id'])
                subscriber_kwargs={'report_keyboard':markup,'subscriber_layout':subscriber_layout}
            except Exception as exc:
                logger.warning('Subscriber button unavailable for record %s (%s)',record_id,type(exc).__name__)
        msg_ids, continuation_text, photos_failed = await send_post_to_channel(
            bot=tracker,channel_id=record["channel_id"],content=content,is_suggested=bool(record["is_suggested"]),**subscriber_kwargs,
        )
        if not msg_ids:
            raise RuntimeError("No confirmed Telegram messages")
        await _db.save_channel_message_ids(record_id,msg_ids)
        channel_msg_id = msg_ids[0]
        # Record continuation before the final status, so restarting between
        # operations cannot cause a second channel publication.
        if continuation_text:
            await channel_comments.queue_continuation(_db,record["channel_id"],channel_msg_id,continuation_text)
        await _db.mark_scheduled_post_sent(record_id)
        logger.info("Scheduled post %s sent to channel %s",record_id,record["channel_id"])
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        # Before the send starts, no Telegram message could have been created.
        # After it starts, only an explicit rejection without prior successful
        # messages is safely retryable. Every other outcome needs review.
        safe_failure = tracker is None or (not tracker.ids and isinstance(exc,SAFE_REJECTION))
        if safe_failure:
            await _db.mark_scheduled_post_failed(record_id)
        else:
            await _db.mark_scheduled_uncertain(record_id)
        logger.error("Scheduled delivery %s failed: %s (%s)",record_id,type(exc).__name__,"retryable" if safe_failure else "uncertain")
        if orig_post and _config:
            kb=get_failed_publish_keyboard(record_id) if safe_failure else None
            if kb and orig_post.get("tg_message_id"):
                await safe_call(_bot.edit_message_reply_markup(
                    chat_id=_config.GROUP_ID,message_id=orig_post["tg_message_id"],reply_markup=kb,
                ),logger,"Could not set retry keyboard")
            await safe_call(_bot.send_message(
                chat_id=_config.GROUP_ID,
                text=("❌ Публикация не выполнена, можно повторить." if safe_failure else "⚠️ Результат отправки не подтверждён. Проверьте канал и /review перед повтором."),
                message_thread_id=orig_post.get("tg_topic_id"),reply_to_message_id=orig_post.get("tg_message_id"),reply_markup=kb,
            ),logger,"Could not send delivery alert")
        return

    # Persist known layout only after successful delivery, never infer an old
    # album from the anchor. Legacy/long discussion continuation stays unknown.
    try:
        canonical=await _db.get_post_by_id(record['post_id'])
        layout=None if continuation_text else ('single_text' if not content.get('photos') and len(msg_ids)==1 else 'complete_media')
        await _db.initialize_lifecycle_record(record_id,canonical['content_json'],layout,subscriber_layout.get('report_anchor_id'))
    except Exception as exc:
        logger.warning('Lifecycle baseline unavailable for record %s (%s)',record_id,type(exc).__name__)
    if subscriber_layout:
        try:
            from public_subscriber import finalize_report_button
            await finalize_report_button(_bot,_db,_config,record_id,subscriber_layout)
        except Exception as exc:
            logger.warning('Subscriber companion result not confirmed for record %s (%s)',record_id,type(exc).__name__)

    # Post-publication notifications never change the confirmed delivery state.
    if orig_post and _refresh_board_fn:
        await safe_call(_refresh_board_fn(orig_post["community_id"]),logger,"Could not refresh schedule board")
    try:
        community = await _db.get_community(orig_post["community_id"])
        if _config and not (community or {}).get("notifications_muted",0):
            channel_id=record["channel_id"]
            ch_id_str=str(abs(channel_id))[3:] if channel_id<0 else str(channel_id)
            link=f"https://t.me/c/{ch_id_str}/{channel_msg_id}"
            time_str=datetime.now(_config.tz).strftime("%d.%m.%Y %H:%M")
            update_line="\n📝 Данные обновились на VK" if content_was_updated else ""
            photo_line="\n⚠️ Часть или все фото не загрузились" if photos_failed else ""
            await safe_call(_bot.send_message(
                chat_id=_config.GROUP_ID,
                text=f'📢 Опубликовано в канале {time_str}{update_line}{photo_line}\n<a href="{link}">Ссылка на пост</a>',
                parse_mode="HTML",message_thread_id=orig_post.get("tg_topic_id"),
                reply_to_message_id=orig_post.get("tg_message_id"),reply_markup=get_published_notification_keyboard(record_id),
                disable_web_page_preview=True,
            ),logger,"Could not send publish notification")
    except Exception:
        logger.exception("Post-delivery notification error for %s",record_id)


# ── Startup reload ─────────────────────────────────────────────────────────────

async def reload_pending_jobs(scheduler: AsyncIOScheduler, db, now: datetime):
    """Re-add all DB-pending jobs into APScheduler after a restart."""
    records = await db.get_pending_scheduled_posts()
    for r in records:
        job_id = f"sched_{r['id']}"
        if scheduler.get_job(job_id):
            continue
        run_date = datetime.fromtimestamp(r["schedule_time"], tz=scheduler.timezone)
        scheduler.add_job(execute_scheduled_post,trigger="date",run_date=max(run_date,now),
                          args=[r["id"]],id=job_id,replace_existing=True)
        await db.update_scheduled_post_job_id(r["id"],job_id)


async def recovery_loop(scheduler,db):
    """Reconcile any pending job missing in APScheduler (including scheduling errors)."""
    while True:
        try:
            await reload_pending_jobs(scheduler,db,datetime.now(scheduler.timezone))
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Could not reconcile scheduler")
        await asyncio.sleep(30)
