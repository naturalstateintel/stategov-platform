"""Re-derive bills.disposition for stored Arkansas bills.

The ingester derives the disposition on every poll, but only for the sessions
in the FTP feed that day. After a change to the rules (a bill its author
withdrew is dead until an action revives it; a bill whose actions say it "is
now Act N" is enacted whatever came after), older sessions keep the old answer
until this runs.

    python -m legtrack_platform.scripts.reclassify_withdrawn --dry-run
    python -m legtrack_platform.scripts.reclassify_withdrawn --session 2025R
    python -m legtrack_platform.scripts.reclassify_withdrawn

It runs the ingester's own rule (_refresh_bill_disposition), so the result is
what the next poll would write. Prints every bill whose disposition changed.
Safe to repeat. --dry-run reports and writes nothing.

Watchers of a bill that changes get the usual status alert on the next poll.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..bill_outcome import outcome_of
from ..db import session_scope
from ..workers.arkleg_ingester import _refresh_bill_disposition

logger = logging.getLogger(__name__)

JURISDICTION = "AR"
Change = tuple[str, str, str, str, str | None]  # session, bill, old, new, status


async def _dispositions(
    db: AsyncSession, session_ids: list[UUID]
) -> dict[UUID, tuple[str, str, str, str | None]]:
    rows = await db.execute(
        text(
            """
            SELECT b.id, s.code, b.bill_id, b.disposition, b.status
            FROM bills b JOIN sessions s ON s.id = b.session_id
            WHERE s.id = ANY(CAST(:ids AS uuid[]))
            """
        ),
        {"ids": session_ids},
    )
    return {row[0]: (row[1], row[2], row[3], row[4]) for row in rows}


async def reclassify(db: AsyncSession, session_code: str | None = None) -> list[Change]:
    """Re-derive dispositions in the caller's transaction and return what
    changed. The caller commits or rolls back."""
    session_ids = list(
        (
            await db.execute(
                text(
                    "SELECT id FROM sessions WHERE jurisdiction = :j "
                    "AND (CAST(:code AS text) IS NULL OR code = :code)"
                ),
                {"j": JURISDICTION, "code": session_code},
            )
        ).scalars()
    )
    if not session_ids:
        return []
    before = await _dispositions(db, session_ids)
    await _refresh_bill_disposition(db, JURISDICTION, session_ids=session_ids)
    after = await _dispositions(db, session_ids)
    return sorted(
        (code, bill, before[bill_id][2], new, status)
        for bill_id, (code, bill, new, status) in after.items()
        if before[bill_id][2] != new
    )


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Re-derive Arkansas bill dispositions")
    ap.add_argument("--session", help="session code, e.g. 2025R; default: every AR session")
    ap.add_argument("--dry-run", action="store_true", help="report changes; write nothing")
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    async with session_scope() as db:
        changes = await reclassify(db, args.session)
        for code, bill, old, new, status in changes:
            print(f"{code}:{bill} {old} ({outcome_of(old)}) -> {new} ({outcome_of(new)}) | {status}")
        if args.dry_run:
            await db.rollback()
    print(f"{'Would change' if args.dry_run else 'Changed'} {len(changes)} bills.")


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
