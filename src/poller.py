"""
VK polling loop: fetch new posts, detect deletions, sync to Telegram topics.
Each community uses its own VK token and posts to its own Telegram channel.
"""
import asyncio
import json
import logging
import time

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest

from apscheduler.jobstores.base import JobLookupError
from apscheduler.schedulers.asyncio import AsyncIOScheduler

import channel_comments
from config import Config
from database import Database, message_ids
from keyboards import get_schedule_keyboard
from post_sender import send_vk_post_to_topic
from tg_utils import safe_call
from vk_client import VKClient
from tracked_send import TrackedSender, SAFE_REJECTION
import runtime_status
from moderation_quality_warning import warn_about_quality


logger = logging.getLogger(__name__)

# Delays between VK API calls to stay under VK's rate limit (error 6/29 = "too many requests").
BETWEEN_COMMUNITIES_DELAY = 1
BETWEEN_WALL_TYPES_DELAY = 0.5
BETWEEN_SENT_POSTS_DELAY = 2
BETWEEN_DELETION_CHECKS_DELAY = 1
BETWEEN_JOB_CANCELS_DELAY = 0.1

# Cap on post_exists() calls per _check_deletions() invocation. A community with
# a large deletion backlog (e.g. after fixing a detection bug) can otherwise stall
# an entire poll cycle for tens of minutes, delaying new-post detection for every
# community. Excess candidates are simply picked up again on the next poll cycle.
# BETWEEN_DELETION_CHECKS_DELAY already paces the actual VK API call rate, so
# raising this cap only affects how much of a large backlog drains per cycle,
# not how fast individual calls fire. Kept low because each call also counts
# against VK's Sept 2026 monthly quota (10,000 calls/month unverified) — a full
# backlog drain at the old cap of 100 could burn a big chunk of the month's
# budget in a single poll cycle.
MAX_DELETION_CHECKS_PER_CYCLE = 20

# Consecutive poll failures (VK API/network errors, not "no new posts") for a
# single community before we alert the admins — avoids alerting on one-off blips.
POLL_FAIL_ALERT_THRESHOLD = 3

# How long a stored post stays eligible for deletion checking. Communities where
# suggested-post submissions vastly outnumber owner posts share VK's global wall
# post-id counter with those submissions, so the last 50 owner posts can span a
# huge id range — min_vk_id (see _check_deletions) then stays far below almost
# the entire post history forever, turning it into a permanent, ever-growing
# deletion-check backlog (observed in production: a post from ~6 months ago was
# still being re-checked every single poll cycle). Moderation removals happen
# shortly after publication in practice, so bounding by age keeps the candidate
# pool small without missing real deletions.
MAX_DELETION_CHECK_AGE_SECONDS = 7 * 24 * 3600


