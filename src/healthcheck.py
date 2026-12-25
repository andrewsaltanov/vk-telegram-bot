"""App heartbeat and standalone Docker health probe (no dependencies)."""
from __future__ import annotations

import asyncio
import logging
import math
import os
from pathlib import Path
import tempfile
import time
from typing import Callable

logger = logging.getLogger(__name__)
DEFAULT_HEALTH_FILE = "/tmp/vk-telegram-bot.health"
HEARTBEAT_SECONDS = 15
MAX_AGE_SECONDS = 75


def health_path() -> Path:
    return Path(os.environ.get("HEALTH_FILE", DEFAULT_HEALTH_FILE))


def is_healthy(path: Path | None = None, max_age: float = MAX_AGE_SECONDS) -> bool:
    """Check that the process is advancing its heartbeat, not external APIs."""
    path = health_path() if path is None else Path(path)
    try:
        timestamp = float(path.read_text(encoding="ascii"))
    except (OSError, ValueError):
        return False
    age = time.time() - timestamp
    return math.isfinite(age) and -5 <= age <= max_age


def _remove(path: Path) -> None:
    try:
        path.unlink(missing_ok=True)
    except OSError:
        logger.warning("Cannot remove heartbeat file", exc_info=True)


def _write(path: Path) -> None:
    # An atomic rename prevents a concurrent probe from seeing a partial value.
    tmp_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w", encoding="ascii", dir=path.parent, delete=False
        ) as tmp:
            tmp_name = tmp.name
            tmp.write(str(time.time()))
        os.replace(tmp_name, path)
    finally:
        if tmp_name is not None:
            _remove(Path(tmp_name))


async def heartbeat(
    healthy: Callable[[], bool] | None = None,
    *,
    interval: float = HEARTBEAT_SECONDS,
    path: Path | None = None,
) -> None:
    """Run after startup; optional predicate checks critical tasks still run.

    A recoverable remote API outage is not a process failure. Check individual
    connections via application metrics instead, so failures don't make the
    container continually restart during an external outage.
    """
    path = health_path() if path is None else Path(path)
    try:
        while True:
            try:
                if healthy is None or healthy():
                    _write(path)
                else:
                    _remove(path)
            except Exception:
                logger.warning("Cannot update heartbeat", exc_info=True)
                _remove(path)
            await asyncio.sleep(interval)
    finally:
        _remove(path)


if __name__ == "__main__":
    raise SystemExit(0 if is_healthy() else 1)
