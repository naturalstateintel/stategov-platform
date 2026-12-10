"""Organization mail worker: amendment alerts, the daily digest and weekly reports.

    python -m legtrack_platform.workers.org_mail --once   # one pass (a Railway cron service)
    python -m legtrack_platform.workers.org_mail --loop   # every ORG_MAIL_INTERVAL_SECONDS

Safe to run as often as you like and from more than one place: every message
is claimed in org_mail_sends before it is sent, and a pass holds a Postgres
advisory lock so two passes never overlap. ORG_MAIL_MODE (dry_run by default)
and ORG_MAIL_KILL decide whether anything leaves; see org_mail/send.py.

Each pass, and every SELF_SERVE_ONBOARDING_INTERVAL_SECONDS in the loop, also
sends the self-serve onboarding emails that are due
(onboarding/self_serve.py). That outbox has its own switch,
SELF_SERVE_ONBOARDING_EMAILS_ENABLED, and its own row claims, so it runs
outside the org mail lock and a failure in either never stops the other.

Each pass also sends the twice-daily feedback digest when a slot is due
(workers/feedback_digest.py, FEEDBACK_DIGEST_ENABLED). It has its own lock and
its own slot claims, and a failure there never stops the other two.

Each pass also sends the reviewer reminders that are due
(workers/review_reminders.py, REVIEW_REMINDERS_ENABLED): a note to each expert
whose feedback request is due within a day, and the overdue summary to admins.
It has its own lock and its own claims, and a failure there never stops the
others.

Each pass also nags the operator about BLR actions held in quarantine
(workers/blr_quarantine_nag.py, BLR_QUARANTINE_NAG_ENABLED): one email listing
every held action as soon as one is held, repeated every
BLR_QUARANTINE_NAG_INTERVAL_MINUTES until none is held. It has its own lock,
and a failure there never stops the others.

Every tick also sends the watch-list "new bill" notices whose five-minute wait
is over (api/org_shares.py, flush_list_add_notices), and each org mail pass
runs the video SLA watch (workers/video_sla_watch.py): an operator email about
hearings that ended with a transcript but still have no video.
"""

from __future__ import annotations

import argparse
import asyncio
import logging

from sqlalchemy import text

from ..config import get_settings
from ..db import sessionmaker
from ..onboarding.self_serve import dispatch_self_serve_onboarding_outbox
from ..org_mail import jobs
from ..org_mail.send import mode
from . import blr_quarantine_nag, data_watchdog, feedback_digest, review_reminders, video_sla_watch

logger = logging.getLogger("org_mail")
LOCK_ID = 0x0A6E_3A11


async def one_pass() -> dict[str, int] | None:
    async with sessionmaker()() as db:
        got = (await db.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})).scalar()
        if not got:
            logger.info("org mail: another pass holds the lock; skipping")
            return None
        try:
            out = await jobs.run_once(db)
            logger.info("org mail pass (%s): %s", mode(), out or "nothing due")
            return out
        finally:
            await db.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ID})
            await db.commit()


async def self_serve_onboarding_pass() -> dict[str, int]:
    """Send the self-serve onboarding emails that are due. Never raises."""
    settings = get_settings()
    if not settings.self_serve_onboarding_emails_enabled:
        return {}
    try:
        async with sessionmaker()() as db:
            out = await dispatch_self_serve_onboarding_outbox(db, settings)
        if out:
            logger.info("self-serve onboarding pass: %s", out)
        return out
    except Exception:
        logger.exception("self-serve onboarding pass failed")
        return {}


async def feedback_digest_pass() -> dict:
    """Send the feedback digest when a slot is due. Never raises."""
    try:
        settings = get_settings()
        if not settings.feedback_digest_enabled:
            return {}
        out = await feedback_digest.run_pass(settings)
        if out:
            logger.info("feedback digest pass: %s", out)
        return out
    except Exception:
        logger.exception("feedback digest pass failed")
        return {}


