"""Bills API — list with filters + single-bill detail with relations."""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable
from datetime import date, datetime
from typing import Annotated, Any, Literal, get_args
from urllib.parse import quote
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query, Request, Response
from pydantic import BaseModel, Field, computed_field, model_validator
from sqlalchemy import func, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..acalink.client import ArkansasCodeCorpus
from ..acalink.resolve import build_code_context
from ..acts_register import ActRecord, acts_for_bills
from ..ai.bill_summary import summary_for_bill
from ..amendment_triage import AmendmentTriage, classify_amendment_text
from ..arkleg_links import amendment_designation
from ..bill_outcome import DISPOSITIONS, outcome_of
from ..bill_sponsor_view import filer_entry
from ..citation_index import matching_bill_ids
from ..code_citations import CodeLocation, parse_code_citations, parse_code_query
from ..committee_votes import CommitteeVoteActionInfo, committee_actions_for_bill
from ..db import get_session
from ..editorial_overlays import (
    EditorialView,
    Provenance,
    Reader,
    has_active,
    load_active,
    merge_view,
)
from ..models import (
    Amendment,
    AmendmentText,
    Bill,
    BillAction,
    BillCodeCitation,
    BillFiscalImpact,
    BillSponsor,
    BillVersion,
    BillVersionText,
    Legislator,
    LegislatorVote,
    RollCallVote,
    Session,
)
from ..party import party_code
from ..review_text import amendment_lines
from ..stakeholders import DEFAULT_LIMIT, Stakeholder, bill_witnesses, match_stakeholders
from ..subjects import SUBJECT_CATALOG, classify_bill_subjects, parse_subject_list
from ..thresholds import VoteThresholds, committee_threshold, compute_vote_thresholds
from ..visibility import action_visible, bill_visible
from ..workers.amendment_text_ingester import normalize_chamber, resolve_amendment_pdf_url
from ..workers.text_diff import diff_texts
from ..workers.version_identity import (
    stable_link,
    trusted_version_text_sql,
    version_identity_verified,
)
from ._jurisdiction import resolve_jurisdiction

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["bills"])

# One process-wide corpus so fetched + parsed Arkansas Code titles are cached
# across requests (the cic-code-ar title HTML/RTF files are 8-14 MB each).
_aca_corpus: ArkansasCodeCorpus | None = None


def _get_aca_corpus() -> ArkansasCodeCorpus:
    global _aca_corpus
    if _aca_corpus is None:
        _aca_corpus = ArkansasCodeCorpus()
    return _aca_corpus


_ARKLEG_BASE = "https://www.arkleg.state.ar.us"


def _arkleg_bill_pdf_url(bill_id: str, session_code: str) -> str | None:
    if not bill_id or not session_code:
        return None
    path = f"/Bills/{session_code}/Public/{bill_id}.pdf"
    return f"{_ARKLEG_BASE}/Home/FTPDocument?path={quote(path, safe='')}"


class SessionInfo(BaseModel):
    code: str
    year: int
    name: str


class SponsorInfo(BaseModel):
    arkleg_member_id: str
    full_name: str
    party: str | None
    chamber: str | None
    district: str | None
    sponsor_type: str
    # "primary" or "cosponsor", the same as sponsor_type.
    role: str = "primary"
    # True for the synthetic entry of a bill filed by a committee (no member
    # sponsor rows): full_name is bills.filed_by and arkleg_member_id is "".
    is_committee: bool = False


class ActionInfo(BaseModel):
    editorial_overlay: Provenance | None = None
    action_date: datetime
    chamber: str | None
    action_code: str | None
    action_description: str | None


class AmendmentInfo(BaseModel):
    amendment_number: str
    chamber: str | None
    filed_date: date | None
    # ArkLeg's own name for it, chamber letter plus number ("S1", "H2").
    # One bill can have both an H1 and an S1, so the number alone is ambiguous.
    designation: str | None = None
    # One of: filed | recommended | adopted | rejected | withdrawn. Derived
    # from the bill's action history in the ingester; see
    # _refresh_amendment_status. `recommended` means a committee reported the
    # bill "do pass as amended"; the chamber has not adopted it yet.
    status: str
    pdf_url: str | None
    # True when extracted, non-empty text is stored in `amendment_texts`.
    has_text: bool = False
    # Deterministic cosmetic / technical / substantive read of that text;
    # null when has_text is false. See amendment_triage.
    triage: AmendmentTriage | None = None


class BillVersionInfo(BaseModel):
    # The published version stage (LegiScan text `type`): Draft / Introduced /
    # Engrossed / Enrolled / Chaptered, etc.
    version_label: str
    # Official ArkLeg PDF for this version (LegiScan `state_link`); never an
    # internal/infra URL.
    pdf_url: str | None
    filed_date: date | None
    # LegiScan doc_id — the stable handle a client passes to the /text and
    # /diff endpoints. Null for any future non-LegiScan source.
    doc_id: int | None = None
    # True when the full text has been extracted and is embeddable / diffable.
    has_text: bool = False


class FiscalImpactInfo(BaseModel):
    id: UUID
    title: str
    agency: str | None
    posted_at: date | None
    cost_summary: str | None
    pdf_url: str


async def _fiscal_impacts(
    db: AsyncSession, bill_ids: list[UUID]
) -> dict[UUID, list[FiscalImpactInfo]]:
    impacts: dict[UUID, list[FiscalImpactInfo]] = defaultdict(list)
    if bill_ids:
        rows = await db.execute(
            select(
                BillFiscalImpact.bill_id, BillFiscalImpact.id, BillFiscalImpact.title,
                BillFiscalImpact.agency, BillFiscalImpact.posted_at,
                BillFiscalImpact.cost_summary, BillFiscalImpact.pdf_url,
            ).where(BillFiscalImpact.bill_id.in_(bill_ids)).order_by(
                BillFiscalImpact.posted_at.desc().nullslast(),
                BillFiscalImpact.created_at.desc(), BillFiscalImpact.id,
            )
        )
        for row in rows:
            impacts[row.bill_id].append(FiscalImpactInfo.model_validate(row, from_attributes=True))
    return impacts


class BillSummary(EditorialView):
    fiscal_impacts: list[FiscalImpactInfo] = Field(default_factory=list)
    id: UUID
    bill_id: str
    chamber: str
    bill_type: str
    bill_number: int
    title: str | None
    plain_caption: str | None = None
    subjects: list[str]
    introduced_date: date | None
    last_action_date: datetime | None
    status: str | None
    disposition: str
    # The Act the bill became and the day the Governor approved it: from the
    # official Acts register when it was reconciled there, else from the
    # bill's own "is now Act N" action (no date). Null for a bill that is not
    # an Act.
    act_number: int | None = None
    act_approved_date: date | None = None
    session_code: str
    pdf_url: str | None
    # ArkLeg's FTPDocument PDF of the bill as it stands (AR only), the same for
    # every reader, signed in or not, whatever their role or organization.
    official_pdf_url: str | None = None
    # Revision activity for the index register (how amended/iterated a bill
    # is). Defaults keep older constructors valid.
    amendment_count: int = 0
    version_count: int = 0
    # Sponsor summary for index cards: the (alphabetically first) primary
    # sponsor's FULL name — several members share surnames — plus the total
    # sponsor-row count. Committee-filed bills (no individual sponsors on the
    # record) keep sponsor_count 0 and show the filer as primary_sponsor.
    sponsor_count: int = 0
    primary_sponsor: str | None = None
    # The committee that filed the bill, verbatim from the official sponsor
    # record ("House Management", "Joint Budget Committee"), for bills with
    # no individual sponsors. Resolve via /api/committees/resolve-alias.
    filed_by: str | None = None

    @computed_field  # type: ignore[prop-decorator]
    @property
    def outcome(self) -> str:
        """open | law | dead, from `disposition` (bill_outcome). A withdrawn
        bill is dead. Readers sort on this instead of mapping reasons."""
        return outcome_of(self.disposition)


class BillCodeCitationInfo(BaseModel):
    title: str
    chapter: str
    section: str
    citation: str
    action_verb: str


