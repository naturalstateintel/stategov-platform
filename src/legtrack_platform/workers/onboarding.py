"""Run the client lifecycle pass once, or at 08:30 America/Chicago each weekday."""

from __future__ import annotations

import argparse
import asyncio
import logging
from datetime import datetime, time, timedelta

from sqlalchemy import text

from ..config import get_settings
from ..db import engine, sessionmaker
from ..onboarding.lifecycle import CENTRAL, run_org
from ..onboarding.provision import Clerk, ResendMailer, operation_lock

log = logging.getLogger(__name__)


def next_run(now: datetime) -> datetime:
    local = now.astimezone(CENTRAL)
    day = local.date()
    if local.time() >= time(8, 30):
        day += timedelta(days=1)
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return datetime.combine(day, time(8, 30), CENTRAL)


async def one_pass(dry_run: bool) -> int:
    s = get_settings()
    preview = dry_run or s.org_mail_mode != "live"
    if s.org_mail_kill:
        return 0
    if not s.clerk_secret_key or (
        not preview
        and s.onboarding_enabled_emails.strip()
        and not all((s.email_link_secret, s.resend_api_key, s.onboarding_reply_to))
    ):
        log.error("Missing Clerk or live delivery configuration")
        return 1
    clerk = Clerk(s.clerk_secret_key, s.clerk_api_url)
    failures = 0
    try:
        async with sessionmaker()() as db:
            keys = (
                await db.scalars(
                    text("""
                SELECT tenant_key FROM onboarding_orgs WHERE NOT paused AND started_at IS NOT NULL
                AND (stage='onboarding' OR (stage='nurture' AND checkin_due)) ORDER BY tenant_key
            """)
                )
            ).all()
        for tk in keys:
            try:
                async with operation_lock(engine(), tk), sessionmaker()() as db:
                    key, count = await run_org(
                        db, s, clerk, ResendMailer(s), tk, datetime.now(CENTRAL), dry_run=dry_run
                    )
                    if key:
                        log.info("%s %s %s=%d", tk, key, "would_send" if preview else "sent", count)
            except Exception as exc:
                # Provider errors may contain customer data; log type and organization only.
                log.error("%s lifecycle pass failed (%s)", tk, type(exc).__name__)
                failures += 1
    finally:
        await clerk.aclose()
    return int(bool(failures))


async def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--loop", action="store_true")
    args = parser.parse_args()
    logging.basicConfig(level=logging.INFO)
    if not args.loop:
        return await one_pass(args.dry_run)
    while True:
        now = datetime.now(CENTRAL)
        await asyncio.sleep(next_run(now).timestamp() - now.timestamp())
        try:
            await one_pass(args.dry_run)
        except Exception as exc:
            log.error("Lifecycle pass failed (%s)", type(exc).__name__)


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
