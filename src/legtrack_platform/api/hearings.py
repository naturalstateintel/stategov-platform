"""Hearings API — committee meetings + their agendas.

A 'hearing' in our domain is a `scheduled_meetings` row, optionally
joined to its `committee_agendas` items (which themselves reference
bills). The web shell uses these to surface what bills are being heard
and when.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from fastapi.responses import RedirectResponse, Response
from pydantic import BaseModel, Field
from sqlalchemy import and_, case, func, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from .. import storage
from ..agenda_outline import outline
from ..arkleg_committees import known_names, official_row, official_rows
from ..committee_match import referral_matches
from ..committee_votes import CommitteeVoteActionInfo, committee_actions_for_hearing
from ..db import get_session
from ..editorial_overlays import EditorialView, Reader, has_active, load_active, merge_view
from ..meeting_filters import real_meeting_clause
from ..models import (
    Bill,
    BillAction,
    Committee,
    CommitteeAgenda,
    MeetingDocument,
    ScheduledMeeting,
    Session,
)
from ..visibility import bill_visible
from ._jurisdiction import resolve_jurisdiction

# Cap on bills surfaced as a committee's referred-bill load (NOT an agenda).
_BILL_LOAD_CAP = 50

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["hearings"])


class CommitteeInfo(BaseModel):
    id: UUID
    name: str
    chamber: str | None
    arkleg_committee_id: str | None


class AgendaBillInfo(EditorialView):
    agenda_item_id: UUID | None = None
    id: UUID
    bill_id: str
    title: str | None
    session_code: str
    # Agenda-item flags (B-07), set on a hearing's `bills` list: the bill
    # sits on the agenda PDF's deferred list, or moved back off it.
    is_deferred: bool = False
    pulled_from_deferred: bool = False


class CommitteeActionInfo(BaseModel):
    action_date: datetime
    chamber: str | None
    action_description: str | None


class AgendaItemInfo(EditorialView):
    id: UUID
    item_order: int
    bill_subtitle: str | None
    bill: AgendaBillInfo | None
    # Listed under the agenda PDF's DEFERRED BILLS heading: parked, not taken
    # up at this meeting.
    is_deferred: bool = False
    # Was on this meeting's deferred list, now back on the live agenda.
    pulled_from_deferred: bool = False
    # What the committee did to this bill ON the meeting date — the real
    # committee "outcome" (e.g. "Returned ... with the recommendation that it Do
    # Pass", "Re-referred"). Arkansas committees vote by voice (no per-member roll
    # call is published), so the action text IS the recorded outcome.
    committee_actions: list[CommitteeActionInfo] = Field(default_factory=list)


class HearingDocumentInfo(BaseModel):
    """A file posted for the meeting on ArkLeg's attachments modal or DOCS
    page (exhibit, agency letter, report, draft minutes). Distinct from the
    agenda PDF."""

    id: UUID
    label: str
    url: str
    file_type: str | None = None
    posted_at: datetime | None = None
    # True when text extraction succeeded — the per-document /text
    # endpoint has content for it.
    has_text: bool = False
    # True when the raw PDF is archived in OUR object storage — the /file
    # endpoint serves our copy (else it redirects to arkleg).
    archived: bool = False
    # Platform route that serves the archived copy or 307-redirects to ArkLeg.
    file_url: str | None = None


def hearing_document_info(doc: MeetingDocument) -> HearingDocumentInfo:
    """Serialize one MeetingDocument row to the canonical API exhibit shape."""
    return HearingDocumentInfo(
        id=doc.id,
        label=doc.label,
        url=doc.url,
        file_type=doc.file_type,
        posted_at=doc.created_at,
        has_text=doc.extract_status == "ok",
        archived=doc.object_key is not None,
        file_url=f"/api/hearings/{doc.meeting_id}/documents/{doc.id}/file",
    )


async def fetch_documents_by_meeting(
    db: AsyncSession, meeting_ids: list[UUID]
) -> dict[UUID, list[HearingDocumentInfo]]:
    """Batch-load MeetingDocument rows for a list of scheduled_meetings."""
    if not meeting_ids:
        return {}
    rows = (
        await db.execute(
            select(MeetingDocument)
            .where(MeetingDocument.meeting_id.in_(meeting_ids))
            .order_by(
                MeetingDocument.meeting_id,
                MeetingDocument.item_order,
                MeetingDocument.created_at,
            )
        )
    ).scalars().all()
    by_meeting: dict[UUID, list[HearingDocumentInfo]] = {}
    for d in rows:
        by_meeting.setdefault(d.meeting_id, []).append(hearing_document_info(d))
    return by_meeting


class HearingSummary(EditorialView):
    id: UUID
    arkleg_meeting_id: str
    arkleg_hearing_slug: str | None
    # Two-letter state ('AR' | 'MS') so the UI labels the hearing correctly
    # instead of assuming Arkansas.
    jurisdiction: str
    meeting_date: datetime
    committee: CommitteeInfo | None
    location: str | None
    description: str | None
    is_legislative: bool
    is_cancelled: bool
    # Bills on this meeting's agenda — surfaced inline so the /today
    # cards can render bill chips without an N+1 round-trip per meeting.
    bills: list[AgendaBillInfo] = Field(default_factory=list)
    # True when an agenda exists at all — a PDF was discovered or bills are
    # attached — even if no bills are on it (interim/study meetings). Lets the
    # UI say "agenda posted" instead of "not posted yet" for bill-less agendas.
    has_agenda: bool = False
    agenda_pdf_url: str | None = None
    document_count: int = 0
    documents: list[HearingDocumentInfo] = Field(default_factory=list)


class HearingBySlug(BaseModel):
    id: UUID
    arkleg_meeting_id: str
    arkleg_hearing_slug: str
    meeting_date: datetime
    committee_id: UUID | None


class HearingDetail(HearingSummary):
    agenda: list[AgendaItemInfo]
    # Full text extracted from the agenda PDF, when we have it. Surfaced so the
    # detail page can show what's on a bill-less agenda and so watchlists can
    # match on agenda content.
    agenda_text: str | None = None
    # agenda_text as an outline (agenda_outline.py): lettered items with their
    # numbered sub-items, the letterhead and roster apart as `preamble`, and
    # whatever follows "Adjournment" (an audit committee's list of audited
    # entities) apart as `appendix`, never inside the adjournment item.
    agenda_outline: dict | None = None
    # Bills CURRENTLY referred to this meeting's committee — NOT a posted agenda.
    # Used for MS meetings (which publish a schedule but no per-meeting docket):
    # derived from the latest "Referred To" action per bill. The UI must label
    # it "bills in this committee", never present it as the meeting's agenda.
    committee_bill_load: list[AgendaBillInfo] = Field(default_factory=list)
    committee_bill_load_total: int = 0
    # Committee motions and outcomes extracted from this hearing's transcript
    # (B-08, StateGov F-123), in recording order. Each cites its segments.
    committee_actions: list[CommitteeVoteActionInfo] = Field(default_factory=list)


class HearingList(BaseModel):
    total: int
    limit: int
    offset: int
    hearings: list[HearingSummary]


def _committee_info(c: Committee | None) -> CommitteeInfo | None:
    if c is None:
        return None
    return CommitteeInfo(
        id=c.id,
        name=c.name,
        chamber=c.chamber,
        arkleg_committee_id=c.arkleg_committee_id,
    )


def _hearing_chamber():
    # ArkLeg files joint sittings under a single host committee. Match the
    # posted chamber pair, without changing that committee's ordinary sittings.
    joint = ScheduledMeeting.description.regexp_match(
        r"\m(house\s*(and|&|/)\s*senate|senate\s*(and|&|/)\s*house)\M", flags="i"
    )
    return case(
        (and_(ScheduledMeeting.jurisdiction == "AR", joint | known_names()), "J"),
        else_=Committee.chamber,
    )


def _hearing_summary(
    m: ScheduledMeeting,
    c: Committee | None,
    chamber: str | None,
    bills: list[AgendaBillInfo] | None = None,
    documents: list[HearingDocumentInfo] | None = None,
) -> HearingSummary:
    info = _committee_info(c)
    if info:
        info.chamber = chamber
    docs = documents or []
    return HearingSummary(
        id=m.id,
        arkleg_meeting_id=m.arkleg_meeting_id,
        arkleg_hearing_slug=m.arkleg_hearing_slug,
        jurisdiction=m.jurisdiction,
        meeting_date=m.meeting_date,
        committee=info,
        location=m.location,
        description=m.description,
        is_legislative=m.is_legislative,
        is_cancelled=m.is_cancelled,
        bills=bills or [],
        has_agenda=bool(m.agenda_pdf_url) or bool(bills),
        agenda_pdf_url=m.agenda_pdf_url,
        document_count=len(docs),
        documents=docs,
    )


@router.get("/hearings", response_model=HearingList)
async def list_hearings(
    db: DbSession,
    desk: Reader,
    upcoming: bool = Query(
        True, description="Only meetings >= now (default true)"
    ),
    on_date: Annotated[
        date | None,
        Query(
            description=(
                "Exact calendar-date filter, AR-local (America/Chicago). "
                "Overrides `upcoming`. Used by the media module's link resolver "
                "to load same-date meetings for description/committee matching."
            )
        ),
    ] = None,
    chamber: str | None = Query(None, description="'H', 'S', or 'J'"),
    legislative: bool | None = Query(
        None,
        description="Filter by ArkLeg's 'Legislative Meeting' flag. "
        "None = all meetings; True = committee/floor only; False = non-legislative.",
    ),
    jurisdiction: str | None = Query(
        None,
        description=(
            "Two-letter state scope (default 'AR'; 'ALL' spans states). "
            "A date-ordered browse surface mixing states corrupts the "
            "'today' view, so the default is scoped."
        ),
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> HearingList:
    meeting_chamber = _hearing_chamber()
    base = select(ScheduledMeeting, Committee, meeting_chamber).outerjoin(
        Committee, ScheduledMeeting.committee_id == Committee.id
    )
    count_base = (
        select(func.count())
        .select_from(ScheduledMeeting)
        .outerjoin(Committee, ScheduledMeeting.committee_id == Committee.id)
    )

    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        base = base.where(ScheduledMeeting.jurisdiction == juris)
        count_base = count_base.where(ScheduledMeeting.jurisdiction == juris)

    if on_date is not None:
        # `meeting_date AT TIME ZONE 'America/Chicago'` — the same AR-local
        # calendar-date coercion the media backfill uses, so both sides agree
        # on which day a meeting belongs to.
        local_date = func.date(
            func.timezone("America/Chicago", ScheduledMeeting.meeting_date)
        )
        base = base.where(local_date == on_date)
        count_base = count_base.where(local_date == on_date)
    elif upcoming is True:
        # Sentinel guard: ArkLeg parks training/placeholder meetings >1yr out.
        horizon = func.now() + text("interval '1 year'")
        real_meeting = real_meeting_clause(ScheduledMeeting)
        base = base.where(
            ScheduledMeeting.meeting_date >= func.now(),
            ScheduledMeeting.meeting_date < horizon,
            real_meeting,
        )
        count_base = count_base.where(
            ScheduledMeeting.meeting_date >= func.now(),
            ScheduledMeeting.meeting_date < horizon,
            real_meeting,
        )
    elif upcoming is False:
        base = base.where(ScheduledMeeting.meeting_date < func.now())
        count_base = count_base.where(ScheduledMeeting.meeting_date < func.now())
    if chamber:
        base = base.where(meeting_chamber == chamber)
        count_base = count_base.where(meeting_chamber == chamber)
    if legislative is not None:
        base = base.where(ScheduledMeeting.is_legislative.is_(legislative))
        count_base = count_base.where(
            ScheduledMeeting.is_legislative.is_(legislative)
        )

    total, populated = (await db.execute(count_base.add_columns(has_active(desk)))).one()
    base = (
        base.order_by(
            ScheduledMeeting.meeting_date.asc()
            if upcoming
            else ScheduledMeeting.meeting_date.desc()
        )
        .limit(limit)
        .offset(offset)
    )
    rows = (await db.execute(base)).all()

    official = await official_rows(db, (c for _, c, _ in rows))

    # Batch-fetch every meeting's agenda bills in a single query, keyed by
    # (committee_id, calendar date). The agenda-to-meeting join is by
    # date-only because the ingester sometimes records different times on
    # CommitteeAgenda.meeting_date vs ScheduledMeeting.meeting_date for
    # the same event — exact-timestamp matching dropped most agendas.
    agenda_keys = [
        (m.committee_id, m.meeting_date.date())
        for m, _, _ in rows
        if m.committee_id is not None
    ]
    bills_by_key: dict[tuple[UUID, datetime.date], list[AgendaBillInfo]] = {}
    if agenda_keys:
        agenda_rows = (
            await db.execute(
                select(
                    CommitteeAgenda.committee_id,
                    func.date(CommitteeAgenda.meeting_date).label("agenda_date"),
                    Bill,
                    Session.code,
                    CommitteeAgenda.id,
                    CommitteeAgenda.is_deferred,
                    CommitteeAgenda.pulled_from_deferred,
                )
                .join(Bill, CommitteeAgenda.bill_id == Bill.id)
                .join(Session, Bill.session_id == Session.id)
                .where(bill_visible(Bill.id))
                .where(
                    tuple_(
                        CommitteeAgenda.committee_id,
                        func.date(CommitteeAgenda.meeting_date),
                    ).in_(agenda_keys)
                )
                .order_by(CommitteeAgenda.item_order)
            )
        ).all()
        for cid, mdate, bill, session_code, item_id, is_deferred, pulled in agenda_rows:
            bills_by_key.setdefault((cid, mdate), []).append(
                AgendaBillInfo(
                    agenda_item_id=item_id,
                    id=bill.id,
                    bill_id=bill.bill_id,
                    title=bill.title,
                    session_code=session_code,
                    is_deferred=is_deferred,
                    pulled_from_deferred=pulled,
                )
            )

    docs_by_meeting = await fetch_documents_by_meeting(db, [m.id for m, _, _ in rows])

    result = HearingList(
        total=total,
        limit=limit,
        offset=offset,
        hearings=[
            _hearing_summary(
                m,
                official_row(c, official),
                classified,
                bills=bills_by_key.get((m.committee_id, m.meeting_date.date()), []),
                documents=docs_by_meeting.get(m.id, []),
            )
            for m, c, classified in rows
        ],
    )

    if populated:
        result.hearings = await _merge_hearings(db, desk, result.hearings)
    return result


async def _merge_hearings(db, desk, hearings):
    ids = []
    for h in hearings:
        ids.append(h.id)
        for b in h.bills:
            ids.extend((b.id, b.agenda_item_id))
        if isinstance(h, HearingDetail):
            ids.extend(b.id for b in h.committee_bill_load)
            for item in h.agenda:
                ids.append(item.id)
                if item.bill:
                    ids.append(item.bill.id)
    active = await load_active(db, desk, ids)
    if not active:
        return hearings
    result = []
    for h in hearings:
        def records(kind, target, state=h.jurisdiction):
            return active.get((state, kind, target), [])

        def chip(b, meeting_id=h.id):
            rows = [r for r in records("bill", b.id)
                    if r["payload"].get("field") in (None, "caption")]
            rows.extend(records("agenda_item", b.agenda_item_id))
            return merge_view(b, rows, meeting_id=meeting_id)

        h = merge_view(h, records("meeting", h.id), caption="description")
        changes = {"bills": [chip(b) for b in h.bills]}
        if isinstance(h, HearingDetail):
            changes["committee_bill_load"] = [chip(b) for b in h.committee_bill_load]
            agenda = []
            for item in h.agenda:
                rows = list(records("agenda_item", item.id))
                if item.bill:
                    rows.extend(r for r in records("bill", item.bill.id) if "is_deferred" in r["payload"])
                item = merge_view(item, rows, caption="bill_subtitle", meeting_id=h.id)
                if item.bill:
                    item = item.model_copy(update={"bill": chip(item.bill)})
                agenda.append(item)
            changes["agenda"] = agenda
        result.append(h.model_copy(update=changes))
    return result


@router.get("/hearings/by-slug/{slug}", response_model=HearingBySlug)
async def get_hearing_by_slug(
    slug: str,
    db: DbSession,
    jurisdiction: str | None = Query(
        None, description="State scope (default 'AR'; 'ALL' spans states)"
    ),
) -> HearingBySlug:
    """Resolve a `(date, alias-resolved committee)` slug to its meeting row.

    Used by the media module during `/internal/hearings/ready` to fill
    `platform_scheduled_meeting_id`. Returns 404 on no match — the
    caller is expected to persist the slug regardless and leave the
    platform link null (visible-unlinked state, never silent gap).

    Slugs are NOT unique: the same committee can meet twice in a day
    (morning + afternoon sessions) and both rows carry the same slug.
    We pick the earliest meeting_time deterministically.

    Slugs are ArkLeg-derived today, so the media caller's omitted
    param (=> AR) is correct; MS meetings (deferred) carry NULL slugs.
    """
    stmt = (
        select(ScheduledMeeting, Committee)
        .outerjoin(Committee, Committee.id == ScheduledMeeting.committee_id)
        .where(ScheduledMeeting.arkleg_hearing_slug == slug)
        .order_by(ScheduledMeeting.meeting_date.asc())
        .limit(1)
    )
    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        stmt = stmt.where(ScheduledMeeting.jurisdiction == juris)
    result = (await db.execute(stmt)).one_or_none()
    if result is None:
        raise HTTPException(status_code=404, detail=f"slug {slug!r} not found")
    row, committee = result
    canonical = official_row(committee, await official_rows(db, [committee]))
    return HearingBySlug(
        id=row.id,
        arkleg_meeting_id=row.arkleg_meeting_id,
        arkleg_hearing_slug=row.arkleg_hearing_slug,
        meeting_date=row.meeting_date,
        committee_id=canonical.id if canonical else None,
    )


async def _committee_bill_load(
    db: AsyncSession, meeting: ScheduledMeeting
) -> tuple[list[AgendaBillInfo], int]:
    """Bills CURRENTLY referred to a meeting's committee — NOT a posted agenda.

    State-agnostic fallback for any meeting that lacks a resolved committee (and
    therefore a real per-meeting docket). Today that's Mississippi — it publishes
    a committee schedule but no docket — while Arkansas meetings carry
    committee_id + real `committee_agendas`/agenda PDFs and so skip this entirely
    (they show their actual agenda). The signal is the set of bills whose latest
    'Referred To' action names this committee, scoped to the meeting's own
    jurisdiction + most-recent session. Returns empty for committees with no
    referred bills (e.g. interim select committees) — hide-not-fake. The UI must
    label this "bills in this committee", never present it as the agenda.
    """
    if meeting.committee_id is not None:
        return ([], 0)
    committee_name = (meeting.description or "").split(" — ")[0].strip()
    if not committee_name:
        return ([], 0)
    sess = (
        await db.execute(
            select(Session.id, Session.code)
            .where(Session.jurisdiction == meeting.jurisdiction)
            .order_by(Session.year.desc())
            .limit(1)
        )
    ).first()
    if sess is None:
        return ([], 0)
    # DISTINCT ON (bill_id) ORDER BY date/sequence desc → each bill's LATEST
    # referral = its current committee (re-referral from X to Y lands it in Y).
    rows = (
        await db.execute(
            select(
                Bill.id, Bill.bill_id, Bill.title, BillAction.action_description
            )
            .select_from(BillAction)
            .join(Bill, BillAction.bill_id == Bill.id)
            .where(
                Bill.session_id == sess.id,
                BillAction.action_description.ilike("Referred To %"),
                bill_visible(Bill.id),
            )
            .distinct(BillAction.bill_id)
            .order_by(
                BillAction.bill_id,
                BillAction.action_date.desc(),
                BillAction.sequence.desc(),
            )
        )
    ).all()
    matched = [
        AgendaBillInfo(id=bid, bill_id=measure, title=title, session_code=sess.code)
        for bid, measure, title, desc in rows
        if referral_matches(committee_name, desc)
    ]
    matched.sort(key=lambda b: b.bill_id)
    return (matched[:_BILL_LOAD_CAP], len(matched))


@router.get("/hearings/{hearing_id}", response_model=HearingDetail)
async def get_hearing(
    hearing_id: str,
    db: DbSession,
    desk: Reader,
) -> HearingDetail:
    # Accept either UUID or ArkLeg meeting_id (numeric string).
    # NOTE: the natural-key path needs a jurisdiction scope before MS
    # hearings land (pre-Jan 2027) — meeting ids are only unique per state.
    try:
        hid = UUID(hearing_id)
        meeting_filter = ScheduledMeeting.id == hid
    except ValueError:
        meeting_filter = ScheduledMeeting.arkleg_meeting_id == hearing_id

    row = (
        await db.execute(
            select(ScheduledMeeting, Committee, _hearing_chamber(), has_active(desk))
            .outerjoin(Committee, ScheduledMeeting.committee_id == Committee.id)
            .where(meeting_filter)
            .limit(1)
        )
    ).first()
    if row is None:
        raise HTTPException(status_code=404, detail=f"Hearing {hearing_id} not found")
    meeting, committee, chamber, populated = row
    official = await official_rows(db, [committee])

    # Agenda items are joined by (committee_id, calendar date) — same join
    # key as `list_hearings`. See the comment there for why date-only:
    # CommitteeAgenda.meeting_date occasionally drifts from
    # ScheduledMeeting.meeting_date for the same event, and exact-timestamp
    # matching dropped most agendas historically.
    agenda_rows: list[tuple[CommitteeAgenda, Bill | None, str | None]] = []
    if meeting.committee_id is not None:
        agenda_rows = (
            await db.execute(
                select(CommitteeAgenda, Bill, Session.code)
                .outerjoin(Bill, CommitteeAgenda.bill_id == Bill.id)
                .outerjoin(Session, Bill.session_id == Session.id)
                .where(
                    and_(
                        CommitteeAgenda.committee_id == meeting.committee_id,
                        func.date(CommitteeAgenda.meeting_date)
                        == func.date(meeting.meeting_date),
                    ),
                    or_(CommitteeAgenda.bill_id.is_(None), bill_visible(CommitteeAgenda.bill_id)),
                )
                .order_by(CommitteeAgenda.item_order)
            )
        ).all()

    # Committee action outcomes: what the committee did to each agenda bill ON
    # the meeting date (calendar-date match, same as the agenda join). When the
    # committee has a chamber, restrict to that chamber so a same-day floor action
    # on the bill doesn't leak in.
    agenda_bill_ids = [bill.id for _item, bill, _sc in agenda_rows if bill is not None]
    actions_by_bill: dict[UUID, list[CommitteeActionInfo]] = {}
    if agenda_bill_ids:
        action_conds = [
            BillAction.bill_id.in_(agenda_bill_ids),
            func.date(BillAction.action_date) == func.date(meeting.meeting_date),
        ]
        if chamber in ("H", "S"):
            action_conds.append(BillAction.chamber == chamber)
        action_rows = (
            await db.execute(
                select(BillAction).where(*action_conds).order_by(BillAction.sequence)
            )
        ).scalars().all()
        for a in action_rows:
            actions_by_bill.setdefault(a.bill_id, []).append(
                CommitteeActionInfo(
                    action_date=a.action_date,
                    chamber=a.chamber,
                    action_description=a.action_description,
                )
            )

    doc_rows = (
        await db.execute(
            select(MeetingDocument)
            .where(MeetingDocument.meeting_id == meeting.id)
            .order_by(MeetingDocument.item_order, MeetingDocument.created_at)
        )
    ).scalars().all()
    documents = [hearing_document_info(d) for d in doc_rows]

    # has_agenda on the detail counts the PDF, any agenda row (incl. bill-less
    # interim items), or stored agenda text — broader than the summary's
    # url/bills proxy, since here we've already loaded the agenda rows.
    summary = _hearing_summary(
        meeting, official_row(committee, official), chamber, documents=documents
    ).model_dump()
    summary["has_agenda"] = (
        bool(meeting.agenda_pdf_url)
        or len(agenda_rows) > 0
        or bool(meeting.agenda_text)
    )

    # Bills currently referred to this committee (NOT the agenda) — fires for any
    # meeting without a resolved committee/docket (today: MS; AR shows its real
    # agenda instead).
    committee_load, committee_load_total = await _committee_bill_load(db, meeting)

    committee_votes = await committee_actions_for_hearing(db, meeting.id)

    detail = HearingDetail(
        **summary,
        committee_actions=committee_votes,
        agenda_text=meeting.agenda_text,
        agenda_outline=outline(meeting.agenda_text),
        committee_bill_load=committee_load,
        committee_bill_load_total=committee_load_total,
        agenda=[
            AgendaItemInfo(
                id=item.id,
                item_order=item.item_order,
                bill_subtitle=item.bill_subtitle,
                bill=(
                    AgendaBillInfo(
                        agenda_item_id=item.id,
                        id=bill.id,
                        bill_id=bill.bill_id,
                        title=bill.title,
                        session_code=session_code,
                        is_deferred=item.is_deferred,
                        pulled_from_deferred=item.pulled_from_deferred,
                    )
                    if bill is not None and session_code is not None
                    else None
                ),
                is_deferred=item.is_deferred,
                pulled_from_deferred=item.pulled_from_deferred,
                committee_actions=(
                    actions_by_bill.get(bill.id, []) if bill is not None else []
                ),
            )
            for item, bill, session_code in agenda_rows
        ],
    )

    return (await _merge_hearings(db, desk, [detail]))[0] if populated else detail


class HearingDocumentText(BaseModel):
    id: UUID
    label: str
    url: str
    file_type: str | None
    # 'pending' | 'ok' | 'empty' | 'error' | 'skipped'. Non-ok statuses
    # still return 200 with empty text — "tried and failed" is a fact,
    # not an absence (hide-not-fake).
    extract_status: str
    char_count: int
    text_content: str
    extracted_at: datetime | None


@router.get(
    "/hearings/{hearing_id}/documents/{document_id}",
    response_model=HearingDocumentText,
)
async def get_hearing_document_text(
    hearing_id: str,
    document_id: UUID,
    db: DbSession,
) -> HearingDocumentText:
    """Full extracted text of one meeting document. Split out from the
    hearing detail response, which stays light — Joint Budget meetings
    carry dozens of multi-KB-text exhibits."""
    # Same dual-key resolution as get_hearing (UUID or ArkLeg meeting id).
    try:
        hid = UUID(hearing_id)
        meeting_filter = ScheduledMeeting.id == hid
    except ValueError:
        meeting_filter = ScheduledMeeting.arkleg_meeting_id == hearing_id

    doc = (
        await db.execute(
            select(MeetingDocument)
            .join(
                ScheduledMeeting,
                ScheduledMeeting.id == MeetingDocument.meeting_id,
            )
            .where(meeting_filter, MeetingDocument.id == document_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise HTTPException(
            status_code=404,
            detail=f"Document {document_id} not found for hearing {hearing_id}",
        )
    return HearingDocumentText(
        id=doc.id,
        label=doc.label,
        url=doc.url,
        file_type=doc.file_type,
        extract_status=doc.extract_status,
        char_count=doc.char_count,
        text_content=doc.text_content,
        extracted_at=doc.extracted_at,
    )


def _safe_pdf_filename(label: str) -> str:
    import re as _re

    stem = _re.sub(r"[^A-Za-z0-9 ._-]", "", label).strip().replace(" ", "-")[:80]
    return f"{stem or 'document'}.pdf"


@router.get("/hearings/{hearing_id}/documents/{document_id}/file")
async def get_hearing_document_file(
    hearing_id: str,
    document_id: UUID,
    db: DbSession,
) -> Response:
    """Serve the ARCHIVED copy of a meeting document from our object storage
    (in-app reading + resilience when arkleg removes the file). Falls back to
    a redirect to the arkleg source when no archive exists — never a dead
    link. The arkleg url stays the citation; this is the reading copy."""
    try:
        hid = UUID(hearing_id)
        meeting_filter = ScheduledMeeting.id == hid
    except ValueError:
        meeting_filter = ScheduledMeeting.arkleg_meeting_id == hearing_id

    doc = (
        await db.execute(
            select(MeetingDocument)
            .join(
                ScheduledMeeting,
                ScheduledMeeting.id == MeetingDocument.meeting_id,
            )
            .where(meeting_filter, MeetingDocument.id == document_id)
            .limit(1)
        )
    ).scalar_one_or_none()
    if doc is None:
        raise HTTPException(
            status_code=404,
            detail=f"Document {document_id} not found for hearing {hearing_id}",
        )
    if doc.object_key:
        data = await storage.get_bytes(doc.object_key)
        if data is not None:
            return Response(
                content=data,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": (
                        f'inline; filename="{_safe_pdf_filename(doc.label)}"'
                    ),
                    "Cache-Control": "public, max-age=3600",
                },
            )
    return RedirectResponse(doc.url, status_code=307)


@router.get("/hearings/{hearing_id}/agenda-file")
async def get_hearing_agenda_file(
    hearing_id: str,
    db: DbSession,
) -> Response:
    """Serve the ARCHIVED agenda PDF from our object storage; redirect to the
    arkleg source when we only hold the url; 404 when the meeting has no
    agenda PDF at all."""
    try:
        hid = UUID(hearing_id)
        meeting_filter = ScheduledMeeting.id == hid
    except ValueError:
        meeting_filter = ScheduledMeeting.arkleg_meeting_id == hearing_id

    meeting = (
        await db.execute(
            select(ScheduledMeeting).where(meeting_filter).limit(1)
        )
    ).scalar_one_or_none()
    if meeting is None:
        raise HTTPException(
            status_code=404, detail=f"Hearing {hearing_id} not found"
        )
    if meeting.agenda_pdf_object_key:
        data = await storage.get_bytes(meeting.agenda_pdf_object_key)
        if data is not None:
            return Response(
                content=data,
                media_type="application/pdf",
                headers={
                    "Content-Disposition": 'inline; filename="agenda.pdf"',
                    "Cache-Control": "public, max-age=3600",
                },
            )
    if meeting.agenda_pdf_url:
        return RedirectResponse(meeting.agenda_pdf_url, status_code=307)
    raise HTTPException(
        status_code=404, detail=f"Hearing {hearing_id} has no agenda PDF"
    )