class BillDetail(BillSummary):
    impacted_stakeholders: list[Stakeholder] = Field(default_factory=list)
    code_citations: list[BillCodeCitationInfo | str] = Field(default_factory=list)
    subtitle: str | None
    session: SessionInfo
    sponsors: list[SponsorInfo]
    actions: list[ActionInfo]
    amendments: list[AmendmentInfo]
    versions: list[BillVersionInfo]
    # Committee motions and outcomes extracted from hearing transcripts (B-08,
    # StateGov F-123). Each cites the transcript segments it came from.
    committee_actions: list[CommitteeVoteActionInfo] = Field(default_factory=list)
    # Arkansas votes needed to pass (thresholds.py). Null outside Arkansas.
    vote_thresholds: VoteThresholds | None = None


class BillList(BaseModel):
    total: int
    limit: int
    offset: int
    bills: list[BillSummary]


def _bill_summary(
    bill: Bill,
    session_code: str,
    jurisdiction: str = "AR",
    amendment_count: int = 0,
    version_count: int = 0,
    sponsor_count: int = 0,
    primary_sponsor: str | None = None,
    fiscal_impacts: list[FiscalImpactInfo] | None = None,
    act: ActRecord | None = None,
) -> BillSummary:
    # ArkLeg FTPDocument URLs only exist for AR bills. Non-AR bills get
    # pdf_url=None here — their official links come from LegiScan
    # state_link via the versions list instead.
    return BillSummary(
        id=bill.id,
        bill_id=bill.bill_id,
        chamber=bill.chamber,
        bill_type=bill.bill_type,
        bill_number=bill.bill_number,
        title=bill.title,
        plain_caption=bill.plain_caption,
        subjects=bill.subjects,
        introduced_date=bill.introduced_date,
        last_action_date=bill.last_action_date,
        status=bill.status,
        disposition=bill.disposition,
        act_number=act.act_number if act else None,
        act_approved_date=act.approved_date if act else None,
        session_code=session_code,
        amendment_count=amendment_count,
        version_count=version_count,
        sponsor_count=sponsor_count,
        # A bill with no sponsor rows shows its filer (committee-filed bills).
        primary_sponsor=primary_sponsor
        or (None if sponsor_count else (bill.filed_by or "").strip() or None),
        filed_by=bill.filed_by,
        fiscal_impacts=fiscal_impacts or [],
        pdf_url=(
            _arkleg_bill_pdf_url(bill.bill_id, session_code)
            if jurisdiction == "AR"
            else None
        ),
        official_pdf_url=(
            _arkleg_bill_pdf_url(bill.bill_id, session_code)
            if jurisdiction == "AR"
            else None
        ),
    )


def _filer_sponsors(filed_by: str | None) -> list[SponsorInfo]:
    """One synthetic primary sponsor for a bill with only a filer, else none."""
    if not filed_by or not filed_by.strip():
        return []
    e = filer_entry(filed_by)
    return [
        SponsorInfo(
            arkleg_member_id="",
            full_name=e["full_name"],
            party=None,
            chamber=None,
            district=None,
            sponsor_type="primary",
            role="primary",
            is_committee=e["is_committee"],
        )
    ]


class SubjectInfo(BaseModel):
    slug: str
    label: str


@router.get("/bills/subjects", response_model=list[SubjectInfo])
def list_bill_subjects() -> list[SubjectInfo]:
    return [SubjectInfo(slug=slug, label=label) for slug, label in SUBJECT_CATALOG.items()]


class HiddenBillsOut(BaseModel):
    # '<session>:<bill>' ("2027R:SB1") for every bill an operator hid.
    refs: list[str]


@router.get("/bills/hidden", response_model=HiddenBillsOut)
async def list_hidden_bills(db: DbSession, response: Response) -> HiddenBillsOut:
    """Bills an operator hid (`hide_bill`), by reference.

    Every platform list already leaves them out. This is for clients that keep
    their own copy of a list (the published app data, a watch list's saved
    copy) so they drop the same bills. Short cache: a restore shows up fast."""
    from ..visibility import all_hidden_refs

    response.headers["Cache-Control"] = "public, max-age=60"
    return HiddenBillsOut(refs=await all_hidden_refs(db))


