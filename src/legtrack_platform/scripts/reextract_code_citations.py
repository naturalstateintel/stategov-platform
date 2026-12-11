"""Re-extract the Arkansas Code citations of stored bill versions.

The index (bill_code_citations) is written when a version's text is extracted.
After a fix to the extractor, the rows written before it stay wrong until the
text is read again. This reads it again, from the text already stored; nothing
is fetched.

    python -m legtrack_platform.scripts.reextract_code_citations --session 2027R --dry-run
    python -m legtrack_platform.scripts.reextract_code_citations --session 2027R
    python -m legtrack_platform.scripts.reextract_code_citations --session 2027R --bill HB1022

Prints each citation added, removed or re-tagged. Safe to repeat: a second run
finds nothing to change. --dry-run reports and writes nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
from uuid import UUID

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..citation_index import refresh_citations
from ..db import session_scope
from ..models import Bill, BillCodeCitation, BillVersion, BillVersionText, Session

logger = logging.getLogger(__name__)

Change = tuple[str, str, str, str | None, str | None]  # bill, version, citation, old verb, new verb


async def _stored(db: AsyncSession, version_ids: list[UUID]) -> dict[tuple[UUID, str], str]:
    rows = await db.execute(
        select(
            BillCodeCitation.bill_version_id, BillCodeCitation.citation, BillCodeCitation.action_verb
        ).where(BillCodeCitation.bill_version_id.in_(version_ids))
    )
    return {(version_id, citation): verb for version_id, citation, verb in rows}


async def reextract_versions(
    db: AsyncSession, versions: list[tuple[UUID, str, str]]
) -> list[Change]:
    """Re-index these (version id, bill number, version label) in the caller's
    transaction and return what changed. The caller commits or rolls back."""
    ids = [version_id for version_id, _, _ in versions]
    before = await _stored(db, ids)
    await refresh_citations(db, ids)
    await db.flush()
    after = await _stored(db, ids)
    names = {version_id: (bill, label) for version_id, bill, label in versions}
    return [
        (*names[key[0]], key[1], before.get(key), after.get(key))
        for key in sorted(before.keys() | after.keys(), key=lambda k: (names[k[0]], k[1]))
        if before.get(key) != after.get(key)
    ]


async def reextract(
    session_code: str, *, bill: str | None = None, dry_run: bool = False, batch_size: int = 100
) -> dict[str, int]:
    """Every stored AR version of a session (or of one bill), in bounded
    transactions."""
    totals = {"versions": 0, "added": 0, "removed": 0, "retagged": 0}
    cursor: UUID | None = None
    while True:
        async with session_scope() as db:
            page = (
                select(BillVersion.id, Bill.bill_id, BillVersion.version_label)
                .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
                .join(Bill, Bill.id == BillVersion.bill_id)
                .join(Session, Session.id == Bill.session_id)
                .where(Session.jurisdiction == "AR", Session.code == session_code)
                .order_by(BillVersion.id)
                .limit(batch_size)
                .with_for_update(of=BillVersion)
            )
            if bill:
                page = page.where(Bill.bill_id == bill.strip().upper())
            if cursor is not None:
                page = page.where(BillVersion.id > cursor)
            versions = [tuple(row) for row in await db.execute(page)]
            if not versions:
                return totals
            for measure, label, citation, old, new in await reextract_versions(db, versions):
                kind = "added" if old is None else "removed" if new is None else "retagged"
                totals[kind] += 1
                print(f"{session_code}:{measure} [{label}] {citation}: {old or '-'} -> {new or '-'}")
            totals["versions"] += len(versions)
            cursor = versions[-1][0]
            if dry_run:
                await db.rollback()


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Re-extract Arkansas Code citations from stored text")
    ap.add_argument("--session", required=True, help="session code, e.g. 2027R")
    ap.add_argument("--bill", help="one measure, e.g. HB1022")
    ap.add_argument("--dry-run", action="store_true", help="report changes; write nothing")
    ap.add_argument("--batch-size", type=int, default=100)
    args = ap.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    totals = await reextract(
        args.session, bill=args.bill, dry_run=args.dry_run, batch_size=args.batch_size
    )
    print(
        f"{'Would change' if args.dry_run else 'Changed'} {args.session}: "
        f"{totals['versions']} versions read, {totals['added']} citations added, "
        f"{totals['removed']} removed, {totals['retagged']} re-tagged."
    )


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
