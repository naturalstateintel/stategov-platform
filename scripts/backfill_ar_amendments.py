"""Backfill AR amendments from the ArkLeg FTPS archive, keyed by chamber.

Before migration 20261028b, amendments were keyed by (bill, number), so a
bill's House Amendment 1 and Senate Amendment 1 collided and one was lost
(HB1007 2025R kept S1 and lost H1). The live poll cannot repair that during
the interim: the current Amendments.txt is empty. The archive at
`/Assembly/2025/2026F/SessionInformation` still has every 2025R / 2026F /
2026S1 amendment.

What it does, in ONE transaction:

1. Upserts every archive amendment on (bill, chamber, number): inserts the
   missing ones, corrects filed_date where it differs.
2. Re-derives amendment status for every bill it touched, with the
   chamber-aware rules (a committee "do pass as amended" is now
   `recommended`, not `adopted`).
3. Writes pre-dispatched baseline alert rows (payload baseline=true) for every
   watcher of a touched bill, so the next poll does not announce year-old
   amendments as news. Nothing is emailed.

Default is a dry run: it does all of the above, prints the counts, and rolls
back. Before the migration is live it prints only the plan (step 1 counts).
`--apply` commits. It never dispatches alerts and never polls the live
session directory.

Run from apps/platform-api. The FTPS credentials come from environment secrets; the
environment secrets DATABASE_URL is not a connection string, so pass the Railway
Postgres public URL as BACKFILL_DATABASE_URL (it survives `env run`,
which would overwrite DATABASE_URL):

    BACKFILL_DATABASE_URL="$(railway variables --service Postgres --kv |
        sed -n 's/^DATABASE_PUBLIC_URL=//p')" \\
    env run --projectId <stateleg-v2> --env prod -- \\
        uv run python scripts/backfill_ar_amendments.py [--apply]
"""

from __future__ import annotations

import argparse
import asyncio
import os
import sys
from collections import Counter

# This script must never send mail, whatever the injected env holds.
os.environ["RESEND_API_KEY"] = ""


def _database_url() -> str:
    url = os.environ.get("BACKFILL_DATABASE_URL") or os.environ["DATABASE_URL"]
    if url.startswith("postgresql://"):
        url = "postgresql+asyncpg://" + url[len("postgresql://"):]
    return url


os.environ["DATABASE_URL"] = _database_url()

from sqlalchemy import text  # noqa: E402
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine  # noqa: E402

from legtrack_platform.config import get_settings  # noqa: E402
from legtrack_platform.workers import arkleg_ftp  # noqa: E402
from legtrack_platform.workers.arkleg_ingester import (  # noqa: E402
    _decode,
    _opt,
    _parse_date,
    _refresh_amendment_status,
    _rows,
)

ARCHIVE_DIR = "/Assembly/2025/2026F/SessionInformation"
ARCHIVE_SESSIONS = ("2025R", "2026F", "2026S1")


def fetch_archive_amendments() -> bytes:
    settings = get_settings()
    with arkleg_ftp.connect(
        host=settings.arkleg_ftp_host,
        port=settings.arkleg_ftp_port,
        user=settings.arkleg_ftp_user,
        password=settings.arkleg_ftp_password,
        spki_pin=settings.arkleg_ftp_tls_spki_pin,
    ) as ftp:
        ftp.cwd(ARCHIVE_DIR)
        return arkleg_ftp.fetch(ftp, "Amendments.txt")


def parse_amendments(raw: bytes) -> tuple[list[dict], Counter]:
    """Archive rows as dicts, deduped on (session, bill, chamber, number)."""
    out: dict[tuple, dict] = {}
    skipped: Counter = Counter()
    for r in _rows(_decode(raw)):
        if len(r) < 13:
            skipped["short_row"] += 1
            continue
        chamber, number, intro, measure, session = r[4], r[5], r[9], r[10], r[12]
        if session not in ARCHIVE_SESSIONS:
            skipped[f"session_{session or 'blank'}"] += 1
            continue
        if not number or not measure or chamber not in ("H", "S"):
            skipped["missing_field"] += 1
            continue
        key = (session, measure, chamber, number)
        if key in out:
            skipped["duplicate"] += 1
            continue
        out[key] = {
            "session": session,
            "measure": measure,
            "chamber": _opt(chamber),
            "amendment_number": number,
            "filed_date": _parse_date(intro),
        }
    return list(out.values()), skipped


