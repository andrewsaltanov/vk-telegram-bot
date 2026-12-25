"""Offline deployment safety regression tests."""
import asyncio
import importlib.util
import os
from pathlib import Path
import sqlite3
import stat
import tempfile
import time
import unittest

from healthcheck import heartbeat, is_healthy

spec = importlib.util.spec_from_file_location(
    "backup", Path(__file__).resolve().parents[1] / "scripts" / "backup.py"
)
backup = importlib.util.module_from_spec(spec)
assert spec.loader is not None
spec.loader.exec_module(backup)


class BackupTests(unittest.TestCase):
    def test_backup_copies_committed_wal_and_retains_only_own_files(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "source.db"
            destination = root / "backups"
            destination.mkdir()
            unrelated = destination / "manual.sqlite3"
            unrelated.write_text("manual", encoding="utf-8")
            with sqlite3.connect(source) as writer:
                writer.execute("PRAGMA journal_mode=WAL")
                writer.execute("CREATE TABLE posts (id INTEGER PRIMARY KEY)")
                writer.execute("INSERT INTO posts VALUES (1)")
                writer.commit()
                first = backup.create_backup(source, destination, retain=2)
                writer.execute("INSERT INTO posts VALUES (2)")
                writer.commit()
                second = backup.create_backup(source, destination, retain=2)
                writer.execute("INSERT INTO posts VALUES (3)")
                writer.commit()
                third = backup.create_backup(source, destination, retain=2)
            self.assertFalse(first.exists())
            self.assertEqual(set(backup.snapshots(destination)), {second, third})
            self.assertTrue(unrelated.exists())
            with sqlite3.connect(third) as restored:
                self.assertEqual(restored.execute("SELECT id FROM posts ORDER BY id").fetchall(),
                                 [(1,), (2,), (3,)])
                self.assertEqual(restored.execute("PRAGMA quick_check").fetchone(), ("ok",))
            if os.name == "posix":
                self.assertEqual(stat.S_IMODE(third.stat().st_mode), 0o600)
            self.assertEqual(list(destination.glob(".snapshot-*")), [])
            self.assertTrue(backup.has_recent_backup(destination, interval=60))
            os.utime(third, (time.time() - 300, time.time() - 300))
            os.utime(second, (time.time() - 300, time.time() - 300))
            self.assertFalse(backup.has_recent_backup(destination, interval=60))

    def test_incomplete_db_not_promoted(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            source = root / "incomplete.db"
            with sqlite3.connect(source) as writer:
                writer.execute("CREATE TABLE posts (id INTEGER)")
            with self.assertRaises(RuntimeError):
                backup.create_backup(source, root / "backups",
                                     required_tables=backup.REQUIRED_TABLES)
            self.assertEqual(list((root / "backups").iterdir()), [])

    def test_missing_source_does_not_create_empty_db(self):
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            with self.assertRaises(FileNotFoundError):
                backup.create_backup(root / "absent.db", root / "backups")
            self.assertFalse((root / "absent.db").exists())
            self.assertFalse((root / "backups").exists())


class HealthTests(unittest.IsolatedAsyncioTestCase):
    async def test_heartbeat_detects_critical_task_failure(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "heartbeat"
            ready = True
            self.assertFalse(is_healthy(path))
            task = asyncio.create_task(heartbeat(lambda: ready, interval=0.01, path=path))
            try:
                await asyncio.sleep(0.05)
                self.assertTrue(is_healthy(path))
                ready = False
                await asyncio.sleep(0.05)
                self.assertFalse(is_healthy(path))
                ready = True
                await asyncio.sleep(0.05)
                self.assertTrue(is_healthy(path))
            finally:
                task.cancel()
                with self.assertRaises(asyncio.CancelledError):
                    await task
            self.assertFalse(path.exists())

    async def test_probe_rejects_stale_and_invalid_heartbeat(self):
        with tempfile.TemporaryDirectory() as temp:
            path = Path(temp) / "heartbeat"
            for value in (str(time.time() - 150), "invalid", "nan", str(time.time() + 150)):
                path.write_text(value, encoding="ascii")
                self.assertFalse(is_healthy(path))


if __name__ == "__main__":
    unittest.main()
