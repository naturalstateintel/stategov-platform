"""Legislators API — list + single-member detail with sponsored bills + votes."""

from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel
from sqlalchemy import or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import (
    Bill,
    BillSponsor,
    Legislator,
    LegislatorVote,
    RollCallVote,
    Session,
)
from ..party import party_code
from ..visibility import bill_visible
from ._jurisdiction import resolve_jurisdiction

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["legislators"])

RosterScope = Literal["incoming", "seated", "all"]


def _normalize_chamber(raw: str | None) -> str | None:
    if not raw:
        return None
    v = raw.strip().lower()
    if v in {"h", "house"}:
        return "H"
    if v in {"s", "senate"}:
        return "S"
    return raw.strip().upper()


def _select_incoming_roster(rows: list[Legislator]) -> list[Legislator]:
    """Return the dialed-in upcoming/active assembly roster without lame-duck duplicates.

    Includes every `elect` member plus every `seated` member whose
    (jurisdiction, chamber, district) is not superseded by an `elect` member.
    Once ArkLeg removes outgoing members and flips `-Elect` rows to `seated`
    at convening, `elect_seats` empties and every `seated` member passes through
    with zero manual changes.
    """
    active = [r for r in rows if r.roster_status in ("seated", "elect")]
    elect_seats = {
        (r.jurisdiction, r.chamber, r.district)
        for r in active
        if r.roster_status == "elect" and r.chamber and r.district and r.district != "0"
    }
    return [
        r
        for r in active
        if r.roster_status == "elect"
        or (r.jurisdiction, r.chamber, r.district) not in elect_seats
    ]


class LegislatorSummary(BaseModel):
    id: UUID
    arkleg_member_id: str
    full_name: str
    chamber: str | None
    party: str | None
    district: str | None
    jurisdiction: str
    roster_status: str = "seated"
    member_type: str | None = None


@router.get("/legislators", response_model=list[LegislatorSummary])
async def list_legislators(
    db: DbSession,
    q: str | None = Query(None, description="Case-insensitive name substring filter"),
    chamber: str | None = Query(None, description="Filter to 'H'/'house' or 'S'/'senate'"),
    jurisdiction: str | None = Query(
        None,
        description=(
            "Two-letter state scope, e.g. 'AR' or 'MS' (case-insensitive). "
            "Omit for 'AR' (safe default); pass 'ALL' to span every "
            "jurisdiction — the media module's cross-state legislator "
            "hydration uses 'ALL', its candidate search passes the "
            "hearing's state."
        ),
    ),
    roster: Annotated[
        RosterScope | None,
        Query(
            description=(
                "Roster slice: 'incoming' (default for single-state calls: incoming/active "
                "135-seat assembly with -Elect members replacing outgoing incumbents in their "
                "district), 'seated' (currently seated rows only), or 'all' (includes "
                "former and outgoing rows; default when jurisdiction='ALL')."
            )
        ),
    ] = None,
    limit: int = Query(200, ge=1, le=500),
) -> list[LegislatorSummary]:
    juris = resolve_jurisdiction(jurisdiction)
    effective_roster: RosterScope = roster if roster is not None else ("all" if juris is None else "incoming")

    base_stmt = select(Legislator).order_by(Legislator.full_name)
    if juris is not None:
        base_stmt = base_stmt.where(Legislator.jurisdiction == juris)

    if effective_roster == "incoming":
        # Compute superseded seats across the jurisdiction BEFORE applying q/chamber/limit
        # so searching an outgoing incumbent (e.g. ?q=Hall) still knows their seat has an -Elect.
        pool_rows = (
            await db.execute(
                base_stmt.where(Legislator.roster_status.in_(("seated", "elect")))
            )
        ).scalars().all()
        rows = _select_incoming_roster(list(pool_rows))
        ch = _normalize_chamber(chamber)
        if ch:
            rows = [r for r in rows if r.chamber == ch]
        if q:
            needle = q.lower()
            rows = [
                r
                for r in rows
                if needle in (r.full_name or "").lower()
                or needle in (r.last_name or "").lower()
                or needle in (r.first_name or "").lower()
            ]
        rows = rows[:limit]
    else:
        stmt = base_stmt
        if effective_roster == "seated":
            stmt = stmt.where(Legislator.roster_status == "seated")
        if q:
            pattern = f"%{q}%"
            stmt = stmt.where(
                or_(
                    Legislator.full_name.ilike(pattern),
                    Legislator.last_name.ilike(pattern),
                    Legislator.first_name.ilike(pattern),
                )
            )
        ch = _normalize_chamber(chamber)
        if ch:
            stmt = stmt.where(Legislator.chamber == ch)
        rows = list((await db.execute(stmt.limit(limit))).scalars().all())

    return [
        LegislatorSummary(
            id=r.id,
            arkleg_member_id=r.arkleg_member_id,
            full_name=r.full_name,
            chamber=r.chamber,
            party=party_code(r.party),
            district=r.district,
            jurisdiction=r.jurisdiction,
            roster_status=r.roster_status,
            member_type=r.member_type,
        )
        for r in rows
    ]


class LegislatorBill(BaseModel):
    bill_id: str
    title: str | None
    last_action_date: datetime | None
    status: str | None
    disposition: str
    session_code: str
    sponsor_type: str