@router.get("/bills", response_model=BillList)
async def list_bills(
    db: DbSession,
    desk: Reader,
    session_code: str | None = Query(
        None, description="ArkLeg session code, e.g. '2025R'"
    ),
    jurisdiction: str | None = Query(
        None,
        description=(
            "Two-letter state scope, e.g. 'AR' or 'MS' (case-insensitive). "
            "Omit for 'AR' (safe default); pass 'ALL' to span every "
            "jurisdiction."
        ),
    ),
    chamber: str | None = Query(None, description="'H' or 'S'"),
    q: str | None = Query(None, description="Substring match on title"),
    code: str | None = Query(None, description="Arkansas Code section or chapter, e.g. 26-51-201 or Title 26, Chapter 51"),
    sponsor: str | None = Query(
        None,
        description="Substring match on sponsor full_name (any sponsor role)",
    ),
    subject: Annotated[list[str] | None, Query(
        description="Match any supplied subject slug or label. Repeat or comma-separate values."
    )] = None,
    disposition: str | None = Query(
        None,
        description=(
            "Filter by outcome bucket: pending | enacted | vetoed | "
            "died_in_committee | died_at_sine_die | withdrawn. Comma-separate "
            "for multiple buckets."
        ),
    ),
    introduced_after: Annotated[date | None, Query(description="Bills introduced on/after this date (inclusive)")] = None,
    introduced_before: Annotated[date | None, Query(description="Bills introduced on/before this date (inclusive)")] = None,
    last_action_after: Annotated[date | None, Query(description="Bills with a last action on/after this date (inclusive)")] = None,
    last_action_before: Annotated[date | None, Query(description="Bills with a last action on/before this date (inclusive)")] = None,
    sort: str | None = Query(
        None,
        description=(
            "'last_action' (default: newest activity first) or 'bill_id' "
            "(chamber/type/number order)"
        ),
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> BillList:
    if sort not in (None, "last_action", "bill_id"):
        raise HTTPException(
            status_code=422, detail="sort must be 'last_action' or 'bill_id'"
        )
    dispositions = (
        [v.strip() for v in disposition.split(",") if v.strip()]
        if disposition
        else []
    )
    unknown = [v for v in dispositions if v not in DISPOSITIONS]
    if unknown:
        raise HTTPException(
            status_code=422,
            detail=f"unknown disposition value(s): {', '.join(unknown)}",
        )
    # Aggregated once per page query — not per-row subqueries.
    amd_counts = (
        select(Amendment.bill_id, func.count().label("amendment_count"))
        .group_by(Amendment.bill_id)
        .subquery()
    )
    ver_counts = (
        select(BillVersion.bill_id, func.count().label("version_count"))
        .group_by(BillVersion.bill_id)
        .subquery()
    )
    spon_counts = (
        select(BillSponsor.bill_id, func.count().label("sponsor_count"))
        .group_by(BillSponsor.bill_id)
        .subquery()
    )
    # The lead sponsor is the primary from the bill's own chamber: ArkLeg
    # marks a House bill's Senate carrier "primary" too. Alphabetically first
    # among those (or among all primaries when none sits in the bill's
    # chamber) keeps the pick deterministic.
    primary_names = (
        select(
            BillSponsor.bill_id,
            func.min(Legislator.full_name).label("primary_sponsor"),
        )
        .join(Legislator, BillSponsor.legislator_id == Legislator.id)
        .where(BillSponsor.sponsor_type == "primary")
        .group_by(BillSponsor.bill_id)
        .subquery()
    )
    own_chamber_primary = (
        select(
            BillSponsor.bill_id,
            func.min(Legislator.full_name).label("primary_sponsor"),
        )
        .join(Legislator, BillSponsor.legislator_id == Legislator.id)
        .join(Bill, BillSponsor.bill_id == Bill.id)
        .where(BillSponsor.sponsor_type == "primary")
        .where(Legislator.chamber == Bill.chamber)
        .group_by(BillSponsor.bill_id)
        .subquery()
    )
    base = (
        select(
            Bill,
            Session.code,
            Session.jurisdiction,
            func.coalesce(amd_counts.c.amendment_count, 0),
            func.coalesce(ver_counts.c.version_count, 0),
            func.coalesce(spon_counts.c.sponsor_count, 0),
            func.coalesce(
                own_chamber_primary.c.primary_sponsor,
                primary_names.c.primary_sponsor,
            ),
        )
        .join(Session, Bill.session_id == Session.id)
        .outerjoin(amd_counts, amd_counts.c.bill_id == Bill.id)
        .outerjoin(ver_counts, ver_counts.c.bill_id == Bill.id)
        .outerjoin(spon_counts, spon_counts.c.bill_id == Bill.id)
        .outerjoin(primary_names, primary_names.c.bill_id == Bill.id)
        .outerjoin(
            own_chamber_primary, own_chamber_primary.c.bill_id == Bill.id
        )
    )
    count_base = (
        select(func.count())
        .select_from(Bill)
        .join(Session, Bill.session_id == Session.id)
    )
    # hide_bill overlays (test bills like "TEST BILL FOR ENGROSSING") keep the
    # row and its audit trail but drop it from every public listing.
    base = base.where(bill_visible(Bill.id))
    count_base = count_base.where(bill_visible(Bill.id))

    if session_code:
        base = base.where(Session.code == session_code)
        count_base = count_base.where(Session.code == session_code)
    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        base = base.where(Session.jurisdiction == juris)
        count_base = count_base.where(Session.jurisdiction == juris)
    if chamber:
        base = base.where(Bill.chamber == chamber)
        count_base = count_base.where(Bill.chamber == chamber)
    if q:
        like = f"%{q}%"
        base = base.where(Bill.title.ilike(like))
        count_base = count_base.where(Bill.title.ilike(like))
    if code is not None:
        location = parse_code_query(code)
        if location is None:
            raise HTTPException(status_code=422, detail="Expected an Arkansas Code section or chapter")
        match = Bill.id.in_(matching_bill_ids(location))
        base = base.where(match)
        count_base = count_base.where(match)
    if sponsor:
        # Subquery over BillSponsor + Legislator avoids row duplication from a
        # join. A bill matches if any of its sponsors (primary or co) has a
        # full_name containing the substring.
        sponsor_like = f"%{sponsor}%"
        sponsor_subq = (
            select(BillSponsor.bill_id)
            .join(Legislator, BillSponsor.legislator_id == Legislator.id)
            .where(Legislator.full_name.ilike(sponsor_like))
        )
        # A committee-filed bill matches on its filer (bills.filed_by).
        sponsor_match = or_(Bill.id.in_(sponsor_subq), Bill.filed_by.ilike(sponsor_like))
        base = base.where(sponsor_match)
        count_base = count_base.where(sponsor_match)
    if subject is not None:
        slugs = parse_subject_list(subject)
        if not slugs:
            raise HTTPException(status_code=422, detail="No recognized bill subject")
        matches = Bill.subjects.overlap(slugs)
        base = base.where(matches)
        count_base = count_base.where(matches)
    if dispositions:
        base = base.where(Bill.disposition.in_(dispositions))
        count_base = count_base.where(Bill.disposition.in_(dispositions))
    if introduced_after:
        base = base.where(Bill.introduced_date >= introduced_after)
        count_base = count_base.where(Bill.introduced_date >= introduced_after)
    if introduced_before:
        base = base.where(Bill.introduced_date <= introduced_before)
        count_base = count_base.where(Bill.introduced_date <= introduced_before)
    if last_action_after:
        # last_action_date is a timestamp; date bounds are inclusive of the
        # named day on both ends.
        after_dt = datetime.combine(last_action_after, datetime.min.time())
        base = base.where(Bill.last_action_date >= after_dt)
        count_base = count_base.where(Bill.last_action_date >= after_dt)
    if last_action_before:
        before_dt = datetime.combine(last_action_before, datetime.max.time())
        base = base.where(Bill.last_action_date <= before_dt)
        count_base = count_base.where(Bill.last_action_date <= before_dt)

    total, populated = (await db.execute(count_base.add_columns(has_active(desk)))).one()
    order = (
        (Bill.chamber, Bill.bill_type, Bill.bill_number)
        if sort == "bill_id"
        else (Bill.last_action_date.desc().nullslast(), Bill.bill_id)
    )
    base = base.order_by(*order).limit(limit).offset(offset)
    rows = (await db.execute(base)).all()
    impacts = await _fiscal_impacts(db, [r[0].id for r in rows])
    acts = await acts_for_bills(db, [r[0].id for r in rows])
    overlays = await load_active(db, desk, [r[0].id for r in rows]) if populated else {}
    return BillList(
        total=total,
        limit=limit,
        offset=offset,
        bills=[
            await _merge_bill(db, b, _bill_summary(
                b,
                code,
                sj,
                amendment_count=amd,
                version_count=ver,
                sponsor_count=spon,
                primary_sponsor=primary,
                fiscal_impacts=impacts[b.id],
                act=acts.get(b.id),
            ), overlays.get((sj, "bill", b.id)), sj)
            for b, code, sj, amd, ver, spon, primary in rows
        ],
    )


async def _resolve_bill_row(
    db: AsyncSession,
    bill_id: str,
    session_code: str | None,
    jurisdiction: str | None = None,
    desk=None,
):
    """Resolve a bill by either its UUID or its measure number (HB1001).

    The measure-number path is jurisdiction-scoped (default AR): bill numbers
    and even session codes (2025R) collide across states, and the year-desc
    fallback below would otherwise silently return the wrong state's bill.
    The UUID path needs no scope.
    """
    try:
        bid_uuid = UUID(bill_id)
    except ValueError:
        bid_uuid = None

    stmt = (
        select(Bill, Session)
        .join(Session, Bill.session_id == Session.id)
        .where(bill_visible(Bill.id))
    )
    if bid_uuid is not None:
        stmt = stmt.where(Bill.id == bid_uuid)
    else:
        stmt = stmt.where(Bill.bill_id == bill_id)
        juris = resolve_jurisdiction(jurisdiction)
        if juris is not None:
            stmt = stmt.where(Session.jurisdiction == juris)
        if session_code:
            stmt = stmt.where(Session.code == session_code)
        else:
            # Default to the most recent session by year.
            stmt = stmt.order_by(Session.year.desc())

    if desk:
        stmt = stmt.add_columns(has_active(desk))
    result = (await db.execute(stmt.limit(1))).first()
    if result is None:
        raise HTTPException(status_code=404, detail=f"Bill {bill_id} not found")
    return result[0], result[1], bool(desk and result[2])


async def _resolve_bill(db, bill_id, session_code, jurisdiction):
    bill, session, _ = await _resolve_bill_row(db, bill_id, session_code, jurisdiction)
    return bill, session


async def _bill_citations(
    db: AsyncSession, bill: Bill, session: Session
) -> dict[CodeLocation, BillCodeCitationInfo]:
    if session.jurisdiction != "AR":
        return {}
    # Prefer a specific action, then the most recently filed trusted version.
    rows = await db.scalars(
        select(BillCodeCitation)
        .join(BillVersion, BillVersion.id == BillCodeCitation.bill_version_id)
        .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
        .where(
            BillCodeCitation.bill_id == bill.id,
            BillVersionText.extract_status == "ok",
            trusted_version_text_sql(),
        )
        .order_by(
            BillVersion.filed_date.desc().nullslast(), BillVersion.created_at.desc(), BillVersion.id
        )
    )
    citations = {}
    for row in rows:
        location = CodeLocation(row.title, row.chapter, row.section)
        if location not in citations or citations[location].action_verb == "references":
            citations[location] = BillCodeCitationInfo.model_validate(row, from_attributes=True)
    return citations


async def _vote_thresholds(
    db: AsyncSession, bill: Bill, session: Session, code_titles: Iterable[str]
) -> VoteThresholds | None:
    """The bill's Arkansas vote thresholds. Detail-only: at most two reads."""
    if session.jurisdiction != "AR":
        return None
    latest = await _latest_version_with_text(db, bill)
    committee = None
    if bill.current_committee_id is not None:
        row = (
            await db.execute(
                text(
                    """
                    SELECT c.id, c.name, c.chamber,
                           count(cm.id) FILTER (WHERE m.seat = 'H') AS house,
                           count(cm.id) FILTER (WHERE m.seat = 'S') AS senate,
                           count(cm.id) FILTER (WHERE m.seat IS DISTINCT FROM 'H'
                                                  AND m.seat IS DISTINCT FROM 'S') AS other
                    FROM committees c
                    LEFT JOIN committee_members cm ON cm.committee_id = c.id
                    LEFT JOIN legislators l ON l.id = cm.legislator_id
                    LEFT JOIN LATERAL (
                        SELECT upper(left(coalesce(cm.chamber, l.chamber), 1)) AS seat
                    ) m ON true
                    WHERE c.id = :cid
                    GROUP BY c.id, c.name, c.chamber
                    """
                ),
                {"cid": bill.current_committee_id},
            )
        ).first()
        if row is not None:
            committee = committee_threshold(
                row.id, row.name, row.chamber, row.house, row.senate, row.other
            )
    return compute_vote_thresholds(
        title=bill.title,
        subtitle=bill.subtitle,
        subjects=bill.subjects or [],
        text=latest[1].text_content if latest else None,
        session_type=session.session_type,
        code_titles=code_titles,
        committee=committee,
    )


async def _bill_stakeholders(
    db: AsyncSession, bill: Bill, session: Session, citations: Iterable[CodeLocation], limit: int
) -> list[Stakeholder]:
    if session.jurisdiction != "AR":
        return []
    return await match_stakeholders(
        db, citations, bill.subjects, witnesses=await bill_witnesses(db, bill), limit=limit
    )


class StakeholderMatches(BaseModel):
    impacted_stakeholders: list[Stakeholder]


class BillStakeholders(StakeholderMatches):
    bill_id: str


STAKEHOLDER_MATCH_WINDOW_S = 60.0
STAKEHOLDER_MATCH_PER_IP = 30


def _rate_limit_stakeholder_match(request: Request) -> None:
    rate_limits.hit(
        ("stakeholder_match", rate_limits.client_ip(request)),
        STAKEHOLDER_MATCH_WINDOW_S,
        STAKEHOLDER_MATCH_PER_IP,
        message="Too many stakeholder match requests. Try again in a minute.",
    )


class DraftMatchIn(BaseModel):
    citations: list[Annotated[str, Field(max_length=120)]] = Field(
        default_factory=list, max_length=200
    )
    subjects: list[Annotated[str, Field(max_length=100)]] = Field(
        default_factory=list, max_length=100
    )
    text: str = Field(default="", max_length=200_000)


MatchLimit = Annotated[int, Query(ge=1, le=100)]


@router.get("/bills/{bill_id}/stakeholders")
async def get_bill_stakeholders(
    bill_id: str,
    db: DbSession,
    session_code: str | None = None,
    jurisdiction: str | None = None,
    limit: MatchLimit = DEFAULT_LIMIT,
) -> BillStakeholders:
    bill, session = await _resolve_bill(db, bill_id, session_code, jurisdiction)
    citations = await _bill_citations(db, bill, session)
    return BillStakeholders(
        bill_id=bill_id,
        impacted_stakeholders=await _bill_stakeholders(db, bill, session, citations, limit),
    )


@router.post("/stakeholders/match", dependencies=[Depends(_rate_limit_stakeholder_match)])
async def match_draft_stakeholders(
    body: DraftMatchIn, db: DbSession, limit: MatchLimit = DEFAULT_LIMIT
) -> StakeholderMatches:
    locations = [ref for value in body.citations if (ref := parse_code_query(value))]
    locations.extend(parse_code_citations(body.text))
    subjects = [*body.subjects, *classify_bill_subjects(body.text)]
    return StakeholderMatches(
        impacted_stakeholders=await match_stakeholders(db, locations, subjects, limit=limit)
    )


@router.get("/bills/{bill_id}", response_model=BillDetail)
async def get_bill(
    bill_id: str,
    db: DbSession,
    desk: Reader,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None,
        description=(
            "State scope for the measure-number lookup path (default 'AR'; "
            "'ALL' spans states). UUID lookups ignore this."
        ),
    ),
) -> BillDetail:
    bill, session, populated = await _resolve_bill_row(db, bill_id, session_code, jurisdiction, desk)

    sponsor_rows = (
        await db.execute(
            select(BillSponsor, Legislator)
            .join(Legislator, BillSponsor.legislator_id == Legislator.id)
            .where(BillSponsor.bill_id == bill.id)
        )
    ).all()

    actions = (
        await db.execute(
            select(BillAction)
            .where(BillAction.bill_id == bill.id, action_visible())
            .order_by(BillAction.action_date)
        )
    ).scalars().all()

    amendments = (
        await db.execute(
            select(Amendment)
            .where(Amendment.bill_id == bill.id)
            .order_by(
                Amendment.filed_date.nullslast(),
                Amendment.chamber,
                Amendment.amendment_number,
            )
        )
    ).scalars().all()

    # Same single round trip as the old has_text lookup; the text also feeds
    # the triage signal.
    amendment_texts_by_id: dict[UUID, str] = (
        {
            amendment_id: text_content
            for amendment_id, text_content in (
                await db.execute(
                    select(AmendmentText.amendment_id, AmendmentText.text_content).where(
                        AmendmentText.amendment_id.in_([am.id for am in amendments]),
                        AmendmentText.extract_status == "ok",
                        func.length(func.btrim(AmendmentText.text_content, " \t\r\n\f\v")) > 0,
                    )
                )
            ).all()
        }
        if amendments
        else {}
    )

    # Published text versions (LegiScan-ingested). version_label is free-text,
    # not ordinal, so order chronologically by filing date then ingest order.
    versions = (
        await db.execute(
            select(BillVersion)
            .where(BillVersion.bill_id == bill.id)
            .order_by(
                BillVersion.filed_date.nullslast(), BillVersion.created_at
            )
        )
    ).scalars().all()

    # Which of those versions have extracted, diffable text.
    versions_with_text = dict(
        (
            await db.execute(
                select(BillVersionText.bill_version_id, BillVersionText.source_url)
                .join(BillVersion, BillVersion.id == BillVersionText.bill_version_id)
                .where(
                    BillVersionText.bill_version_id.in_([v.id for v in versions]),
                    BillVersionText.extract_status == "ok",
                    trusted_version_text_sql(),
                )
            )
        ).all()
    ) if versions else {}

    citations = await _bill_citations(db, bill, session) if versions_with_text else {}

    committee_actions = await committee_actions_for_bill(
        db, bill.bill_id, session.code, session.jurisdiction
    )

    # Same pick as the list: own-chamber primary first, then by name.
    primary_full_names = [
        name
        for _, name in sorted(
            (leg.chamber != bill.chamber, leg.full_name)
            for sp, leg in sponsor_rows
            if sp.sponsor_type == "primary" and leg.full_name
        )
    ]
    impacts = await _fiscal_impacts(db, [bill.id])
    detail = BillDetail(
        **_bill_summary(
            bill,
            session.code,
            session.jurisdiction,
            fiscal_impacts=impacts[bill.id],
            amendment_count=len(amendments),
            version_count=len(versions),
            sponsor_count=len(sponsor_rows),
            primary_sponsor=primary_full_names[0] if primary_full_names else None,
            act=(await acts_for_bills(db, [bill.id])).get(bill.id),
        ).model_dump(exclude={"outcome"}),
        impacted_stakeholders=await _bill_stakeholders(db, bill, session, citations, DEFAULT_LIMIT),
        code_citations=[citations[loc] for loc in sorted(citations, key=CodeLocation.sort_key)],
        subtitle=bill.subtitle,
        session=SessionInfo(code=session.code, year=session.year, name=session.name),
        sponsors=[
            SponsorInfo(
                arkleg_member_id=leg.arkleg_member_id,
                full_name=leg.full_name,
                party=party_code(leg.party),
                chamber=leg.chamber,
                district=leg.district,
                sponsor_type=sp.sponsor_type,
                role=sp.sponsor_type,
            )
            for sp, leg in sponsor_rows
        ]
        or _filer_sponsors(bill.filed_by),
        actions=[
            ActionInfo(
                action_date=a.action_date,
                chamber=a.chamber,
                action_code=a.action_code,
                action_description=a.action_description,
            )
            for a in actions
        ],
        amendments=[
            AmendmentInfo(
                amendment_number=am.amendment_number,
                chamber=am.chamber,
                designation=amendment_designation(am.chamber, am.amendment_number),
                filed_date=am.filed_date,
                status=am.status,
                # Stored pdf_url when present; deterministic ArkLeg fallback for AR.
                pdf_url=resolve_amendment_pdf_url(
                    am.pdf_url,
                    session_code=session.code,
                    bill_id=bill.bill_id,
                    chamber=am.chamber,
                    amendment_number=am.amendment_number,
                    jurisdiction=session.jurisdiction,
                ),
                has_text=am.id in amendment_texts_by_id,
                triage=classify_amendment_text(amendment_texts_by_id.get(am.id)),
            )
            for am in amendments
        ],
        versions=[
            BillVersionInfo(
                version_label=v.version_label,
                pdf_url=stable_link(versions_with_text.get(v.id)) or stable_link(v.pdf_url),
                filed_date=v.filed_date,
                doc_id=v.doc_id,
                has_text=v.id in versions_with_text,
            )
            for v in versions
        ],
        committee_actions=committee_actions,
        vote_thresholds=await _vote_thresholds(db, bill, session, [loc.title for loc in citations]),
    )

    overlays = await load_active(db, desk, [bill.id]) if populated else {}
    return await _merge_bill(db, bill, detail, overlays.get((session.jurisdiction, "bill", bill.id)), session.jurisdiction)


async def _official_citations(db, bill, jurisdiction):
    # Search spans trusted published versions. Report each location once,
    # preferring a specific action, then the most recently filed version.
    citations: dict[CodeLocation, BillCodeCitationInfo] = {}
    if jurisdiction == "AR":
        rows = await db.scalars(
            select(BillCodeCitation)
            .join(BillVersion, BillVersion.id == BillCodeCitation.bill_version_id)
            .join(BillVersionText, BillVersionText.bill_version_id == BillVersion.id)
            .where(BillCodeCitation.bill_id == bill.id, BillVersionText.extract_status == "ok",
                   trusted_version_text_sql())
            .order_by(BillVersion.filed_date.desc().nullslast(), BillVersion.created_at.desc(), BillVersion.id)
        )
        for row in rows:
            location = CodeLocation(row.title, row.chapter, row.section)
            if location not in citations or citations[location].action_verb == "references":
                citations[location] = BillCodeCitationInfo.model_validate(row, from_attributes=True)

    return [citations[loc] for loc in sorted(citations, key=CodeLocation.sort_key)]


async def _merge_bill(db, bill, view, rows, jurisdiction):
    if not rows:
        return view
    fields = {r["payload"].get("field") for r in rows}
    if "summary" in fields:
        view = view.model_copy(update={"summary": await summary_for_bill(db, bill)})
    if "code_citations" in fields and not isinstance(view, BillDetail):
        view = view.model_copy(update={"code_citations": await _official_citations(db, bill, jurisdiction)})
    deferrals = {r["id"]: UUID(r["payload"]["meeting_id"]) for r in rows
                 if "is_deferred" in r["payload"]}
    official_values = {}
    if deferrals:
        flags = dict((await db.execute(text("""
            SELECT m.id, bool_or(a.is_deferred) FROM scheduled_meetings m
            JOIN committee_agendas a ON a.committee_id=m.committee_id
              AND m.meeting_date::date=a.meeting_date::date
            WHERE m.id=ANY(CAST(:ids AS uuid[])) AND a.bill_id=:bill AND m.jurisdiction=:state
            GROUP BY m.id
        """), {"ids": list(deferrals.values()), "bill": bill.id, "state": jurisdiction})).all())
        official_values = {overlay: flags.get(meeting) for overlay, meeting in deferrals.items()}
    merged = merge_view(view, rows, official_values=official_values)
    if isinstance(merged, BillDetail):
        desk_actions = [
            ActionInfo(action_date=source.updated_at, chamber=None, action_code=None,
                       action_description=source.note or source.value.get("event_type", "committee_vote").replace("_", " "),
                       editorial_overlay=source)
            for source in merged.editorial_overlays if source.field == "manual_event"
        ]
        if desk_actions:
            merged.actions = sorted([*merged.actions, *desk_actions], key=lambda action: action.action_date)
    return merged


class BillVersionRecord(BaseModel):
    """One stored `bill_versions` row plus the provenance of its text pull.

    Every locator here is served verbatim from a stored column — never
    constructed by pattern from an identifier.
    """

    # LegiScan doc_id — the stable handle for /text and /diff. Null for a
    # future non-LegiScan source.
    doc_id: int | None
    version_label: str
    filed_date: date | None
    # Official ArkLeg PDF link as stored on bill_versions.
    pdf_url: str | None
    # True only when the text was extracted successfully ('ok').
    has_text: bool
    # 'ok' | 'empty' | 'error'; null when no text row exists at all — the
    # two are different facts and we do not conflate them.
    text_status: str | None
    char_count: int | None
    # The pdf_url actually fetched, as recorded at fetch time.
    source_url: str | None
    # When the source document was pulled off arkleg (the attempt time, so an
    # 'error' row still says when we last tried). Null with no text row.
    retrieved_at: datetime | None
    # Preserve the vendor locator separately when the display link is resolved
    # to an exact archive or withheld because its version identity is unknown.
    metadata_pdf_url: str | None = None
    version_identity: Literal["resolved", "unverified", "direct"] = "direct"
    source_resolution: dict | None = None


class BillVersionList(BaseModel):
    fiscal_impacts: list[FiscalImpactInfo] = Field(default_factory=list)
    bill_id: str
    total: int
    versions: list[BillVersionRecord]
    # ArkLeg's FTPDocument PDF of the bill as it stands (AR only). A version
    # whose own link is withheld (mutable or unverified) still has this.
    official_pdf_url: str | None = None


@router.get("/bills/{bill_id}/versions", response_model=BillVersionList)
async def list_bill_versions(
    bill_id: str,
    db: DbSession,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
) -> BillVersionList:
    """Every stored published version of a bill, with source-document
    provenance.

    Returns exactly the rows we hold: no padding, no placeholder version, no
    inferred "Introduced" when none exists. A bill with one version returns
    one version.
    """
    bill, _session = await _resolve_bill(db, bill_id, session_code, jurisdiction)

    rows = (
        await db.execute(
            # Explicit columns, not whole entities: bill_version_texts holds
            # the full extracted document in `text_content` and this is a
            # metadata listing — selecting the entity would drag megabytes out
            # of Postgres per request.
            select(
                BillVersion.doc_id,
                BillVersion.version_label,
                BillVersion.filed_date,
                BillVersion.pdf_url,
                BillVersionText.extract_status,
                BillVersionText.char_count,
                BillVersionText.source_url,
                BillVersionText.retrieved_at,
                BillVersionText.source_resolution,
            )
            .outerjoin(
                BillVersionText,
                BillVersionText.bill_version_id == BillVersion.id,
            )
            .where(BillVersion.bill_id == bill.id)
            # version_label is free-text, not ordinal — chronological first,
            # matching BillDetail.versions. doc_id then id break the tie so a
            # batch-inserted set (identical created_at, possibly identical or
            # null filed_date and doc_id) still returns in a total, stable
            # order across requests; BillDetail stops at created_at, so only
            # this endpoint is guaranteed deterministic on such a set.
            .order_by(
                BillVersion.filed_date.nullslast(),
                BillVersion.created_at,
                BillVersion.doc_id.nullslast(),
                BillVersion.id,
            )
        )
    ).all()

    impacts = await _fiscal_impacts(db, [bill.id])
    return BillVersionList(
        official_pdf_url=(
            _arkleg_bill_pdf_url(bill.bill_id, _session.code)
            if _session.jurisdiction == "AR"
            else None
        ),
        fiscal_impacts=impacts[bill.id],
        bill_id=bill.bill_id,
        total=len(rows),
        versions=[
            BillVersionRecord(
                doc_id=doc_id,
                version_label=version_label,
                filed_date=filed_date,
                pdf_url=(stable_link(source_url) if source_resolution and version_identity_verified(pdf_url, version_label, source_url, source_resolution)
                         else stable_link(pdf_url)),
                metadata_pdf_url=pdf_url,
                has_text=extract_status == "ok" and version_identity_verified(pdf_url, version_label, source_url, source_resolution),
                version_identity=("unverified" if not version_identity_verified(pdf_url, version_label, source_url, source_resolution)
                                  else "resolved" if source_resolution else "direct"),
                source_resolution=source_resolution,
                text_status=extract_status,
                char_count=char_count,
                source_url=source_url,
                retrieved_at=retrieved_at,
            )
            for (
                doc_id,
                version_label,
                filed_date,
                pdf_url,
                extract_status,
                char_count,
                source_url,
                retrieved_at,
                source_resolution,
            ) in rows
        ],
    )


class VersionRef(BaseModel):
    doc_id: int | None
    version_label: str
    filed_date: date | None


class BillVersionTextOut(VersionRef):
    char_count: int
    text: str


class DiffTokenOut(BaseModel):
    # equal | delete (current side) | insert (proposed side)
    op: str
    text: str


class BillDiffSegmentOut(BaseModel):
    """One contiguous redline block. Segments cover the WHOLE document in
    order, unchanged stretches included — see `workers.text_diff.diff_texts`.
    """

    # The four difflib opcodes, enumerated so a consumer can switch on them
    # from the OpenAPI schema rather than from a comment.
    op: Literal["equal", "insert", "delete", "replace"]
    old_lines: list[str]
    new_lines: list[str]
    # Word-level marking inside a changed block; only present on a 'replace'
    # whose old/new line counts match, null everywhere else.
    inline: list[list[DiffTokenOut]] | None = None


class BillDiffSummaryOut(BaseModel):
    added: int
    removed: int
    changed: int
    unchanged: int
    changed_pct: float


class DiffVersionRef(BaseModel):
    """One side of a diff plus the provenance of the document compared.

    Every locator here is served verbatim from a stored column — never
    constructed by pattern from an identifier. Deliberately separate from
    `VersionRef` so widening the diff does not change the text endpoint.
    """

    # LegiScan doc_id — the stable handle for /text and /diff. Non-null for
    # the same reason as the two fields at the bottom: this ref is only built
    # for a side resolved by an exact `doc_id ==` match.
    doc_id: int
    version_label: str
    filed_date: date | None
    # Official ArkLeg PDF link as stored on bill_versions.
    pdf_url: str | None
    # The pdf_url actually fetched, as recorded at fetch time.
    source_url: str | None
    # When the source document was pulled off arkleg. Non-null: this ref is
    # only ever built for a side that has an 'ok' text row, and both columns
    # are NOT NULL on `bill_version_texts`. Only the locators above are
    # genuinely optional, so a consumer knows exactly what to defend against.
    retrieved_at: datetime
    char_count: int


# The five distinct facts behind "we cannot diff this pair". They stay
# distinct because "we do not hold this version", "we never pulled its text",
# "the pull failed" and "the document had no extractable text" are different
# answers, and a consumer has to be able to tell them apart.
DiffUnavailableReason = Literal[
    "version_not_found",
    "text_not_extracted",
    "text_extract_failed",
    "text_empty",
    "same_version",
    "version_identity_unverified",
]


class BillDiffOut(BaseModel):
    """Availability envelope around a version-to-version redline.

    When `available` is false, `summary` and `segments` are BOTH null — never
    an empty list. "We do not hold this text" and "nothing changed" are
    different facts and an empty diff must never stand in for the latter.
    """

    available: bool
    # Enumerated so a consumer branches on the reason from the schema, and so
    # adding a fifth failure fact is a type error rather than a silent
    # contract break. Null when available.
    reason: DiffUnavailableReason | None = None
    message: str | None = None
    from_version: DiffVersionRef | None = None
    to_version: DiffVersionRef | None = None
    summary: BillDiffSummaryOut | None = None
    segments: list[BillDiffSegmentOut] | None = None

    @model_validator(mode="after")
    def _payload_matches_availability(self) -> BillDiffOut:
        """The story's central guarantee, enforced structurally rather than by
        convention: an unavailable diff carries no payload at all (and never
        `[]`, which reads as "nothing changed"), and an available one always
        carries both halves. Any future caller that builds this model by hand
        fails here instead of shipping a lie.
        """
        if self.available:
            if self.summary is None or self.segments is None:
                raise ValueError("an available diff must carry summary and segments")
        elif self.summary is not None or self.segments is not None:
            raise ValueError("an unavailable diff must carry no diff payload")
        return self


def _diff_version_ref(
    version: BillVersion, vtext: BillVersionText
) -> DiffVersionRef:
    return DiffVersionRef(
        doc_id=version.doc_id,
        version_label=version.version_label,
        filed_date=version.filed_date,
        pdf_url=vtext.source_url or version.pdf_url,
        source_url=vtext.source_url,
        retrieved_at=vtext.retrieved_at,
        char_count=vtext.char_count,
    )


# Every reason in `DiffUnavailableReason` gets its message here, including
# `same_version`, so message construction lives in exactly one place. The
# dict is keyed by the Literal's members and asserted complete below, so a
# new reason cannot ship without its message.
_DIFF_UNAVAILABLE_MESSAGES: dict[DiffUnavailableReason, str] = {
    "version_identity_unverified": "The exact source document for version doc_id={doc_id} is not verified",
    "version_not_found": "No stored version for doc_id={doc_id}",
    "text_not_extracted": "No extracted text for version doc_id={doc_id}",
    "text_extract_failed": "Text extraction failed for version doc_id={doc_id}",
    "text_empty": "Version doc_id={doc_id} has no extractable text",
    "same_version": "from_doc and to_doc are the same version (doc_id={doc_id})",
}

# The completeness the comment above promises, checked at import rather than
# with `assert` (which `python -O` strips). A reason without a message would
# be a KeyError — a 500 on the one path whose whole job is to answer 200.
if set(_DIFF_UNAVAILABLE_MESSAGES) != set(get_args(DiffUnavailableReason)):
    raise RuntimeError("every DiffUnavailableReason needs an unavailable message")


def _diff_unavailable(reason: DiffUnavailableReason, doc_id: int) -> BillDiffOut:
    """Build an unavailable envelope. `summary` and `segments` stay null —
    never `[]` — so this can never be read as "nothing changed".
    """
    return BillDiffOut(
        available=False,
        reason=reason,
        message=_DIFF_UNAVAILABLE_MESSAGES[reason].format(doc_id=doc_id),
    )


async def _resolve_version_for_diff(
    db: AsyncSession, bill: Bill, doc_id: int
) -> tuple[BillVersion | None, BillVersionText | None, DiffUnavailableReason | None]:
    """Resolve one side of a diff without raising.

    Returns `(version, text, reason)` where `reason` is null only when the
    version has usable ('ok') text. The four failure facts stay distinct —
    the version does not exist, we never pulled its text, the pull failed, or
    the document had no extractable text — because a consumer needs to tell
    "we do not have it" from "we tried and it is a scanned image".
    """
    row = (
        await db.execute(
            select(BillVersion, BillVersionText)
            .outerjoin(
                BillVersionText,
                BillVersionText.bill_version_id == BillVersion.id,
            )
            .where(
                BillVersion.bill_id == bill.id,
                BillVersion.doc_id == doc_id,
            )
        )
    ).first()
    if row is None:
        return None, None, "version_not_found"
    version, vtext = row[0], row[1]
    if vtext is None:
        return version, None, "text_not_extracted"
    if vtext.extract_status == "error":
        return version, vtext, "text_extract_failed"
    if vtext.extract_status == "empty":
        # Parsed fine but yielded no text (likely a scan).
        return version, vtext, "text_empty"
    if vtext.extract_status != "ok":
        # `extract_status` is a plain varchar with no CHECK constraint, so a
        # future extractor could write a status this endpoint predates. Say
        # the weaker, still-true thing ("we have no extracted text for this
        # version") rather than asserting the document itself has none.
        return version, vtext, "text_not_extracted"
    if not version_identity_verified(version.pdf_url, version.version_label, vtext.source_url, vtext.source_resolution):
        return version, vtext, "version_identity_unverified"
    if not vtext.text_content.strip():
        # `text_content` is NOT NULL DEFAULT '', so an 'ok' row can still hold
        # nothing. Diffing it would render the other version as a 100% rewrite
        # (or, against another blank, as an unchanged bill) — both are lies.
        # This is why the diff path classifies usability in Python while
        # `_resolve_version_text` filters on `extract_status` in SQL: the text
        # endpoint's contract is frozen, the diff's honesty guarantee is not.
        return version, vtext, "text_empty"
    return version, vtext, None


async def _resolve_version_text(
    db: AsyncSession, bill: Bill, doc_id: int
) -> tuple[BillVersion, BillVersionText]:
    """Resolve one of a bill's versions (by LegiScan doc_id) to its extracted
    text. 404 when the version is unknown or its text isn't extracted yet —
    we surface "not available", never a fabricated/empty body (hide-not-fake).
    """
    row = (
        await db.execute(
            select(BillVersion, BillVersionText)
            .join(
                BillVersionText,
                BillVersionText.bill_version_id == BillVersion.id,
            )
            .where(
                BillVersion.bill_id == bill.id,
                BillVersion.doc_id == doc_id,
                BillVersionText.extract_status == "ok",
                trusted_version_text_sql(),
            )
        )
    ).first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"No extracted text for version doc_id={doc_id}",
        )
    return row[0], row[1]


