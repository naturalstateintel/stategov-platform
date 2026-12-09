"""Sessions API — list every known legislative session with light stats."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import and_, func, not_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Bill, BillAction, Session
from ..visibility import bill_visible
from ._jurisdiction import resolve_jurisdiction

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["sessions"])


class SessionStats(BaseModel):
    code: str
    year: int
    name: str
    session_type: str
    start_date: date | None
    end_date: date | None
    bill_count: int
    latest_action_date: datetime | None


@router.get("/sessions", response_model=list[SessionStats])
async def list_sessions(
    db: DbSession,
    jurisdiction: str | None = Query(
        None,
        description=(
            "Two-letter state scope, e.g. 'AR' or 'MS' (case-insensitive). "
            "Omit for 'AR' (safe default); pass 'ALL' to list sessions "
            "across every jurisdiction."
        ),
    ),
) -> list[SessionStats]:
    """Return all sessions ordered by latest activity, then year desc.

    Powers the web shell's session selector so it can list every known
    session without scanning a recent slice of /api/bills.
    """
    bill_count = func.count(Bill.id).label("bill_count")
    latest_action = func.max(Bill.last_action_date).label("latest_action_date")

    stmt = (
        select(
            Session.code,
            Session.year,
            Session.name,
            Session.session_type,
            Session.start_date,
            Session.end_date,
            bill_count,
            latest_action,
        )
        .join(Bill, and_(Bill.session_id == Session.id, bill_visible(Bill.id)), isouter=True)
        .group_by(Session.id)
        .order_by(latest_action.desc().nullslast(), Session.year.desc())
    )
    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        stmt = stmt.where(Session.jurisdiction == juris)
    rows = (await db.execute(stmt)).all()
    return [
        SessionStats(
            code=r.code,
            year=r.year,
            name=r.name,
            session_type=r.session_type,
            start_date=r.start_date,
            end_date=r.end_date,
            bill_count=r.bill_count,
            latest_action_date=r.latest_action_date,
        )
        for r in rows
    ]


# A session counts as meeting when its own record says so: today falls inside
# its start/end dates, or (dates are not ingested yet) its bills moved in the
# last few days. Prefiling ("Filed", "Referred To ...") happens weeks before a
# session convenes, so those actions alone never count.
CALENDAR_WINDOW_DAYS = 5
CALENDAR_MIN_ACTIONS = 5
# A started session with no end date stops counting after this long.
OPEN_ENDED_MAX = timedelta(days=120)
_PREFILE_ACTIONS = ("filed", "referred to%")


class SessionCalendar(BaseModel):
    in_session: bool
    meeting: list[str]
    as_of: date
    rule: str


def _floor_or_committee_action():
    desc = func.lower(func.trim(func.coalesce(BillAction.action_description, "")))
    return not_(or_(desc == _PREFILE_ACTIONS[0], desc.like(_PREFILE_ACTIONS[1])))


@router.get("/sessions/calendar", response_model=SessionCalendar)
async def session_calendar(
    db: DbSession,
    jurisdiction: str | None = Query(None, description="Two-letter state scope; omitted = AR."),
) -> SessionCalendar:
    """Which sessions are meeting today. The core's AI features read this to
    switch between their interim and session weekly budgets automatically."""
    juris = resolve_jurisdiction(jurisdiction) or "AR"
    today = datetime.now(UTC).date()
    since = datetime.now(UTC) - timedelta(days=CALENDAR_WINDOW_DAYS)

    dated = (
        await db.execute(
            select(Session.code).where(
                Session.jurisdiction == juris,
                Session.start_date.is_not(None),
                Session.start_date <= today,
                or_(
                    Session.end_date >= today,
                    and_(Session.end_date.is_(None), Session.start_date >= today - OPEN_ENDED_MAX),
                ),
            )
        )
    ).scalars().all()
    active = (
        await db.execute(
            select(Session.code)
            .join(Bill, Bill.session_id == Session.id)
            .join(BillAction, BillAction.bill_id == Bill.id)
            .where(
                Session.jurisdiction == juris,
                Session.start_date.is_(None),
                and_(BillAction.action_date >= since, _floor_or_committee_action()),
                bill_visible(Bill.id),
            )
            .group_by(Session.code)
            .having(func.count(BillAction.id) >= CALENDAR_MIN_ACTIONS)
        )
    ).scalars().all()
    meeting = sorted(set(dated) | set(active))
    return SessionCalendar(
        in_session=bool(meeting),
        meeting=meeting,
        as_of=today,
        rule=(
            f"start_date..end_date when set, else {CALENDAR_MIN_ACTIONS}+ bill actions "
            f"other than prefiling in the last {CALENDAR_WINDOW_DAYS} days"
        ),
    )