class LegislatorDetail(BaseModel):
    id: UUID
    arkleg_member_id: str
    full_name: str
    first_name: str | None
    last_name: str | None
    chamber: str | None
    party: str | None
    district: str | None
    roster_status: str = "seated"
    member_type: str | None = None
    bills: list[LegislatorBill]


async def _resolve_legislator(
    db: AsyncSession, identifier: str, jurisdiction: str | None = None
) -> Legislator:
    """Resolve by UUID or member id (arkleg_member_id / LegiScan people_id).

    The natural-key path is jurisdiction-scoped (default AR): member ids are
    only unique per (jurisdiction, arkleg_member_id) — MS rows store numeric
    LegiScan people_ids there, so an unscoped lookup can collide with an AR
    numeric id and raise MultipleResultsFound. The UUID path needs no scope.
    """
    try:
        leg_uuid = UUID(identifier)
    except ValueError:
        leg_uuid = None

    stmt = select(Legislator)
    if leg_uuid is not None:
        stmt = stmt.where(Legislator.id == leg_uuid)
    else:
        stmt = stmt.where(Legislator.arkleg_member_id == identifier)
        juris = resolve_jurisdiction(jurisdiction)
        if juris is not None:
            stmt = stmt.where(Legislator.jurisdiction == juris)
    leg = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if leg is None:
        raise HTTPException(status_code=404, detail=f"Legislator {identifier} not found")
    return leg


@router.get("/legislators/{identifier}", response_model=LegislatorDetail)
async def get_legislator(
    identifier: str,
    db: DbSession,
    session_code: str | None = Query(
        None, description="Optional session code to filter sponsored bills"
    ),
    jurisdiction: str | None = Query(
        None,
        description=(
            "State scope for the member-id lookup path (default 'AR'; "
            "'ALL' spans states). UUID lookups ignore this."
        ),
    ),
) -> LegislatorDetail:
    leg = await _resolve_legislator(db, identifier, jurisdiction)

    stmt = (
        select(Bill, Session.code, BillSponsor.sponsor_type)
        .join(BillSponsor, BillSponsor.bill_id == Bill.id)
        .join(Session, Bill.session_id == Session.id)
        .where(BillSponsor.legislator_id == leg.id, bill_visible(Bill.id))
        .order_by(Bill.last_action_date.desc().nullslast(), Bill.bill_id)
    )
    if session_code:
        stmt = stmt.where(Session.code == session_code)
    rows = (await db.execute(stmt)).all()

    bills = [
        LegislatorBill(
            bill_id=b.bill_id,
            title=b.title,
            last_action_date=b.last_action_date,
            status=b.status,
            disposition=b.disposition,
            session_code=code,
            sponsor_type=stype,
        )
        for b, code, stype in rows
    ]

    return LegislatorDetail(
        id=leg.id,
        arkleg_member_id=leg.arkleg_member_id,
        full_name=leg.full_name,
        first_name=leg.first_name,
        last_name=leg.last_name,
        chamber=leg.chamber,
        party=party_code(leg.party),
        district=leg.district,
        roster_status=leg.roster_status,
        member_type=leg.member_type,
        bills=bills,
    )


class LegislatorVoteRow(BaseModel):
    vote_id: UUID
    bill_id: str
    bill_title: str | None
    session_code: str
    chamber: str
    arkleg_rcs: str
    vote_date: datetime | None
    yeas: int
    nays: int
    present: int
    non_voting: int
    excused: int
    position: str
    source_url: str | None


class LegislatorVotes(BaseModel):
    votes: list[LegislatorVoteRow]


@router.get("/legislators/{identifier}/votes", response_model=LegislatorVotes)
async def get_legislator_votes(
    identifier: str,
    db: DbSession,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the member-id lookup path"
    ),
    limit: int = Query(200, ge=1, le=500),
) -> LegislatorVotes:
    leg = await _resolve_legislator(db, identifier, jurisdiction)

    stmt = (
        select(RollCallVote, LegislatorVote.position, Bill, Session.code)
        .join(LegislatorVote, LegislatorVote.vote_id == RollCallVote.id)
        .join(Bill, Bill.id == RollCallVote.bill_id)
        .join(Session, Session.id == Bill.session_id)
        .where(LegislatorVote.legislator_id == leg.id, bill_visible(Bill.id))
        .order_by(RollCallVote.vote_date.desc().nullslast())
        .limit(limit)
    )
    if session_code:
        stmt = stmt.where(Session.code == session_code)

    rows = (await db.execute(stmt)).all()
    return LegislatorVotes(
        votes=[
            LegislatorVoteRow(
                vote_id=rcv.id,
                bill_id=bill.bill_id,
                bill_title=bill.title,
                session_code=code,
                chamber=rcv.chamber,
                arkleg_rcs=rcv.arkleg_rcs,
                vote_date=rcv.vote_date,
                yeas=rcv.yeas,
                nays=rcv.nays,
                present=rcv.present,
                non_voting=rcv.non_voting,
                excused=rcv.excused,
                position=position,
                source_url=rcv.source_url,
            )
            for rcv, position, bill, code in rows
        ]
    )
