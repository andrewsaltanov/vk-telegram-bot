"""
VK Bots Long Poll listener — one instance per community, detects new
published wall posts (wall_post_new) in near-real-time.

Runs as a standalone asyncio task alongside the bot's Telegram polling and
VK poller (wired up in main.py). See:
docs/superpowers/specs/2026-09-17-vk-long-poll-design.md
"""
import asyncio
import logging
from urllib.parse import urlsplit,urlunsplit

import aiohttp
import runtime_status

logger = logging.getLogger(__name__)

LONG_POLL_WAIT_SECONDS = 25
RECONNECT_DELAY_SECONDS = 5


async def _get_long_poll_session(
    session: aiohttp.ClientSession, token: str, group_id: int
) -> dict | None:
    params = {"group_id": abs(group_id), "v": "5.199", "access_token": token}
    try:
        async with session.get(
            "https://api.vk.com/method/groups.getLongPollServer",
            params=params,
            timeout=aiohttp.ClientTimeout(total=15),
        ) as resp:
            data = await resp.json()
        if "error" in data:
            logger.error("groups.getLongPollServer failed for group %s: code=%s",group_id,data["error"].get("error_code"))
            return None
        resp_data = data.get("response") or {}
        if not all(k in resp_data for k in ("key", "server", "ts")):
            logger.error(
                f"groups.getLongPollServer returned unusable session for group {group_id}"
            )
            return None
        raw=str(resp_data['server'])
        address=urlsplit(raw if '://' in raw else 'https://'+raw)
        if address.scheme not in ('http','https') or not address.hostname or address.username or address.password or address.fragment:
            logger.warning('Long Poll endpoint rejected for group %s',group_id)
            return None
        # Never send the VK Long Poll session key over cleartext HTTP.
        resp_data['server']=urlunsplit(('https',address.netloc,address.path,address.query,''))
        return resp_data
    except Exception as e:
        logger.warning(
            f"groups.getLongPollServer network error for group {group_id}: "
            f"{type(e).__name__}"
        )
        return None


async def run_long_poll(comm_cfg, poller) -> None:
    group_id = comm_cfg.group_id
    token = comm_cfg.token
    async with aiohttp.ClientSession() as session:
        lp_session = None
        reconnect_delay = RECONNECT_DELAY_SECONDS
        while True:
            if lp_session is None:
                lp_session = await _get_long_poll_session(session, token, group_id)
                if lp_session is None:
                    runtime_status.note(group_id,"long_poll",False)
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay=min(300,reconnect_delay*2)
                    continue

            try:
                async with session.get(
                    lp_session["server"],
                    params={
                        "act": "a_check",
                        "key": lp_session["key"],
                        "ts": lp_session["ts"],
                        "wait": LONG_POLL_WAIT_SECONDS,
                    },
                    timeout=aiohttp.ClientTimeout(total=LONG_POLL_WAIT_SECONDS + 10),
                ) as resp:
                    # a_check's response content-type isn't guaranteed to be
                    # application/json on VK's long-poll host — skip the strict
                    # check so a wrong header doesn't masquerade as a network error.
                    data = await resp.json(content_type=None)
            except asyncio.CancelledError:
                raise
            except Exception as e:
                logger.warning(
                    f"Long Poll network error for group {group_id}: "
                    f"{type(e).__name__}"
                )
                # The session itself may be the cause (e.g. a broken "server"
                # value) — don't silently keep retrying with the same state
                # forever; discard it and re-fetch a fresh one next iteration.
                runtime_status.note(group_id,"long_poll",False)
                poller.request_published_catchup(group_id)
                lp_session = None
                await asyncio.sleep(reconnect_delay)
                reconnect_delay=min(300,reconnect_delay*2)
                continue

            try:
                failed = data.get("failed")
                if failed == 1:
                    # History gap — VK supplies a fresh ts to resume from, same session.
                    runtime_status.note(group_id,"long_poll",False,"history_gap")
                    poller.request_published_catchup(group_id)
                    changed_ts=data["ts"]
                    if changed_ts==lp_session["ts"]:
                        lp_session=None
                        await asyncio.sleep(reconnect_delay)
                        reconnect_delay=min(300,reconnect_delay*2)
                    else:
                        lp_session["ts"]=changed_ts
                    continue
                if failed in (2, 3):
                    # Key expired (2) or session data lost (3) — both need a fresh session.
                    logger.info(
                        f"Long Poll session for group {group_id} expired (failed={failed}), reconnecting"
                    )
                    runtime_status.note(group_id,"long_poll",False)
                    poller.request_published_catchup(group_id)
                    lp_session = None
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay=min(300,reconnect_delay*2)
                    continue
                if failed:
                    logger.error(f"Long Poll unexpected failure for group {group_id}: code={failed}")
                    runtime_status.note(group_id,"long_poll",False,"unexpected_failure")
                    poller.request_published_catchup(group_id)
                    lp_session = None
                    await asyncio.sleep(reconnect_delay)
                    reconnect_delay=min(300,reconnect_delay*2)
                    continue

                next_ts = data["ts"]
                updates = data.get("updates", [])
                if not isinstance(updates,list):
                    raise ValueError("updates not a list")
            except Exception as e:
                # Valid JSON but the wrong shape (e.g. not a dict, or missing
                # expected keys) — treat like a network/protocol error.
                logger.warning(f"Long Poll malformed response for group {group_id}: {e}")
                runtime_status.note(group_id,"long_poll",False)
                poller.request_published_catchup(group_id)
                lp_session = None
                await asyncio.sleep(reconnect_delay)
                reconnect_delay=min(300,reconnect_delay*2)
                continue

            persisted = True
            for update in updates:
                if not isinstance(update,dict) or update.get("type") != "wall_post_new":
                    continue
                post = update.get("object") or {}
                if not isinstance(post,dict):
                    continue
                # wall.get(filter="owner") — the path this replaces — returns only
                # community-authored published posts. wall_post_new fires for
                # suggests, postponed posts, and third-party wall posts too; those
                # must not reach the published topic (suggests have their own
                # poll + topic, and dedup won't catch a suggest arriving twice
                # under different post_type values).
                if post.get("post_type") not in ("post", "copy"):
                    continue
                if post.get("from_id") != -abs(group_id) or post.get("owner_id") != -abs(group_id):
                    continue
                try:
                    await poller.handle_new_published_post(group_id, post)
                except asyncio.CancelledError:
                    raise
                except Exception as e:
                    logger.error("Failed to persist wall_post_new for group %s: %s",group_id,type(e).__name__)
                    persisted = False
                    break
            if persisted:
                lp_session["ts"] = next_ts
                reconnect_delay=RECONNECT_DELAY_SECONDS
                runtime_status.note(group_id,"long_poll",True)
            else:
                runtime_status.note(group_id,"long_poll",False,"queue_error")
                await asyncio.sleep(RECONNECT_DELAY_SECONDS)
