"""Bill-summary generator: writes a cited summary for each bill's newest text.

Runs as its own loop every BILL_SUMMARY_INTERVAL_S in each process that runs
the version followups (workers/version_followups.py): the legiscan ingester
(Railway platform-api-legiscan-ingester) and the version_followups process,
unless VERSION_FOLLOWUPS_ENABLED=0 there. Each pass takes the shared summary
lease (workers/followup_lock), so two processes never summarise at once. Needs
OPENROUTER_BILL_SUMMARIES_API_KEY on that service; without it the loop does
not start.

Each pass works down the coverage order (ai/bill_summary.py _WORK_SQL) and
stops cleanly at the week's budget. Progress is the bill_summaries table, so
the backfill resumes by itself every week when the budget resets.

Manual use (same key, same budget):
    python -m legtrack_platform.workers.bill_summaries --status
    python -m legtrack_platform.workers.bill_summaries --once [--limit N]
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging

from ..ai.bill_summary import coverage, run_pass
from ..config import get_settings
from ..db import sessionmaker
from ..log_redaction import configure_secure_logging
from . import followup_lock

logger = logging.getLogger(__name__)


async def loop() -> None:
    interval = get_settings().bill_summary_interval_s
    logger.info("bill summaries: loop starting; interval=%ss", interval)
    while True:
        try:
            async with followup_lock.exclusive(followup_lock.SUMMARY_LEASE) as lease:
                stats = (
                    await run_pass(before_each=lease.renew, may_write=lease.owns) if lease else None
                )
            if stats is None:
                logger.info("bill summaries: another process holds the summary lease; skipping")
            elif stats["ok"] or stats["none"] or stats["error"] or stats["stopped"] not in (None, "no key"):
                logger.info("bill summaries: pass %s", stats)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("bill summaries: pass failed")
        await asyncio.sleep(interval)


async def _status() -> None:
    async with sessionmaker()() as db:
        print(json.dumps(await coverage(db), indent=2, default=str))


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--once", action="store_true", help="one pass, then exit")
    parser.add_argument("--limit", type=int, default=500)
    parser.add_argument("--status", action="store_true", help="coverage per session, no model calls")
    args = parser.parse_args()
    configure_secure_logging(literals=[get_settings().openrouter_bill_summaries_api_key])
    if args.status:
        asyncio.run(_status())
    elif args.once:
        print(json.dumps(asyncio.run(run_pass(limit=args.limit))))
    else:
        asyncio.run(loop())


if __name__ == "__main__":
    main()