@router.get(
    "/bills/{bill_id}/versions/{doc_id}/text",
    response_model=BillVersionTextOut,
)
async def get_bill_version_text(
    bill_id: str,
    doc_id: int,
    db: DbSession,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
) -> BillVersionTextOut:
    """Full extracted text of one published bill version (for in-app embedding)."""
    bill, _session = await _resolve_bill(db, bill_id, session_code, jurisdiction)
    version, vtext = await _resolve_version_text(db, bill, doc_id)
    return BillVersionTextOut(
        doc_id=version.doc_id,
        version_label=version.version_label,
        filed_date=version.filed_date,
        char_count=vtext.char_count,
        text=vtext.text_content,
    )


class AmendmentTextLineOut(BaseModel):
    p: int | None
    n: int | None
    t: str
    s: str | None


class AmendmentTextOut(BaseModel):
    amendment_id: UUID
    bill_id: str
    session_code: str
    chamber: str | None
    amendment_number: str
    status: str
    filed_date: date | None
    pdf_url: str | None
    page_count: int | None
    text: str
    lines: list[AmendmentTextLineOut]
    extracted_at: datetime | None
    triage: AmendmentTriage | None = None


@router.get(
    "/bills/{session_code}/{bill_id}/amendments/{chamber}/{amendment_number}/text",
    response_model=AmendmentTextOut,
)
async def get_bill_amendment_text(
    session_code: str,
    bill_id: str,
    chamber: str,
    amendment_number: str,
    db: DbSession,
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
) -> AmendmentTextOut:
    """Extracted full text and cleaned reader lines for one bill amendment."""
    norm_chamber = normalize_chamber(chamber)
    if norm_chamber is None:
        raise HTTPException(
            status_code=404,
            detail=f"Amendment {chamber}/{amendment_number} not found",
        )
    chamber_variants = ("H", "HOUSE") if norm_chamber == "H" else ("S", "SENATE")

    stmt = (
        select(Amendment, AmendmentText, Bill, Session)
        .join(Bill, Bill.id == Amendment.bill_id)
        .join(Session, Session.id == Bill.session_id)
        .outerjoin(AmendmentText, AmendmentText.amendment_id == Amendment.id)
        .where(
            func.upper(Session.code) == session_code.strip().upper(),
            func.upper(Bill.bill_id) == bill_id.strip().upper(),
            func.upper(Amendment.chamber).in_(chamber_variants),
            Amendment.amendment_number == amendment_number.strip(),
            bill_visible(Bill.id),
        )
    )
    juris = resolve_jurisdiction(jurisdiction)
    if juris is not None:
        stmt = stmt.where(Session.jurisdiction == juris)

    row = (await db.execute(stmt.limit(1))).first()
    if row is None:
        raise HTTPException(
            status_code=404,
            detail=f"Amendment {norm_chamber}{amendment_number.strip()} not found for {session_code}/{bill_id}",
        )
    am, atext, bill, session = row[0], row[1], row[2], row[3]
    if (
        atext is None
        or atext.extract_status != "ok"
        or not atext.text_content.strip()
    ):
        raise HTTPException(
            status_code=404,
            detail=f"No extracted text for amendment {norm_chamber}{am.amendment_number} on {session.code}/{bill.bill_id}",
        )

    pdf_url = resolve_amendment_pdf_url(
        am.pdf_url or atext.pdf_url,
        session_code=session.code,
        bill_id=bill.bill_id,
        chamber=am.chamber,
        amendment_number=am.amendment_number,
        jurisdiction=session.jurisdiction,
    )
    return AmendmentTextOut(
        amendment_id=am.id,
        bill_id=bill.bill_id,
        session_code=session.code,
        chamber=am.chamber,
        amendment_number=am.amendment_number,
        status=am.status,
        filed_date=am.filed_date,
        pdf_url=pdf_url,
        page_count=atext.page_count,
        text=atext.text_content,
        lines=[AmendmentTextLineOut(**ln) for ln in amendment_lines(atext.text_content)],
        extracted_at=atext.extracted_at,
        triage=classify_amendment_text(atext.text_content),
    )


