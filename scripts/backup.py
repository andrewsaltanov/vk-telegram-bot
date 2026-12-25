"""Create consistent SQLite snapshots without stopping the running bot.

Uses SQLite's online backup API (includes committed WAL changes). No credentials
are required; the source database is opened read-only. Files appear atomically
only after successful quick_check, and retention only removes our own snapshots.
"""
from __future__ import annotations

import argparse
from datetime import datetime, timezone
import logging
import os
from pathlib import Path
import re
import signal
import sqlite3
import tempfile
import time
import uuid

logger = logging.getLogger(__name__)
REQUIRED_TABLES = frozenset({"communities", "posts", "scheduled_channel_posts"})
SNAPSHOT = re.compile(r"bot-\d{8}T\d{12}Z-[0-9a-f]{8}\.sqlite3\Z")


def snapshots(directory: Path) -> list[Path]:
    return sorted(
        (p for p in directory.iterdir()
         if SNAPSHOT.fullmatch(p.name) and not p.is_symlink() and p.is_file()),
        reverse=True,
    )


def prune(directory: Path, retain: int) -> None:
    if retain < 1:
        raise ValueError("retain must be at least one")
    for old in snapshots(directory)[retain:]:
        # A concurrent manual backup may already have pruned the same file.
        old.unlink(missing_ok=True)


def has_recent_backup(directory: Path, interval: int) -> bool:
    """Read-only backup health probe: at least one complete, recent snapshot."""
    try:
        newest = snapshots(directory)[0]
        age = time.time() - newest.stat().st_mtime
        return newest.stat().st_size > 0 and -5 <= age <= max(120, interval * 2 + 120)
    except (OSError, IndexError):
        return False


def create_backup(
    source: Path,
    directory: Path,
    retain: int = 7,
    *,
    timeout: float = 300,
    required_tables: frozenset[str] = frozenset(),
) -> Path:
    if retain < 1 or timeout <= 0:
        raise ValueError("retain must be positive and timeout must be > 0")
    source = source.resolve(strict=True)
    if not source.is_file():
        raise ValueError("source is not a regular file")
    directory = Path(directory)
    if directory.is_symlink():
        raise ValueError("backup destination must not be a symlink")
    directory.mkdir(parents=True, mode=0o700, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    destination = directory / f"bot-{stamp}-{uuid.uuid4().hex[:8]}.sqlite3"
    fd, staging_name = tempfile.mkstemp(prefix=".snapshot-", suffix=".tmp", dir=directory)
    os.close(fd)
    staging = Path(staging_name)
    deadline = time.monotonic() + timeout

    def progress(_status: int, _remaining: int, _total: int) -> None:
        if time.monotonic() >= deadline:
            raise TimeoutError("SQLite backup did not complete before timeout")

    try:
        src = sqlite3.connect(source.as_uri() + "?mode=ro", uri=True, timeout=5)
        try:
            dst = sqlite3.connect(staging, timeout=5)
            try:
                src.backup(dst, pages=128, progress=progress, sleep=0.1)
                # A standalone snapshot must not require a separate WAL file.
                dst.execute("PRAGMA journal_mode=DELETE")
                result = dst.execute("PRAGMA quick_check").fetchall()
                if result != [("ok",)]:
                    raise RuntimeError("SQLite snapshot failed quick_check")
                if required_tables:
                    tables = {
                        row[0] for row in dst.execute(
                            "SELECT name FROM sqlite_master WHERE type='table'"
                        )
                    }
                    if not required_tables <= tables:
                        raise RuntimeError("Application database is not initialized yet")
            finally:
                dst.close()
        finally:
            src.close()
        staging.chmod(0o600)
        with staging.open("rb") as stream:
            os.fsync(stream.fileno())
        os.replace(staging, destination)
        # Promote a complete snapshot before deleting older copies.
        try:
            prune(directory, retain)
        except OSError as exc:
            logger.warning("Snapshot complete but retention could not prune old files: %s", exc)
        return destination
    finally:
        for path in (staging, Path(f"{staging}-wal"), Path(f"{staging}-shm"),
                     Path(f"{staging}-journal")):
            path.unlink(missing_ok=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(os.environ.get("DB_PATH", "data/bot.db")))
    parser.add_argument("--destination", type=Path, default=Path(os.environ.get("BACKUP_DIR", "data/backups")))
    parser.add_argument("--retain", type=int, default=os.environ.get("BACKUP_KEEP", "7"))
    parser.add_argument("--interval", type=int, default=os.environ.get("BACKUP_INTERVAL_SECONDS", "86400"))
    parser.add_argument("--check", action="store_true", help="check for a recent completed snapshot")
    parser.add_argument("--watch", action="store_true", help="backup immediately and periodically")
    args = parser.parse_args()
    if args.retain < 1 or args.interval < 60:
        parser.error("--retain must be >= 1 and --interval >= 60 seconds")
    if args.check:
        return 0 if has_recent_backup(args.destination, args.interval) else 1
    os.umask(0o077)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")

    def stop(_signal: int, _frame: object) -> None:
        raise SystemExit(0)

    signal.signal(signal.SIGTERM, stop)
    while True:
        try:
            result = create_backup(args.source, args.destination, args.retain, required_tables=REQUIRED_TABLES)
            logger.info("SQLite snapshot created: %s", result.name)
            delay = args.interval
        except Exception as exc:
            logger.error("SQLite backup failed: %s", exc)
            if not args.watch:
                return 1
            delay = 60
        if not args.watch:
            return 0
        time.sleep(delay)


if __name__ == "__main__":
    raise SystemExit(main())
