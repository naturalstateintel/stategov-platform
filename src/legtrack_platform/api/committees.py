"""Committee endpoints — alias resolution for slug derivation.

Used by the VPS scraper (step e of the media↔platform hearing join,
see `docs/media-platform-join-design.md`): given a raw committee name
from the calendar HTML, return the canonical committee name BLR uses,
so the VPS can derive a slug that matches `scheduled_meetings.arkleg_hearing_slug`.
"""

from __future__ import annotations

import re
from datetime import UTC, date, datetime, timedelta
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from ..arkleg_committees import alias_key, committee_code, known_names, official_row, official_rows
from ..db import get_session
from ..meeting_filters import real_meeting_clause
from ..models import (
    AgendaSnapshot,
    Bill,
    Committee,
    CommitteeAlias,
    CommitteeMember,
    Legislator,
    ScheduledMeeting,
    Session,
)
from ..party import party_code
from ..visibility import bill_visible
from ._jurisdiction import resolve_jurisdiction
from .hearings import HearingDocumentInfo, fetch_documents_by_meeting

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["committees"])

class ResolveAliasResponse(BaseModel):
    committee_id: UUID
    canonical_name: str
    session_id: UUID
    alias_source: str


@router.get("/committees/resolve-alias", response_model=ResolveAliasResponse)
async def resolve_committee_alias(
    db: DbSession,
    name: str = Query(..., description="Raw committee name as seen on the calendar"),
) -> ResolveAliasResponse:
    """Resolve a raw committee name → BLR canonical via `committee_aliases`.

    Picks the most recent session if the alias maps in multiple
    sessions (canonical name is stable across sessions for the same
    `arkleg_committee_id`). 404 on no match — the caller treats this
    as "unlinkable" and persists data without a slug.

    This endpoint serves the Arkansas calendar.
    """
    normalized = alias_key(name)
    row = (
        await db.execute(
            select(CommitteeAlias, Committee)
            .join(Committee, Committee.id == CommitteeAlias.committee_id)
            .join(Session, Session.id == CommitteeAlias.session_id)
            .where(Session.jurisdiction == "AR", CommitteeAlias.normalized.in_({normalized, " ".join(name.upper().split())}))
            .order_by(Session.year.desc(), Session.start_date.desc().nulls_last(),
                      Session.code.desc(), (CommitteeAlias.normalized == normalized).desc(),
                      CommitteeAlias.last_seen.desc())
            .limit(1)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"no alias for {name!r}")
    alias, committee = row
    committee = official_row(committee, await official_rows(db, [committee]))
    return ResolveAliasResponse(
        committee_id=committee.id,
        canonical_name=alias_key(committee.name) if committee_code(committee.name) else committee.name,
        session_id=alias.session_id,
        alias_source=alias.source,
    )


class AgendaChangeBill(BaseModel):
    bill_id: str
    title: str | None


class MeetingAgendaChange(BaseModel):
    meeting_id: UUID
    arkleg_meeting_id: str
    meeting_date: datetime
    committee_name: str | None
    # When the change was detected = capture time of the newest snapshot.
    detected_at: datetime
    added: list[AgendaChangeBill]
    removed: list[AgendaChangeBill]
    document_count: int = 0
    documents: list[HearingDocumentInfo] = Field(default_factory=list)


class CommitteeAgendaChangesOut(BaseModel):
    committee_id: UUID
    changes: list[MeetingAgendaChange]


@router.get(
    "/committees/{committee_id}/agenda-changes",
    response_model=CommitteeAgendaChangesOut,
)
async def committee_agenda_changes(
    committee_id: UUID,
    db: DbSession,
    days: int = Query(
        14, ge=1, le=60, description="Forward horizon in days (upcoming meetings)"
    ),
    limit: int = Query(50, ge=1, le=200),
) -> CommitteeAgendaChangesOut:
    """What changed on this committee's upcoming agendas — bills ADDED or
    REMOVED between the two most recent agenda snapshots of each meeting.

    Public, all-bills view (no per-user watchlist). Diffs the two latest
    `agenda_snapshots` per meeting, mirroring `emit_agenda_changed_events`
    but without the `tracked_bills` scoping. Windowed to meetings from
    yesterday through `days` ahead so it answers "what shifted on what's
    coming up." Reorders are not detected (add/remove only), matching v1.
    """
    now = datetime.now(UTC)
    lo = now - timedelta(days=1)
    hi = now + timedelta(days=days)

    meetings = (
        await db.execute(
            select(ScheduledMeeting, Committee.name)
            .outerjoin(Committee, Committee.id == ScheduledMeeting.committee_id)
            .where(
                ScheduledMeeting.committee_id == committee_id,
                ScheduledMeeting.meeting_date >= lo,
                ScheduledMeeting.meeting_date <= hi,
            )
            .order_by(ScheduledMeeting.meeting_date.asc())
            .limit(limit)
        )
    ).all()

    docs_by_meeting = await fetch_documents_by_meeting(db, [sm.id for sm, _ in meetings])

    changes: list[MeetingAgendaChange] = []
    for sm, committee_name in meetings:
        snaps = (
            await db.execute(
                select(AgendaSnapshot)
                .where(AgendaSnapshot.meeting_id == sm.id)
                .order_by(AgendaSnapshot.captured_at.desc())
                .limit(2)
            )
        ).scalars().all()
        if len(snaps) < 2:
            continue

        latest_ids = [str(b) for b in snaps[0].bill_ids]
        prev_set = {str(b) for b in snaps[1].bill_ids}
        latest_set = set(latest_ids)
        added_ids = [b for b in latest_ids if b not in prev_set]
        removed_ids = [str(b) for b in snaps[1].bill_ids if str(b) not in latest_set]
        if not added_ids and not removed_ids:
            continue

        # Resolve internal bill UUIDs → public measure number + title.
        wanted = {bid for bid in (*added_ids, *removed_ids)}
        bill_rows = (
            await db.execute(
                select(Bill.id, Bill.bill_id, Bill.title).where(
                    Bill.id.in_([UUID(b) for b in wanted]), bill_visible(Bill.id)
                )
            )
        ).all()
        by_id = {str(r.id): (r.bill_id, r.title) for r in bill_rows}

        def _bills(ids: list[str], by_id=by_id) -> list[AgendaChangeBill]:
            out: list[AgendaChangeBill] = []
            for bid in ids:
                resolved = by_id.get(bid)
                if resolved is None:
                    continue
                out.append(AgendaChangeBill(bill_id=resolved[0], title=resolved[1]))
            return out

        added, removed = _bills(added_ids), _bills(removed_ids)
        # A change that only moved hidden bills is no change a reader can see.
        if not added and not removed:
            continue
        meeting_docs = docs_by_meeting.get(sm.id, [])
        changes.append(
            MeetingAgendaChange(
                meeting_id=sm.id,
                arkleg_meeting_id=sm.arkleg_meeting_id,
                meeting_date=sm.meeting_date,
                committee_name=committee_name,
                detected_at=snaps[0].captured_at,
                added=added,
                removed=removed,
                document_count=len(meeting_docs),
                documents=meeting_docs,
            )
        )

    return CommitteeAgendaChangesOut(committee_id=committee_id, changes=changes)


class CommitteeMemberOut(BaseModel):
    legislator_id: UUID
    arkleg_member_id: str
    full_name: str
    party: str | None
    chamber: str | None
    district: str | None
    # chair | co_chair | vice_chair | member
    role: str


class CommitteeMembersOut(BaseModel):
    committee_id: UUID
    committee_name: str | None
    # Additive provenance: which session's roster this actually is. Populated on
    # every path, including the unscoped one, so a derived label can say where
    # it came from.
    session_id: UUID
    session_code: str
    members: list[CommitteeMemberOut]


_ROLE_RANK = {"chair": 0, "co_chair": 1, "vice_chair": 2, "member": 3}


def _in_force(session: Session, as_of: date) -> bool:
    """Is `session` in force on `as_of`?

    Both bounds must be present. A null bound is unknown validity, never
    "open-ended" — treating it as open would let one session swallow every
    date, which is exactly the fabrication this scoping exists to prevent.
    """
    if session.start_date is None or session.end_date is None:
        return False
    return session.start_date <= as_of <= session.end_date


def _scope_desc(
    session_code: str | None, as_of: date | None, jurisdiction: str | None = None
) -> str:
    parts = []
    if session_code is not None:
        parts.append(f"session_code={session_code}")
    if as_of is not None:
        parts.append(f"as_of={as_of.isoformat()}")
    if jurisdiction is not None:
        parts.append(f"jurisdiction={jurisdiction}")
    return " ".join(parts)


async def _resolve_scoped_committee(
    db: AsyncSession,
    committee_id: str,
    session_code: str | None,
    as_of: date | None,
    jurisdiction: str | None,
) -> tuple[Committee, Session]:
    """Pick the committee row in force for the requested session/date.

    With neither selector supplied this is verbatim today's behaviour (newest
    `created_at` for the arkleg code, or the exact UUID row). With a selector,
    zero or more than one candidate means **no roster** — an explicit 404 that
    names the reason and the input, never the nearest or newest row.
    """
    # Blank / whitespace-only is "absent", matching `if session_code:` in
    # bills.py — an empty param must not silently switch on scoped mode.
    session_code = session_code.strip() if session_code else None
    session_code = session_code or None
    jurisdiction_given = jurisdiction is not None and jurisdiction.strip() != ""
    scoped = session_code is not None or as_of is not None
    # A jurisdiction the caller actually typed is honoured on its own, so it is
    # never silently discarded; the defaulted 'AR' only narrows a scoped lookup.
    juris = (
        resolve_jurisdiction(jurisdiction) if scoped or jurisdiction_given else None
    )
    # The UUID branch only checks a jurisdiction the caller typed, so its
    # messages must not claim one they never sent.
    scope = _scope_desc(session_code, as_of, juris if jurisdiction_given else None)
    # Every code branch below *does* apply the jurisdiction — the defaulted AR
    # included, and 'ALL' is what makes cross-state matching possible — so its
    # 404s name it. Otherwise a row filtered out by a default the caller never
    # saw comes back as "no session covers that date", which is simply false.
    filtered_scope = (
        _scope_desc(session_code, as_of, juris or "ALL")
        if scoped or jurisdiction_given
        else scope
    )

    try:
        cid: UUID | None = UUID(committee_id)
    except ValueError:
        cid = None

    # 1. UUID fully determines the row; a supplied scope only verifies it.
    #    Jurisdiction is not a selector here — same reasoning as bills.py
    #    `_resolve_bill` ("the UUID path needs no scope") — so it is only
    #    checked when the caller asked for it explicitly.
    if cid is not None:
        row = (
            await db.execute(
                select(Committee, Session)
                .join(Session, Session.id == Committee.session_id)
                .where(Committee.id == cid)
                .limit(1)
            )
        ).first()
        if row is None:
            raise HTTPException(
                status_code=404, detail=f"Committee {committee_id} not found"
            )
        committee, session = row
        if scoped or jurisdiction_given:
            juris_mismatch = (
                jurisdiction_given
                and juris is not None
                and session.jurisdiction != juris
            )
            if juris_mismatch:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Committee {committee_id} belongs to session "
                        f"{session.code} in jurisdiction {session.jurisdiction}, "
                        f"which is not in force for {scope}"
                    ),
                )
            if session_code is not None and session.code != session_code:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Committee {committee_id} belongs to session "
                        f"{session.code} and is not in force for {scope}"
                    ),
                )
            if as_of is not None and not _in_force(session, as_of):
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Committee {committee_id} belongs to session "
                        f"{session.code}, which is not in force for {scope}"
                    ),
                )
        return committee, session

    # 2. Unscoped arkleg code — the legacy newest-`created_at` row. The join to
    #    Session only supplies the provenance fields (and an explicit
    #    jurisdiction filter); the row it picks is unchanged.
    if not scoped:
        legacy_stmt = (
            select(Committee, Session)
            .join(Session, Session.id == Committee.session_id)
            .where(Committee.arkleg_committee_id == committee_id)
        )
        if jurisdiction_given and juris is not None:
            legacy_stmt = legacy_stmt.where(Session.jurisdiction == juris)
        row = (
            await db.execute(
                legacy_stmt.order_by(Committee.created_at.desc()).limit(1)
            )
        ).first()
        if row is None:
            # A jurisdiction filter that removed the row must say so; "not
            # found" would blame the code for a filter the caller applied.
            if jurisdiction_given and juris is not None:
                raise HTTPException(
                    status_code=404,
                    detail=(
                        f"Committee {committee_id} has no row in jurisdiction "
                        f"{juris}"
                    ),
                )
            raise HTTPException(
                status_code=404, detail=f"Committee {committee_id} not found"
            )
        return row[0], row[1]

    # 3. Scoped arkleg code. An unknown code is "not found" whatever the scope,
    #    so separate it from "known code, no row in force".
    exists = (
        await db.execute(
            select(Committee.id)
            .where(Committee.arkleg_committee_id == committee_id)
            .limit(1)
        )
    ).first()
    if exists is None:
        raise HTTPException(
            status_code=404, detail=f"Committee {committee_id} not found"
        )

    if session_code is not None:
        sess_stmt = select(Session).where(Session.code == session_code)
        if juris is not None:
            sess_stmt = sess_stmt.where(Session.jurisdiction == juris)
        sessions = (await db.execute(sess_stmt)).scalars().all()
        if not sessions:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"No session {session_code} in jurisdiction "
                    f"{juris or 'ALL'} — cannot serve a roster for {scope}"
                ),
            )
        if len(sessions) > 1:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Ambiguous session for {filtered_scope}: {len(sessions)} sessions "
                    f"match across jurisdictions; no roster served"
                ),
            )
        session = sessions[0]
        if as_of is not None and not _in_force(session, as_of):
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Conflicting scope {filtered_scope}: session {session.code} runs "
                    f"{session.start_date}..{session.end_date} and is not in "
                    f"force on that date"
                ),
            )
        committee = (
            await db.execute(
                select(Committee)
                .where(
                    Committee.arkleg_committee_id == committee_id,
                    Committee.session_id == session.id,
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if committee is None:
            raise HTTPException(
                status_code=404,
                detail=(
                    f"Committee {committee_id} is not in force for {filtered_scope}: "
                    f"no committee row in session {session.code}"
                ),
            )
        return committee, session

    # 4. as_of only — both bounds must be real and must bracket the date.
    cand_stmt = (
        select(Committee, Session)
        .join(Session, Session.id == Committee.session_id)
        .where(
            Committee.arkleg_committee_id == committee_id,
            Session.start_date.is_not(None),
            Session.end_date.is_not(None),
            Session.start_date <= as_of,
            Session.end_date >= as_of,
        )
    )
    if juris is not None:
        cand_stmt = cand_stmt.where(Session.jurisdiction == juris)
    candidates = (await db.execute(cand_stmt)).all()
    if not candidates:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Committee {committee_id} is not in force for {filtered_scope}: "
                f"no session with both date bounds covers that date"
            ),
        )
    if len(candidates) > 1:
        raise HTTPException(
            status_code=404,
            detail=(
                f"Ambiguous roster for {filtered_scope}: {len(candidates)} committee "
                f"rows are in force on that date; no roster served"
            ),
        )
    return candidates[0][0], candidates[0][1]


@router.get("/committees/{committee_id}/members", response_model=CommitteeMembersOut)
async def committee_members(
    committee_id: str,
    db: DbSession,
    session_code: Annotated[
        str | None,
        Query(
            description=(
                "Session code (e.g. 2023R) whose roster to serve. Omit for the "
                "most recently ingested roster for this committee."
            )
        ),
    ] = None,
    as_of: Annotated[
        date | None,
        Query(
            description=(
                "Serve the roster of the session in force on this date "
                "(YYYY-MM-DD). 404 when no session, or more than one, is in "
                "force."
            )
        ),
    ] = None,
    jurisdiction: Annotated[
        str | None,
        Query(
            description=(
                "Two-letter state code; 'ALL' spans every jurisdiction. "
                "Honoured whenever it is supplied. It also defaults to AR "
                "when session_code or as_of is supplied, so a scoped lookup "
                "never spans states by accident."
            )
        ),
    ] = None,
) -> CommitteeMembersOut:
    """Roster for a committee — its members with role + chamber, resolved to
    platform legislators. Accepts the committee UUID or its arkleg_committee_id.
    Membership is scraped from ArkLeg roster pages (canonical fact); members we
    can't resolve unambiguously are omitted, never guessed.

    Committee rows are per session. With `session_code` or `as_of` the row in
    force for that session/date is served; with neither, the most recently
    created row for the code is served, exactly as before. When nothing is
    unambiguously in force the answer is a 404 naming the reason, never the
    nearest roster.
    """
    committee, session = await _resolve_scoped_committee(
        db, committee_id, session_code, as_of, jurisdiction
    )

    family = committee_code(committee.name) if session.jurisdiction == "AR" else None
    seat_filter = CommitteeMember.committee_id == committee.id
    if family:
        committee = official_row(committee, await official_rows(db, [committee]))
        seat_filter = CommitteeMember.committee_id.in_(
            select(Committee.id).where(Committee.session_id == session.id, known_names(family))
        )

    rows = (
        await db.execute(
            select(CommitteeMember, Legislator)
            .join(Legislator, Legislator.id == CommitteeMember.legislator_id)
            .where(seat_filter)
        )
    ).all()

    if family:
        by_legislator = {}
        for cm, leg in sorted(rows, key=lambda row: _ROLE_RANK.get(row[0].role, 9)):
            by_legislator.setdefault(leg.id, (cm, leg))
        rows = by_legislator.values()
    members = [
        CommitteeMemberOut(
            legislator_id=leg.id,
            arkleg_member_id=leg.arkleg_member_id,
            full_name=leg.full_name,
            party=party_code(leg.party),
            chamber=cm.chamber or leg.chamber,
            district=leg.district,
            role=cm.role,
        )
        for cm, leg in rows
    ]
    members.sort(key=lambda m: (_ROLE_RANK.get(m.role, 9), m.full_name, m.legislator_id))

    return CommitteeMembersOut(
        committee_id=committee.id,
        committee_name=committee.name,
        session_id=session.id,
        session_code=session.code,
        members=members,
    )


class LegislatorCommitteeOut(BaseModel):
    committee_id: UUID
    name: str | None
    chamber: str | None
    # chair | co_chair | vice_chair | member
    role: str


class LegislatorCommitteesOut(BaseModel):
    legislator_id: UUID
    full_name: str | None
    committees: list[LegislatorCommitteeOut]


@router.get(
    "/legislators/{legislator_id}/committees",
    response_model=LegislatorCommitteesOut,
)
async def legislator_committees(
    legislator_id: str,
    db: DbSession,
) -> LegislatorCommitteesOut:
    """The committees a legislator serves on — the inverse of
    /committees/{id}/members. Powers the app's committee auto-personalization: a
    member tenant carrying this legislator id gets its home keyed to the member's
    real committee assignments, no manual follow setup. Accepts the legislator
    UUID or its arkleg_member_id. Membership is the scraped ArkLeg roster fact;
    unresolved rows are omitted, never guessed.
    """
    try:
        lid = UUID(legislator_id)
        stmt = select(Legislator).where(Legislator.id == lid)
    except ValueError:
        stmt = select(Legislator).where(
            Legislator.arkleg_member_id == legislator_id
        )
    legislator = (await db.execute(stmt.limit(1))).scalar_one_or_none()
    if legislator is None:
        raise HTTPException(
            status_code=404, detail=f"Legislator {legislator_id} not found"
        )

    rows = (
        await db.execute(
            select(CommitteeMember, Committee)
            .join(Committee, Committee.id == CommitteeMember.committee_id)
            .where(CommitteeMember.legislator_id == legislator.id)
        )
    ).all()

    official = await official_rows(db, (c for _, c in rows))
    rows = sorted(rows, key=lambda row: _ROLE_RANK.get(row[0].role, 9))
    seen: set[UUID] = set()
    committees: list[LegislatorCommitteeOut] = []
    for cm, c in rows:
        c = official_row(c, official)
        if c.id in seen:
            continue
        seen.add(c.id)
        committees.append(
            LegislatorCommitteeOut(
                committee_id=c.id, name=c.name, chamber=c.chamber, role=cm.role
            )
        )
    committees.sort(key=lambda x: (_ROLE_RANK.get(x.role, 9), x.name or ""))

    return LegislatorCommitteesOut(
        legislator_id=legislator.id,
        full_name=legislator.full_name,
        committees=committees,
    )


_SLUG_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_TRAILING_CHAMBER_RE = re.compile(r"\s*-\s*(house|senate|joint)\s*$", re.IGNORECASE)


def _committee_slug(name: str) -> str:
    return _SLUG_NON_ALNUM_RE.sub("-", name.replace("&", " and ").lower()).strip("-")


def _committee_subject_slug(name: str) -> str:
    stripped = _TRAILING_CHAMBER_RE.sub("", name.strip())
    stripped = re.sub(r"\bcommittee\b", " ", stripped, flags=re.IGNORECASE)
    return _committee_slug(stripped)


class CommitteeMeetingOut(BaseModel):
    id: UUID
    arkleg_meeting_id: str
    arkleg_hearing_slug: str | None = None
    meeting_date: datetime
    location: str | None = None
    description: str | None = None
    is_legislative: bool = True
    is_cancelled: bool = False
    agenda_pdf_url: str | None = None
    has_agenda: bool = False
    document_count: int = 0
    documents: list[HearingDocumentInfo] = Field(default_factory=list)


class CommitteeDetailOut(BaseModel):
    id: UUID
    name: str
    chamber: str | None = None
    arkleg_committee_id: str | None = None
    session_id: UUID
    session_code: str
    upcoming_meetings: list[CommitteeMeetingOut] = Field(default_factory=list)
    recent_meetings: list[CommitteeMeetingOut] = Field(default_factory=list)
    meetings: list[CommitteeMeetingOut] = Field(default_factory=list)


async def _resolve_committee_by_slug(
    db: AsyncSession,
    raw_slug: str,
    session_code: str | None,
    as_of: date | None,
    jurisdiction: str | None,
) -> tuple[Committee, Session] | None:
    """Resolve a committee by URL slug or name (e.g. 'public-health-welfare-and-labor')."""
    slug = _committee_slug(raw_slug)
    if not slug:
        return None
    subject_slug = _committee_subject_slug(raw_slug.replace("-", " "))
    session_code = (session_code or "").strip() or None
    juris = resolve_jurisdiction(jurisdiction)

    stmt = select(Committee, Session).join(Session, Session.id == Committee.session_id)
    if juris is not None:
        stmt = stmt.where(Session.jurisdiction == juris)
    if session_code is not None:
        stmt = stmt.where(Session.code == session_code)
    if as_of is not None:
        stmt = stmt.where(
            Session.start_date.is_not(None),
            Session.end_date.is_not(None),
            Session.start_date <= as_of,
            Session.end_date >= as_of,
        )
    rows = (
        await db.execute(
            stmt.order_by(
                Session.year.desc(),
                Session.start_date.desc().nulls_last(),
                Committee.created_at.desc(),
            )
        )
    ).all()

    exact: list[tuple[Committee, Session]] = []
    subject_matches: list[tuple[Committee, Session]] = []
    for c, s in rows:
        c_slug = _committee_slug(c.name)
        if c_slug == slug:
            exact.append((c, s))
        elif subject_slug and _committee_subject_slug(c.name) == subject_slug:
            subject_matches.append((c, s))
    if exact:
        return exact[0]
    if subject_matches:
        return subject_matches[0]

    # Fallback: match against committee_aliases normalized names.
    alias_stmt = (
        select(CommitteeAlias, Committee, Session)
        .join(Committee, Committee.id == CommitteeAlias.committee_id)
        .join(Session, Session.id == Committee.session_id)
    )
    if juris is not None:
        alias_stmt = alias_stmt.where(Session.jurisdiction == juris)
    if session_code is not None:
        alias_stmt = alias_stmt.where(Session.code == session_code)
    alias_rows = (
        await db.execute(
            alias_stmt.order_by(
                Session.year.desc(),
                Session.start_date.desc().nulls_last(),
                CommitteeAlias.last_seen.desc(),
            )
        )
    ).all()
    for al, c, s in alias_rows:
        slug_match = _committee_slug(al.normalized) == slug or (
            bool(subject_slug) and _committee_subject_slug(al.normalized) == subject_slug
        )
        if slug_match and (as_of is None or _in_force(s, as_of)):
            return c, s
    return None


@router.get("/committees/{committee_id}", response_model=CommitteeDetailOut)
async def get_committee_detail(
    committee_id: str,
    db: DbSession,
    session_code: Annotated[str | None, Query()] = None,
    as_of: Annotated[date | None, Query()] = None,
    jurisdiction: Annotated[str | None, Query()] = None,
    recent_days: Annotated[int, Query(ge=1, le=365)] = 90,
    upcoming_days: Annotated[int, Query(ge=1, le=365)] = 90,
    limit: Annotated[int, Query(ge=1, le=200)] = 50,
) -> CommitteeDetailOut:
    """Committee detail with upcoming and recent meetings plus meeting exhibits.

    Accepts a committee UUID, ArkLeg committee code, or committee slug
    (such as 'public-health-welfare-and-labor'). Every returned meeting
    includes its `documents` array and `document_count` batch-loaded in one query.
    """
    try:
        committee, session = await _resolve_scoped_committee(
            db, committee_id, session_code, as_of, jurisdiction
        )
    except HTTPException as exc:
        if exc.status_code != 404:
            raise
        try:
            UUID(committee_id)
            raise
        except ValueError:
            pass
        resolved = await _resolve_committee_by_slug(
            db, committee_id, session_code, as_of, jurisdiction
        )
        if resolved is None:
            raise
        committee, session = resolved

    scoped = bool((session_code or "").strip()) or as_of is not None
    family = committee_code(committee.name) if session.jurisdiction == "AR" else None
    if family:
        committee = official_row(committee, await official_rows(db, [committee]))

    # Gather sibling committee rows (same ArkLeg family / code) so meetings
    # filed under alias rows or recent sessions are included cleanly.
    committee_ids: set[UUID] = {committee.id}
    if family:
        fam_ids = (
            await db.execute(
                select(Committee.id).where(
                    Committee.session_id == session.id, known_names(family)
                )
            )
        ).scalars().all()
        committee_ids.update(fam_ids)
    if not scoped and committee.arkleg_committee_id:
        code_ids = (
            await db.execute(
                select(Committee.id)
                .join(Session, Session.id == Committee.session_id)
                .where(
                    Session.jurisdiction == session.jurisdiction,
                    Committee.arkleg_committee_id == committee.arkleg_committee_id,
                )
            )
        ).scalars().all()
        committee_ids.update(code_ids)

    now = datetime.now(UTC)
    lo = now - timedelta(days=recent_days)
    hi = min(now + timedelta(days=upcoming_days), now + timedelta(days=365))

    meeting_rows = (
        await db.execute(
            select(ScheduledMeeting)
            .where(
                ScheduledMeeting.committee_id.in_(committee_ids),
                ScheduledMeeting.meeting_date >= lo,
                ScheduledMeeting.meeting_date <= hi,
                real_meeting_clause(ScheduledMeeting),
            )
            .order_by(ScheduledMeeting.meeting_date.asc())
        )
    ).scalars().all()

    upcoming_raw = [m for m in meeting_rows if m.meeting_date >= now][:limit]
    recent_raw = list(reversed([m for m in meeting_rows if m.meeting_date < now]))[:limit]
    selected = [*upcoming_raw, *recent_raw]
    docs_by_meeting = await fetch_documents_by_meeting(db, [m.id for m in selected])

    def _to_out(m: ScheduledMeeting) -> CommitteeMeetingOut:
        docs = docs_by_meeting.get(m.id, [])
        return CommitteeMeetingOut(
            id=m.id,
            arkleg_meeting_id=m.arkleg_meeting_id,
            arkleg_hearing_slug=m.arkleg_hearing_slug,
            meeting_date=m.meeting_date,
            location=m.location,
            description=m.description,
            is_legislative=m.is_legislative,
            is_cancelled=m.is_cancelled,
            agenda_pdf_url=m.agenda_pdf_url,
            has_agenda=bool(m.agenda_pdf_url) or bool(m.agenda_text),
            document_count=len(docs),
            documents=docs,
        )

    upcoming_out = [_to_out(m) for m in upcoming_raw]
    recent_out = [_to_out(m) for m in recent_raw]
    return CommitteeDetailOut(
        id=committee.id,
        name=committee.name,
        chamber=committee.chamber,
        arkleg_committee_id=committee.arkleg_committee_id,
        session_id=session.id,
        session_code=session.code,
        upcoming_meetings=upcoming_out,
        recent_meetings=recent_out,
        meetings=[*upcoming_out, *recent_out],
    )