@router.get("/bills/{bill_id}/diff", response_model=BillDiffOut)
async def get_bill_diff(
    bill_id: str,
    db: DbSession,
    # Bounded to int8 so an out-of-range doc_id is a 422 rather than an
    # asyncpg range error surfacing as a 500. In-range but unknown ids still
    # resolve to `version_not_found`, which is the honest answer.
    from_doc: int = Query(
        ...,
        ge=-(2**63),
        le=2**63 - 1,
        description="doc_id of the earlier version",
    ),
    to_doc: int = Query(
        ...,
        ge=-(2**63),
        le=2**63 - 1,
        description="doc_id of the later version",
    ),
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
) -> BillDiffOut:
    """Structured redline between two published versions of a bill.

    Always 200 for a known bill. When either side has no usable stored text
    the response is `available: false` with a machine-readable `reason` and
    NO diff payload — `summary` and `segments` are null, never an empty list,
    so "we do not have the text" can never be read as "nothing changed".
    An unknown *bill* still 404s: that is a routing fact, not a data fact.

    The diff itself is line-level with word-level inline marking inside
    changed lines — see `workers.text_diff.diff_texts`.
    """
    bill, _session = await _resolve_bill(db, bill_id, session_code, jurisdiction)

    from_v, from_t, from_reason = await _resolve_version_for_diff(db, bill, from_doc)
    if from_reason is not None:
        return _diff_unavailable(from_reason, from_doc)
    if from_doc == to_doc:
        # A version compared to itself is not a version pair; a zero-change
        # result would read as "the amendment changed nothing". Checked AFTER
        # resolution so we never assert "same version" about a doc_id we do
        # not actually hold — that would be a claim about data we lack.
        return _diff_unavailable("same_version", from_doc)
    to_v, to_t, to_reason = await _resolve_version_for_diff(db, bill, to_doc)
    if to_reason is not None:
        return _diff_unavailable(to_reason, to_doc)

    if from_v is None or from_t is None or to_v is None or to_t is None:
        # Unreachable: a null reason means both were resolved. Handled as a
        # real branch rather than an `assert`, which `python -O` strips. Name
        # the side that is actually unresolved — blaming `to_doc` for a `from`
        # side failure would be a false statement about a document we may hold.
        unresolved = from_doc if (from_v is None or from_t is None) else to_doc
        return _diff_unavailable("text_not_extracted", unresolved)
    result = diff_texts(from_t.text_content, to_t.text_content)
    return BillDiffOut(
        available=True,
        from_version=_diff_version_ref(from_v, from_t),
        to_version=_diff_version_ref(to_v, to_t),
        summary=BillDiffSummaryOut(**result["summary"]),
        segments=[BillDiffSegmentOut(**seg) for seg in result["segments"]],
    )