async def review_reminders_pass(*, force: bool = False) -> dict:
    """Send the reviewer reminders that are due. Never raises."""
    try:
        settings = get_settings()
        if not settings.review_reminders_enabled:
            return {}
        out = await review_reminders.run_pass(settings, force=force)
        if out:
            logger.info("review reminders pass: %s", out)
        return out
    except Exception:
        logger.exception("review reminders pass failed")
        return {}


async def blr_quarantine_nag_pass() -> dict:
    """Email the operator about held BLR actions when due. Never raises."""
    try:
        settings = get_settings()
        if not settings.blr_quarantine_nag_enabled:
            return {}
        out = await blr_quarantine_nag.run_pass(settings)
        if out:
            logger.info("blr quarantine nag pass: %s", out)
        return out
    except Exception:
        logger.exception("blr quarantine nag pass failed")
        return {}


async def list_notices_pass() -> dict:
    """Send the watch-list "new bill" notices whose five-minute wait is over. Never raises."""
    try:
        from ..api.org_shares import flush_list_add_notices

        async with sessionmaker()() as db:
            out = await flush_list_add_notices(db)
        if out:
            logger.info("watch-list notices pass: %s", out)
        return out
    except Exception:
        logger.exception("watch-list notices pass failed")
        return {}


async def policy_alerts_pass() -> dict:
    """Route and deliver the policy-routed alerts (a bill added to a watch
    list, every new bill filed) between ingester polls, so "right away" means
    about a minute, not the next poll. Never raises."""
    try:
        from .notification_router import run_policy_alert_router

        async with sessionmaker()() as db:
            done = await run_policy_alert_router(db)
        out = {
            "routed": done.routed.pending,
            "in_app": done.in_app,
            "emails": done.email.messages,
            "suppressed": done.routed.suppressed + done.email.suppressed,
        }
        if any(out.values()):
            logger.info("policy alerts pass: %s", out)
        return out
    except Exception:
        logger.exception("policy alerts pass failed")
        return {}


async def data_watchdog_pass() -> dict:
    """Check org watch-list/follow/report counts for anomalous drops and prune 90d archive. Never raises."""
    try:
        settings = get_settings()
        if not settings.data_watchdog_enabled:
            return {}
        async with sessionmaker()() as db:
            out = await data_watchdog.run_pass(db, settings=settings)
        if out.get("alerted") or out.get("archive_pruned"):
            logger.info("data watchdog pass: %s", out)
        return out
    except Exception:
        logger.exception("data watchdog pass failed")
        return {}


async def video_sla_pass() -> dict:
    """Email the operator about hearings stuck at Video pending. Never raises."""
    try:
        settings = get_settings()
        if not settings.video_sla_alert_enabled:
            return {}
        out = await video_sla_watch.run_pass(settings)
        if out and out.get("status") not in ("none_stuck", "not_due"):
            logger.info("video sla pass: %s", out)
        return out
    except Exception:
        logger.exception("video sla pass failed")
        return {}


async def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--loop", action="store_true")
    ap.add_argument("--once", action="store_true")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if not a.loop:
        try:
            await one_pass()
        finally:
            await self_serve_onboarding_pass()
            await feedback_digest_pass()
            await review_reminders_pass(force=True)
            await blr_quarantine_nag_pass()
            await list_notices_pass()
            await policy_alerts_pass()
            await video_sla_pass()
            await data_watchdog_pass()
        return
    settings = get_settings()
    every = max(60, settings.org_mail_interval_seconds)
    tick = max(30, min(every, settings.self_serve_onboarding_interval_seconds))
    loop = asyncio.get_running_loop()
    next_org_mail = loop.time()
    while True:
        if loop.time() >= next_org_mail:
            next_org_mail = loop.time() + every
            try:
                await one_pass()
            except Exception:
                logger.exception("org mail pass failed")
            await video_sla_pass()
        await list_notices_pass()
        await policy_alerts_pass()
        await self_serve_onboarding_pass()
        await feedback_digest_pass()
        await review_reminders_pass()
        await blr_quarantine_nag_pass()
        await data_watchdog_pass()
        await asyncio.sleep(tick)


if __name__ == "__main__":
    asyncio.run(main())
