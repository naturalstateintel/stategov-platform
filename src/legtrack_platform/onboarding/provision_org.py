"""Provision a customer organization and send Tal's welcome email.

Staff-run once per signed deal (docs/specs/client-onboarding.md, part 1):

    uv run python scripts/provision_org.py --name "Example Public Affairs" \\
      --type lobbying_firm --admin "Pat Doe <pat@example.com>" \\
      --signed 2026-11-20 --renews 2027-11-20 --dry-run

Finds or creates the Clerk organization by exact name, invites the admin
(role org:admin, Clerk's own email off), writes the `onboarding_orgs` row and
sends the welcome email with the invitation link. Safe to rerun: an existing
organization and a pending invitation are reused, and a welcome already sent
stops the run.

Run it with the platform-api-web environment so the Clerk key, the database
and Resend are the ones the app uses (never paste them):

    railway run -s platform-api-web -- uv run python scripts/provision_org.py ...

`--dry-run` writes nothing to Clerk, the database or Resend. It still looks
the organization and invitation up when the key and DATABASE_URL are present.
Output is ids only.
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from datetime import date
from email.utils import parseaddr

from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.config import get_settings
from legtrack_platform.onboarding.provision import (
    ORG_TYPES,
    Clerk,
    OrgRequest,
    PgStore,
    ProvisionError,
    ResendMailer,
    clerk_instance,
    live_run_problems,
    operation_lock,
    provision,
)


def parse_request(a: argparse.Namespace) -> OrgRequest:
    admin_name, admin_email = parseaddr(a.admin)
    return OrgRequest(
        name=a.name.strip(),
        org_type=a.type,
        admin_name=admin_name.strip() or None,
        admin_email=admin_email.strip(),
        signed_on=date.fromisoformat(a.signed),
        renews_on=date.fromisoformat(a.renews),
    )


async def run(req: OrgRequest, dry_run: bool) -> int:
    settings = get_settings()
    have_db = bool(os.environ.get("DATABASE_URL"))
    if not dry_run:
        problems = live_run_problems(settings, have_database=have_db)
        if problems:
            for p in problems:
                print(f"not run: {p}", file=sys.stderr)
            return 2

    print(f"mode: {'dry run, nothing is written' if dry_run else 'live'}")
    clerk = None
    if settings.clerk_secret_key:
        clerk = Clerk(settings.clerk_secret_key, settings.clerk_api_url)
        print(f"clerk: {clerk_instance(settings.clerk_secret_key)} instance")
    engine = create_async_engine(settings.database_url) if have_db else None
    try:
        if engine is None:
            return await _go(req, settings, clerk, None, dry_run)
        async with async_sessionmaker(engine, expire_on_commit=False)() as db:
            if dry_run:
                return await _go(req, settings, clerk, PgStore(db), True)
            async with operation_lock(engine, req.name):
                return await _go(req, settings, clerk, PgStore(db), False)
    finally:
        if clerk is not None:
            await clerk.aclose()
        if engine is not None:
            await engine.dispose()


async def _go(req, settings, clerk, store, dry_run) -> int:
    try:
        await provision(
            req,
            settings=settings,
            clerk=clerk,
            store=store,
            mailer=None if dry_run else ResendMailer(settings),
            dry_run=dry_run,
        )
    except ProvisionError as e:
        print(f"stopped: {e}", file=sys.stderr)
        return 1
    return 0


def main() -> None:
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    ap.add_argument("--name", required=True, help="organization name, exactly as in Clerk")
    ap.add_argument("--type", required=True, choices=ORG_TYPES)
    ap.add_argument("--admin", required=True, help='first admin, "Name <email>"')
    ap.add_argument("--signed", required=True, help="contract date, YYYY-MM-DD")
    ap.add_argument("--renews", required=True, help="renewal or end-of-term date, YYYY-MM-DD")
    ap.add_argument("--dry-run", action="store_true", help="print the plan, write nothing")
    a = ap.parse_args()
    try:
        req = parse_request(a)
    except (ProvisionError, ValueError) as e:
        sys.exit(f"stopped: {e}")
    sys.exit(asyncio.run(run(req, a.dry_run)))


if __name__ == "__main__":
    main()