class CodeDiffOut(BaseModel):
    # highlight: render current/proposed with changed words marked.
    # plain: change too large to redline usefully; show the two texts side by side.
    mode: str
    changed_pct: float
    # Did we scope the current text to the named subdivision for a fair before/after?
    subdivision_anchored: bool
    # The current text actually compared (subdivision-scoped, or the whole section).
    current_compare_text: str
    added_words: int
    removed_words: int
    # Present only in 'highlight' mode; null when suppressed ('plain').
    current_tokens: list[DiffTokenOut] | None
    proposed_tokens: list[DiffTokenOut] | None


class CodeContextBlockOut(BaseModel):
    # The bill's SECTION number this reference came from.
    bill_section_no: int
    # Canonical A.C.A. citation (e.g. "26-52-302"); prose targets keep their raw form.
    citation: str
    # The section's caption, e.g. "Additional taxes levied." (null when unknown).
    heading: str | None
    subdivision: str
    # amend | repeal | add_subdivision | add_section | add_chapter | add_subchapter
    operation: str
    # resolved | unavailable | creates_new
    ref_state: str
    # Current statutory text the bill edits, when available in the public-domain
    # edition; null when unavailable or when the bill creates new law.
    current_code_text: str | None
    current_code_source: str | None
    # The bill's proposed new statutory text (amend/add); null for repeal.
    bill_new_text: str | None
    # Deterministic, fabrication-free plain-English "what changes" line.
    change_summary: str | None
    # Current-vs-proposed redline; null when there's nothing to diff.
    diff: CodeDiffOut | None
    cite_token: str | None
    source_url: str | None
    edition: str
    note: str | None


