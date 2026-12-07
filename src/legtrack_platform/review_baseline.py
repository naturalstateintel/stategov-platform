"""Amended since review: compare a review's baseline with the bill as it stands.

A review (an external feedback request in api/reviews.py, or a member's review
on the org desk in api/org_review.py) keeps the bill's newest version id and
its amendment count from when it was sent or saved. Read back, it says whether
the bill has moved since:

    amended_since_review = the newest version is no longer the reviewed one
                           OR there are more amendments than were counted

A review with no baseline (sent before baselines were kept) is never flagged.
When the reviewed version row is gone from `bill_versions` (a source swap
rewrites rows, not the bill), the version half cannot say and only the
amendment count decides.

The newest version is the last one in the order every version list here uses
(filed date, then created, then doc_id, then id; a version with no filed date
sorts last), so the flag agrees with the versions the app shows.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass
from datetime import date
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

# The reverse of api/reviews._versions and api/bills.list_bill_versions.
_NEWEST_VERSION = """
    SELECT v.id FROM bill_versions v WHERE v.bill_id = b.id
    ORDER BY v.filed_date DESC NULLS FIRST, v.created_at DESC, v.doc_id DESC NULLS FIRST, v.id DESC
    LIMIT 1
"""


@dataclass(frozen=True)
class Revision:
    """Where a bill stands now."""

    version_id: uuid.UUID | None
    amendment_count: int
    latest_amendment_at: date | None


@dataclass(frozen=True)
class Baseline:
    """What a review was taken against."""

    version_id: uuid.UUID | None
    amendment_count: int | None


async def revisions(db: AsyncSession, bill_ids: list[uuid.UUID]) -> dict[uuid.UUID, Revision]:
    """{bill uuid: Revision} for every bill in the record among `bill_ids`."""
    ids = list({b for b in bill_ids if b is not None})
    if not ids:
        return {}
    rows = await db.execute(
        text(
            f"""
            SELECT b.id AS bill_id, ({_NEWEST_VERSION}) AS version_id,
                   (SELECT count(*) FROM amendments a WHERE a.bill_id = b.id) AS amendment_count,
                   (SELECT max(a.filed_date) FROM amendments a WHERE a.bill_id = b.id) AS latest_amendment_at
            FROM bills b WHERE b.id = ANY(:ids)
            """
        ),
        {"ids": ids},
    )
    return {
        r.bill_id: Revision(r.version_id, int(r.amendment_count or 0), r.latest_amendment_at)
        for r in rows
    }


async def existing_versions(db: AsyncSession, version_ids: list[uuid.UUID | None]) -> set[uuid.UUID]:
    """The ids among `version_ids` still in `bill_versions`."""
    ids = list({v for v in version_ids if v is not None})
    if not ids:
        return set()
    rows = await db.execute(text("SELECT id FROM bill_versions WHERE id = ANY(:ids)"), {"ids": ids})
    return {r[0] for r in rows}


async def resolve_version(db: AsyncSession, bill_id: uuid.UUID, raw: Any) -> uuid.UUID | None:
    """A version id a client sent, as this bill's `bill_versions.id`.

    Takes the row id (a UUID string) or the LegiScan doc_id the app reads from
    the versions routes (an int, or digits). None when it names no version of
    this bill, so the caller falls back to the bill's newest version."""
    if raw is None or isinstance(raw, bool):
        return None
    value = str(raw).strip()
    if not value:
        return None
    if value.isdigit():
        if len(value) > 18:
            return None
        sql, arg = "SELECT id FROM bill_versions WHERE bill_id = :b AND doc_id = :v", int(value)
    else:
        try:
            arg = uuid.UUID(value)
        except ValueError:
            return None
        sql = "SELECT id FROM bill_versions WHERE bill_id = :b AND id = :v"
    return (await db.execute(text(sql), {"b": bill_id, "v": arg})).scalar_one_or_none()


async def snapshot(
    db: AsyncSession,
    bill_id: uuid.UUID | None,
    version_raw: Any = None,
    amendment_count: int | None = None,
) -> Baseline:
    """The baseline to store with a review: what the client sent where it
    names this bill's version or a count, the bill's current state otherwise."""
    if bill_id is None:
        return Baseline(None, amendment_count)
    version_id = await resolve_version(db, bill_id, version_raw)
    if version_id is None or amendment_count is None:
        now = (await revisions(db, [bill_id])).get(bill_id)
        if now is not None:
            version_id = version_id or now.version_id
            if amendment_count is None:
                amendment_count = now.amendment_count
    return Baseline(version_id, amendment_count)


def amended_since(baseline: Baseline, now: Revision | None, reviewed_version_exists: bool) -> bool:
    if now is None:
        return False
    moved = (
        baseline.version_id is not None
        and reviewed_version_exists
        and now.version_id is not None
        and now.version_id != baseline.version_id
    )
    more = baseline.amendment_count is not None and now.amendment_count > baseline.amendment_count
    return bool(moved or more)


def fields(baseline: Baseline, now: Revision | None, reviewed_version_exists: bool) -> dict:
    """The wire fields every review carries."""
    amended = amended_since(baseline, now, reviewed_version_exists)
    return {
        "reviewed_version_id": str(baseline.version_id) if baseline.version_id else None,
        "reviewed_amendment_count": baseline.amendment_count,
        "current_version_id": str(now.version_id) if now and now.version_id else None,
        "current_amendment_count": now.amendment_count if now else None,
        "amended_since_review": amended,
        "needs_re_review": amended,
    }