async def run(apply: bool) -> None:
    raw = fetch_archive_amendments()
    archive, skipped = parse_amendments(raw)
    print(f"archive: {len(raw)} bytes, {len(archive)} amendments, skipped {dict(skipped)}")

    engine = create_async_engine(
        os.environ["DATABASE_URL"],
        connect_args={
            "server_settings": {"statement_timeout": "120000", "lock_timeout": "5000"}
        },
    )
    try:
        async with AsyncSession(engine) as db:
            head = (
                await db.execute(text("SELECT version_num FROM alembic_version"))
            ).scalar_one()
            bill_index = {
                (row.code, row.bill_id): row.id
                for row in (
                    await db.execute(
                        text(
                            """
                            SELECT s.code, b.bill_id, b.id
                            FROM bills b JOIN sessions s ON s.id = b.session_id
                            WHERE s.jurisdiction = 'AR'
                              AND s.code = ANY(:codes)
                            """
                        ),
                        {"codes": list(ARCHIVE_SESSIONS)},
                    )
                ).all()
            }
            existing = {
                (row.bill_id, row.chamber, row.amendment_number): row
                for row in (
                    await db.execute(
                        text(
                            "SELECT id, bill_id, chamber, amendment_number, "
                            "filed_date, status FROM amendments "
                            "WHERE bill_id = ANY(:ids)"
                        ),
                        {"ids": list(bill_index.values())},
                    )
                ).all()
            }

            no_bill = 0
            inserts: list[dict] = []
            date_fixes: list[dict] = []
            touched: set = set()
            for a in archive:
                bid = bill_index.get((a["session"], a["measure"]))
                if bid is None:
                    no_bill += 1
                    continue
                key = (bid, a["chamber"], a["amendment_number"])
                row = existing.get(key)
                if row is None:
                    inserts.append({**a, "bill_id": bid})
                    touched.add(bid)
                elif row.filed_date != a["filed_date"]:
                    date_fixes.append({"id": row.id, "filed_date": a["filed_date"]})
                    touched.add(bid)
            # Every bill with an amendment gets its statuses re-derived: the
            # do-pass-as-amended rule changed for all of them.
            touched |= {k[0] for k in existing}

            by_session = Counter(a["session"] for a in inserts)
            print(
                f"plan: insert {len(inserts)} {dict(by_session)}, "
                f"fix filed_date {len(date_fixes)}, archive rows with no bill {no_bill}, "
                f"bills to re-derive {len(touched)}"
            )

            if head < "20261028b":
                # The old (bill, number) key would reject an H1 next to an S1.
                print(f"prod is at {head}: migration 20261028b is not live, stopping after the plan")
                return

            if inserts:
                await db.execute(
                    text(
                        """
                        INSERT INTO amendments
                            (id, bill_id, amendment_number, chamber, filed_date, status, created_at)
                        VALUES
                            (gen_random_uuid(), :bill_id, :amendment_number, :chamber,
                             :filed_date, 'filed', now())
                        """
                    ),
                    [
                        {k: a[k] for k in ("bill_id", "amendment_number", "chamber", "filed_date")}
                        for a in inserts
                    ],
                )
            if date_fixes:
                await db.execute(
                    text("UPDATE amendments SET filed_date = :filed_date WHERE id = :id"),
                    date_fixes,
                )

            before = {
                row.id: row.status
                for row in (
                    await db.execute(
                        text("SELECT id, status FROM amendments WHERE bill_id = ANY(:ids)"),
                        {"ids": list(touched)},
                    )
                ).all()
            }
            derived = await _refresh_amendment_status(db, list(touched))
            transitions = Counter(f"{before.get(k)}->{v}" for k, v in derived.items())
            print(f"status changes: {len(derived)} {dict(transitions)}")

            # Baselines: one pre-dispatched row per watcher per new amendment,
            # and per watcher per amendment whose status is not 'filed', unless
            # the watcher already has a row for it. Same keys the emitters use.
            filed_baselines = (
                await db.execute(
                    text(
                        """
                        INSERT INTO alert_events
                            (user_id, tenant_key, subscription_item_id, bill_id,
                             event_type, payload, dispatched_at)
                        SELECT w.user_id, w.tenant_key, w.subscription_item_id, a.bill_id,
                               'amendment_filed',
                               jsonb_build_object(
                                   'amendment_number', a.amendment_number,
                                   'chamber', a.chamber,
                                   'filed_date', a.filed_date,
                                   'baseline', true),
                               now()
                        FROM amendments a
                        JOIN bill_watchers w ON w.bill_id = a.bill_id
                        WHERE a.bill_id = ANY(:ids)
                          AND NOT EXISTS (
                              SELECT 1 FROM alert_events e
                              WHERE e.user_id IS NOT DISTINCT FROM w.user_id
                                AND e.subscription_item_id IS NOT DISTINCT FROM w.subscription_item_id
                                AND e.bill_id = a.bill_id
                                AND e.event_type = 'amendment_filed'
                                AND e.payload->>'amendment_number' = a.amendment_number
                                AND e.payload->>'chamber' IS NOT DISTINCT FROM a.chamber)
                        """
                    ),
                    {"ids": list(touched)},
                )
            ).rowcount
            status_baselines = (
                await db.execute(
                    text(
                        """
                        WITH latest AS (
                            SELECT DISTINCT ON (user_id, subscription_item_id, bill_id,
                                                payload->>'chamber', payload->>'amendment_number')
                                user_id, subscription_item_id, bill_id,
                                payload->>'chamber' AS chamber,
                                payload->>'amendment_number' AS amendment_number,
                                payload->>'new_status' AS last_status
                            FROM alert_events
                            WHERE event_type = 'amendment_status_changed'
                              AND bill_id = ANY(:ids)
                            ORDER BY user_id, subscription_item_id, bill_id,
                                     payload->>'chamber', payload->>'amendment_number', seq DESC
                        )
                        INSERT INTO alert_events
                            (user_id, tenant_key, subscription_item_id, bill_id,
                             event_type, payload, dispatched_at)
                        SELECT w.user_id, w.tenant_key, w.subscription_item_id, a.bill_id,
                               'amendment_status_changed',
                               jsonb_build_object(
                                   'amendment_number', a.amendment_number,
                                   'chamber', a.chamber,
                                   'old_status', COALESCE(l.last_status, 'filed'),
                                   'new_status', a.status,
                                   'baseline', true),
                               now()
                        FROM amendments a
                        JOIN bill_watchers w ON w.bill_id = a.bill_id
                        LEFT JOIN latest l
                               ON l.user_id IS NOT DISTINCT FROM w.user_id
                              AND l.subscription_item_id IS NOT DISTINCT FROM w.subscription_item_id
                              AND l.bill_id = a.bill_id
                              AND l.chamber IS NOT DISTINCT FROM a.chamber
                              AND l.amendment_number = a.amendment_number
                        WHERE a.bill_id = ANY(:ids)
                          AND a.status <> COALESCE(l.last_status, 'filed')
                        """
                    ),
                    {"ids": list(touched)},
                )
            ).rowcount
            print(
                f"baseline alert rows (pre-dispatched, never emailed): "
                f"amendment_filed {filed_baselines}, "
                f"amendment_status_changed {status_baselines}"
            )

            if apply:
                await db.commit()
                print("APPLIED: committed")
            else:
                await db.rollback()
                print("DRY RUN: rolled back, nothing written")
    finally:
        await engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--apply", action="store_true", help="commit (default: dry run)")
    args = parser.parse_args()
    asyncio.run(run(args.apply))


if __name__ == "__main__":
    sys.exit(main())