class BillCodeContextOut(BaseModel):
    bill_id: str
    version_label: str | None
    doc_id: int | None
    # {edition, refs_total, resolved, unavailable, creates_new, truncated}
    meta: dict[str, Any]
    blocks: list[CodeContextBlockOut]


async def _latest_version_with_text(
    db: AsyncSession, bill: Bill
) -> tuple[BillVersion, BillVersionText] | None:
    """The most recent published version that has extracted text."""
    row = (
        await db.execute(
            select(BillVersion, BillVersionText)
            .join(
                BillVersionText,
                BillVersionText.bill_version_id == BillVersion.id,
            )
            .where(
                BillVersion.bill_id == bill.id,
                BillVersionText.extract_status == "ok",
                trusted_version_text_sql(),
            )
            .order_by(
                BillVersion.filed_date.desc().nullslast(),
                BillVersion.created_at.desc(),
            )
            .limit(1)
        )
    ).first()
    return (row[0], row[1]) if row else None


@router.get("/bills/{bill_id}/code-context", response_model=BillCodeContextOut)
async def get_bill_code_context(
    bill_id: str,
    db: DbSession,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
    doc_id: int | None = Query(
        None,
        description=(
            "Pin a specific version by LegiScan doc_id; omit to use the latest "
            "version that has extracted text."
        ),
    ),
) -> BillCodeContextOut:
    """Resolve a bill's 'Arkansas Code Sec. X is amended...' references to the
    CURRENT statute it edits, so an AI summary can explain the real change.

    Arkansas-only for now (the corpus is the Arkansas Code). Every resolved block
    carries the public-domain edition + a clickable source anchor; references the
    edition has no usable text for are surfaced honestly, never fabricated.
    """
    bill, session = await _resolve_bill(db, bill_id, session_code, jurisdiction)

    if session.jurisdiction != "AR":
        return BillCodeContextOut(
            bill_id=bill.bill_id,
            version_label=None,
            doc_id=None,
            meta={
                "edition": None,
                "refs_total": 0,
                "resolved": 0,
                "unavailable": 0,
                "creates_new": 0,
                "truncated": 0,
                "note": "Code context is available for Arkansas bills only.",
            },
            blocks=[],
        )

    if doc_id is not None:
        version, vtext = await _resolve_version_text(db, bill, doc_id)
    else:
        pair = await _latest_version_with_text(db, bill)
        if pair is None:
            raise HTTPException(
                status_code=404,
                detail=f"No extracted text for bill {bill.bill_id}",
            )
        version, vtext = pair

    blocks, meta = await build_code_context(vtext.text_content, _get_aca_corpus())
    return BillCodeContextOut(
        bill_id=bill.bill_id,
        version_label=version.version_label,
        doc_id=version.doc_id,
        meta=meta,
        blocks=[CodeContextBlockOut(**vars(b)) for b in blocks],
    )


