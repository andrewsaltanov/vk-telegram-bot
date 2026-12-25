import asyncio
import logging
import os
import re
from datetime import datetime

from aiogram import Bot, Dispatcher
from aiogram.client.default import DefaultBotProperties
from aiogram.enums import ParseMode
from aiogram.fsm.storage.memory import MemoryStorage, SimpleEventIsolation

import schedule_board
import channel_comments
from scheduler_plans import moderation_maintenance_loop
from schedule_policy import validate_policy,defaults
from healthcheck import heartbeat
from instance_lock import exclusive_bot_instance
from config import load_config
from database import Database
from handlers import router
from long_poll import run_long_poll
from poller import VKPoller
from lifecycle import lifecycle_loop
from moderator_reminders import reminder_loop
from public_subscriber import init_subscriber_features, validate_subscriber_features, subscriber_maintenance_loop
from scheduler import create_scheduler, init as init_scheduler, reload_pending_jobs, recovery_loop, cancel_active_deliveries
from setup import setup_communities
from topic_bindings import preflight_database,TopicBindingError
from general_panel import refresh_general_panel,general_panel_loop
from daily_report import daily_report_loop
from bootstrap import load_bootstrap_manifest,parse_cutoff

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
logger = logging.getLogger(__name__)


class SecretFormatter(logging.Formatter):
    def __init__(self, fmt, secrets):
        super().__init__(fmt)
        self.secrets = sorted({str(s) for s in secrets if s}, key=len, reverse=True)

    def format(self, record):
        rendered = super().format(record)
        for secret in self.secrets:
            rendered = rendered.replace(secret, "***")
        return rendered


async def main():
    os.umask(0o077)
    config = load_config()
    validate_policy(defaults(config))
    secrets = [config.BOT_TOKEN] + [value for c in config.COMMUNITIES for value in (c.token,c.user_token)]
    for handler in logging.getLogger().handlers:
        handler.setFormatter(SecretFormatter("%(asctime)s [%(levelname)s] %(name)s: %(message)s",secrets))

    if not config.ADMIN_IDS:
        raise RuntimeError("ADMIN_IDS is required; refusing unrestricted production startup.")
    if config.BOOTSTRAP_FROM:
        parse_cutoff(config.BOOTSTRAP_FROM)
    if config.OLD_BOT_STOPPED_AT:
        parse_cutoff(config.OLD_BOT_STOPPED_AT)
    if config.DAILY_REPORT_ENABLED and not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]",config.DAILY_REPORT_TIME):
        raise RuntimeError("DAILY_REPORT_TIME must be HH:MM (local TIMEZONE).")

    # Read-only offline gate before creating/migrating files or opening the bot
    # network session. Refuse missing/ambiguous mappings, including old DB
    # group provenance and differing publication-channel IDs.
    try:
        await asyncio.to_thread(preflight_database,config,config.DB_PATH,immutable=False)
    except TopicBindingError as exc:
        logger.error("Migration preflight failed: %s",exc)
        raise
    with exclusive_bot_instance(config.DB_PATH):
        await _run_locked(config)