class VKPoller:
    def __init__(self, bot: Bot, db: Database, config: Config, scheduler: AsyncIOScheduler):
        self.bot = bot
        self.db = db
        self.config = config
        self.scheduler = scheduler
        self.running = False
        self._delivery_lock = asyncio.Lock()
        self._blocked_topics = set()
        self._published_catchup_requested = set()
        # (community_id, post_type) -> consecutive VK API/network failures.
        # In-memory only (resets on restart) — this only paces admin alerts,
        # nothing depends on it surviving a restart.
        self._poll_fail_counts: dict[tuple[int, str], int] = {}

    async def start(self):
        self.running = True
        logger.info(
            f"VK Poller started (suggested interval={self.config.POLL_INTERVAL}s, "
            f"published safety-net interval={self.config.PUBLISHED_SAFETY_POLL_INTERVAL}s, "
            f"communities={[c.group_id for c in self.config.COMMUNITIES]})"
        )
        tick = 0
        while self.running:
            try:
                await self._poll_all(check_published=self._should_check_published(tick))
            except Exception as e:
                logger.error(f"Polling cycle error: {e}", exc_info=True)
            tick += 1
            await asyncio.sleep(self.config.POLL_INTERVAL)

    def stop(self):
        self.running = False

    def _published_check_every_n_ticks(self) -> int:
        return max(1, self.config.PUBLISHED_SAFETY_POLL_INTERVAL // self.config.POLL_INTERVAL)

    def _should_check_published(self, tick: int) -> bool:
        return tick % self._published_check_every_n_ticks() == 0

    # ── Main cycle ────────────────────────────────────────────────────────────

    async def _poll_all(self, check_published: bool):
        communities = await self.db.get_communities()
        for community in communities:
            # Get per-community VK token from config
            comm_cfg = self.config.get_community_config(community["vk_id"])
            if not comm_cfg:
                logger.warning(f"No config for community {community['vk_id']}, skipping.")
                continue
            try:
                async with VKClient(comm_cfg.token, user_token=comm_cfg.user_token) as vk:
                    await self._poll_community(vk, community, check_published)
            except Exception as e:
                logger.error(
                    f"Error polling community {community['vk_id']}: {e}", exc_info=True
                )
            await asyncio.sleep(BETWEEN_COMMUNITIES_DELAY)


    def request_published_catchup(self, group_id: int):
        # A lost Long Poll cursor requests a bounded wall scan at the next
        # normal polling tick (never overrides an explicitly paused poller).
        self._published_catchup_requested.add(group_id)

    async def _poll_community(self, vk: VKClient, community: dict, check_published: bool):
        # "published" now arrives in real time via VK Bots Long Poll (see
        # long_poll.py) — this periodic check only runs occasionally, as a
        # deletion-detection safety net and catch-up for anything Long Poll missed.
        group_id=community["vk_id"]
        requested=group_id in self._published_catchup_requested
        bootstrap_lane=await self.db.get_bootstrap_lane(group_id,"published")
        if check_published or requested or (bootstrap_lane and bootstrap_lane["status"]=="scanning") or await self.db.get_catchup(group_id, "published"):
            self._published_catchup_requested.discard(group_id)
            await self._poll_wall(vk, community, "published")
            await asyncio.sleep(BETWEEN_WALL_TYPES_DELAY)
        await self._poll_wall(vk, community, "suggested")

    # ── Entry point for the Long Poll listener (long_poll.py) ────────────────

    async def handle_new_published_post(self, vk_id: int, post: dict) -> None:
        """Called by long_poll.py when VK delivers a wall_post_new event."""
        community = await self.db.get_community(vk_id)
        if not community:
            logger.warning(f"Long Poll wall_post_new for unknown community {vk_id}, ignoring.")
            return
        post_id = post.get("id")
        if type(post_id) is not int or post_id<=0:
            logger.warning("wall_post_new for %s has no usable post id", vk_id)
            return
        # The Long Poll cursor is NOT the wall scan watermark. Updating a
        # shared high-water mark with a single event can skip intervening posts.
        await self._send_post(community, post, community.get("published_topic_id"), "published")

    # ── Wall polling ──────────────────────────────────────────────────────────

    async def _poll_wall(self, vk: VKClient, community: dict, post_type: str):
        community_id = community["vk_id"]
        topic_id = community.get("published_topic_id" if post_type == "published" else "suggested_topic_id")
        bootstrap=await self.db.get_bootstrap_state()
        if bootstrap:
            lane=await self.db.get_bootstrap_lane(community_id,post_type)
            if lane and lane["status"]=="scanning":
                return await self._bootstrap_scan(vk,community,post_type,topic_id,bootstrap,lane)
        key = "last_post_id" if post_type == "published" else "last_suggest_id"
        watermark = community.get(key) or 0
        fetch = vk.get_wall_posts if post_type == "published" else vk.get_suggested_posts
        fail_key = (community_id, post_type)
        page_size, stride = 50, 40   # overlap pages to tolerate normal feed movement
        state = await self.db.get_catchup(community_id, post_type) if watermark else None
        offset = state["next_offset"] if state else 0
        base = state["base_id"] if state else watermark
        high = state["high_id"] if state else watermark
        first_page = None

        for _ in range(self.config.VK_CATCHUP_MAX_PAGES):
            posts = await fetch(community_id, count=page_size, offset=offset)
            if posts is None:
                runtime_status.note(community_id, post_type, False)
                await self._note_poll_failure(community, post_type, fail_key)
                return
            runtime_status.note(community_id, post_type, True)
            await self._note_poll_recovery(community, post_type, fail_key)
            posts = [p for p in posts if isinstance(p,dict) and type(p.get("id")) is int and p["id"]>0]
            posts.sort(key=lambda p: (p["date"] if type(p.get("date")) is int else 0, p["id"]))
            if offset == 0:
                first_page = posts
                high = max((p["id"] for p in posts), default=watermark)
                high = max(high, watermark)
            if watermark == 0:
                # The deliberate initial limit does not flood the workgroup.
                n = self.config.INITIAL_POSTS_COUNT if getattr(self.config,"ALLOW_INITIAL_BACKFILL",False) else 0
                selected = posts if bootstrap else (posts[-n:] if n > 0 else [])
                for post in selected:
                    await self._send_post(community, post, topic_id, post_type)
                if high:
                    await self.db.update_community_last_id(community_id, post_type, high)
                break

            for post in posts:
                # After the date bootstrap, continue checking all fetched
                # first-page records by source date so a late/out-of-order
                # low VK id cannot bypass cutoff or be ignored.
                if (bootstrap and offset==0) or base < post["id"] <= high:
                    await self._send_post(community, post, topic_id, post_type)

            # An old pinned item alone is not proof of reaching the boundary.
            # Do one extra older page where necessary. Empty pages terminate.
            if not posts or all(p["id"] <= base for p in posts):
                await self.db.update_community_last_id(community_id, post_type, high)
                await self.db.clear_catchup(community_id, post_type)
                break
            offset += stride
            await self.db.save_catchup(community_id, post_type, base, high, offset)
            await asyncio.sleep(BETWEEN_WALL_TYPES_DELAY)
        else:
            logger.info("Catch-up for %s/%s paused at offset %s (bounded API budget)", community_id, post_type, offset)

        if first_page is not None:
            await self._check_deletions(vk, community, post_type, {p["id"] for p in first_page})

    async def _bootstrap_scan(self,vk,community,post_type,topic_id,state,lane):
        """One-time date scan ignores legacy IDs and persists bounded page progress.

        Overlap tolerates normal feed movement. A pinned old item is not a
        boundary. Two fully older pages or an empty result finish the scan;
        unknown dates are quarantined and never used as boundary evidence.
        """
        community_id=community["vk_id"]
        fetch=vk.get_wall_posts if post_type=="published" else vk.get_suggested_posts
        key=(community_id,post_type)
        cutoff=state["cutoff_ts"]
        offset=lane["next_offset"];head=lane["head_high_id"];older=lane["older_pages"]
        for _ in range(self.config.VK_CATCHUP_MAX_PAGES):
            posts=await fetch(community_id,count=50,offset=offset)
            if posts is None:
                runtime_status.note(community_id,post_type,False)
                await self._note_poll_failure(community,post_type,key)
                return
            runtime_status.note(community_id,post_type,True)
            await self._note_poll_recovery(community,post_type,key)
            valid=[p for p in posts if isinstance(p,dict) and type(p.get("id")) is int and p["id"]>0]
            if offset==0:
                head=max((p["id"] for p in valid),default=0)
            for post in sorted(valid,key=lambda p:(p.get("date") if type(p.get("date")) is int else 0,p["id"])):
                await self._send_post(community,post,topic_id,post_type)
            # If VK returned only malformed items, do not claim a finished
            # scan. Preserve pagination progress, leaving source records untrusted.
            real=[p for p in valid if not p.get("is_pinned")]
            if real and all(type(p.get("date")) is int and 0<p["date"]<cutoff for p in real) and len(valid)==len(posts):
                older+=1
            else:
                older=0
            if not posts or older>=2:
                await self.db.finish_bootstrap_lane(community_id,post_type,head)
                logger.info("Date bootstrap complete VK %s/%s; cutoff=%s; head=%s",community_id,post_type,cutoff,head)
                return
            offset+=40
            await self.db.save_bootstrap_progress(community_id,post_type,offset,head,older)
            await asyncio.sleep(BETWEEN_WALL_TYPES_DELAY)
        logger.info("Date bootstrap VK %s/%s paused at offset %s (bounded page budget)",community_id,post_type,offset)

    # ── Poll failure tracking / admin alerts ─────────────────────────────────────

    async def _note_poll_failure(self, community: dict, post_type: str, fail_key: tuple):
        count = self._poll_fail_counts.get(fail_key, 0) + 1
        self._poll_fail_counts[fail_key] = count
        if count == POLL_FAIL_ALERT_THRESHOLD:
            label = "публикаций" if post_type == "published" else "предложки"
            await safe_call(
                self.bot.send_message(
                    chat_id=self.config.GROUP_ID,
                    text=(
                        f"⚠️ Сообщество «{community.get('name', community['vk_id'])}» "
                        f"({label}): ошибка опроса VK {count} циклов подряд — "
                        "проверьте токен/доступ."
                    ),
                ),
                logger,
                "Could not send poll-failure alert",
            )

    async def _note_poll_recovery(self, community: dict, post_type: str, fail_key: tuple):
        count = self._poll_fail_counts.pop(fail_key, 0)
        if count >= POLL_FAIL_ALERT_THRESHOLD:
            label = "публикаций" if post_type == "published" else "предложки"
            await safe_call(
                self.bot.send_message(
                    chat_id=self.config.GROUP_ID,
                    text=(
                        f"✅ Опрос VK для «{community.get('name', community['vk_id'])}» "
                        f"({label}) восстановлен."
                    ),
                ),
                logger,
                "Could not send poll-recovery notice",
            )

    # ── Deletion check ────────────────────────────────────────────────────────

    async def _check_deletions(
        self,
        vk: VKClient,
        community: dict,
        post_type: str,
        current_vk_ids: set,
    ):
        if not current_vk_ids:
            return
        if post_type == "suggested":
            # A suggested post vanishes from wall.get(filter=suggests) both when it's
            # withdrawn/deleted AND when it's approved onto the public wall (often
            # under a different post id) — post_exists() can't tell those apart, so
            # we never auto-clean-up suggested posts here. Confirmed in production:
            # a suggested post got marked "deleted" and its message/DB row removed
            # just 11 minutes after being posted, almost certainly because it was
            # approved, not withdrawn. Published posts don't have this ambiguity.
            return
        # Only check posts that fall within the ID range VK returned.
        # Posts older than the batch's oldest ID can't appear in a 50-post fetch,
        # so calling post_exists() for them every cycle burns API quota needlessly.
        min_vk_id = min(current_vk_ids)
        min_created_at = time.time() - MAX_DELETION_CHECK_AGE_SECONDS
        stored_posts = await self.db.get_posts_by_community(
            community["vk_id"], post_type
        )
        bootstrap=await self.db.get_bootstrap_state()
        candidates = [
            s for s in stored_posts
            if (not bootstrap or (s["id"]>=1000000000 and s.get("source_date") is not None and s["source_date"]>=bootstrap["cutoff_ts"]))
            and s["vk_post_id"] >= min_vk_id
            and s["vk_post_id"] not in current_vk_ids
            and s["created_at"] >= min_created_at
        ]
        candidates.sort(key=lambda s: s["vk_post_id"])  # oldest first — drain backlog in order

        to_check = candidates[:MAX_DELETION_CHECKS_PER_CYCLE]
        deferred = len(candidates) - len(to_check)
        if deferred:
            logger.info(
                f"Deletion check for community {community['vk_id']} ({post_type}): "
                f"{deferred} candidate(s) deferred to next cycle"
            )

        for stored in to_check:
            exists = await vk.post_exists(community["vk_id"], stored["vk_post_id"])
            if not exists:
                await self._handle_deleted(stored)
            await asyncio.sleep(BETWEEN_DELETION_CHECKS_DELAY)

    # ── Send single post ──────────────────────────────────────────────────────

    async def _send_post(self, community: dict, post: dict, topic_id: int | None, post_type: str):
        """Persist first; a dedicated worker delivers independent of VK availability."""
        community_id = community["vk_id"]
        content = VKClient.extract_post_content(post)
        content["author_link"] = VKClient.get_author_link(post, community_id)
        content["post_link"] = VKClient.get_post_link(community_id, post["id"])
        content["community_name"] = community.get("name", "")
        content_json=json.dumps(content,ensure_ascii=False)
        if await self.db.get_bootstrap_state():
            await self.db.save_bootstrap_candidate(post["id"],community_id,post_type,topic_id,content_json,post.get("date"))
        else:
            await self.db.save_post_get_id(
                vk_post_id=post["id"], community_id=community_id,post_type=post_type,
                tg_topic_id=topic_id,content_json=content_json,
            )

    async def delivery_loop(self):
        while True:
            try:
                await self.db.release_bootstrap_deferred()
                for row in await self.db.get_due_source_deletions():
                    async with self._delivery_lock:
                        await self._remove_source_messages(row)
                due = await self.db.get_due_deliveries()
                for row in due:
                    await self._deliver_post(row)
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.exception("Inbound delivery cycle failed; queue remains durable")
            await asyncio.sleep(2)

    async def _deliver_post(self, row: dict):
        async with self._delivery_lock:
            community = await self.db.get_community(row["community_id"])
            if not community or not self.config.get_community_config(row["community_id"]):
                await self.db.defer_post_delivery(row["id"],300)
                return
            topic_key = "published_topic_id" if row["post_type"] == "published" else "suggested_topic_id"
            topic_id = community.get(topic_key)
            lane=(row["community_id"],row["post_type"])
            if not topic_id or lane in self._blocked_topics:
                if lane not in self._blocked_topics:
                    logger.error("Missing existing topic mapping VK %s/%s. Delivery deferred; no topic will be created. Repair binding manually.",*lane)
                    self._blocked_topics.add(lane)
                await self.db.defer_post_delivery(row["id"],300)
                return
            if row.get("tg_topic_id")!=topic_id:
                # The durable delivery record belongs to a different topic.
                # Never silently retarget even if an administrator changed config.
                if await self.db.claim_post_delivery(row["id"],row.get("tg_topic_id")):
                    await self.db.set_post_delivery(row["id"],"uncertain")
                logger.error("Delivery #%s references a different topic; manual review required; no resend.",row["id"])
                return
            post_id = row["id"]
            if not await self.db.claim_post_delivery(post_id, topic_id):
                return
            try:
                content=json.loads(row["content_json"])
                if not isinstance(content,dict):
                    raise ValueError("Invalid content")
            except (TypeError,ValueError):
                await self.db.set_post_delivery(post_id,"failed")
                logger.error("Corrupt inbound content for record %s",post_id)
                return
            tracker = TrackedSender(
                self.bot, lambda ids: self.db.save_post_message_ids(post_id, ids)
            )
            try:
                ids = await send_vk_post_to_topic(
                    bot=tracker, chat_id=self.config.GROUP_ID, thread_id=topic_id,
                    content=content, keyboard=get_schedule_keyboard(post_id),
                    is_suggested=row["post_type"] == "suggested", post_db_id=post_id,
                )
                if not ids:
                    raise RuntimeError("No confirmed Telegram messages")
                await self.db.save_post_message_ids(post_id, ids)
                await self.db.set_post_delivery(post_id, "sent")
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                # Only a definitive Telegram rejection with no successful
                # messages is safely retryable. If any send succeeded, or
                # the response is ambiguous, pause for review instead.
                status = "uncertain"
                next_attempt = 0
                attempts = row.get("delivery_attempts", 0) + 1
                if isinstance(exc, SAFE_REJECTION) and not tracker.ids:
                    missing_topic = isinstance(exc, TelegramBadRequest) and any(x in str(exc).lower() for x in ("thread","topic_closed","topic not found","topic closed"))
                    if missing_topic:
                        self._blocked_topics.add(lane)
                        status = "failed"
                        logger.error("Existing topic %s rejected delivery for VK %s/%s; binding retained, lane paused until restart after manual verification.",topic_id,*lane)
                    elif attempts < self.config.DELIVERY_MAX_ATTEMPTS:
                        status = "pending"
                        next_attempt = int(time.time()) + min(3600,self.config.DELIVERY_RETRY_SECONDS * 2 ** (attempts-1))
                    else:
                        status = "failed"
                await self.db.set_post_delivery(post_id, status, next_attempt)
                logger.warning("Post %s delivery %s (%s)",post_id,status,type(exc).__name__)
                if status in ("failed", "uncertain") and lane not in self._blocked_topics:
                    await safe_call(self.bot.send_message(
                        chat_id=self.config.GROUP_ID,
                        text=f"⚠️ Пост #{post_id} не подтверждён ({status}). Проверьте /review перед повтором.",
                        message_thread_id=topic_id,
                    ),logger,"Could not notify delivery review")
            else:
                # Supplemental private-forum warning is deliberately outside
                # the durable send transaction and does not change delivery state.
                await warn_about_quality(self.bot,self.db,self.config,post_id)

    # ── Handle deletion ───────────────────────────────────────────────────────

    async def _handle_deleted(self, stored_post: dict):
        post_id = stored_post["id"]
        vk_post_id = stored_post["vk_post_id"]
        community_id = stored_post["community_id"]

        logger.info(
            f"VK post {vk_post_id} (community {community_id}) deleted — cleaning up."
        )

        async with self._delivery_lock:
            stored_post = await self.db.get_post_by_id(post_id)
            if not stored_post or stored_post.get("source_deleted"):
                return
            # Keep source/schedule history to avoid resurrecting deleted posts.
            await self.db.mark_post_source_deleted(post_id)
            # Keep the moderator source message for a confirmed public
            # publication; the independent lifecycle review owns any explicit
            # decision about the published channel record.
            sent=await self.db.get_sent_channel_post_for_vk_id(vk_post_id,community_id)
            if sent:
                await self.db.complete_source_deletion(post_id,True)
            else:
                await self._remove_source_messages(stored_post)
            for sched in await self.db.get_pending_scheduled_for_post(post_id):
                if await self.db.mark_scheduled_post_cancelled(sched["id"]):
                    if sched.get("job_id"):
                        try:
                            self.scheduler.remove_job(sched["job_id"])
                        except JobLookupError:
                            pass

    async def _remove_source_messages(self, row: dict):
        bootstrap=await self.db.get_bootstrap_state()
        if bootstrap and (row["id"]<1000000000 or row.get("source_date") is None or row["source_date"]<bootstrap["cutoff_ts"]):
            logger.warning("Historical deletion #%s left untouched in date bootstrap",row["id"])
            await self.db.complete_source_deletion(row["id"],True)
            return
        community=await self.db.get_community(row["community_id"])
        topic_key="published_topic_id" if row["post_type"]=="published" else "suggested_topic_id"
        if not community or not row.get("tg_topic_id") or community.get(topic_key)!=row.get("tg_topic_id"):
            logger.error("Historical source deletion #%s refers to an unverified topic; refusing Telegram message deletion.",row["id"])
            await self.db.complete_source_deletion(row["id"],True)
            return
        done=True
        for msg_id in message_ids(row,"tg_message_ids","tg_message_id"):
            try:
                await self.bot.delete_message(chat_id=self.config.GROUP_ID,message_id=msg_id)
            except TelegramBadRequest as exc:
                if "message to delete not found" not in str(exc).lower():
                    done=False
                    logger.warning("Could not delete message %s: %s",msg_id,type(exc).__name__)
            except Exception:
                done=False
                logger.exception("Could not delete message %s",msg_id)
        await self.db.complete_source_deletion(row["id"],done)
