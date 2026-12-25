
"""Bridge pure plan calculations, atomic database commits and APScheduler/UI."""
import asyncio
import logging
import time
from datetime import datetime
from apscheduler.jobstores.base import JobLookupError
from schedule_policy import build_plan, defaults
from database import ScheduleConflict
from scheduler import execute_scheduled_post
from keyboards import get_scheduled_badge,get_schedule_keyboard
from schedule_board import refresh_schedule_board
from tg_utils import safe_call

logger=logging.getLogger(__name__)


async def preview_plan(db, config, channel_id, action, *, post_ids=None, record_ids=None,
                       target_time=None, earliest=None, override=False):
    """No mutation. A snapshot of exact proposed changes expires after three minutes."""
    now=int(time.time())
    state=await db.get_channel_plan_state(channel_id,list(post_ids or []),defaults(config),now)
    return build_plan(state,config,channel_id,action,post_ids=post_ids,record_ids=record_ids,
                      target_time=target_time,earliest=earliest,override=override,created_at=now)


async def _install_jobs(db,scheduler,config,result):
    for item in result:
        if item.get("old_record_id"):
            old_job=item.get("old_job_id") or f"sched_{item['old_record_id']}"
            try:
                scheduler.remove_job(old_job)
            except JobLookupError:
                pass
            except Exception:
                logger.warning("Could not remove cancelled job %s; database claim prevents sending",old_job)
    for item in result:
        record_id=item["record_id"]
        job_id=f"sched_{record_id}"
        date=datetime.fromtimestamp(item["schedule_time"],config.tz)
        try:
            scheduler.add_job(execute_scheduled_post,trigger="date",run_date=date,
                              args=[record_id],id=job_id,replace_existing=True)
            await db.update_scheduled_post_job_id(record_id,job_id)
        except Exception:
            logger.exception("Plan record %s saved; recovery worker will enqueue",record_id)
    return result


async def apply_plan(db,scheduler,config,plan,moderator_id):
    """Revalidate the whole preview and atomically commit, or do nothing."""
    result=await db.apply_channel_plan(plan,config,moderator_id)
    return await _install_jobs(db,scheduler,config,result)


async def schedule_direct(db,scheduler,config,channel_id,action,post_id,moderator_id,target_time=None,*,expected_reservation=None):
    """One click for next free slot or an explicit in-window time without shifts."""
    result=await db.direct_channel_schedule(config,channel_id,action,post_id,moderator_id,target_time,**({"expected_reservation":expected_reservation} if expected_reservation is not None else {}))
    return await _install_jobs(db,scheduler,config,result)


async def sync_plan_ui(bot,db,config,result):
    communities=set()
    channels=set()
    for item in result:
        post=await db.get_post_by_id(item["post_id"])
        if not post:
            continue
        communities.add(post["community_id"])
        community=await db.get_community(post["community_id"])
        if community:
            channels.add(community["channel_id"])
        if post.get("tg_message_id"):
            await safe_call(bot.edit_message_reply_markup(
                chat_id=config.GROUP_ID,message_id=post["tg_message_id"],
                reply_markup=get_scheduled_badge(post["id"],item["schedule_time"],config.TIMEZONE,record_id=item["record_id"]),
            ),logger,"Could not update original post schedule badge")
    # Communities can share one Telegram channel; refresh all boards bound to it.
    for c in await db.get_communities():
        if c.get("channel_id") in channels:
            communities.add(c["vk_id"])
    for community_id in communities:
        await safe_call(refresh_schedule_board(community_id),logger,"Could not refresh schedule board")

async def moderation_maintenance_loop(bot,db,config):
    """Release deferred work and refresh schedule boards on a separate timer."""
    while True:
        try:
            rows=await db.release_due_moderation()
            for row in rows:
                if row.get("tg_message_id"):
                    await safe_call(bot.edit_message_reply_markup(
                        chat_id=config.GROUP_ID,message_id=row["tg_message_id"],
                        reply_markup=get_schedule_keyboard(row["id"]),
                    ),logger,"Could not restore deferred post keyboard")
            for c in await db.get_communities():
                if config.get_community_config(c["vk_id"]):
                    await safe_call(refresh_schedule_board(c["vk_id"]),logger,"Could not update periodic schedule board")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Moderator maintenance cycle failed")
        await asyncio.sleep(300)
