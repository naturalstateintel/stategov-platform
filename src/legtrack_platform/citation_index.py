"""Version-scoped Arkansas Code index. Run with python -m legtrack_platform.citation_index to backfill."""

from __future__ import annotations

import asyncio
from uuid import UUID

from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from .code_citations import CodeLocation, parse_code_citations
from .db import session_scope
from .models import Bill, BillCodeCitation, BillVersion, BillVersionText, Session
from .workers.version_identity import trusted_version_text_sql


def matching_bill_ids(location: CodeLocation):
    """Match whole chapter components and recheck source identity at read time."""
    stmt = (
        select(BillCodeCitation.bill_id)
        .join(BillVersion, BillVersion.id == BillCodeCitation.bill_version_id)
        .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
        .where(
            BillCodeCitation.title == location.title,
            BillCodeCitation.chapter == location.chapter,
            BillVersionText.extract_status == "ok",
            trusted_version_text_sql(),
        )
    )
    if location.section:
        stmt = stmt.where(BillCodeCitation.section == location.section)
    return stmt


async def refresh_citations(db: AsyncSession, version_ids: list[UUID]) -> None:
    """Synchronize rows in the caller's transaction, with the parent versions already locked."""
    texts = await db.execute(
        select(BillVersion.id, BillVersion.bill_id, BillVersionText.text_content)
        .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
        .join(Bill, Bill.id == BillVersion.bill_id)
        .join(Session, Session.id == Bill.session_id)
        .where(
            BillVersion.id.in_(version_ids),
            Session.jurisdiction == "AR",
            BillVersionText.extract_status == "ok",
            trusted_version_text_sql(),
        )
    )
    stored = {
        (row.bill_version_id, row.citation): row
        for row in await db.scalars(
            select(BillCodeCitation).where(BillCodeCitation.bill_version_id.in_(version_ids))
        )
    }
    for version_id, bill_id, content in texts:
        for ref in parse_code_citations(content):
            old = stored.pop((version_id, ref.citation), None)
            if old is None:
                db.add(
                    BillCodeCitation(
                        bill_id=bill_id,
                        bill_version_id=version_id,
                        title=ref.title,
                        chapter=ref.chapter,
                        section=ref.section,
                        citation=ref.citation,
                        action_verb=ref.action_verb,
                    )
                )
            elif old.action_verb != ref.action_verb:
                old.action_verb = ref.action_verb
    if stored:
        await db.execute(
            delete(BillCodeCitation).where(
                BillCodeCitation.id.in_([row.id for row in stored.values()])
            )
        )


async def backfill_code_citations(batch_size: int = 100) -> int:
    """Reindex stored AR versions in bounded transactions. Return versions visited."""
    if batch_size < 1:
        raise ValueError("batch_size must be positive")
    cursor = None
    visited = 0
    while True:
        async with session_scope() as db:
            page = (
                select(BillVersion.id)
                .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
                .join(Bill, Bill.id == BillVersion.bill_id)
                .join(Session, Session.id == Bill.session_id)
                .where(Session.jurisdiction == "AR")
                .order_by(BillVersion.id)
                .limit(batch_size)
                .with_for_update(of=BillVersion)
            )
            if cursor is not None:
                page = page.where(BillVersion.id > cursor)
            ids = list(await db.scalars(page))
            if not ids:
                return visited
            await refresh_citations(db, ids)
            visited += len(ids)
            cursor = ids[-1]


if __name__ == "__main__":
    print(f"Indexed {asyncio.run(backfill_code_citations())} stored bill versions.")
