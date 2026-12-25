import json
import os
from dataclasses import dataclass, field
from functools import cached_property
from typing import List
from zoneinfo import ZoneInfo

from dotenv import load_dotenv

load_dotenv()


@dataclass
class CommunityConfig:
    group_id: int
    name: str
    token: str        # community/group token (for posting on behalf of group)
    channel_id: int
    user_token: str = ""  # admin user token (required for wall.get + suggests)
    published_topic_id: int | None = None  # optional, explicit binding to an already-existing topic
    suggested_topic_id: int | None = None


@dataclass
class Config:
    BOT_TOKEN: str
    GROUP_ID: int
    ADMIN_IDS: List[int]
    COMMUNITIES: List[CommunityConfig]
    POLL_INTERVAL: int = 300
    POLL_ENABLED: bool = True
    INITIAL_POSTS_COUNT: int = 10
    DB_PATH: str = "/app/data/bot.db"
    TIMEZONE: str = "Europe/Moscow"
    COMMUNITIES_FILE: str = "/app/communities.json"
    PUBLISHED_SAFETY_POLL_INTERVAL: int = 14400
    VK_CATCHUP_MAX_PAGES: int = 3
    DELIVERY_MAX_ATTEMPTS: int = 5
    DELIVERY_RETRY_SECONDS: int = 10
    MAX_OVERDUE_SECONDS: int = 86400
    PUBLISH_START_MIN: int = 480
    PUBLISH_END_MIN: int = 1380
    PUBLISH_INTERVAL_MIN: int = 60
    LEGACY_FORUM_GROUP_ID: int | None = None
    ALLOW_NEW_TOPIC_BINDINGS: bool = False
    ALLOW_CHANNEL_REBIND: bool = False
    ALLOW_INITIAL_BACKFILL: bool = False
    DAILY_REPORT_ENABLED: bool = True
    DAILY_REPORT_TIME: str = "23:15"
    BOOTSTRAP_FROM: str = ""
    BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE: bool = False
    BOOTSTRAP_HISTORY_MANIFEST: str = ""
    OLD_BOT_STOPPED_AT: str = ""
    BOOTSTRAP_RELEASE_VERIFIED_ABSENT: bool = False
    LIFECYCLE_ENABLED: bool = True
    LIFECYCLE_LOOKBACK_DAYS: int = 14
    LIFECYCLE_INTERVAL_SECONDS: int = 21600
    LIFECYCLE_MAX_RECORDS: int = 10
    SUBSCRIBER_CHANNEL_IDS: list[int] = field(default_factory=list)
    SUBSCRIBER_NAVIGATION_ENABLED: bool = False
    SUBSCRIBER_REPORTS_ENABLED: bool = True

    def get_community_config(self, group_id: int) -> CommunityConfig | None:
        for c in self.COMMUNITIES:
            if c.group_id == group_id:
                return c
        return None

    @cached_property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.TIMEZONE)