async def _run_locked(config):
    # Database
    db = Database(config.DB_PATH)
    await db.connect()

    # Bot & Dispatcher
    bot = Bot(
        token=config.BOT_TOKEN,
        default=DefaultBotProperties(parse_mode=ParseMode.HTML),
    )
    dp = Dispatcher(storage=MemoryStorage(),events_isolation=SimpleEventIsolation())
    dp.include_router(router)

    # APScheduler — persistent via DB, in-memory at runtime
    scheduler = create_scheduler(config.TIMEZONE)
    schedule_board.init(bot, db, config)
    init_scheduler(bot, db, config, refresh_board_fn=schedule_board.refresh_schedule_board)
    now = datetime.now(config.tz)
    # Validate exactly the stored forum topic IDs before ANY worker, panel,
    # daily report, or scheduled delivery. No topic creation is permitted.
    try:
        await setup_communities(bot, db, config)
        state=await db.initialize_bootstrap(config)
        if state:
            logger.info("Date bootstrap cutoff=%s; exclusive live boundary=%s; historical candidates require operator review or exact verified manifest",state["cutoff_ts"],state["safe_live_after"])
        imported=await load_bootstrap_manifest(db,config)
        if imported:
            logger.info("Verified history manifest imported: %s present, %s exact absences, %s authorized for release",imported["positive"],imported["absent"],imported["release_allowed"])
        await db.recover_deliveries()
        await init_subscriber_features(db)
        if getattr(config,'SUBSCRIBER_CHANNEL_IDS',[]):
            await validate_subscriber_features(bot,config)
    except BaseException:
        await db.close()
        await bot.session.close()
        raise
    try:
        await refresh_general_panel(bot,db,config)
    except asyncio.CancelledError:
        await db.close()
        await bot.session.close()
        raise
    except Exception:
        logger.warning("General panel initialization failed; background worker will check safely")
    await reload_pending_jobs(scheduler, db, now)
    scheduler.start()
    logger.info("APScheduler started")

    # VK Bots Long Poll uses each community's own group token (not the shared
    # VK_USER_TOKEN wall.get relies on), so it's independent of VK_POLLING_ENABLED
    # and keeps running even while the wall.get-based poller is paused (e.g. the
    # user token got flood-controlled/blocked account-wide) — the listeners only
    # need handle_new_published_post() on the poller instance, not poller.start().
    poller = VKPoller(bot=bot, db=db, config=config, scheduler=scheduler)
    poller_task = None
    if config.POLL_ENABLED:
        poller_task = asyncio.create_task(poller.start())
    else:
        logger.warning(
            "VK wall.get polling disabled (VK_POLLING_ENABLED=false) — the "
            "suggested-queue poll and published safety-net poll (deletion "
            "detection) are off, but VK Bots Long Poll still delivers new "
            "published posts, and the bot still handles Telegram commands and "
            "fires already-scheduled publications."
        )
    long_poll_tasks = [
        asyncio.create_task(run_long_poll(comm_cfg, poller))
        for comm_cfg in config.COMMUNITIES
    ]

    monitored_tasks = long_poll_tasks + [
        asyncio.create_task(poller.delivery_loop(), name="inbound_delivery"),
        asyncio.create_task(channel_comments.continuation_loop(bot,db,config),name="continuations"),
        asyncio.create_task(recovery_loop(scheduler,db),name="scheduler_recovery"),
        asyncio.create_task(moderation_maintenance_loop(bot,db,config),name="moderation_maintenance"),
        asyncio.create_task(general_panel_loop(bot,db,config),name="general_panel"),
    ]
    monitored_tasks.append(asyncio.create_task(reminder_loop(bot,db,config),name='moderator_reminders'))
    if getattr(config,'LIFECYCLE_ENABLED',True):
        monitored_tasks.append(asyncio.create_task(lifecycle_loop(bot,db,config),name='lifecycle'))
    if getattr(config,'SUBSCRIBER_CHANNEL_IDS',[]):
        monitored_tasks.append(asyncio.create_task(subscriber_maintenance_loop(bot,db,config),name='subscriber_maintenance'))
    if poller_task:
        monitored_tasks.append(poller_task)
    if config.DAILY_REPORT_ENABLED:
        monitored_tasks.append(asyncio.create_task(daily_report_loop(bot,db,config),name="daily_report"))
    health_task = asyncio.create_task(heartbeat(lambda: all(not task.done() for task in monitored_tasks)),name="health")
    polling_task = asyncio.create_task(dp.start_polling(bot, db=db, config=config, scheduler=scheduler),name="telegram")
    tasks = monitored_tasks + [health_task,polling_task]
    logger.info("Bot is running. Press Ctrl+C to stop.")
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        if polling_task in done:
            await polling_task
        else:
            for task in done:
                if not task.cancelled() and task.exception():
                    raise RuntimeError(f"Critical task {task.get_name()} failed") from task.exception()
            raise RuntimeError("Critical worker stopped unexpectedly")
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks,return_exceptions=True)
        scheduler.shutdown(wait=False)
        await cancel_active_deliveries()
        await db.close()
        await bot.session.close()
        logger.info("Bot stopped.")


if __name__ == "__main__":
    asyncio.run(main())