@router.get("/bills/{bill_id}/summary")
async def get_bill_summary(
    bill_id: str,
    db: DbSession,
    desk: Reader,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
) -> dict:
    """The cited AI summary of the bill's text (specs/core-ai-content.md).

    `summary` is null when there is nothing to show: apps then show no card,
    never a placeholder. When the newest text version has no summary yet, the
    newest summarized version is returned with `describes_current_version`
    false and a `version_note` naming the version it describes. Generated by
    the bill-summary worker (ai/bill_summary.py); this route never calls a
    model.
    """
    bill, session, populated = await _resolve_bill_row(db, bill_id, session_code, jurisdiction, desk)
    data = {"bill_id": bill.bill_id, "session_code": session.code,
            "jurisdiction": session.jurisdiction, "summary": await summary_for_bill(db, bill)}
    overlays = await load_active(db, desk, [bill.id]) if populated else {}
    rows = [r for r in overlays.get((session.jurisdiction, "bill", bill.id), ())
            if r["payload"].get("field") == "summary"]
    return merge_view(EditorialView(**data), rows).model_dump() if rows else data


class VoteMemberPosition(BaseModel):
    arkleg_member_id: str
    full_name: str
    party: str | None
    chamber: str | None
    district: str | None
    position: str


class RollCallSummary(BaseModel):
    vote_id: UUID
    chamber: str
    arkleg_rcs: str
    vote_date: datetime | None
    yeas: int
    nays: int
    present: int
    non_voting: int
    excused: int
    source_url: str | None
    members: list[VoteMemberPosition]


class BillVotes(BaseModel):
    votes: list[RollCallSummary]


@router.get("/bills/{bill_id}/votes", response_model=BillVotes)
async def get_bill_votes(
    bill_id: str,
    db: DbSession,
    session_code: str | None = Query(None),
    jurisdiction: str | None = Query(
        None, description="State scope for the measure-number lookup path"
    ),
) -> BillVotes:
    bill, _session = await _resolve_bill(db, bill_id, session_code, jurisdiction)

    headers = (
        await db.execute(
            select(RollCallVote)
            .where(RollCallVote.bill_id == bill.id)
            .order_by(RollCallVote.vote_date.desc().nullslast())
        )
    ).scalars().all()
    if not headers:
        return BillVotes(votes=[])

    member_rows = (
        await db.execute(
            select(LegislatorVote, Legislator)
            .join(Legislator, Legislator.id == LegislatorVote.legislator_id)
            .where(LegislatorVote.vote_id.in_([h.id for h in headers]))
        )
    ).all()

    by_vote: dict[UUID, list[VoteMemberPosition]] = {}
    for lv, leg in member_rows:
        by_vote.setdefault(lv.vote_id, []).append(
            VoteMemberPosition(
                arkleg_member_id=leg.arkleg_member_id,
                full_name=leg.full_name,
                party=party_code(leg.party),
                chamber=leg.chamber,
                district=leg.district,
                position=lv.position,
            )
        )
    # Stable per-vote sort: Y / N / P / NV / E, then alpha by name. Lets
    # the UI render sections without re-sorting on the client.
    order = {"Y": 0, "N": 1, "P": 2, "NV": 3, "E": 4}
    for members in by_vote.values():
        members.sort(key=lambda m: (order.get(m.position, 99), m.full_name))

    return BillVotes(
        votes=[
            RollCallSummary(
                vote_id=h.id,
                chamber=h.chamber,
                arkleg_rcs=h.arkleg_rcs,
                vote_date=h.vote_date,
                yeas=h.yeas,
                nays=h.nays,
                present=h.present,
                non_voting=h.non_voting,
                excused=h.excused,
                source_url=h.source_url,
                members=by_vote.get(h.id, []),
            )
            for h in headers
        ]
    )