def load_config() -> Config:
    admin_ids = [
        int(x.strip())
        for x in os.environ.get("ADMIN_IDS", "").split(",")
        if x.strip()
    ]

    communities_file = os.environ.get("COMMUNITIES_FILE", "/app/communities.json")
    communities: List[CommunityConfig] = []
    if os.path.exists(communities_file):
        with open(communities_file, encoding="utf-8") as f:
            raw = json.load(f)
        # Global user token fallback (if not set per-community)
        global_user_token = os.environ.get("VK_USER_TOKEN", "")
        for item in raw:
            communities.append(
                CommunityConfig(
                    group_id=int(item["group_id"]),
                    name=item.get("name", f"Community {item['group_id']}"),
                    token=item["token"],
                    channel_id=int(item["channel_id"]),
                    user_token=item.get("user_token", global_user_token),
                    published_topic_id=int(item["published_topic_id"]) if item.get("published_topic_id") is not None else None,
                    suggested_topic_id=int(item["suggested_topic_id"]) if item.get("suggested_topic_id") is not None else None,
                )
            )
    else:
        raise FileNotFoundError(
            f"communities.json not found at {communities_file}. "
            "Set COMMUNITIES_FILE env var or mount the file."
        )

    subscriber_ids=list(dict.fromkeys(int(x.strip()) for x in os.environ.get('SUBSCRIBER_CHANNEL_IDS','').split(',') if x.strip()))
    if not set(subscriber_ids).issubset({c.channel_id for c in communities}):
        raise ValueError('SUBSCRIBER_CHANNEL_IDS must refer to configured publication channels')
    return Config(
        BOT_TOKEN=os.environ["BOT_TOKEN"],
        GROUP_ID=int(os.environ["GROUP_ID"]),
        ADMIN_IDS=admin_ids,
        COMMUNITIES=communities,
        # POLL_INTERVAL now only paces the "suggested" queue (no VK event
        # exists for it under any transport). Published posts arrive via VK
        # Bots Long Poll instead (see long_poll.py); PUBLISHED_SAFETY_POLL_INTERVAL
        # below is just a slow safety net for deletion detection and catching
        # anything a Long Poll reconnect gap missed.
        POLL_INTERVAL=max(1,int(os.environ.get("POLL_INTERVAL", "1200"))),
        PUBLISHED_SAFETY_POLL_INTERVAL=max(1,int(os.environ.get("PUBLISHED_SAFETY_POLL_INTERVAL", "14400"))),
        POLL_ENABLED=os.environ.get("VK_POLLING_ENABLED", "true").strip().lower() not in ("0", "false", "no"),
        INITIAL_POSTS_COUNT=int(os.environ.get("INITIAL_POSTS_COUNT", "10")),
        DB_PATH=os.environ.get("DB_PATH", "/app/data/bot.db"),
        TIMEZONE=os.environ.get("TIMEZONE", "Europe/Moscow"),
        COMMUNITIES_FILE=communities_file,
        VK_CATCHUP_MAX_PAGES=max(1,min(20,int(os.environ.get("VK_CATCHUP_MAX_PAGES","3")))),
        DELIVERY_MAX_ATTEMPTS=max(1,int(os.environ.get("DELIVERY_MAX_ATTEMPTS","5"))),
        DELIVERY_RETRY_SECONDS=max(1,int(os.environ.get("DELIVERY_RETRY_SECONDS","10"))),
        MAX_OVERDUE_SECONDS=max(0,int(os.environ.get("MAX_OVERDUE_SECONDS","86400"))),
        PUBLISH_START_MIN=int(os.environ.get("PUBLISH_START_MIN","480")),
        PUBLISH_END_MIN=int(os.environ.get("PUBLISH_END_MIN","1380")),
        PUBLISH_INTERVAL_MIN=int(os.environ.get("PUBLISH_INTERVAL_MIN","60")),
        LEGACY_FORUM_GROUP_ID=int(os.environ["LEGACY_FORUM_GROUP_ID"]) if os.environ.get("LEGACY_FORUM_GROUP_ID","").strip() else None,
        ALLOW_NEW_TOPIC_BINDINGS=os.environ.get("ALLOW_NEW_TOPIC_BINDINGS","false").strip().lower() in ("1","true","yes"),
        ALLOW_CHANNEL_REBIND=os.environ.get("ALLOW_CHANNEL_REBIND","false").strip().lower() in ("1","true","yes"),
        ALLOW_INITIAL_BACKFILL=os.environ.get("ALLOW_INITIAL_BACKFILL","false").strip().lower() in ("1","true","yes"),
        DAILY_REPORT_ENABLED=os.environ.get("DAILY_REPORT_ENABLED","true").strip().lower() in ("1","true","yes"),
        DAILY_REPORT_TIME=os.environ.get("DAILY_REPORT_TIME","23:15").strip(),
        BOOTSTRAP_FROM=os.environ.get("BOOTSTRAP_FROM","").strip(),
        BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE=os.environ.get("BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE","false").strip().lower() in ("1","true","yes"),
        BOOTSTRAP_HISTORY_MANIFEST=os.environ.get("BOOTSTRAP_HISTORY_MANIFEST","").strip(),
        OLD_BOT_STOPPED_AT=os.environ.get("OLD_BOT_STOPPED_AT","").strip(),
        BOOTSTRAP_RELEASE_VERIFIED_ABSENT=os.environ.get("BOOTSTRAP_RELEASE_VERIFIED_ABSENT","false").strip().lower() in ("1","true","yes"),
        LIFECYCLE_ENABLED=os.environ.get('LIFECYCLE_ENABLED','true').strip().lower() in ('true','1','yes'),
        LIFECYCLE_LOOKBACK_DAYS=max(1,min(30,int(os.environ.get('LIFECYCLE_LOOKBACK_DAYS','14')))),
        LIFECYCLE_INTERVAL_SECONDS=max(3600,int(os.environ.get('LIFECYCLE_INTERVAL_SECONDS','21600'))),
        LIFECYCLE_MAX_RECORDS=max(1,min(30,int(os.environ.get('LIFECYCLE_MAX_RECORDS','10')))),
        SUBSCRIBER_CHANNEL_IDS=subscriber_ids,
        SUBSCRIBER_NAVIGATION_ENABLED=os.environ.get('SUBSCRIBER_NAVIGATION_ENABLED','false').strip().lower() in ('true','1','yes'),
        SUBSCRIBER_REPORTS_ENABLED=os.environ.get('SUBSCRIBER_REPORTS_ENABLED','true').strip().lower() in ('true','1','yes'),
    )
