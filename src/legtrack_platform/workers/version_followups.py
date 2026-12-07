"""What happens to a bill version after it lands: text extraction and summaries.

Two independent loops, neither tied to where versions come from:

- version text (`version_text_ingester.poll_once`): download, archive and
  extract every version still missing trusted text, every
  VERSION_TEXT_INTERVAL_S (6 h).
- bill summaries (`bill_summaries.loop`): cited summaries of new text, every
  BILL_SUMMARY_INTERVAL_S, only when OPENROUTER_BILL_SUMMARIES_API_KEY is set.

They used to live inside the LegiScan versions ingester, which still runs
them (text right after each LegiScan poll, or on its own loop without
LEGISCAN_API_KEY). This process (Procfile `version_followups`) runs them too,
so LegiScan can be removed without losing either.

Running both is safe in any order: every pass takes a lease
(workers/followup_lock.py) and skips if another process holds it; the holder
renews it per item, and a dead holder's lease expires after 30 minutes. VERSION_FOLLOWUPS_ENABLED=0 only
says "not in this process".
"""

from __future__ import annotations

import asyncio
import logging
import signal

from ..config import get_settings
from ..log_redaction import configure_secure_logging
from . import bill_summaries, version_text_ingester

logger = logging.getLogger(__name__)


async def text_loop(interval_s: int | None = None) -> None:
    """Version-text extraction forever; one failed pass never ends the loop."""
    interval = get_settings().version_text_interval_s if interval_s is None else interval_s
    logger.info("version text: loop starting; interval=%ss", interval)
    while True:
        try:
            await version_text_ingester.poll_once()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("version text: pass failed")
        await asyncio.sleep(interval)


def start(*, text: bool = True, summaries: bool = True) -> list[asyncio.Task]:
    """Start the loops as tasks in the running event loop. Summaries start only
    with their OpenRouter key, as before."""
    tasks = []
    if text:
        tasks.append(asyncio.create_task(text_loop(), name="version-text"))
    if summaries and get_settings().openrouter_bill_summaries_api_key:
        tasks.append(asyncio.create_task(bill_summaries.loop(), name="bill-summaries"))
    return tasks


async def run() -> None:
    settings = get_settings()
    if not settings.version_followups_enabled:
        logger.info("version followups: VERSION_FOLLOWUPS_ENABLED is off here; exiting")
        return
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    tasks = start()
    try:
        await asyncio.gather(*tasks)
    except asyncio.CancelledError:
        logger.info("version followups: SIGTERM, stopped")
    finally:
        for t in tasks:
            t.cancel()


def main() -> None:
    settings = get_settings()
    configure_secure_logging(literals=[settings.openrouter_bill_summaries_api_key])
    asyncio.run(run())


if __name__ == "__main__":
    main()
