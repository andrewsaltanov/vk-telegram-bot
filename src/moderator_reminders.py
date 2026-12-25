"""Low-noise, durable daily reminders in the existing General topic."""
import asyncio
import logging
from datetime import datetime, timedelta, time

from general_context import configured_community

logger=logging.getLogger(__name__)


async def send_due_reminders(bot,db,config,*,now=None):
    now=now or datetime.now(config.tz)
    policy=await db.get_reminder_policy()
    if not policy["enabled"]:
        return
    communities=[c for c in await db.get_communities() if configured_community(config,c)]
    names={c["vk_id"]:c["name"] for c in communities}
    day=now.date().isoformat()
    waiting=await db.get_waiting_moderation_counts(int((now-timedelta(hours=policy["waiting_hours"])).timestamp()))
    if isinstance(waiting,dict):
        waiting=[{"community_id":k,"count":v} for k,v in waiting.items()]
    stale=[f"• {names[r['community_id']]}: {r['count']}" for r in waiting
           if r["community_id"] in names and r["count"]]
    if stale and await db.claim_reminder(f"moderation-waiting:{day}"):
        await _send(bot,config,f"🔔 Ожидают модерации более {policy['waiting_hours']} ч.\n"+
                    "\n".join(stale)+"\nОткройте /moderation в панели General.")
    if now.hour>=policy["evening_hour"]:
        tomorrow=now.date()+timedelta(days=1)
        start=datetime.combine(tomorrow,time.min,tzinfo=config.tz)
        end=datetime.combine(tomorrow+timedelta(days=1),time.min,tzinfo=config.tz)
        by_channel={}
        for c in communities:
            by_channel.setdefault(c["channel_id"],[]).append(c["name"])
        empty=[]
        for channel,labels in by_channel.items():
            queue=await db.get_channel_schedule(channel,int(start.timestamp()),int(end.timestamp()))
            if not any(r.get("status") in ("pending","processing","sending","uncertain","sent") for r in queue):
                empty.append("• "+", ".join(labels))
        if empty and await db.claim_reminder(f"tomorrow-empty:{day}"):
            await _send(bot,config,"🔔 Завтра нет запланированных публикаций в каналах:\n"+
                        "\n".join(empty)+"\nОткройте /queue или /calendar в панели General.")


async def _send(bot,config,text):
    try:
        # General already exists, no message_thread_id and no notifications.
        await bot.send_message(chat_id=config.GROUP_ID,text=text[:4000],parse_mode=None,disable_notification=True)
    except Exception as exc:
        # Durable day claim already made. Never blindly retry ambiguous send.
        logger.warning("Moderator reminder delivery not confirmed: %s",type(exc).__name__)


async def reminder_loop(bot,db,config):
    while True:
        try:
            await send_due_reminders(bot,db,config)
        except Exception as exc:
            logger.warning("Moderator reminder check failed: %s",type(exc).__name__)
        await asyncio.sleep(300)
