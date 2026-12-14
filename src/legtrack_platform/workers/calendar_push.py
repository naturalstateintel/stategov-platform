"""Background worker: keep connected Outlook & Google "StateGov" calendars
in sync with legislative hearing times, rooms, cancellations, agendas, and
exhibits.

Run once:   python -m legtrack_platform.workers.calendar_push --once
Run looped: python -m legtrack_platform.workers.calendar_push --loop
"""

from __future__ import annotations

import argparse
import asyncio
import contextlib
import logging
import signal
import sys

from ..calendar_push import sync_all_enabled_users
from ..config import get_settings
from ..db import sessionmaker

logger = logging.getLogger(__name__)


async def run_once() -> dict[str, int]:
    settings = get_settings()
    if not settings.calendar_push_enabled:
        logger.info("calendar_push disabled (CALENDAR_PUSH_ENABLED=false)")
        return {"users": 0, "synced": 0, "failed": 0, "created": 0, "updated": 0, "deleted": 0}
    async with sessionmaker()() as db:
        stats = await sync_all_enabled_users(db)
    if stats["users"] or stats["failed"]:
        logger.info(
            "calendar_push pass: users=%d synced=%d failed=%d created=%d updated=%d deleted=%d",
            stats["users"],
            stats["synced"],
            stats["failed"],
            stats["created"],
            stats["updated"],
            stats["deleted"],
        )
    return stats


async def run_loop() -> None:
    stop = asyncio.Event()
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        with contextlib.suppress(NotImplementedError):
            loop.add_signal_handler(sig, stop.set)
    interval = get_settings().calendar_push_interval_s
    logger.info("calendar_push worker started (interval=%ds)", interval)
    while not stop.is_set():
        try:
            await run_once()
        except Exception:
            logger.exception("calendar_push loop error")
        with contextlib.suppress(TimeoutError):
            await asyncio.wait_for(stop.wait(), timeout=interval)


def main(argv: list[str] | None = None) -> int:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    parser = argparse.ArgumentParser(description="StateGov live calendar push sync worker")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="Run a single reconciliation pass and exit")
    group.add_argument("--loop", action="store_true", help="Run continuously on CALENDAR_PUSH_INTERVAL_S")
    args = parser.parse_args(argv)
    if args.loop:
        asyncio.run(run_loop())
    else:
        asyncio.run(run_once())
    return 0


if __name__ == "__main__":
    sys.exit(main())
