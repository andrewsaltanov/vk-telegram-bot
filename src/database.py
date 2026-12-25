import asyncio
from contextlib import asynccontextmanager
import aiosqlite
import logging
import json
import time
from typing import Optional, List

logger = logging.getLogger(__name__)

# Default "nearby schedule" conflict window for get_pending_for_channel_near_time (±30 min).
DEFAULT_CONFLICT_WINDOW_SECONDS = 1800
_UNSET = object()


class ScheduleConflict(ValueError):
    pass


def message_ids(record: dict, list_field: str, legacy_field: str) -> list[int]:
    try:
        ids = json.loads(record.get(list_field) or "[]")
        result = [int(x) for x in ids if isinstance(x, int)]
    except (ValueError, TypeError):
        result = []
    first = record.get(legacy_field)
    if first and first not in result:
        result.insert(0, first)
    return list(dict.fromkeys(result))


class Database:
    def __init__(self, db_path: str):
        self.db_path = db_path
        # Shared runtime reader is never upgraded to a writer. SQLite WAL
        # does not permit upgrading a stale read snapshot after another
        # connection commits (SQLITE_BUSY_SNAPSHOT, despite busy_timeout).
        self._conn: Optional[aiosqlite.Connection] = None
        self._writer: Optional[aiosqlite.Connection] = None
        self._writer_lock=asyncio.Lock()
        self._reader_lock=asyncio.Lock()

    # ── Schema migrations ─────────────────────────────────────────────────────
    # Add new SQL strings here (append only — never edit existing entries).
    _MIGRATIONS: list = [
        # v1 — add channel_message_id to scheduled_channel_posts
        "ALTER TABLE scheduled_channel_posts ADD COLUMN channel_message_id INTEGER",
        # v2 — add schedule_board_msg_id to communities (for per-topic queue board)
        "ALTER TABLE communities ADD COLUMN schedule_board_msg_id INTEGER",
        # v3 — add notifications_muted to communities (for mute feature)
        "ALTER TABLE communities ADD COLUMN notifications_muted INTEGER DEFAULT 0",
        # v4 — add suggested_board_msg_id to communities (queue board mirrored into the suggested topic)
        "ALTER TABLE communities ADD COLUMN suggested_board_msg_id INTEGER",
        # v5+ durable inbound/outbound delivery and explicit ambiguity tracking.
        "ALTER TABLE posts ADD COLUMN delivery_status TEXT DEFAULT 'pending'",
        "ALTER TABLE posts ADD COLUMN tg_message_ids TEXT DEFAULT '[]'",
        "ALTER TABLE posts ADD COLUMN delivery_attempts INTEGER DEFAULT 0",
        "ALTER TABLE posts ADD COLUMN next_attempt_at INTEGER DEFAULT 0",
        "ALTER TABLE posts ADD COLUMN source_deleted INTEGER DEFAULT 0",
        "ALTER TABLE posts ADD COLUMN override_text TEXT",
        "UPDATE posts SET delivery_status = CASE WHEN tg_message_id IS NULL THEN 'uncertain' ELSE 'sent' END",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN channel_message_ids TEXT DEFAULT '[]'",
        "ALTER TABLE pending_comment_continuations ADD COLUMN next_chunk INTEGER DEFAULT 0",
        "CREATE TABLE IF NOT EXISTS poll_catchup (community_id INTEGER NOT NULL, post_type TEXT NOT NULL, base_id INTEGER NOT NULL, high_id INTEGER NOT NULL, next_offset INTEGER NOT NULL, PRIMARY KEY (community_id, post_type))",
        "CREATE INDEX IF NOT EXISTS idx_posts_delivery ON posts(delivery_status, next_attempt_at)",
        "CREATE INDEX IF NOT EXISTS idx_channel_schedule ON scheduled_channel_posts(channel_id,status,schedule_time)",
        "CREATE TABLE IF NOT EXISTS forwarded_channel_posts (channel_id INTEGER NOT NULL, channel_msg_id INTEGER NOT NULL, chat_id INTEGER NOT NULL, message_id INTEGER NOT NULL, created_at INTEGER DEFAULT (strftime('%s','now')), PRIMARY KEY(channel_id,channel_msg_id))",
        "ALTER TABLE posts ADD COLUMN source_delete_status TEXT DEFAULT 'none'",
        "ALTER TABLE posts ADD COLUMN source_delete_next_attempt INTEGER DEFAULT 0",
        "ALTER TABLE posts ADD COLUMN moderation_status TEXT DEFAULT 'pending'",
        "ALTER TABLE posts ADD COLUMN moderation_until INTEGER",
        "ALTER TABLE posts ADD COLUMN moderator_id INTEGER",
        "ALTER TABLE posts ADD COLUMN moderated_at INTEGER",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN sent_at INTEGER",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN policy_start_min INTEGER",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN policy_end_min INTEGER",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN policy_interval_seconds INTEGER DEFAULT 0",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN manual_override INTEGER DEFAULT 0",

        "UPDATE scheduled_channel_posts SET sent_at=schedule_time WHERE status='sent' AND sent_at IS NULL",
        """CREATE TABLE IF NOT EXISTS channel_policy (
            channel_id INTEGER PRIMARY KEY,start_min INTEGER NOT NULL,end_min INTEGER NOT NULL,interval_min INTEGER NOT NULL,
            moderator_id INTEGER,updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')))""",
        """CREATE TABLE IF NOT EXISTS moderation_events (
            id INTEGER PRIMARY KEY,post_id INTEGER NOT NULL,moderator_id INTEGER,event TEXT NOT NULL,
            old_status TEXT,new_status TEXT,details TEXT,created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            FOREIGN KEY(post_id) REFERENCES posts(id) ON DELETE CASCADE)""",
        "CREATE INDEX IF NOT EXISTS idx_moderation_events_post ON moderation_events(post_id,id)",
        "CREATE INDEX IF NOT EXISTS idx_posts_moderation ON posts(community_id,moderation_status,created_at)",
        """UPDATE posts SET moderation_status=CASE
            WHEN EXISTS(SELECT 1 FROM scheduled_channel_posts s WHERE s.post_id=posts.id AND s.status IN ('pending','processing','sending','uncertain')) THEN 'scheduled'
            WHEN EXISTS(SELECT 1 FROM scheduled_channel_posts s WHERE s.post_id=posts.id AND s.status='sent') THEN 'sent'
            ELSE 'pending' END""",
        """CREATE TRIGGER IF NOT EXISTS mod_schedule_insert AFTER INSERT ON scheduled_channel_posts
          WHEN NEW.status='pending' BEGIN
            UPDATE posts SET moderation_status='scheduled',moderation_until=NULL,moderated_at=strftime('%s','now') WHERE id=NEW.post_id;
          END""",
        """CREATE TRIGGER IF NOT EXISTS mod_schedule_status AFTER UPDATE OF status ON scheduled_channel_posts
          WHEN NEW.status<>OLD.status BEGIN
            UPDATE posts SET moderation_status=CASE
              WHEN EXISTS(SELECT 1 FROM scheduled_channel_posts s WHERE s.post_id=NEW.post_id AND s.status IN ('pending','processing','sending','uncertain')) THEN 'scheduled'
              WHEN EXISTS(SELECT 1 FROM scheduled_channel_posts s WHERE s.post_id=NEW.post_id AND s.status='sent') THEN 'sent'
              WHEN moderation_status='scheduled' THEN 'approved' ELSE moderation_status END,
              moderated_at=strftime('%s','now') WHERE id=NEW.post_id;
            INSERT INTO moderation_events(post_id,moderator_id,event,old_status,new_status,details)
              SELECT NEW.post_id,NULL,'system_'||NEW.status,OLD.status,NEW.status,'schedule_id='||NEW.id
              WHERE NEW.status IN ('sent','failed','uncertain');
          END""",


        """CREATE TABLE IF NOT EXISTS forum_binding (
            id INTEGER PRIMARY KEY CHECK(id=1),group_id INTEGER NOT NULL,
            verified_at INTEGER NOT NULL DEFAULT (strftime('%s','now')))""",
        """CREATE TABLE IF NOT EXISTS general_panel_state (
            group_id INTEGER PRIMARY KEY,message_id INTEGER,status TEXT NOT NULL,
            updated_at INTEGER NOT NULL DEFAULT (strftime('%s','now')))""",
        "ALTER TABLE posts ADD COLUMN source_date INTEGER",
        "ALTER TABLE posts ADD COLUMN bootstrap_resolution TEXT",
        "ALTER TABLE posts ADD COLUMN bootstrap_resolved_at INTEGER",
        "ALTER TABLE posts ADD COLUMN bootstrap_moderator_id INTEGER",
        "ALTER TABLE posts ADD COLUMN bootstrap_defer_until INTEGER",
        """CREATE TABLE IF NOT EXISTS bootstrap_state (
            id INTEGER PRIMARY KEY CHECK(id=1),cutoff_ts INTEGER NOT NULL,started_at INTEGER NOT NULL,
            safe_live_after INTEGER)""",
        """CREATE TABLE IF NOT EXISTS bootstrap_lanes (
            community_id INTEGER NOT NULL,post_type TEXT NOT NULL,original_watermark INTEGER NOT NULL,
            status TEXT NOT NULL DEFAULT 'scanning',next_offset INTEGER NOT NULL DEFAULT 0,
            head_high_id INTEGER NOT NULL DEFAULT 0,older_pages INTEGER NOT NULL DEFAULT 0,
            completed_at INTEGER,PRIMARY KEY(community_id,post_type))""",
        """CREATE TABLE IF NOT EXISTS bootstrap_history (
            community_id INTEGER NOT NULL,post_type TEXT NOT NULL,vk_post_id INTEGER NOT NULL,
            topic_id INTEGER NOT NULL,tg_message_ids TEXT NOT NULL,source TEXT NOT NULL,
            imported_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),
            PRIMARY KEY(community_id,post_type,vk_post_id))""",
        """CREATE TABLE IF NOT EXISTS bootstrap_conflicts (
            community_id INTEGER NOT NULL,post_type TEXT NOT NULL,vk_post_id INTEGER NOT NULL,old_post_id INTEGER,
            topic_id INTEGER NOT NULL,source_date INTEGER,reason TEXT NOT NULL,
            PRIMARY KEY(community_id,post_type,vk_post_id))""",
        "CREATE INDEX IF NOT EXISTS idx_bootstrap_review ON posts(delivery_status,community_id,source_date)",
        """CREATE TABLE IF NOT EXISTS bootstrap_absence (
            community_id INTEGER NOT NULL,post_type TEXT NOT NULL,vk_post_id INTEGER NOT NULL,topic_id INTEGER NOT NULL,
            checked_at INTEGER NOT NULL,release_allowed INTEGER NOT NULL DEFAULT 0,
            PRIMARY KEY(community_id,post_type,vk_post_id))""",

        "ALTER TABLE posts ADD COLUMN attention_flags TEXT DEFAULT '[]'",
        "ALTER TABLE posts ADD COLUMN attention_status TEXT DEFAULT 'clear'",
        "ALTER TABLE posts ADD COLUMN attention_updated_at INTEGER",
        "CREATE INDEX IF NOT EXISTS idx_posts_attention ON posts(attention_status,community_id,attention_updated_at)",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN lifecycle_checked_at INTEGER DEFAULT 0",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN lifecycle_baseline_json TEXT",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN lifecycle_status TEXT DEFAULT 'active'",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN lifecycle_layout TEXT",
        "CREATE INDEX IF NOT EXISTS idx_lifecycle_due ON scheduled_channel_posts(status,lifecycle_status,lifecycle_checked_at,sent_at)",
        """CREATE TABLE IF NOT EXISTS lifecycle_alerts (
            id INTEGER PRIMARY KEY AUTOINCREMENT,record_id INTEGER NOT NULL REFERENCES scheduled_channel_posts(id),
            kind TEXT NOT NULL,old_content_json TEXT,new_content_json TEXT, fingerprint TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'open',notification_status TEXT NOT NULL DEFAULT 'pending',
            created_at INTEGER NOT NULL DEFAULT (strftime('%s','now')),moderator_id INTEGER,
            resolution TEXT,resolved_at INTEGER,removed_ids TEXT DEFAULT '[]',action_error TEXT,
            UNIQUE(record_id,fingerprint))""",
        "CREATE INDEX IF NOT EXISTS idx_lifecycle_alert_status ON lifecycle_alerts(status,notification_status,created_at)",
        """CREATE TABLE IF NOT EXISTS reminder_policy (
            id INTEGER PRIMARY KEY CHECK(id=1),enabled INTEGER DEFAULT 1,waiting_hours INTEGER DEFAULT 2,evening_hour INTEGER DEFAULT 20)""",
        """CREATE TABLE IF NOT EXISTS reminder_claims (
            key TEXT PRIMARY KEY,claimed_at INTEGER NOT NULL DEFAULT (strftime('%s','now')))""",
        "ALTER TABLE scheduled_channel_posts ADD COLUMN lifecycle_report_anchor_id INTEGER",

    ]

    async def connect(self):
        # Migrations run alone, before workers start. Retain their transaction
        # semantics, then close that read/write handle completely.
        self._conn = await aiosqlite.connect(self.db_path,timeout=10)
        self._conn.row_factory = aiosqlite.Row
        try:
            async with self._conn.execute("PRAGMA journal_mode=WAL") as cur:
                await cur.fetchone()
            await self._conn.execute("PRAGMA foreign_keys=ON")
            await self._conn.execute("PRAGMA busy_timeout=10000")
            await self._create_tables()
            await self._run_migrations()
            await self._conn.close()
            self._conn=None
            # Runtime readers can safely overlap other connections' commits.
            # query_only makes accidental writes through this handle fail fast.
            self._conn=await aiosqlite.connect(self.db_path,timeout=10,isolation_level=None)
            self._conn.row_factory=aiosqlite.Row
            await self._conn.execute("PRAGMA query_only=ON")
            self._writer=await aiosqlite.connect(self.db_path,timeout=10,isolation_level=None)
            await self._writer.execute("PRAGMA foreign_keys=ON")
            await self._writer.execute("PRAGMA busy_timeout=10000")
        except BaseException:
            await self.close()
            raise
        logger.info(f"Database connected: {self.db_path}")

    async def _run_migrations(self):
        """Apply any pending schema migrations, tracked by _schema_version table."""
        await self._conn.execute("""
            CREATE TABLE IF NOT EXISTS _schema_version (
                id      INTEGER PRIMARY KEY CHECK(id = 1),
                version INTEGER NOT NULL DEFAULT 0
            )
        """)
        await self._conn.execute(
            "INSERT OR IGNORE INTO _schema_version (id, version) VALUES (1, 0)"
        )
        await self._conn.commit()

        async with self._conn.execute(
            "SELECT version FROM _schema_version WHERE id = 1"
        ) as cur:
            row = await cur.fetchone()
        current = row["version"] if row else 0

        for idx, sql in enumerate(self._MIGRATIONS, start=1):
            if idx <= current:
                continue
            logger.info(f"Applying DB migration {idx}/{len(self._MIGRATIONS)} …")
            try:
                await self._conn.execute(sql)
            except aiosqlite.OperationalError as e:
                # Column/index already exists from a manual migration — safe to skip
                if "duplicate column name" not in str(e).lower():
                    raise
                logger.warning(f"Migration {idx} skipped (already applied): {e}")
            await self._conn.execute(
                "UPDATE _schema_version SET version = ? WHERE id = 1", (idx,)
            )
            await self._conn.commit()
            logger.info(f"Migration {idx} applied.")

        if current < len(self._MIGRATIONS):
            logger.info(f"DB schema updated to version {len(self._MIGRATIONS)}.")

    async def close(self):
        if self._writer:
            await self._writer.close()
            self._writer=None
        if self._conn:
            await self._conn.close()
            self._conn=None

    async def _create_tables(self):
        await self._conn.executescript("""
            CREATE TABLE IF NOT EXISTS communities (
                vk_id              INTEGER PRIMARY KEY,
                name               TEXT NOT NULL,
                screen_name        TEXT DEFAULT '',
                channel_id         INTEGER DEFAULT 0,
                published_topic_id INTEGER,
                suggested_topic_id INTEGER,
                last_post_id       INTEGER DEFAULT 0,
                last_suggest_id    INTEGER DEFAULT 0
            );

            CREATE TABLE IF NOT EXISTS posts (
                id            INTEGER PRIMARY KEY AUTOINCREMENT,
                vk_post_id    INTEGER NOT NULL,
                community_id  INTEGER NOT NULL,
                post_type     TEXT NOT NULL,
                tg_message_id INTEGER,
                tg_topic_id   INTEGER,
                content_json  TEXT,
                created_at    INTEGER DEFAULT (strftime('%s','now')),
                UNIQUE(vk_post_id, community_id, post_type)
            );

            CREATE TABLE IF NOT EXISTS scheduled_channel_posts (
                id           INTEGER PRIMARY KEY AUTOINCREMENT,
                post_id      INTEGER NOT NULL REFERENCES posts(id) ON DELETE CASCADE,
                channel_id   INTEGER NOT NULL,
                content_json TEXT NOT NULL,
                is_suggested INTEGER DEFAULT 0,
                schedule_time INTEGER NOT NULL,
                job_id       TEXT,
                channel_message_id INTEGER,
                status       TEXT DEFAULT 'pending',
                created_at   INTEGER DEFAULT (strftime('%s','now'))
            );

            CREATE TABLE IF NOT EXISTS pending_comment_continuations (
                id                INTEGER PRIMARY KEY AUTOINCREMENT,
                channel_id        INTEGER NOT NULL,
                channel_msg_id    INTEGER NOT NULL,
                continuation_text TEXT NOT NULL,
                status            TEXT DEFAULT 'pending',
                created_at        INTEGER DEFAULT (strftime('%s','now'))
            );
        """)
        await self._conn.commit()

    # ── Communities ───────────────────────────────────────────────────────────

    async def get_communities(self) -> List[dict]:
        async with self._read("SELECT * FROM communities") as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_community(self, vk_id: int) -> Optional[dict]:
        async with self._read(
            "SELECT * FROM communities WHERE vk_id = ?", (vk_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def upsert_community(
        self,
        vk_id: int,
        name: str,
        screen_name: str,
        channel_id: int,
        published_topic_id: int,
        suggested_topic_id: int,
    ):
        await self._write(
            """
            INSERT INTO communities
                (vk_id, name, screen_name, channel_id, published_topic_id, suggested_topic_id)
            VALUES (?, ?, ?, ?, ?, ?)
            ON CONFLICT(vk_id) DO UPDATE SET
                name               = excluded.name,
                screen_name        = excluded.screen_name,
                channel_id         = excluded.channel_id,
                published_topic_id = excluded.published_topic_id,
                suggested_topic_id = excluded.suggested_topic_id
            """,
            (vk_id, name, screen_name, channel_id, published_topic_id, suggested_topic_id),
        )

    _LAST_ID_COL = {"published": "last_post_id", "suggested": "last_suggest_id"}
    _TOPIC_COL = {"published": "published_topic_id", "suggested": "suggested_topic_id"}

    async def update_community_last_id(self, vk_id: int, post_type: str, post_id: int):
        col = self._LAST_ID_COL[post_type]
        await self._write(
            f"UPDATE communities SET {col} = MAX({col}, ?) WHERE vk_id = ?", (post_id, vk_id)
        )

    # ── Posts ─────────────────────────────────────────────────────────────────

    async def save_post_get_id(
        self,
        vk_post_id: int,
        community_id: int,
        post_type: str,
        tg_topic_id: int,
        content_json: str,
    ) -> Optional[int]:
        try:
            return await self._write(
                """
                INSERT INTO posts (vk_post_id, community_id, post_type, tg_topic_id, content_json)
                VALUES (?, ?, ?, ?, ?)
                """,
                (vk_post_id, community_id, post_type, tg_topic_id, content_json),return_id=True,
            )
        except aiosqlite.IntegrityError:
            return None

    async def update_post_message_id(self, post_id: int, tg_message_id: int):
        await self._write(
            "UPDATE posts SET tg_message_id = ? WHERE id = ?", (tg_message_id, post_id)
        )

    async def get_post(self, vk_post_id: int, community_id: int, post_type: str) -> Optional[dict]:
        async with self._read(
            "SELECT * FROM posts WHERE vk_post_id=? AND community_id=? AND post_type=?",
            (vk_post_id, community_id, post_type),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_post_by_id(self, post_id: int) -> Optional[dict]:
        async with self._read("SELECT * FROM posts WHERE id = ?", (post_id,)) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_posts_by_community(self, community_id: int, post_type: str) -> List[dict]:
        async with self._read(
            "SELECT * FROM posts WHERE community_id=? AND post_type=? AND source_deleted=0",
            (community_id, post_type),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def delete_post_by_id(self, post_id: int):
        """Delete post; CASCADE removes its scheduled_channel_posts rows."""
        await self._write("DELETE FROM posts WHERE id = ?", (post_id,))

    # ── Scheduled channel posts ────────────────────────────────────────────────

    async def save_scheduled_post_record(
        self,
        post_id: int,
        channel_id: int,
        content_json: str,
        is_suggested: bool,
        schedule_time: int,
    ) -> int:
        """Insert a scheduled-post record and return its id."""
        return await self._write(
            """
            INSERT INTO scheduled_channel_posts
                (post_id, channel_id, content_json, is_suggested, schedule_time)
            VALUES (?, ?, ?, ?, ?)
            """,
            (post_id, channel_id, content_json, int(is_suggested), schedule_time),return_id=True,
        )

    async def update_scheduled_post_job_id(self, record_id: int, job_id: str):
        await self._write(
            "UPDATE scheduled_channel_posts SET job_id = ? WHERE id = ?", (job_id, record_id)
        )

    async def get_scheduled_post_record(self, record_id: int) -> Optional[dict]:
        async with self._read(
            "SELECT * FROM scheduled_channel_posts WHERE id = ?", (record_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_pending_scheduled_posts(self) -> List[dict]:
        """All pending scheduled posts — used on startup to reload APScheduler."""
        async with self._read(
            "SELECT * FROM scheduled_channel_posts WHERE status = 'pending'"
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_pending_scheduled_for_post(self, post_id: int) -> List[dict]:
        async with self._read(
            "SELECT * FROM scheduled_channel_posts WHERE post_id = ? AND status = 'pending'",
            (post_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def mark_scheduled_post_sent(self, record_id: int):
        await self._write(
            "UPDATE scheduled_channel_posts SET status = 'sent',sent_at=strftime('%s','now') WHERE id = ? AND status='sending'", (record_id,)
        )

    async def mark_scheduled_post_cancelled(self, record_id: int) -> bool:
        return await self._change(
            "UPDATE scheduled_channel_posts SET status='cancelled' WHERE id=? AND status IN ('pending','processing')",
            (record_id,),
        )

    async def mark_scheduled_post_failed(self, record_id: int):
        await self._change(
            "UPDATE scheduled_channel_posts SET status='failed' WHERE id=? AND status IN ('processing','sending')",
            (record_id,),
        )

    async def reset_scheduled_post_pending(self, record_id: int, moderator_id=None) -> bool:
        return await self._retry_schedule(record_id,moderator_id,allow_uncertain=False)

    async def update_scheduled_post_channel_msg_id(self, record_id: int, channel_msg_id: int):
        await self._write(
            "UPDATE scheduled_channel_posts SET channel_message_id = ? WHERE id = ?",
            (channel_msg_id, record_id),
        )

    async def get_sent_channel_post_for_vk_id(
        self, vk_post_id: int, community_id: int
    ) -> Optional[dict]:
        """Find the most recent sent channel publication for this vk_post_id."""
        async with self._read(
            """
            SELECT scp.*, p.content_json AS orig_content_json
            FROM scheduled_channel_posts scp
            JOIN posts p ON scp.post_id = p.id
            WHERE p.vk_post_id = ? AND p.community_id = ?
              AND scp.status = 'sent'
            ORDER BY scp.schedule_time DESC LIMIT 1
            """,
            (vk_post_id, community_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    # ── Schedule board ─────────────────────────────────────────────────────────

    async def get_pending_for_channel(self, channel_id: int) -> List[dict]:
        """All pending scheduled posts for a channel, sorted by time (for board rendering)."""
        async with self._read(
            """
            SELECT scp.id, scp.schedule_time, scp.content_json
            FROM scheduled_channel_posts scp
            WHERE scp.channel_id = ? AND scp.status = 'pending'
            ORDER BY scp.schedule_time ASC
            """,
            (channel_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def set_schedule_board_msg_id(self, vk_id: int, msg_id: Optional[int]):
        await self._write(
            "UPDATE communities SET schedule_board_msg_id = ? WHERE vk_id = ?",
            (msg_id, vk_id),
        )

    async def set_suggested_board_msg_id(self, vk_id: int, msg_id: Optional[int]):
        await self._write(
            "UPDATE communities SET suggested_board_msg_id = ? WHERE vk_id = ?",
            (msg_id, vk_id),
        )

    async def get_all_pending_with_community(self) -> List[dict]:
        """All pending scheduled posts with community name — for /queue command."""
        async with self._read(
            """
            SELECT scp.id, scp.schedule_time, scp.content_json,
                   c.name AS community_name, p.community_id AS community_id
            FROM scheduled_channel_posts scp
            JOIN posts p ON scp.post_id = p.id
            JOIN communities c ON p.community_id = c.vk_id
            WHERE scp.status = 'pending'
            ORDER BY scp.schedule_time ASC
            """
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_pending_for_channel_near_time(
        self, channel_id: int, schedule_ts: int, window: int = DEFAULT_CONFLICT_WINDOW_SECONDS
    ) -> List[dict]:
        """Pending posts for a channel within `window` seconds of schedule_ts."""
        async with self._read(
            """
            SELECT id, schedule_time
            FROM scheduled_channel_posts
            WHERE channel_id = ? AND status IN ('pending','processing','sending')
              AND ABS(schedule_time - ?) < ?
            """,
            (channel_id, schedule_ts, window),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # ── Content and analytics updates ──────────────────────────────────────────

    async def update_post_content_json(self, post_id: int, content_json: str):
        """Update a post's content_json."""
        await self._write(
            "UPDATE posts SET content_json = ? WHERE id = ?", (content_json, post_id)
        )

    async def update_scheduled_post_content_json(self, record_id: int, content_json: str):
        """Update a scheduled post record's content_json."""
        await self._write(
            "UPDATE scheduled_channel_posts SET content_json = ? WHERE id = ?",
            (content_json, record_id),
        )

    async def get_community_by_topic_id(self, topic_id: int) -> Optional[dict]:
        """Find community by either published_topic_id or suggested_topic_id."""
        async with self._read(
            "SELECT * FROM communities WHERE published_topic_id = ? OR suggested_topic_id = ?",
            (topic_id, topic_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_community_by_channel_id(self, channel_id: int) -> Optional[dict]:
        async with self._read(
            "SELECT * FROM communities WHERE channel_id = ?", (channel_id,)
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_unscheduled_posts_for_topic(self, topic_id: int) -> List[dict]:
        """Posts in a topic that have no pending scheduled channel publication."""
        async with self._read(
            """
            SELECT p.*
            FROM posts p
            WHERE p.tg_topic_id = ? AND p.source_deleted=0 AND p.delivery_status='sent' AND p.moderation_status IN ('pending','approved')
              AND (p.id>=1000000000 OR NOT EXISTS(SELECT 1 FROM bootstrap_state WHERE id=1))
              AND NOT EXISTS (
                  SELECT 1 FROM scheduled_channel_posts scp
                  WHERE scp.post_id = p.id AND scp.status IN ('pending', 'processing', 'sending', 'sent', 'uncertain','failed')
              )
            ORDER BY p.vk_post_id ASC
            """,
            (topic_id,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_pending_suggested_count(self, community_id: int) -> int:
        """Count suggested posts for a community that have not yet been published."""
        async with self._read(
            """
            SELECT COUNT(*) FROM posts p
            WHERE p.community_id = ? AND p.post_type = 'suggested' AND p.source_deleted=0
              AND NOT EXISTS (
                  SELECT 1 FROM scheduled_channel_posts scp
                  WHERE scp.post_id = p.id AND scp.status = 'sent'
              )
            """,
            (community_id,),
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0

    async def get_published_count_since(self, community_id: int, since_ts: int) -> int:
        """Count channel posts published (status='sent') since a unix timestamp."""
        async with self._read(
            """
            SELECT COUNT(*) FROM scheduled_channel_posts scp
            JOIN posts p ON scp.post_id = p.id
            WHERE p.community_id = ? AND scp.status = 'sent' AND scp.schedule_time >= ?
            """,
            (community_id, since_ts),
        ) as cur:
            row = await cur.fetchone()
            return row[0] if row else 0

    async def set_notifications_muted(self, vk_id: int, muted: bool):
        """Set the notifications_muted flag for a community."""
        await self._write(
            "UPDATE communities SET notifications_muted = ? WHERE vk_id = ?",
            (int(muted), vk_id),
        )

    # ── Pending comment continuations ────────────────────────────────────────

    async def create_pending_continuation(
        self, channel_id: int, channel_msg_id: int, continuation_text: str
    ) -> int:
        return await self._write(
            """
            INSERT INTO pending_comment_continuations (channel_id, channel_msg_id, continuation_text)
            VALUES (?, ?, ?)
            """,
            (channel_id, channel_msg_id, continuation_text),return_id=True,
        )

    async def get_pending_continuation(
        self, channel_id: int, channel_msg_id: int
    ) -> Optional[dict]:
        async with self._read(
            """
            SELECT * FROM pending_comment_continuations
            WHERE channel_id = ? AND channel_msg_id = ? AND status = 'pending'
            """,
            (channel_id, channel_msg_id),
        ) as cur:
            row = await cur.fetchone()
            return dict(row) if row else None

    async def get_stale_pending_continuations(self, cutoff_ts: int) -> List[dict]:
        """Pending continuations whose channel-post mirror never showed up in the
        discussion group before `cutoff_ts` — retain unresolved content for review."""
        async with self._read(
            """
            SELECT * FROM pending_comment_continuations
            WHERE status = 'pending' AND created_at < ?
            """,
            (cutoff_ts,),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def mark_continuation_sent(self, continuation_id: int):
        await self._write(
            "UPDATE pending_comment_continuations SET status = 'sent' WHERE id = ?",
            (continuation_id,),
        )

    async def mark_continuation_failed(self, continuation_id: int):
        await self._write(
            "UPDATE pending_comment_continuations SET status = 'failed' WHERE id = ?",
            (continuation_id,),
        )


    # Durable delivery -------------------------------------------------------
    @asynccontextmanager
    async def _read(self,query,params=()):
        # Avoid concurrent cursors making another ordinary read inherit a
        # stale WAL snapshot. Queries yield their results before unlocking.
        async with self._reader_lock:
            async with self._conn.execute(query,params) as cur:
                yield cur

    async def _write(self,query,params=(),*,return_id=False):
        """One single-statement, autocommitted write on the dedicated writer.

        No reader can leave a stale snapshot on this connection, and a failed
        INSERT cannot strand a transaction. The per-writer lock also prevents
        unrelated coroutines from interleaving execution/finalization.
        Multi-step operations continue using their own BEGIN IMMEDIATE handles.
        """
        async with self._writer_lock:
            async with self._writer.execute(query,params) as cur:
                return cur.lastrowid if return_id else cur.rowcount>0

    async def _change(self, query, params=()) -> bool:
        return await self._write(query,params)

    async def recover_deliveries(self):
        # A process killed during an external send cannot know whether it was
        # accepted. Never retry these automatically. Processing hasn't sent yet.
        await self._change("UPDATE posts SET delivery_status='uncertain' WHERE delivery_status='sending'")
        await self._change("UPDATE scheduled_channel_posts SET status='uncertain' WHERE status='sending'")
        await self._change("UPDATE scheduled_channel_posts SET status='pending' WHERE status='processing'")
        await self._change("UPDATE pending_comment_continuations SET status='uncertain' WHERE status='sending'")
        await self._change("UPDATE general_panel_state SET status='uncertain' WHERE status='sending'")
        await self._change("UPDATE lifecycle_alerts SET status='uncertain',action_error='interrupted' WHERE status='acting'")
        await self._change("UPDATE lifecycle_alerts SET notification_status='uncertain' WHERE notification_status='sending'")

    async def get_due_deliveries(self, limit=50):
        async with self._read(
            "SELECT * FROM posts WHERE delivery_status='pending' AND source_deleted=0 AND next_attempt_at<=? ORDER BY id LIMIT ?",
            (int(time.time()), limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def claim_post_delivery(self, post_id: int, topic_id: int) -> bool:
        return await self._change(
            "UPDATE posts SET delivery_status='sending',delivery_attempts=delivery_attempts+1,tg_topic_id=? WHERE id=? AND delivery_status='pending' AND source_deleted=0",
            (topic_id, post_id),
        )

    async def set_post_delivery(self, post_id: int, status: str, next_attempt_at=0):
        await self._change(
            "UPDATE posts SET delivery_status=?,next_attempt_at=? WHERE id=? AND delivery_status='sending'",
            (status,next_attempt_at,post_id),
        )

    async def save_post_message_ids(self, post_id: int, ids: list[int]):
        await self._change(
            "UPDATE posts SET tg_message_ids=?,tg_message_id=? WHERE id=?",
            (json.dumps(ids),ids[0] if ids else None,post_id),
        )

    async def mark_post_source_deleted(self, post_id: int):
        await self._change(
            "UPDATE posts SET source_deleted=1,source_delete_status='pending' WHERE id=? AND source_deleted=0", (post_id,),
        )

    async def get_catchup(self, community_id: int, post_type: str):
        async with self._read(
            "SELECT * FROM poll_catchup WHERE community_id=? AND post_type=?",
            (community_id,post_type),
        ) as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def save_catchup(self, community_id: int, post_type: str, base_id: int, high_id: int, next_offset: int):
        await self._change(
            """INSERT INTO poll_catchup VALUES(?,?,?,?,?)
               ON CONFLICT(community_id,post_type) DO UPDATE SET base_id=excluded.base_id,high_id=excluded.high_id,next_offset=excluded.next_offset""",
            (community_id,post_type,base_id,high_id,next_offset),
        )

    async def clear_catchup(self, community_id: int, post_type: str):
        await self._change("DELETE FROM poll_catchup WHERE community_id=? AND post_type=?",(community_id,post_type))

    async def claim_scheduled_post(self, record_id: int) -> bool:
        return await self._change(
            "UPDATE scheduled_channel_posts SET status='processing' WHERE id=? AND status='pending'",
            (record_id,),
        )

    async def begin_scheduled_send(self, record_id: int) -> bool:
        return await self._change(
            """UPDATE scheduled_channel_posts AS target SET status='sending' WHERE id=? AND status='processing'
               AND EXISTS(SELECT 1 FROM posts p WHERE p.id=target.post_id AND p.source_deleted=0)
               AND NOT EXISTS(SELECT 1 FROM scheduled_channel_posts other
                 WHERE other.channel_id=target.channel_id AND other.id<>target.id
                 AND (other.status='sending' OR (other.status='sent'
                      AND COALESCE(other.sent_at,other.schedule_time)>strftime('%s','now')-target.policy_interval_seconds)))""",
            (record_id,),
        )

    async def mark_scheduled_uncertain(self, record_id: int):
        await self._change(
            "UPDATE scheduled_channel_posts SET status='uncertain' WHERE id=? AND status IN ('pending','processing','sending')",
            (record_id,),
        )

    async def save_channel_message_ids(self, record_id: int, ids: list[int]):
        await self._change(
            "UPDATE scheduled_channel_posts SET channel_message_ids=?,channel_message_id=? WHERE id=?",
            (json.dumps(ids),ids[0] if ids else None,record_id),
        )

    async def set_post_draft_text(self, post_id: int, text: str | None,moderator_id=None,*,expected_override_text=_UNSET) -> bool:
        if not await self.bootstrap_mutation_allowed(post_id):
            return False
        # Keep a scheduled draft and its pending delivery payload in the same
        # transaction. A running or uncertain send cannot be edited.
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT content_json,source_deleted,moderation_status,override_text FROM posts WHERE id=?",(post_id,)) as cur:
                p=await cur.fetchone()
            if not p or p["source_deleted"]:
                return False
            if expected_override_text is not _UNSET and p['override_text']!=expected_override_text:
                return False
            async with conn.execute("SELECT id,status,content_json FROM scheduled_channel_posts WHERE post_id=? AND status IN ('pending','processing','sending','uncertain')",(post_id,)) as cur:
                records=await cur.fetchall()
            if any(r["status"]!="pending" for r in records):
                return False
            await conn.execute("UPDATE posts SET override_text=? WHERE id=?",(text,post_id))
            for r in records:
                content=json.loads(r["content_json"])
                if text is not None:
                    content["text"]=text
                    content["editor_override"]=True
                else:
                    content["text"]=json.loads(p["content_json"]).get("text","")
                    content.pop("editor_override",None)
                await conn.execute("UPDATE scheduled_channel_posts SET content_json=? WHERE id=? AND status='pending'",
                                   (json.dumps(content,ensure_ascii=False),r["id"]))
            if moderator_id:
                await self._audit(conn,post_id,moderator_id,"edit_draft" if text is not None else "reset_draft",
                                  p["moderation_status"],p["moderation_status"])
            await conn.commit()
            return True

    async def replace_pending_schedule(self, post_id: int, channel_id: int, content_json: str,
                                       is_suggested: bool, schedule_time: int):
        if not await self.bootstrap_mutation_allowed(post_id):
            raise ScheduleConflict("Архивная запись недоступна для планирования.")
        # Separate connection owns transaction: no unrelated coroutine can
        # commit another's transaction through the shared aiosqlite connection.
        async with aiosqlite.connect(self.db_path, timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT source_deleted,override_text FROM posts WHERE id=?",(post_id,)) as cur:
                post=await cur.fetchone()
            if not post or post["source_deleted"]:
                raise ScheduleConflict("Пост удалён или не найден")
            async with conn.execute(
                """SELECT id FROM scheduled_channel_posts WHERE
                   (post_id=? AND status IN ('processing','sending','uncertain'))
                   OR (channel_id=? AND post_id<>? AND status IN ('pending','processing','sending')
                       AND ABS(schedule_time-?)<?) LIMIT 1""",
                (post_id,channel_id,post_id,schedule_time,DEFAULT_CONFLICT_WINDOW_SECONDS),
            ) as cur:
                if await cur.fetchone():
                    raise ScheduleConflict("Время занято (интервал 30 минут) или публикация уже выполняется/требует проверки.")
            async with conn.execute("SELECT id,job_id FROM scheduled_channel_posts WHERE post_id=? AND status='pending'",(post_id,)) as cur:
                old=[dict(r) for r in await cur.fetchall()]
            if post["override_text"] is not None:
                obj=json.loads(content_json)
                obj["text"]=post["override_text"]
                obj["editor_override"]=True
                content_json=json.dumps(obj,ensure_ascii=False)
            await conn.execute("UPDATE scheduled_channel_posts SET status='cancelled' WHERE post_id=? AND status='pending'",(post_id,))
            async with conn.execute(
                """INSERT INTO scheduled_channel_posts(post_id,channel_id,content_json,is_suggested,schedule_time)
                   VALUES(?,?,?,?,?)""",
                (post_id,channel_id,content_json,int(is_suggested),schedule_time),
            ) as cur:
                record_id=cur.lastrowid
            await conn.commit()
            return record_id, old

    async def get_delivery_stats(self) -> dict:
        result={"inbound":{}, "scheduled":{}, "continuations":{}}
        for key,table,column in (
            ("inbound","posts","delivery_status"),
            ("scheduled","scheduled_channel_posts","status"),
            ("continuations","pending_comment_continuations","status"),
        ):
            # Imported uncertain/failed rows are archive-only under bootstrap.
            # Keep their actual DB states but do not count them as live problems.
            where=(f" WHERE NOT (id<1000000000 AND {column} IN ('uncertain','failed') AND EXISTS(SELECT 1 FROM bootstrap_state))"
                   if key in ("inbound","scheduled") else "")
            async with self._read(f"SELECT {column}, COUNT(*) FROM {table}{where} GROUP BY {column}") as cur:
                result[key]={r[0]:r[1] for r in await cur.fetchall()}
        return result

    async def get_review_deliveries(self, kind: str, limit=30, offset=0):
        # During date-bootstrap, imported low-ID records cannot be operated on
        # by /resolve. Never present those historical rows as actionable work.
        live=" AND (id>=1000000000 OR NOT EXISTS(SELECT 1 FROM bootstrap_state))"
        if kind=="inbound":
            sql="SELECT id,community_id,vk_post_id,delivery_status AS status,tg_message_id,tg_message_ids,tg_topic_id,created_at FROM posts WHERE source_deleted=0 AND delivery_status IN ('uncertain','failed')"
        elif kind=="scheduled":
            sql="SELECT id,channel_id,schedule_time,status,channel_message_id,channel_message_ids FROM scheduled_channel_posts WHERE status IN ('uncertain','failed')"
        else:
            raise ValueError("invalid delivery kind")
        async with self._read(sql+live+" ORDER BY id DESC LIMIT ? OFFSET ?",(limit,offset)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def count_legacy_review_deliveries(self):
        if await self.get_bootstrap_state() is None:return {"inbound":0,"scheduled":0}
        async with self._read("SELECT COUNT(*) FROM posts WHERE id<1000000000 AND source_deleted=0 AND delivery_status IN ('uncertain','failed')") as cur:
            inbound=(await cur.fetchone())[0]
        async with self._read("SELECT COUNT(*) FROM scheduled_channel_posts WHERE id<1000000000 AND status IN ('uncertain','failed')") as cur:
            scheduled=(await cur.fetchone())[0]
        return {"inbound":inbound,"scheduled":scheduled}

    @staticmethod
    def _valid_reconcile_ids(ids):
        return isinstance(ids,list) and 1<=len(ids)<=100 and all(type(x) is int and x>0 for x in ids) and len(ids)==len(set(ids))

    async def reconcile_post_delivery(self, post_id: int, action: str, msg_ids=None) -> bool:
        if not await self.bootstrap_mutation_allowed(post_id):
            return False
        if action=="retry":
            return await self._change(
                "UPDATE posts SET delivery_status='pending',delivery_attempts=0,next_attempt_at=0,tg_message_ids='[]',tg_message_id=NULL WHERE id=? AND source_deleted=0 AND delivery_status IN ('uncertain','failed')",
                (post_id,))
        if action=="sent" and self._valid_reconcile_ids(msg_ids):
            async with aiosqlite.connect(self.db_path,timeout=10) as conn:
                conn.row_factory=aiosqlite.Row
                await conn.execute('BEGIN IMMEDIATE')
                async with conn.execute("SELECT * FROM posts WHERE id=? AND delivery_status='uncertain' AND source_deleted=0",(post_id,)) as cur:
                    row=await cur.fetchone()
                if not row or not set(message_ids(dict(row),'tg_message_ids','tg_message_id')).issubset(msg_ids):
                    return False
                if not await self._bootstrap_ids_available(conn,msg_ids,row['community_id'],row['post_type'],row['vk_post_id']):
                    return False
                await conn.execute("UPDATE posts SET delivery_status='sent',tg_message_ids=?,tg_message_id=? WHERE id=?",(json.dumps(msg_ids),msg_ids[0],post_id))
                await conn.commit()
                return True
        return False

    async def reconcile_scheduled_delivery(self, record_id: int, action: str, msg_ids=None, moderator_id=None) -> bool:
        if not await self.bootstrap_mutation_allowed(record_id):
            return False
        if action=="retry":
            return await self._retry_schedule(record_id,moderator_id,allow_uncertain=True)
        if action not in ("sent","cancel") or (action=="sent" and not self._valid_reconcile_ids(msg_ids)):
            return False
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT * FROM scheduled_channel_posts WHERE id=?",(record_id,)) as cur:
                row=await cur.fetchone()
            if not row or row["status"] not in (("uncertain",) if action=="sent" else ("failed","uncertain")):
                return False
            if action=="sent":
                if not set(message_ids(dict(row),'channel_message_ids','channel_message_id')).issubset(msg_ids):
                    return False
                for mid in msg_ids:
                    async with conn.execute("""SELECT 1 FROM scheduled_channel_posts s WHERE s.channel_id=? AND s.id<>?
                        AND (s.channel_message_id=? OR EXISTS(SELECT 1 FROM json_each(CASE WHEN json_valid(s.channel_message_ids) THEN s.channel_message_ids ELSE '[]' END) j WHERE j.value=?)) LIMIT 1""",(row['channel_id'],record_id,mid,mid)) as cur:
                        if await cur.fetchone():
                            return False
                # Also reject an independently tracked album report companion.
                async with conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='subscriber_publications'") as cur:
                    has_subscriber_table=await cur.fetchone()
                if has_subscriber_table:
                    for mid in msg_ids:
                        async with conn.execute('SELECT 1 FROM subscriber_publications WHERE channel_id=? AND companion_id=? LIMIT 1',(row['channel_id'],mid)) as cur:
                            if await cur.fetchone():
                                return False
                await conn.execute("UPDATE scheduled_channel_posts SET status='sent',sent_at=strftime('%s','now'),channel_message_ids=?,channel_message_id=? WHERE id=?",
                                   (json.dumps(msg_ids),msg_ids[0],record_id))
            else:
                await conn.execute("UPDATE scheduled_channel_posts SET status='cancelled' WHERE id=?",(record_id,))
            if moderator_id:
                await conn.execute("UPDATE posts SET moderator_id=?,moderated_at=strftime('%s','now') WHERE id=?",(moderator_id,row["post_id"]))
                await self._audit(conn,row["post_id"],moderator_id,"resolve_"+action,row["status"],"sent" if action=="sent" else "approved",{"record_id":record_id})
            await conn.commit()
            return True

    async def record_forward(self, channel_id: int, channel_msg_id: int, chat_id: int, msg_id: int):
        await self._change(
            "INSERT OR REPLACE INTO forwarded_channel_posts(channel_id,channel_msg_id,chat_id,message_id) VALUES(?,?,?,?)",
            (channel_id,channel_msg_id,chat_id,msg_id),
        )

    async def get_forward(self, channel_id: int, channel_msg_id: int):
        async with self._read("SELECT * FROM forwarded_channel_posts WHERE channel_id=? AND channel_msg_id=?",(channel_id,channel_msg_id)) as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def claim_continuation(self, continuation_id: int, *, expected_next_chunk=None,require_unmapped=False) -> bool:
        return await self._change(
            """UPDATE pending_comment_continuations AS p SET status='sending' WHERE id=? AND status='pending'
               AND (? IS NULL OR next_chunk=?)
               AND (NOT ? OR NOT EXISTS(SELECT 1 FROM forwarded_channel_posts f
                 WHERE f.channel_id=p.channel_id AND f.channel_msg_id=p.channel_msg_id))""",
            (continuation_id,expected_next_chunk,expected_next_chunk,int(require_unmapped)))

    async def record_continuation_chunk(self, continuation_id: int, index: int):
        await self._change("UPDATE pending_comment_continuations SET next_chunk=? WHERE id=? AND status='sending'",(index,continuation_id))

    async def mark_continuation_uncertain(self, continuation_id: int):
        await self._change("UPDATE pending_comment_continuations SET status='uncertain' WHERE id=?",(continuation_id,))

    async def reset_continuation_pending(self, continuation_id: int):
        await self._change("UPDATE pending_comment_continuations SET status='pending' WHERE id=? AND status='sending'",(continuation_id,))

    async def prune_forwarded_posts(self):
        await self._change("DELETE FROM forwarded_channel_posts WHERE created_at<?",(int(time.time())-86400,))

    async def get_ready_continuations(self):
        async with self._read(
            """SELECT p.*,f.chat_id,f.message_id FROM pending_comment_continuations p
               JOIN forwarded_channel_posts f ON p.channel_id=f.channel_id AND p.channel_msg_id=f.channel_msg_id
               WHERE p.status='pending'"""
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_reserved_for_channel(self,channel_id: int):
        async with self._read(
            """SELECT id,post_id,CASE WHEN status='sent' THEN COALESCE(sent_at,schedule_time) ELSE schedule_time END AS schedule_time,status
               FROM scheduled_channel_posts WHERE channel_id=? AND
               (status IN ('pending','processing','sending','uncertain') OR
                (status='sent' AND COALESCE(sent_at,schedule_time)>=?)) ORDER BY schedule_time""",
            (channel_id,int(time.time())-86400),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def defer_post_delivery(self,post_id: int,seconds=60):
        await self._change(
            "UPDATE posts SET next_attempt_at=? WHERE id=? AND delivery_status='pending'",
            (int(time.time())+seconds,post_id),
        )

    async def get_due_source_deletions(self,limit=20):
        async with self._read(
            "SELECT * FROM posts WHERE source_delete_status='pending' AND source_delete_next_attempt<=? ORDER BY id LIMIT ?",
            (int(time.time()),limit),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def complete_source_deletion(self,post_id: int,done: bool):
        await self._change(
            "UPDATE posts SET source_delete_status=?,source_delete_next_attempt=? WHERE id=?",
            ("done" if done else "pending",0 if done else int(time.time())+60,post_id),
        )


    # Moderator and channel-policy APIs ---------------------------------------
    async def get_channel_policy(self,channel_id: int):
        async with self._read("SELECT start_min,end_min,interval_min FROM channel_policy WHERE channel_id=?",(channel_id,)) as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def set_channel_policy(self,channel_id: int,start_min: int,end_min: int,interval_min: int,moderator_id=None):
        from schedule_policy import validate_policy
        validate_policy({"start_min":start_min,"end_min":end_min,"interval_min":interval_min})
        return await self._change(
            """INSERT INTO channel_policy(channel_id,start_min,end_min,interval_min,moderator_id)
               SELECT ?,?,?,?,? WHERE EXISTS(SELECT 1 FROM communities WHERE channel_id=?)
               ON CONFLICT(channel_id) DO UPDATE SET start_min=excluded.start_min,end_min=excluded.end_min,
                 interval_min=excluded.interval_min,moderator_id=excluded.moderator_id,updated_at=strftime('%s','now')""",
            (channel_id,start_min,end_min,interval_min,moderator_id,channel_id),
        )

    async def get_channel_schedule(self,channel_id: int,start_ts: int,end_ts: int):
        async with self._read(
            """SELECT s.*,p.tg_topic_id,p.tg_message_id,p.community_id,p.moderation_status,p.override_text,
                      p.post_type,p.source_deleted,p.delivery_status AS source_delivery_status
               FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
               WHERE s.channel_id=? AND s.schedule_time>=? AND s.schedule_time<? AND s.status<>'cancelled'
               ORDER BY s.schedule_time,s.id""",
            (channel_id,start_ts,end_ts),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_moderation_posts(self,community_id: int,status=None,limit=20,offset=0):
        status=None if status=="all" else status
        async with self._read(
            """SELECT * FROM posts WHERE community_id=? AND source_deleted=0 AND delivery_status='sent'
               AND (id>=1000000000 OR NOT EXISTS(SELECT 1 FROM bootstrap_state WHERE id=1))
               AND (? IS NULL OR moderation_status=?)
               ORDER BY created_at,id LIMIT ? OFFSET ?""",
            (community_id,status,status,limit,offset),
        ) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_moderation_events(self,post_id: int,limit=20):
        async with self._read("SELECT * FROM moderation_events WHERE post_id=? ORDER BY id DESC LIMIT ?",(post_id,limit)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    @staticmethod
    async def _audit(conn,post_id,moderator_id,event,old_status,new_status,details=None):
        await conn.execute(
            "INSERT INTO moderation_events(post_id,moderator_id,event,old_status,new_status,details) VALUES(?,?,?,?,?,?)",
            (post_id,moderator_id,event,old_status,new_status,json.dumps(details,ensure_ascii=False) if details is not None else None),
        )

    async def set_moderation(self,post_id: int,status: str,moderator_id: int,defer_until=None,reason=None,*,expected_moderation_status=_UNSET,expected_moderated_at=_UNSET) -> bool:
        if not await self.bootstrap_mutation_allowed(post_id):
            return False
        if status not in ("pending","approved","skip","defer","reject") or not moderator_id:
            return False
        if reason is not None and (not isinstance(reason,str) or len(reason)>200):
            return False
        if status=="defer":
            try:
                defer_until=int(defer_until)
                if defer_until<=int(time.time()):
                    return False
            except (TypeError,ValueError):
                return False
        else:
            defer_until=None
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                """SELECT moderation_status,moderated_at FROM posts WHERE id=? AND source_deleted=0 AND delivery_status='sent'
                   AND moderation_status<>'sent' AND NOT EXISTS(
                       SELECT 1 FROM scheduled_channel_posts WHERE post_id=posts.id AND status IN ('pending','processing','sending','uncertain','sent'))""",
                (post_id,),
            ) as cur:
                p=await cur.fetchone()
            if not p:
                return False
            if expected_moderation_status is not _UNSET and p['moderation_status']!=expected_moderation_status:
                return False
            if expected_moderated_at is not _UNSET and p['moderated_at']!=expected_moderated_at:
                return False
            await conn.execute("UPDATE posts SET moderation_status=?,moderation_until=?,moderator_id=?,moderated_at=strftime('%s','now') WHERE id=?",
                               (status,defer_until,moderator_id,post_id))
            await self._audit(conn,post_id,moderator_id,"moderate",p["moderation_status"],status,{"defer_until":defer_until,"reason":reason if status=="reject" else None})
            await conn.commit()
            return True

    async def mark_manual_moderation(self,post_id: int,moderator_id: int,undo=False) -> bool:
        if not await self.bootstrap_mutation_allowed(post_id):
            return False
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                """SELECT moderation_status FROM posts WHERE id=? AND source_deleted=0 AND delivery_status='sent'
                   AND NOT EXISTS(SELECT 1 FROM scheduled_channel_posts WHERE post_id=posts.id
                     AND status IN ('pending','processing','sending','uncertain','sent'))""",(post_id,)
            ) as cur:
                row=await cur.fetchone()
            if not row or (undo and row["moderation_status"]!="sent") or (not undo and row["moderation_status"]=="sent"):
                return False
            if undo:
                async with conn.execute("SELECT event FROM moderation_events WHERE post_id=? ORDER BY id DESC LIMIT 1",(post_id,)) as cur:
                    ev=await cur.fetchone()
                if not ev or ev["event"]!="manual_sent":
                    return False
            target="approved" if undo else "sent"
            await conn.execute("UPDATE posts SET moderation_status=?,moderation_until=NULL,moderator_id=?,moderated_at=strftime('%s','now') WHERE id=?",(target,moderator_id,post_id))
            await self._audit(conn,post_id,moderator_id,"manual_undo" if undo else "manual_sent",row["moderation_status"],target)
            await conn.commit()
            return True

    async def cancel_schedule_for_moderator(self,record_id: int,moderator_id: int) -> bool:
        if not await self.bootstrap_mutation_allowed(record_id):
            return False
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT post_id,schedule_time FROM scheduled_channel_posts WHERE id=? AND status='pending'",(record_id,)) as cur:
                row=await cur.fetchone()
            if not row:
                return False
            await conn.execute("UPDATE scheduled_channel_posts SET status='cancelled' WHERE id=? AND status='pending'",(record_id,))
            await conn.execute("UPDATE posts SET moderator_id=?,moderated_at=strftime('%s','now') WHERE id=?",(moderator_id,row["post_id"]))
            await self._audit(conn,row["post_id"],moderator_id,"cancel","scheduled","approved",{"record_id":record_id,"schedule_time":row["schedule_time"]})
            await conn.commit()
            return True

    # Atomic plan snapshot / commit ------------------------------------------
    async def _read_plan_state(self,conn,channel_id,post_ids,default_policy,anchor):
        async with conn.execute("SELECT start_min,end_min,interval_min FROM channel_policy WHERE channel_id=?",(channel_id,)) as cur:
            row=await cur.fetchone()
            policy=dict(row) if row else dict(default_policy)
        async with conn.execute(
            """SELECT s.id,s.post_id,s.channel_id,
                 CASE WHEN s.status='sent' THEN COALESCE(s.sent_at,s.schedule_time) ELSE s.schedule_time END AS schedule_time,
                 s.status,s.content_json,s.is_suggested,s.job_id,p.source_deleted
               FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id WHERE s.channel_id=?
               AND (s.status IN ('pending','processing','sending','uncertain') OR
                 (s.status='sent' AND COALESCE(s.sent_at,s.schedule_time)>=?))
               ORDER BY s.id""",
            (channel_id,anchor-86400),
        ) as cur:
            records=[dict(r) for r in await cur.fetchall()]
        posts=[]
        if post_ids:
            if len(post_ids)>60:
                raise ScheduleConflict("Выберите не более 60 объявлений.")
            marks=",".join("?" for _ in post_ids)
            async with conn.execute(
                f"""SELECT p.*,c.channel_id FROM posts p JOIN communities c ON c.vk_id=p.community_id
                    WHERE p.id IN ({marks}) ORDER BY p.id""",tuple(post_ids)
            ) as cur:
                posts=[dict(r) for r in await cur.fetchall()]
            for p in posts:
                async with conn.execute("SELECT status FROM scheduled_channel_posts WHERE post_id=? ORDER BY id",(p["id"],)) as cur:
                    p["schedule_statuses"]=",".join(r[0] for r in await cur.fetchall())
        return {"policy":policy,"records":records,"posts":posts}

    async def get_channel_plan_state(self,channel_id: int,post_ids,default_policy,anchor):
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN")
            return await self._read_plan_state(conn,channel_id,post_ids,default_policy,anchor)

    async def _write_channel_plan(self,conn,plan,state,moderator_id):
        if not moderator_id:
            raise ScheduleConflict("Необходим идентификатор модератора.")
        changes=plan["changes"]
        async with conn.execute("SELECT 1 FROM bootstrap_state WHERE id=1") as cur:
            boot=await cur.fetchone()
        if boot and any(c["post_id"]<1000000000 or (c["old_record_id"] is not None and c["old_record_id"]<1000000000) for c in changes):
            raise ScheduleConflict("Архивные кнопки прежнего бота недействительны; используйте новые объявления из проверки загрузки.")
        changed_old={x["old_record_id"] for x in changes if x["old_record_id"]}
        if len({x["post_id"] for x in changes})!=len(changes):
            raise ScheduleConflict("Повторяющееся объявление в операции.")
        if any(c["new_time"]<=int(time.time()) for c in changes):
            raise ScheduleConflict("Время публикации уже прошло. Обновите план.")
        records={r["id"]:r for r in state["records"]}
        posts={p["id"]:p for p in state["posts"]}
        for change in changes:
            async with conn.execute("SELECT id,status FROM scheduled_channel_posts WHERE post_id=? AND status IN ('pending','processing','sending','uncertain')",(change["post_id"],)) as cur:
                if any(r["id"] not in changed_old or r["status"]!="pending" for r in await cur.fetchall()):
                    raise ScheduleConflict("Расписание объявления изменилось или отправка выполняется.")
        for record_id in changed_old:
            async with conn.execute("UPDATE scheduled_channel_posts SET status='cancelled' WHERE id=? AND status='pending'",(record_id,)) as cur:
                if cur.rowcount!=1:
                    raise ScheduleConflict("Запись уже начала отправляться; обновите план.")
        result=[]
        for change in changes:
            pid=change["post_id"]
            old=records.get(change["old_record_id"])
            if old:
                content_json=old["content_json"];is_suggested=old["is_suggested"]
                previous_status="scheduled"
            else:
                p=posts[pid]
                content=json.loads(p["content_json"])
                if p["override_text"] is not None:
                    content["text"]=p["override_text"]
                    content["editor_override"]=True
                content_json=json.dumps(content,ensure_ascii=False);is_suggested=int(p["post_type"]=="suggested")
                previous_status=p["moderation_status"]
            policy=plan["policy"]
            manual_override=int((plan["override"] and change["new_time"]==plan["target_time"]) or plan["action"]=="swap")
            async with conn.execute(
                """INSERT INTO scheduled_channel_posts(post_id,channel_id,content_json,is_suggested,schedule_time,
                   policy_start_min,policy_end_min,policy_interval_seconds,manual_override) VALUES(?,?,?,?,?,?,?,?,?)""",
                (pid,plan["channel_id"],content_json,is_suggested,change["new_time"],policy["start_min"],policy["end_min"],policy["interval_min"]*60,manual_override),
            ) as cur:
                new_id=cur.lastrowid
            await conn.execute("UPDATE posts SET moderation_status='scheduled',moderation_until=NULL,moderator_id=?,moderated_at=strftime('%s','now') WHERE id=?",(moderator_id,pid))
            await self._audit(conn,pid,moderator_id,plan["action"],previous_status,"scheduled",
                              {"old_record_id":change["old_record_id"],"old_time":change["old_time"],"record_id":new_id,"new_time":change["new_time"]})
            result.append({"post_id":pid,"record_id":new_id,"schedule_time":change["new_time"],"old_record_id":change["old_record_id"],
                           "old_job_id":old.get("job_id") if old else None})
        return result

    async def apply_channel_plan(self,plan,config,moderator_id):
        from schedule_policy import build_plan,defaults
        now=int(time.time())
        if plan["expires_at"]<now:
            raise ScheduleConflict("План устарел. Создайте новый предпросмотр.")
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("BEGIN IMMEDIATE")
            state=await self._read_plan_state(conn,plan["channel_id"],plan["post_ids"],defaults(config),plan["created_at"])
            fresh=build_plan(state,config,plan["channel_id"],plan["action"],post_ids=plan["post_ids"],record_ids=plan["record_ids"],
                target_time=plan["target_time"],earliest=plan["earliest"],override=plan["override"],created_at=plan["created_at"])
            if fresh["fingerprint"]!=plan["fingerprint"] or fresh["changes"]!=plan["changes"]:
                raise ScheduleConflict("Очередь или объявления изменились. Создайте новый предпросмотр.")
            result=await self._write_channel_plan(conn,fresh,state,moderator_id)
            await conn.commit()
            return result

    async def direct_channel_schedule(self,config,channel_id,action,post_id,moderator_id,target_time=None,*,expected_reservation=None):
        from schedule_policy import build_plan,defaults
        if action not in ("next","manual"):
            raise ScheduleConflict("Это действие требует предварительного подтверждения.")
        now=int(time.time())
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("BEGIN IMMEDIATE")
            state=await self._read_plan_state(conn,channel_id,[post_id],defaults(config),now)
            if expected_reservation is not None:
                async with conn.execute("SELECT id,schedule_time FROM scheduled_channel_posts WHERE post_id=? AND status='pending' ORDER BY id",(post_id,)) as cur:
                    current=tuple((r["id"],r["schedule_time"]) for r in await cur.fetchall())
                if current!=tuple(expected_reservation):
                    raise ScheduleConflict("Расписание объявления изменилось. Откройте свежий список слотов.")
            plan=build_plan(state,config,channel_id,action,post_ids=[post_id],target_time=target_time,created_at=now)
            result=await self._write_channel_plan(conn,plan,state,moderator_id)
            await conn.commit()
            return result


    async def _retry_schedule(self,record_id,moderator_id=None,allow_uncertain=False):
        if not await self.bootstrap_mutation_allowed(record_id):
            return False
        now=int(time.time())
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                """SELECT s.*,p.source_deleted FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
                   WHERE s.id=?""",(record_id,)
            ) as cur:
                row=await cur.fetchone()
            if not row or row["source_deleted"] or row["status"] not in (("failed","uncertain") if allow_uncertain else ("failed",)):
                return False
            if not allow_uncertain and (row["channel_message_id"] or json.loads(row["channel_message_ids"] or "[]")):
                return False
            async with conn.execute("SELECT interval_min FROM channel_policy WHERE channel_id=?",(row["channel_id"],)) as cur:
                policy=await cur.fetchone()
            gap=policy["interval_min"]*60 if policy else (row["policy_interval_seconds"] or 3600)
            async with conn.execute(
                """SELECT id FROM scheduled_channel_posts WHERE id<>? AND
                   ((post_id=? AND status IN ('pending','processing','sending','uncertain'))
                   OR (channel_id=? AND (status='sending' OR
                    (status IN ('pending','processing','uncertain') AND ABS(schedule_time-?)<?) OR
                    (status='sent' AND ABS(COALESCE(sent_at,schedule_time)-?)<?)))) LIMIT 1""",
                (record_id,row["post_id"],row["channel_id"],now,gap,now,gap),
            ) as cur:
                if await cur.fetchone():
                    return False
            await conn.execute(
                """UPDATE scheduled_channel_posts SET status='pending',schedule_time=?,channel_message_ids='[]',
                   channel_message_id=NULL,manual_override=1,policy_interval_seconds=? WHERE id=?""",(now,gap,record_id),
            )
            if moderator_id:
                await conn.execute("UPDATE posts SET moderator_id=?,moderated_at=strftime('%s','now') WHERE id=?",(moderator_id,row["post_id"]))
                await self._audit(conn,row["post_id"],moderator_id,"retry",row["status"],"scheduled",{"record_id":record_id})
            await conn.commit()
            return True

    async def release_due_moderation(self):
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                """SELECT id,community_id,tg_message_id FROM posts WHERE moderation_status='defer'
                   AND moderation_until<=strftime('%s','now') AND source_deleted=0 AND delivery_status='sent'
                   AND NOT EXISTS(SELECT 1 FROM scheduled_channel_posts s WHERE s.post_id=posts.id
                     AND s.status IN ('pending','processing','sending','uncertain','sent'))"""
            ) as cur:
                rows=[dict(r) for r in await cur.fetchall()]
            for row in rows:
                await conn.execute("UPDATE posts SET moderation_status='pending',moderation_until=NULL,moderated_at=strftime('%s','now') WHERE id=? AND moderation_status='defer'",(row["id"],))
                await self._audit(conn,row["id"],None,"defer_expired","defer","pending")
            await conn.commit()
            return rows


    async def get_forum_group_id(self):
        async with self._read("SELECT group_id FROM forum_binding WHERE id=1") as cur:
            row=await cur.fetchone()
            return row[0] if row else None

    async def get_topic_binding_metadata(self):
        rows=await self.get_communities()
        group=await self.get_forum_group_id()
        async with self._read(
            """SELECT p.community_id,COUNT(*) FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
               WHERE s.status IN ('pending','processing','sending','uncertain') GROUP BY p.community_id"""
        ) as cur:
            active={r[0]:r[1] for r in await cur.fetchall()}
        async with self._read(
            """SELECT id,community_id,post_type,tg_topic_id FROM posts WHERE delivery_status IN ('pending','sending') AND source_deleted=0"""
        ) as cur:
            pending=[dict(r) for r in await cur.fetchall()]
        async with self._read(
            """SELECT 'schedule' AS kind,s.id,p.community_id,s.channel_id FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
               WHERE s.status IN ('pending','processing','sending','uncertain')"""
        ) as cur:
            pending.extend(dict(r) for r in await cur.fetchall())
        return rows,group,active,pending

    async def apply_forum_binding_plan(self,plan):
        """Apply only a fully validated explicit binding plan, never erase IDs."""
        from topic_bindings import TopicBindingError
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("PRAGMA foreign_keys=ON")
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT * FROM communities") as cur:
                rows={r["vk_id"]:dict(r) for r in await cur.fetchall()}
            key_fields=("channel_id","published_topic_id","suggested_topic_id","last_post_id","last_suggest_id")
            if set(rows)!=set(plan["original"]) or any(
                any(r.get(k)!=plan["original"][cid].get(k) for k in key_fields) for cid,r in rows.items()
            ):
                raise TopicBindingError("Привязки изменились при проверке. Остановите другой экземпляр и повторите запуск.")
            async with conn.execute("SELECT group_id FROM forum_binding WHERE id=1") as cur:
                stored=await cur.fetchone()
            actual=stored[0] if stored else None
            if actual!=plan["stored_group_id"]:
                raise TopicBindingError("Группа привязки изменилась во время проверки.")
            targets={r["vk_id"]:r for r in plan["proposed"]}
            async with conn.execute(
                """SELECT s.id,p.community_id,s.channel_id FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
                   WHERE s.status IN ('pending','processing','sending','uncertain')"""
            ) as cur:
                for r in await cur.fetchall():
                    target=targets.get(r["community_id"])
                    if not target or r["channel_id"]!=target["channel_id"]:
                        raise TopicBindingError("Активное расписание изменилось или назначено иному каналу.")
            async with conn.execute(
                """SELECT id,community_id,post_type,tg_topic_id FROM posts WHERE delivery_status IN ('pending','sending') AND source_deleted=0"""
            ) as cur:
                for r in await cur.fetchall():
                    target=targets.get(r["community_id"])
                    field="published_topic_id" if r["post_type"]=="published" else "suggested_topic_id"
                    if not target or r["tg_topic_id"]!=target[field]:
                        raise TopicBindingError("Входящая очередь изменилась или ссылается на иной топик.")
            for r in plan["proposed"]:
                old=rows.get(r["vk_id"])
                if old:
                    if old["channel_id"]!=r["channel_id"]:
                        async with conn.execute(
                            """SELECT 1 FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
                               WHERE p.community_id=? AND s.status IN ('pending','processing','sending','uncertain') LIMIT 1""",(r["vk_id"],)
                        ) as cur:
                            if await cur.fetchone():
                                raise TopicBindingError("В изменяемом канале появилась активная публикация; запуск остановлен.")
                    # Existing IDs and last IDs are preserved exactly, except
                    # explicit filling of absent binding or allowed channel correction.
                    await conn.execute(
                        "UPDATE communities SET channel_id=?,published_topic_id=?,suggested_topic_id=? WHERE vk_id=?",
                        (r["channel_id"],r["published_topic_id"],r["suggested_topic_id"],r["vk_id"]),
                    )
                else:
                    await conn.execute(
                        """INSERT INTO communities(vk_id,name,screen_name,channel_id,published_topic_id,suggested_topic_id,last_post_id,last_suggest_id)
                           VALUES(?,?,?,?,?,?,?,?)""",
                        (r["vk_id"],r["name"],r["screen_name"],r["channel_id"],r["published_topic_id"],r["suggested_topic_id"],r["last_post_id"],r["last_suggest_id"]),
                    )
            await conn.execute("INSERT OR IGNORE INTO forum_binding(id,group_id) VALUES(1,?)",(plan["group_id"],))
            await conn.commit()

    async def get_general_panel_state(self,group_id):
        async with self._read("SELECT * FROM general_panel_state WHERE group_id=?",(group_id,)) as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def claim_general_panel(self,group_id):
        # A previous ambiguous send is never automatically retried.
        return await self._change(
            """INSERT INTO general_panel_state(group_id,message_id,status) VALUES(?,NULL,'sending')
               ON CONFLICT(group_id) DO UPDATE SET status='sending',message_id=NULL,updated_at=strftime('%s','now')
               WHERE general_panel_state.status='missing'""",(group_id,))

    async def save_general_panel_message(self,group_id,message_id):
        return await self._change(
            "UPDATE general_panel_state SET message_id=?,status='ready',updated_at=strftime('%s','now') WHERE group_id=? AND status='sending'",
            (message_id,group_id))

    async def mark_general_panel_missing(self,group_id,expected_message_id):
        return await self._change(
            "UPDATE general_panel_state SET message_id=NULL,status='missing',updated_at=strftime('%s','now') WHERE group_id=? AND status='ready' AND message_id=?",
            (group_id,expected_message_id))

    async def mark_general_panel_uncertain(self,group_id):
        return await self._change(
            "UPDATE general_panel_state SET status='uncertain',updated_at=strftime('%s','now') WHERE group_id=? AND (status='sending' OR (status='ready' AND message_id IS NULL))",
            (group_id,))

    async def reset_general_panel_for_retry(self,group_id):
        return await self._change(
            "UPDATE general_panel_state SET status='missing',message_id=NULL,updated_at=strftime('%s','now') WHERE group_id=? AND status IN ('uncertain','missing')",
            (group_id,))

    async def adopt_general_panel_message(self,group_id,message_id):
        return await self._change(
            """INSERT INTO general_panel_state(group_id,message_id,status) VALUES(?,?,'ready')
               ON CONFLICT(group_id) DO UPDATE SET status='ready',message_id=excluded.message_id,updated_at=strftime('%s','now')
               WHERE general_panel_state.status IN ('uncertain','missing') OR (general_panel_state.status='ready' AND general_panel_state.message_id=excluded.message_id)""",(group_id,message_id))


    # Date-based, one-time bootstrap ---------------------------------------
    async def initialize_bootstrap(self,config,now=None):
        from bootstrap import parse_cutoff,ID_BASE
        configured=parse_cutoff(config.BOOTSTRAP_FROM) if getattr(config,"BOOTSTRAP_FROM",None) else None
        now=int(time.time()) if now is None else int(now)
        if configured is not None and configured>now:
            raise ValueError("BOOTSTRAP_FROM is in the future.")
        exclusive=getattr(config,"BOOTSTRAP_CONFIRM_EXCLUSIVE_SOURCE",False)
        stopped=parse_cutoff(config.OLD_BOT_STOPPED_AT) if getattr(config,"OLD_BOT_STOPPED_AT","") else None
        if exclusive and stopped is None:
            raise ValueError("Explicit OLD_BOT_STOPPED_AT is required for exclusive-source bootstrap.")
        if stopped is not None and stopped>now:
            raise ValueError("OLD_BOT_STOPPED_AT is in the future.")
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT * FROM bootstrap_state WHERE id=1") as cur:
                state=await cur.fetchone()
            if state is None and configured is None:
                return None
            if state is not None and configured is not None and configured!=state["cutoff_ts"]:
                raise ValueError("BOOTSTRAP_FROM differs from persisted cutoff; automatic re-bootstrap refused.")
            if stopped is not None and stopped<(state["cutoff_ts"] if state else configured):
                raise ValueError("OLD_BOT_STOPPED_AT precedes bootstrap cutoff.")
            if state and state["safe_live_after"] is not None and stopped is not None and stopped!=state["safe_live_after"]:
                raise ValueError("Attested stop time differs from persisted safe-forward boundary.")
            if not getattr(config,"POLL_ENABLED",True):
                async with conn.execute("SELECT COUNT(*) FROM bootstrap_lanes WHERE status='scanning'") as cur:
                    undrained=(await cur.fetchone())[0]
                if state is None or undrained:
                    raise ValueError("Enable VK_POLLING_ENABLED for unfinished date bootstrap; Long Poll alone cannot backfill wall/proposals.")
            if state is None:
                live_after=stopped if exclusive else None
                await conn.execute("INSERT INTO bootstrap_state(id,cutoff_ts,started_at,safe_live_after) VALUES(1,?,?,?)",
                                   (configured,now,live_after))
                # Old persisted IDs are historical; reserve a high ID range for
                # all newly-created callback records, independently of old counters.
                for table in ("posts","scheduled_channel_posts"):
                    async with conn.execute("SELECT seq FROM sqlite_sequence WHERE name=?",(table,)) as cur:
                        seq=await cur.fetchone()
                    if seq:
                        await conn.execute("UPDATE sqlite_sequence SET seq=MAX(seq,1000000000) WHERE name=?",(table,))
                    else:
                        await conn.execute("INSERT INTO sqlite_sequence(name,seq) VALUES(?,1000000000)",(table,))
                # Imported historical work is not a trusted delivery queue.
                await conn.execute("""UPDATE posts SET delivery_status='bootstrap_review',bootstrap_resolution='legacy_pending_unknown'
                    WHERE delivery_status='pending' AND source_deleted=0""")
                await conn.execute("""UPDATE scheduled_channel_posts SET status='uncertain'
                    WHERE status IN ('pending','processing','sending')""")
                await conn.execute("UPDATE pending_comment_continuations SET status='uncertain' WHERE status IN ('pending','sending')")
                await conn.execute("DELETE FROM poll_catchup")
            elif state["safe_live_after"] is None and exclusive:
                # If exclusivity was confirmed later, the ambiguous period
                # remains historical and is never silently released.
                await conn.execute("UPDATE bootstrap_state SET safe_live_after=? WHERE id=1",(stopped,))
            for comm in config.COMMUNITIES:
                async with conn.execute("SELECT last_post_id,last_suggest_id FROM communities WHERE vk_id=?",(comm.group_id,)) as cur:
                    row=await cur.fetchone()
                if not row:
                    raise ValueError(f"Missing verified topic binding for VK {comm.group_id}.")
                for lane,original in (("published",row["last_post_id"]),("suggested",row["last_suggest_id"])):
                    await conn.execute("INSERT OR IGNORE INTO bootstrap_lanes(community_id,post_type,original_watermark) VALUES(?,?,?)",
                                       (comm.group_id,lane,original))
            if not getattr(config,"POLL_ENABLED",True):
                async with conn.execute("SELECT COUNT(*) FROM bootstrap_lanes WHERE status='scanning'") as cur:
                    if (await cur.fetchone())[0]:
                        raise ValueError("Enable VK_POLLING_ENABLED to finish bootstrap lanes.")
            await conn.commit()
        return await self.get_bootstrap_state()

    async def get_bootstrap_state(self):
        async with self._read("SELECT * FROM bootstrap_state WHERE id=1") as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def get_bootstrap_lane(self,community_id,post_type):
        async with self._read("SELECT * FROM bootstrap_lanes WHERE community_id=? AND post_type=?",(community_id,post_type)) as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def save_bootstrap_progress(self,community_id,post_type,offset,head_high,older_pages):
        await self._change(
            """UPDATE bootstrap_lanes SET next_offset=?,head_high_id=?,older_pages=?
               WHERE community_id=? AND post_type=? AND status='scanning'""",
            (offset,head_high,older_pages,community_id,post_type))

    async def finish_bootstrap_lane(self,community_id,post_type,head_high):
        # The old watermark was saved in bootstrap_lanes. Only after durable
        # date scan completion set a new progress watermark. A single event
        # never advances it, and restart repeats unfinished pages safely.
        col=self._LAST_ID_COL[post_type]
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute(
                """UPDATE bootstrap_lanes SET status='complete',head_high_id=?,completed_at=strftime('%s','now')
                   WHERE community_id=? AND post_type=? AND status='scanning'""",
                (head_high,community_id,post_type)) as cur:
                changed=cur.rowcount==1
            if changed:
                await conn.execute(f"UPDATE communities SET {col}=? WHERE vk_id=?",(head_high,community_id))
                await conn.execute("DELETE FROM poll_catchup WHERE community_id=? AND post_type=?",(community_id,post_type))
            await conn.commit()
            return changed

    async def save_bootstrap_candidate(self,vk_post_id,community_id,post_type,topic_id,content_json,source_date):
        """One transaction chooses review/delivered/fresh queue from evidence and actual date."""
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT * FROM bootstrap_state WHERE id=1") as cur:
                state=await cur.fetchone()
            if not state:
                return None
            field=self._TOPIC_COL[post_type]
            async with conn.execute(f"SELECT {field} FROM communities WHERE vk_id=?",(community_id,)) as cur:
                bound=await cur.fetchone()
            if not bound or bound[0]!=topic_id:
                raise ValueError("Bootstrap candidate references a different topic.")
            actual_date=source_date if type(source_date) is int and 0<source_date<=int(time.time())+300 else None
            async with conn.execute("SELECT * FROM posts WHERE vk_post_id=? AND community_id=? AND post_type=?",
                                    (vk_post_id,community_id,post_type)) as cur:
                existing=await cur.fetchone()
            if actual_date is not None and actual_date<state["cutoff_ts"]:
                if existing and existing["delivery_status"] in ("bootstrap_review","bootstrap_deferred") and existing["source_date"] is None:
                    await conn.execute("UPDATE posts SET source_date=?,delivery_status='bootstrap_skipped',bootstrap_resolution='before_cutoff' WHERE id=?",
                                       (actual_date,existing["id"]))
                    await conn.commit()
                return None
            async with conn.execute("SELECT * FROM bootstrap_history WHERE community_id=? AND post_type=? AND vk_post_id=?",
                                    (community_id,post_type,vk_post_id)) as cur:
                evidence=await cur.fetchone()
            if evidence and evidence["topic_id"]!=topic_id:
                raise ValueError("Bootstrap history references a different topic.")
            async with conn.execute("SELECT topic_id,checked_at,release_allowed FROM bootstrap_absence WHERE community_id=? AND post_type=? AND vk_post_id=?",
                                    (community_id,post_type,vk_post_id)) as cur:
                absence=await cur.fetchone()
            verified_absent=bool(absence and absence["topic_id"]==topic_id and absence["release_allowed"] and actual_date is not None and actual_date<=absence["checked_at"])
            if existing and existing["tg_topic_id"]!=topic_id:
                # Preserve old historical rows; collision requires manual review.
                if not evidence:
                    await conn.execute(
                        """INSERT OR IGNORE INTO bootstrap_conflicts VALUES(?,?,?,?,?,?,?)""",
                        (community_id,post_type,vk_post_id,existing["id"],topic_id,actual_date,"historic row has different topic"),
                    )
                    await conn.commit()
                return None
            if existing:
                if existing["delivery_status"] in ("bootstrap_review","bootstrap_deferred","bootstrap_skipped"):
                    # A later valid date can resolve missing date, but never
                    # silently release an already staged ambiguous candidate.
                    await conn.execute("UPDATE posts SET source_date=COALESCE(?,source_date),content_json=? WHERE id=?",
                                       (actual_date,content_json,existing["id"]))
                    if verified_absent and existing["delivery_status"]=="bootstrap_review" and existing["bootstrap_resolution"] not in ("restore","before_cutoff"):
                        await conn.execute("UPDATE posts SET delivery_status='pending',bootstrap_resolution='verified_absent_manifest' WHERE id=?",(existing["id"],))
                    await conn.commit()
                return existing["id"]
            live=state["safe_live_after"]
            if evidence:
                ids=json.loads(evidence["tg_message_ids"])
                status="sent";resolution="present_manifest";anchor=ids[0]
            elif verified_absent:
                ids=[];status="pending";resolution="verified_absent_manifest";anchor=None
            elif actual_date is not None and live is not None and actual_date>live:
                ids=[];status="pending";resolution="exclusive_live";anchor=None
            else:
                ids=[];status="bootstrap_review";resolution="missing_date" if actual_date is None else "history_unverified";anchor=None
            async with conn.execute(
                """INSERT INTO posts(vk_post_id,community_id,post_type,tg_topic_id,content_json,source_date,
                  delivery_status,tg_message_ids,tg_message_id,bootstrap_resolution,created_at)
                  VALUES(?,?,?,?,?,?,?,?,?,?,?)""",
                (vk_post_id,community_id,post_type,topic_id,content_json,actual_date,status,json.dumps(ids),anchor,resolution,actual_date or int(time.time())),
            ) as cur:
                pid=cur.lastrowid
            await conn.commit()
            return pid

    @staticmethod
    async def _bootstrap_ids_available(conn,ids,cid,lane,vk_id):
        # Telegram message IDs are unique in a forum supergroup, even across topics.
        for msg in ids:
            async with conn.execute(
                """SELECT 1 FROM posts p WHERE NOT(p.community_id=? AND p.post_type=? AND p.vk_post_id=?)
                   AND (p.tg_message_id=? OR EXISTS(SELECT 1 FROM json_each(
                         CASE WHEN json_valid(p.tg_message_ids) THEN p.tg_message_ids ELSE '[]' END) j WHERE j.value=?))
                   LIMIT 1""",(cid,lane,vk_id,msg,msg)) as cur:
                if await cur.fetchone():
                    return False
            async with conn.execute(
                """SELECT 1 FROM bootstrap_history h WHERE NOT(h.community_id=? AND h.post_type=? AND h.vk_post_id=?)
                   AND EXISTS(SELECT 1 FROM json_each(h.tg_message_ids) j WHERE j.value=?) LIMIT 1""",
                (cid,lane,vk_id,msg)) as cur:
                if await cur.fetchone():
                    return False
        return True

    async def import_bootstrap_history(self,rows,absences=None):
        """Atomic idempotent exact positives and separately gated source-level absence."""
        absences=absences or []
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            for row in rows:
                cid,lane,vk_id,topic,ids=(row[k] for k in ("community_id","post_type","vk_post_id","topic_id","tg_message_ids"))
                field=self._TOPIC_COL[lane]
                async with conn.execute(f"SELECT {field} FROM communities WHERE vk_id=?",(cid,)) as cur:
                    bound=await cur.fetchone()
                if not bound or bound[0]!=topic:
                    raise ValueError("Manifest topic differs from verified binding.")
                if not await self._bootstrap_ids_available(conn,ids,cid,lane,vk_id):
                    raise ValueError("A Telegram message ID is already bound to another source key.")
                encoded=json.dumps(ids)
                async with conn.execute("SELECT topic_id,tg_message_ids FROM bootstrap_history WHERE community_id=? AND post_type=? AND vk_post_id=?",
                                        (cid,lane,vk_id)) as cur:
                    known=await cur.fetchone()
                if known and (known["topic_id"]!=topic or json.loads(known["tg_message_ids"])!=ids):
                    raise ValueError("Manifest conflicts with existing verified evidence; resolve manually.")
                async with conn.execute("SELECT release_allowed FROM bootstrap_absence WHERE community_id=? AND post_type=? AND vk_post_id=?",(cid,lane,vk_id)) as cur:
                    opposite=await cur.fetchone()
                if opposite:
                    # Later positive evidence supersedes unclaimed absence and
                    # must prevent a duplicate. This occurs before workers run.
                    await conn.execute("DELETE FROM bootstrap_absence WHERE community_id=? AND post_type=? AND vk_post_id=?",(cid,lane,vk_id))
                await conn.execute("INSERT OR IGNORE INTO bootstrap_history(community_id,post_type,vk_post_id,topic_id,tg_message_ids,source) VALUES(?,?,?,?,?,'manifest')",
                                   (cid,lane,vk_id,topic,encoded))
                # Existing staged rows become delivered only when exact positive evidence matches.
                await conn.execute(
                    """UPDATE posts SET delivery_status='sent',tg_message_id=?,tg_message_ids=?,
                       bootstrap_resolution='present_manifest',bootstrap_resolved_at=strftime('%s','now')
                       WHERE community_id=? AND post_type=? AND vk_post_id=? AND tg_topic_id=?
                       AND (delivery_status IN ('bootstrap_review','bootstrap_deferred','bootstrap_skipped') OR
                            (delivery_status='pending' AND delivery_attempts=0))""",
                    (ids[0],encoded,cid,lane,vk_id,topic))
            for row in absences:
                cid,lane,vk_id,topic,checked,release=(row[k] for k in ("community_id","post_type","vk_post_id","topic_id","checked_at","release_allowed"))
                field=self._TOPIC_COL[lane]
                async with conn.execute(f"SELECT {field} FROM communities WHERE vk_id=?",(cid,)) as cur:
                    bound=await cur.fetchone()
                if not bound or bound[0]!=topic:
                    raise ValueError("Absence evidence topic differs from verified binding.")
                async with conn.execute("SELECT 1 FROM bootstrap_history WHERE community_id=? AND post_type=? AND vk_post_id=?",(cid,lane,vk_id)) as cur:
                    if await cur.fetchone():
                        raise ValueError("Absence evidence conflicts with verified existing Telegram delivery.")
                await conn.execute(
                    """INSERT INTO bootstrap_absence VALUES(?,?,?,?,?,?)
                       ON CONFLICT(community_id,post_type,vk_post_id) DO UPDATE SET
                       checked_at=CASE WHEN release_allowed=1 AND excluded.release_allowed=0 THEN checked_at ELSE MAX(checked_at,excluded.checked_at) END,
                       release_allowed=MAX(release_allowed,excluded.release_allowed)""",
                    (cid,lane,vk_id,topic,checked,release))
                if release:
                    await conn.execute(
                        """UPDATE posts SET delivery_status='pending',bootstrap_resolution='verified_absent_manifest'
                           WHERE community_id=? AND post_type=? AND vk_post_id=? AND tg_topic_id=?
                           AND delivery_status='bootstrap_review' AND source_date IS NOT NULL AND source_date<=?
                           AND source_date>=(SELECT cutoff_ts FROM bootstrap_state WHERE id=1) AND source_deleted=0
                           AND COALESCE(bootstrap_resolution,'') NOT IN ('restore','before_cutoff')""",
                        (cid,lane,vk_id,topic,checked))
            await conn.commit()

    async def get_bootstrap_candidates(self,community_id=None,limit=20,offset=0,status="bootstrap_review",topic_id=None):
        if status=="all":
            status=None
        async with self._read(
            """SELECT * FROM posts WHERE source_deleted=0 AND (? IS NULL OR community_id=?)
               AND (? IS NULL OR tg_topic_id=?) AND
               ((? IS NULL AND (delivery_status LIKE 'bootstrap_%' OR bootstrap_resolution='present_unlinked'))
                 OR delivery_status=? OR (?='present_unlinked' AND delivery_status='sent' AND bootstrap_resolution='present_unlinked'))
               ORDER BY COALESCE(source_date,created_at),id LIMIT ? OFFSET ?""",
            (community_id,community_id,topic_id,topic_id,status,status,status,limit,offset)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def resolve_bootstrap_candidate(self,post_id,action,moderator_id,msg_ids=None,defer_until=None,expected_snapshot=None):
        if action not in ("present","present_unlinked","send","skip","defer","restore") or not moderator_id:
            return False
        if action=="present" and (not msg_ids or len(msg_ids)>50 or any(type(x) is not int or x<=0 for x in msg_ids) or len(set(msg_ids))!=len(msg_ids)):
            return False
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute("BEGIN IMMEDIATE")
            async with conn.execute("SELECT * FROM posts WHERE id=? AND source_deleted=0",(post_id,)) as cur:
                row=await cur.fetchone()
            if not row or (row["delivery_status"] not in ("bootstrap_review","bootstrap_deferred","bootstrap_skipped")
                           and not (action=="present" and row["bootstrap_resolution"]=="present_unlinked")):
                return False
            if expected_snapshot is not None and any(row[k]!=expected_snapshot.get(k) for k in ("delivery_status","bootstrap_resolved_at","bootstrap_resolution")):
                return False
            if expected_snapshot is not None and any(k in expected_snapshot and row[k]!=expected_snapshot[k] for k in ('source_date','content_json')):
                return False
            if row["bootstrap_resolution"]=="before_cutoff" and action in ("send","restore"):
                return False
            field=self._TOPIC_COL[row["post_type"]]
            async with conn.execute(f"SELECT {field} FROM communities WHERE vk_id=?",(row["community_id"],)) as cur:
                bound=await cur.fetchone()
            if not bound or bound[0]!=row["tg_topic_id"]:
                return False
            async with conn.execute("SELECT cutoff_ts FROM bootstrap_state WHERE id=1") as cur:
                state=await cur.fetchone()
            if not state:
                return False
            status={"present":"sent","present_unlinked":"sent","send":"pending","skip":"bootstrap_skipped",
                    "defer":"bootstrap_deferred","restore":"bootstrap_review"}[action]
            if action=="send":
                if row["source_date"] is None or row["source_date"]<state[0]:
                    return False
                async with conn.execute("SELECT 1 FROM bootstrap_history WHERE community_id=? AND post_type=? AND vk_post_id=?",
                    (row["community_id"],row["post_type"],row["vk_post_id"])) as cur:
                    if await cur.fetchone():
                        return False
            if action=="defer" and defer_until is not None:
                if int(defer_until)<=int(time.time()):
                    return False
            else:
                defer_until=None
            ids=list(msg_ids or []) if action=="present" else []
            if action=="present":
                if not await self._bootstrap_ids_available(conn,ids,row["community_id"],row["post_type"],row["vk_post_id"]):
                    return False
                async with conn.execute("SELECT topic_id,tg_message_ids FROM bootstrap_history WHERE community_id=? AND post_type=? AND vk_post_id=?",
                    (row["community_id"],row["post_type"],row["vk_post_id"])) as cur:
                    known=await cur.fetchone()
                if known and (known["topic_id"]!=row["tg_topic_id"] or json.loads(known["tg_message_ids"])!=ids):
                    return False
                await conn.execute(
                    """INSERT OR IGNORE INTO bootstrap_history(community_id,post_type,vk_post_id,topic_id,tg_message_ids,source)
                       VALUES(?,?,?,?,?,'moderator')""",
                    (row["community_id"],row["post_type"],row["vk_post_id"],row["tg_topic_id"],json.dumps(ids)))
            await conn.execute(
                """UPDATE posts SET delivery_status=?,tg_message_id=?,tg_message_ids=?,bootstrap_resolution=?,
                   bootstrap_resolved_at=strftime('%s','now'),bootstrap_moderator_id=?,bootstrap_defer_until=?,
                   delivery_attempts=0,next_attempt_at=0 WHERE id=?""",
                (status,ids[0] if ids else None,json.dumps(ids),action,moderator_id,defer_until,post_id))
            await self._audit(conn,post_id,moderator_id,"bootstrap_"+action,row["delivery_status"],status)
            await conn.commit()
            return True

    async def release_bootstrap_deferred(self):
        await self._change(
            """UPDATE posts SET delivery_status='bootstrap_review',bootstrap_defer_until=NULL
               WHERE delivery_status='bootstrap_deferred' AND bootstrap_defer_until IS NOT NULL
               AND bootstrap_defer_until<=strftime('%s','now')""")

    async def get_bootstrap_status(self):
        state=await self.get_bootstrap_state()
        if not state:
            return {"enabled":False,"lanes":[],"counts":{}}
        async with self._read("SELECT * FROM bootstrap_lanes ORDER BY community_id,post_type") as cur:
            lanes=[dict(r) for r in await cur.fetchall()]
        async with self._read("SELECT delivery_status,COUNT(*) FROM posts WHERE bootstrap_resolution IS NOT NULL GROUP BY delivery_status") as cur:
            counts={r[0]:r[1] for r in await cur.fetchall()}
        async with self._read("SELECT COUNT(*) FROM bootstrap_conflicts") as cur:
            conflicts=(await cur.fetchone())[0]
        return dict(state,enabled=True,lanes=lanes,counts=counts,conflicts=conflicts)


    async def bootstrap_mutation_allowed(self,record_id):
        return record_id>=1000000000 or await self.get_bootstrap_state() is None

    # Moderator attention and journal ---------------------------------------
    async def save_attention_flags(self,post_id: int,flags: list[str]) -> bool:
        flags=sorted(set(str(f)[:300] for f in flags if f))[:20]
        encoded=json.dumps(flags,ensure_ascii=False)
        return await self._change("""UPDATE posts SET attention_flags=?,attention_status=?,attention_updated_at=strftime('%s','now')
            WHERE id=? AND source_deleted=0 AND attention_flags<>?""",(encoded,"open" if flags else "clear",post_id,encoded))

    async def get_attention_posts(self,community_id=None,status='open',limit=20,offset=0):
        async with self._read("""SELECT * FROM posts WHERE source_deleted=0 AND delivery_status='sent'
            AND (? IS NULL OR community_id=?) AND attention_status=?
            ORDER BY attention_updated_at DESC,id DESC LIMIT ? OFFSET ?""",(community_id,community_id,status,max(1,min(100,limit)),max(0,offset))) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def resolve_attention(self,post_id,moderator_id,action='acknowledge',reason=None):
        if not moderator_id or action not in ('acknowledge','reopen') or not await self.bootstrap_mutation_allowed(post_id):
            return False
        target='acknowledged' if action=='acknowledge' else 'open'
        old='open' if target=='acknowledged' else 'acknowledged'
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            await conn.execute('BEGIN IMMEDIATE')
            async with conn.execute("UPDATE posts SET attention_status=?,attention_updated_at=strftime('%s','now') WHERE id=? AND attention_status=? AND source_deleted=0",(target,post_id,old)) as cur:
                if not cur.rowcount:
                    return False
            await self._audit(conn,post_id,moderator_id,'attention_'+action,old,target,{'reason':str(reason)[:200] if reason else None})
            await conn.commit()
            return True

    async def get_moderation_journal(self,community_id=None,limit=20,offset=0):
        async with self._read("""SELECT e.*,p.community_id,p.vk_post_id,p.post_type,p.tg_topic_id,p.tg_message_id
            FROM moderation_events e JOIN posts p ON p.id=e.post_id WHERE (? IS NULL OR p.community_id=?)
            ORDER BY e.id DESC LIMIT ? OFFSET ?""",(community_id,community_id,max(1,min(200,limit)),max(0,offset))) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # Independent deduplicated reminder digests ----------------------------
    async def get_reminder_policy(self):
        async with self._read('SELECT enabled,waiting_hours,evening_hour FROM reminder_policy WHERE id=1') as cur:
            row=await cur.fetchone()
        return {'enabled':bool(row['enabled']),'waiting_hours':row['waiting_hours'],'evening_hour':row['evening_hour']} if row else {'enabled':True,'waiting_hours':2,'evening_hour':20}

    async def set_reminder_policy(self,enabled,waiting_hours,evening_hour):
        if not isinstance(waiting_hours,int) or not 1<=waiting_hours<=168 or not isinstance(evening_hour,int) or not 0<=evening_hour<=23:
            return False
        return await self._change('''INSERT INTO reminder_policy(id,enabled,waiting_hours,evening_hour) VALUES(1,?,?,?)
            ON CONFLICT(id) DO UPDATE SET enabled=excluded.enabled,waiting_hours=excluded.waiting_hours,evening_hour=excluded.evening_hour''',(int(bool(enabled)),waiting_hours,evening_hour))

    async def claim_reminder(self,key):
        if not isinstance(key,str) or not key or len(key)>200:
            return False
        return await self._change('INSERT OR IGNORE INTO reminder_claims(key) VALUES(?)',(key,))

    async def get_waiting_moderation_counts(self,before_ts):
        async with self._read("""SELECT community_id,COUNT(*) AS count FROM posts WHERE source_deleted=0
            AND delivery_status='sent' AND moderation_status IN ('pending','approved') AND created_at<=?
            AND (NOT EXISTS(SELECT 1 FROM bootstrap_state) OR id>=1000000000) GROUP BY community_id""",(int(before_ts),)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    # Lifecycle observations, separate from actual publication receipts -----
    async def initialize_lifecycle_record(self,record_id,baseline_json,layout,report_anchor_id=None):
        return await self._change("""UPDATE scheduled_channel_posts SET lifecycle_baseline_json=COALESCE(lifecycle_baseline_json,?),lifecycle_layout=COALESCE(lifecycle_layout,?),lifecycle_report_anchor_id=COALESCE(lifecycle_report_anchor_id,?)
            WHERE id=? AND status='sent'""",(baseline_json,layout,report_anchor_id,record_id))

    async def get_lifecycle_due(self,now_ts,lookback_seconds,interval_seconds,limit=10):
        async with self._read("""SELECT s.*,p.community_id,p.vk_post_id,p.post_type,p.content_json AS source_content_json,
            p.tg_topic_id,p.tg_message_id,p.source_date FROM scheduled_channel_posts s JOIN posts p ON p.id=s.post_id
            JOIN communities c ON c.vk_id=p.community_id WHERE s.status='sent' AND s.lifecycle_status='active'
             AND s.channel_id=c.channel_id AND s.channel_message_id IS NOT NULL AND s.sent_at>=?
             AND s.lifecycle_checked_at<=? AND (NOT EXISTS(SELECT 1 FROM bootstrap_state) OR (s.id>=1000000000 AND p.id>=1000000000))
             AND NOT EXISTS(SELECT 1 FROM lifecycle_alerts a WHERE a.record_id=s.id AND a.status IN ('acting','uncertain'))
             ORDER BY s.lifecycle_checked_at,s.id LIMIT ?""",(now_ts-lookback_seconds,now_ts-interval_seconds,max(1,min(30,limit)))) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def record_lifecycle_observation(self,record_id,checked_at,kind=None,old_content_json=None,new_content_json=None,fingerprint=None):
        """Persist observation and optional deduped alert atomically; no external action."""
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            await conn.execute('BEGIN IMMEDIATE')
            async with conn.execute("""UPDATE scheduled_channel_posts SET lifecycle_checked_at=?,lifecycle_baseline_json=COALESCE(?,lifecycle_baseline_json)
                WHERE id=? AND status='sent' AND lifecycle_status='active' AND lifecycle_checked_at<?
                AND NOT EXISTS(SELECT 1 FROM lifecycle_alerts a WHERE a.record_id=scheduled_channel_posts.id AND a.status IN ('acting','uncertain'))""",(checked_at,new_content_json,record_id,checked_at)) as cur:
                if not cur.rowcount:
                    return None
            alert_id=None
            if kind and fingerprint:
                async with conn.execute('''INSERT OR IGNORE INTO lifecycle_alerts(record_id,kind,old_content_json,new_content_json,fingerprint)
                    VALUES(?,?,?,?,?)''',(record_id,kind,old_content_json,new_content_json,fingerprint)) as cur:
                    if cur.rowcount:
                        alert_id=cur.lastrowid
            await conn.commit()
            return alert_id

    _LIFECYCLE_SELECT="""SELECT a.*,s.post_id,s.channel_id,s.channel_message_id,s.channel_message_ids,s.lifecycle_status,
        s.lifecycle_layout,s.lifecycle_report_anchor_id,s.content_json AS published_content_json,s.is_suggested,s.status AS publication_status,
        p.community_id,p.vk_post_id,p.post_type,p.tg_topic_id,p.tg_message_id
        FROM lifecycle_alerts a JOIN scheduled_channel_posts s ON s.id=a.record_id JOIN posts p ON p.id=s.post_id"""

    async def get_lifecycle_alert(self,alert_id):
        async with self._read(self._LIFECYCLE_SELECT+' WHERE a.id=?',(alert_id,)) as cur:
            row=await cur.fetchone()
            return dict(row) if row else None

    async def get_lifecycle_alerts(self,status='open',limit=30,offset=0):
        async with self._read(self._LIFECYCLE_SELECT+' WHERE a.status=? ORDER BY a.id DESC LIMIT ? OFFSET ?',(status,max(1,min(200,limit)),max(0,offset))) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def get_pending_lifecycle_notifications(self,limit=10):
        async with self._read(self._LIFECYCLE_SELECT+" WHERE a.notification_status='pending' AND a.status='open' ORDER BY a.id LIMIT ?",(limit,)) as cur:
            return [dict(r) for r in await cur.fetchall()]

    async def claim_lifecycle_notification(self,alert_id):
        return await self._change("UPDATE lifecycle_alerts SET notification_status='sending' WHERE id=? AND notification_status='pending' AND status='open'",(alert_id,))

    async def finish_lifecycle_notification(self,alert_id,status):
        if status not in ('sent','uncertain'):
            return False
        return await self._change("UPDATE lifecycle_alerts SET notification_status=? WHERE id=? AND notification_status='sending'",(status,alert_id))

    async def claim_lifecycle_action(self,alert_id,action,moderator_id,expected_status='open'):
        if expected_status!='open' or not moderator_id or action not in ('acknowledge','unavailable','remove','update'):
            return False
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute('BEGIN IMMEDIATE')
            async with conn.execute("""SELECT a.*,s.post_id,s.lifecycle_status,s.status AS publication_status FROM lifecycle_alerts a
                JOIN scheduled_channel_posts s ON s.id=a.record_id WHERE a.id=? AND a.status='open'
                AND NOT EXISTS(SELECT 1 FROM lifecycle_alerts b WHERE b.record_id=a.record_id AND b.status IN ('acting','uncertain'))""",(alert_id,)) as cur:
                a=await cur.fetchone()
            if not a or a['publication_status']!='sent' or (action in ('update','unavailable') and a['lifecycle_status']!='active') or (action=='remove' and a['lifecycle_status'] not in ('active','unavailable')):
                return False
            # Only the newest observed change may be applied to public content.
            if action=='update':
                async with conn.execute("SELECT 1 FROM lifecycle_alerts WHERE record_id=? AND id>? LIMIT 1",(a['record_id'],alert_id)) as cur:
                    if await cur.fetchone():
                        return False
            await conn.execute("UPDATE lifecycle_alerts SET status='acting',moderator_id=?,resolution=? WHERE id=?",(moderator_id,action,alert_id))
            await self._audit(conn,a['post_id'],moderator_id,'lifecycle_claim','open','acting',{'alert_id':alert_id,'action':action})
            await conn.commit()
            return True

    async def record_lifecycle_removed_id(self,alert_id,message_id):
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            await conn.execute('BEGIN IMMEDIATE')
            async with conn.execute("SELECT removed_ids FROM lifecycle_alerts WHERE id=? AND status='acting' AND resolution='remove'",(alert_id,)) as cur:
                row=await cur.fetchone()
            if not row:
                return False
            ids=list(dict.fromkeys(json.loads(row[0] or '[]')+[int(message_id)]))
            await conn.execute('UPDATE lifecycle_alerts SET removed_ids=? WHERE id=?',(json.dumps(ids),alert_id))
            await conn.commit()
            return True

    async def finish_lifecycle_action(self,alert_id,status,*,new_content_json=None,error=None):
        if status not in ('resolved','uncertain','open'):
            return False
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute('BEGIN IMMEDIATE')
            async with conn.execute("SELECT a.*,s.post_id FROM lifecycle_alerts a JOIN scheduled_channel_posts s ON s.id=a.record_id WHERE a.id=? AND a.status='acting'",(alert_id,)) as cur:
                a=await cur.fetchone()
            if not a:
                return False
            if status=='resolved':
                if a['resolution'] in ('remove','unavailable'):
                    await conn.execute('UPDATE scheduled_channel_posts SET lifecycle_status=? WHERE id=?',('removed' if a['resolution']=='remove' else 'unavailable',a['record_id']))
                elif a['resolution']=='update' and new_content_json is not None:
                    await conn.execute('UPDATE scheduled_channel_posts SET content_json=? WHERE id=?',(new_content_json,a['record_id']))
            await conn.execute("UPDATE lifecycle_alerts SET status=?,action_error=?,resolved_at=strftime('%s','now') WHERE id=?",(status,error,alert_id))
            await self._audit(conn,a['post_id'],a['moderator_id'],'lifecycle_'+str(a['resolution']),'acting',status,{'alert_id':alert_id,'error':error})
            await conn.commit()
            return True

    async def create_manual_lifecycle_alert(self,record_id,moderator_id):
        if not moderator_id or not await self.bootstrap_mutation_allowed(record_id):
            return None
        async with aiosqlite.connect(self.db_path,timeout=10) as conn:
            conn.row_factory=aiosqlite.Row
            await conn.execute('BEGIN IMMEDIATE')
            async with conn.execute("SELECT id,post_id,content_json FROM scheduled_channel_posts WHERE id=? AND status='sent' AND lifecycle_status IN ('active','unavailable')",(record_id,)) as cur:
                r=await cur.fetchone()
            if not r:
                return None
            async with conn.execute("SELECT id FROM lifecycle_alerts WHERE record_id=? AND status IN ('acting','uncertain')",(record_id,)) as cur:
                if await cur.fetchone():
                    return None
            async with conn.execute("SELECT id FROM lifecycle_alerts WHERE record_id=? AND kind='manual' AND status='open' ORDER BY id DESC LIMIT 1",(record_id,)) as cur:
                a=await cur.fetchone()
            if a:
                return a['id']
            import uuid
            async with conn.execute("""INSERT INTO lifecycle_alerts(record_id,kind,old_content_json,fingerprint,notification_status)
                VALUES(?,'manual',?,?,'sent')""",(record_id,r['content_json'],uuid.uuid4().hex)) as cur:
                alert_id=cur.lastrowid
            await self._audit(conn,r['post_id'],moderator_id,'lifecycle_manual_preview',None,'open',{'alert_id':alert_id})
            await conn.commit()
            return alert_id

    async def get_moderation_stats(self):
        async with self._read("SELECT event,COUNT(*) AS count FROM moderation_events GROUP BY event") as cur:
            counts={r['event']:r['count'] for r in await cur.fetchall()}
        async with self._read("""SELECT COALESCE(json_extract(details,'$.reason'),'не указана') AS reason,COUNT(*) AS count
            FROM moderation_events WHERE event='moderate' AND new_status='reject' AND (details IS NULL OR json_valid(details)) GROUP BY reason""") as cur:
            reasons={r['reason']:r['count'] for r in await cur.fetchall()}
        if reasons:
            counts['Причины отказов']=reasons
        return counts
