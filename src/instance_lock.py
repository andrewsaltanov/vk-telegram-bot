"""Exclusive writer lock for crash-safe recovery of SQLite bot state."""
import fcntl
import os
from contextlib import contextmanager
from pathlib import Path

@contextmanager
def exclusive_bot_instance(db_path):
    """One bot writer per SQLite state. Keep the lock file inode stable.

    Recovery changes interrupted sending/processing rows; a second concurrent
    bot must never recover a first bot's active sends. Backup readers do not
    take this lock. POSIX flock is released automatically on process exit.
    """
    path=Path(db_path).resolve()
    path.parent.mkdir(parents=True,exist_ok=True)
    lock_path=path.with_name(path.name+'.lock')
    fd=os.open(lock_path,os.O_CREAT|os.O_RDWR|getattr(os,'O_NOFOLLOW',0),0o600)
    try:
        try:
            fcntl.flock(fd,fcntl.LOCK_EX|fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError('Another bot process is already using this SQLite database; refusing concurrent recovery or delivery.') from None
        yield
    finally:
        os.close(fd)
