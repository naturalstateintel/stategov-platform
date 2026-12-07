"""Jurisdiction decouple (migration 0025) — the three formerly-global unique
keys must now be unique *per jurisdiction*, not globally.

Proves both halves: a second state may reuse AR's session code / member id /
meeting id, but a same-state duplicate still collides. Uses flush() (no commit)
so each test discards its rows on session close.
"""
from __future__ import annotations

from datetime import UTC, datetime

import pytest
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.models import Legislator, ScheduledMeeting, Session

# Sentinel values unlikely to exist in the test DB from other (committing) tests.
_CODE = "JD-DECOUPLE-S"
_MEM = "JD-DECOUPLE-M"
_MEET = "JD-DECOUPLE-MTG"


async def test_session_code_unique_per_jurisdiction(db: AsyncSession) -> None:
    db.add(Session(jurisdiction="AR", code=_CODE, year=2025, session_type="regular", name="AR"))
    db.add(Session(jurisdiction="MS", code=_CODE, year=2025, session_type="regular", name="MS"))
    await db.flush()  # same code, different states → fine

    db.add(Session(jurisdiction="AR", code=_CODE, year=2025, session_type="regular", name="dup"))
    with pytest.raises(IntegrityError):
        await db.flush()  # same state + same code → collision


async def test_legislator_member_id_unique_per_jurisdiction(db: AsyncSession) -> None:
    db.add(Legislator(jurisdiction="AR", arkleg_member_id=_MEM, full_name="AR Member"))
    db.add(Legislator(jurisdiction="MS", arkleg_member_id=_MEM, full_name="MS Member"))
    await db.flush()

    db.add(Legislator(jurisdiction="AR", arkleg_member_id=_MEM, full_name="dup"))
    with pytest.raises(IntegrityError):
        await db.flush()


async def test_meeting_id_unique_per_jurisdiction(db: AsyncSession) -> None:
    now = datetime(2026, 1, 15, tzinfo=UTC)
    db.add(ScheduledMeeting(jurisdiction="AR", arkleg_meeting_id=_MEET, meeting_date=now))
    db.add(ScheduledMeeting(jurisdiction="MS", arkleg_meeting_id=_MEET, meeting_date=now))
    await db.flush()

    db.add(ScheduledMeeting(jurisdiction="AR", arkleg_meeting_id=_MEET, meeting_date=now))
    with pytest.raises(IntegrityError):
        await db.flush()


async def test_jurisdiction_defaults_to_ar(db: AsyncSession) -> None:
    """Legacy inserts that omit jurisdiction must land as 'AR' (server_default)."""
    leg = Legislator(arkleg_member_id="JD-DECOUPLE-DEF", full_name="No Juris Given")
    db.add(leg)
    await db.flush()
    await db.refresh(leg)
    assert leg.jurisdiction == "AR"
