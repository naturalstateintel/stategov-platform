"""Fill missing Arkansas bill subjects from the bill record.

Run with DATABASE_URL set: python -m legtrack_platform.subject_backfill
Each batch commits independently. Existing tags, including summary-worker tags,
are preserved. Bills with no matching text remain eligible on later runs.
"""

import asyncio

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from .ai.bill_summary import latest_summary_query, summary_texts
from .db import sessionmaker
from .models import Bill, BillSummary, Committee, Session
from .subjects import classify_bill_subjects


async def backfill(db: AsyncSession, *, batch_size: int = 250) -> int:
    if batch_size <= 0:
        raise ValueError("batch_size must be positive")
    sentences = (
        latest_summary_query(Bill.id)
        .with_only_columns(BillSummary.sentences)
        .correlate(Bill)
        .scalar_subquery()
    )
    batch = (
        select(Bill, Committee.name, sentences)
        .join(Session, Session.id == Bill.session_id)
        .outerjoin(Committee, Committee.id == Bill.current_committee_id)
        .where(Session.jurisdiction == "AR", Bill.subjects == [])
        .order_by(Bill.id)
        .limit(batch_size)
        .with_for_update(of=Bill)
    )
    after = None
    changed = 0
    while True:
        rows = (await db.execute(batch if after is None else batch.where(Bill.id > after))).all()
        if not rows:
            return changed
        for bill, committee_name, summary in rows:
            tags = classify_bill_subjects(
                bill.title, bill.subtitle, "\n".join(summary_texts(summary)), committee_name
            )
            if tags:
                bill.subjects = tags
                changed += 1
        after = rows[-1][0].id
        await db.commit()


async def main() -> None:
    async with sessionmaker()() as db:
        print(f"Tagged {await backfill(db)} bills.")


if __name__ == "__main__":
    asyncio.run(main())
