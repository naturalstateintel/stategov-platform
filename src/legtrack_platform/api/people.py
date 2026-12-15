"""People DB + Hearing Context Pack API (Public scope only).

Reads (public records, same exposure as /legislators and /hearings):
- GET  /api/people                                 search people by name/alias/org/kind
- GET  /api/people/{person_id}                     profile: aliases, dated affiliations,
                                                   testimony appearances, receipts
- GET  /api/hearings/{scheduled_meeting_id}/context-pack
                                                   Stage 0 deterministic keyterms + candidates

Service writes (header `x-stategov-service-token`, PLATFORM_SERVICE_TOKEN):
- POST /api/internal/people/upsert-from-hearing    media / workers push resolved witnesses,
                                                   phonetic_asr aliases and appearances
- POST /api/internal/people/merge | /unmerge       reversible merges

Nothing here reads or writes Organization, Client or Personal memory.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import Annotated, Literal
from uuid import UUID

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import Text, cast, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from .. import people_store
from ..db import get_session
from ..models import (
    Bill,
    Organization,
    Person,
    PersonAffiliation,
    PersonAlias,
    PersonEvidence,
    ScheduledMeeting,
    TestimonyAppearance,
)
from ..people_context import build_context_pack
from ..people_identity import normalize_name, normalize_org
from ._jurisdiction import resolve_jurisdiction
from .legislator_links import require_platform_service_token

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["people"])

PersonKind = Literal[
    "legislator",
    "agency_official",
    "lobbyist",
    "legislative_staff",
    "local_official",
    "advocate",
    "public_witness",
]
Position = Literal["for", "against", "neutral", "informational", "unknown"]
Attribution = Literal["confirmed", "self_identified", "inferred"]


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AffiliationOut(BaseModel):
    id: UUID
    organization_id: UUID
    organization_name: str
    org_type: str
    role_title: str | None
    rel_type: str
    valid_from: date | None
    valid_to: date | None
    observed_at: datetime
    source_type: str
    source_url: str | None


class PersonSummary(BaseModel):
    id: UUID
    canonical_name: str
    primary_kind: str
    jurisdiction: str
    legislator_id: UUID | None
    verification_status: str
    active_affiliations: list[AffiliationOut]
    evidence_count: int


class AliasOut(BaseModel):
    alias_text: str
    alias_type: str
    source: str
    created_at: datetime


class AppearanceOut(BaseModel):
    id: UUID
    hearing_id: UUID
    scheduled_meeting_id: UUID | None
    meeting_date: datetime | None
    bill_id: UUID | None
    bill_number: str | None
    representing_org_id: UUID | None
    representing_org_name: str | None
    stated_capacity: str | None
    position: str
    start_ms: int | None
    end_ms: int | None
    attribution_status: str
    receipts: list[dict]


class EvidenceOut(BaseModel):
    id: UUID
    claim_kind: str
    claim_value: dict
    source_type: str
    source_url: str | None
    source_date: date | None
    retrieved_at: datetime
    excerpt: str | None
    verification_state: str
    superseded_by_id: UUID | None


class PersonProfile(BaseModel):
    id: UUID
    canonical_name: str
    primary_kind: str
    jurisdiction: str
    legislator_id: UUID | None
    bio_summary: str | None
    public_urls: list[dict]
    verification_status: str
    merged_ids: list[UUID]
    aliases: list[AliasOut]
    affiliations: list[AffiliationOut]
    appearances: list[AppearanceOut]
    evidence: list[EvidenceOut]


class PackCandidateOut(BaseModel):
    person_id: UUID | None
    legislator_id: UUID | None
    canonical_name: str
    role: str
    kind: str
    org_names: list[str]
    aliases: list[str]


class ContextPack(BaseModel):
    meeting_id: UUID
    committee_id: UUID | None
    committee_name: str | None
    jurisdiction: str
    date: date
    keyterms: list[str]
    candidates: list[PackCandidateOut]


class WitnessUpsertIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    stated_name: str = Field(min_length=1, max_length=256)
    stated_org: str | None = Field(default=None, max_length=256)
    stated_title: str | None = Field(default=None, max_length=256)
    stated_capacity: str | None = Field(default=None, max_length=2000)
    person_id: UUID | None = None
    legislator_id: UUID | None = None
    canonical_name: str | None = Field(default=None, max_length=256)
    primary_kind: PersonKind | None = None
    position: Position = "unknown"
    bill_id: UUID | None = None
    first_seg_idx: int | None = Field(default=None, ge=0)
    start_ms: int | None = Field(default=None, ge=0)
    end_ms: int | None = Field(default=None, ge=0)
    attribution_status: Attribution = "inferred"
    asr_aliases: list[str] = Field(default_factory=list, max_length=20)
    receipts: list[dict] = Field(default_factory=list, max_length=20)


class HearingUpsertIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    hearing_id: UUID
    scheduled_meeting_id: UUID | None = None
    jurisdiction: str = Field(default="AR", min_length=2, max_length=8)
    source: str = Field(default="media", min_length=1, max_length=64)
    witnesses: list[WitnessUpsertIn] = Field(max_length=500)


class WitnessUpsertOut(BaseModel):
    stated_name: str
    status: Literal["resolved", "created", "hearing_local"]
    person_id: UUID | None
    appearance_id: UUID
    representing_org_id: UUID | None
    candidate_ids: list[UUID]


class HearingUpsertOut(BaseModel):
    hearing_id: UUID
    results: list[WitnessUpsertOut]


class MergeIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    person_id: UUID
    into_person_id: UUID | None = None
    reason: str = Field(min_length=1, max_length=500)
    source: str = Field(default="ops", min_length=1, max_length=64)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _aff_out(aff: PersonAffiliation, org: Organization) -> AffiliationOut:
    return AffiliationOut(
        id=aff.id,
        organization_id=org.id,
        organization_name=org.name,
        org_type=org.org_type,
        role_title=aff.role_title,
        rel_type=aff.rel_type,
        valid_from=aff.valid_from,
        valid_to=aff.valid_to,
        observed_at=aff.observed_at,
        source_type=aff.source_type,
        source_url=aff.source_url,
    )


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


@router.get("/people", response_model=list[PersonSummary])
async def search_people(
    db: DbSession,
    q: str | None = Query(None, max_length=256, description="Name or alias"),
    org: str | None = Query(None, max_length=256, description="Organization name or alias"),
    kind: Annotated[PersonKind | None, Query()] = None,
    jurisdiction: str | None = Query(None, description="Two-letter state; 'ALL' spans every state"),
    limit: int = Query(50, ge=1, le=200),
) -> list[PersonSummary]:
    juris = resolve_jurisdiction(jurisdiction)
    stmt = select(Person).where(Person.merged_into_person_id.is_(None))
    if juris is not None:
        stmt = stmt.where(Person.jurisdiction == juris)
    if kind is not None:
        stmt = stmt.where(Person.primary_kind == kind)
    if q and q.strip():
        norm = normalize_name(q)
        like = f"%{norm}%"
        # Aliases of merged-away rows count toward their survivor.
        alias_hit = (
            select(func.coalesce(Person.merged_into_person_id, Person.id))
            .join(PersonAlias, PersonAlias.person_id == Person.id)
            .where(PersonAlias.normalized_alias.like(like))
        )
        stmt = stmt.where(or_(Person.normalized_name.like(like), Person.id.in_(alias_hit)))
    if org and org.strip():
        norm_org = normalize_org(org)
        org_ids = select(Organization.id).where(
            or_(
                Organization.normalized_name.like(f"%{norm_org}%"),
                func.lower(cast(Organization.aliases, Text)).like(f"%{org.strip().lower()}%"),
            )
        )
        stmt = stmt.where(
            Person.id.in_(
                select(PersonAffiliation.person_id).where(
                    PersonAffiliation.organization_id.in_(org_ids),
                    people_store.active_affiliation_clause(),
                )
            )
        )
    people = (
        (await db.execute(stmt.order_by(Person.normalized_name, Person.id).limit(limit)))
        .scalars()
        .all()
    )
    if not people:
        return []
    ids = [p.id for p in people]
    aff_rows = (
        await db.execute(
            select(PersonAffiliation, Organization)
            .join(Organization, Organization.id == PersonAffiliation.organization_id)
            .where(
                PersonAffiliation.person_id.in_(ids),
                people_store.active_affiliation_clause(),
            )
            .order_by(PersonAffiliation.valid_from.desc().nulls_last(), Organization.name)
        )
    ).all()
    affs: dict[UUID, list[AffiliationOut]] = {}
    for aff, o in aff_rows:
        affs.setdefault(aff.person_id, []).append(_aff_out(aff, o))
    ev_counts = dict(
        (
            await db.execute(
                select(PersonEvidence.person_id, func.count())
                .where(
                    PersonEvidence.person_id.in_(ids),
                    PersonEvidence.verification_state != "superseded",
                )
                .group_by(PersonEvidence.person_id)
            )
        ).all()
    )
    return [
        PersonSummary(
            id=p.id,
            canonical_name=p.canonical_name,
            primary_kind=p.primary_kind,
            jurisdiction=p.jurisdiction,
            legislator_id=p.legislator_id,
            verification_status=p.verification_status,
            active_affiliations=affs.get(p.id, []),
            evidence_count=ev_counts.get(p.id, 0),
        )
        for p in people
    ]


@router.get("/people/{person_id}", response_model=PersonProfile)
async def get_person(person_id: UUID, db: DbSession) -> PersonProfile:
    if await db.get(Person, person_id) is None:
        raise HTTPException(status_code=404, detail="person not found")
    canonical = await people_store.canonical_person_id(db, person_id)
    person = await db.get(Person, canonical)
    family = await people_store.merged_family(db, canonical)

    aliases = (
        (
            await db.execute(
                select(PersonAlias)
                .where(PersonAlias.person_id.in_(family))
                .order_by(PersonAlias.alias_type, PersonAlias.alias_text)
            )
        )
        .scalars()
        .all()
    )
    aff_rows = (
        await db.execute(
            select(PersonAffiliation, Organization)
            .join(Organization, Organization.id == PersonAffiliation.organization_id)
            .where(PersonAffiliation.person_id.in_(family))
            .order_by(
                PersonAffiliation.valid_to.desc().nulls_first(),
                PersonAffiliation.valid_from.desc().nulls_last(),
                Organization.name,
            )
        )
    ).all()
    app_rows = (
        await db.execute(
            select(
                TestimonyAppearance, ScheduledMeeting.meeting_date, Bill.bill_id, Organization.name
            )
            .outerjoin(
                ScheduledMeeting, ScheduledMeeting.id == TestimonyAppearance.scheduled_meeting_id
            )
            .outerjoin(Bill, Bill.id == TestimonyAppearance.bill_id)
            .outerjoin(Organization, Organization.id == TestimonyAppearance.representing_org_id)
            .where(TestimonyAppearance.person_id.in_(family))
            .order_by(
                ScheduledMeeting.meeting_date.desc().nulls_last(),
                TestimonyAppearance.created_at.desc(),
            )
            .limit(500)
        )
    ).all()
    evidence = (
        (
            await db.execute(
                select(PersonEvidence)
                .where(PersonEvidence.person_id.in_(family))
                .order_by(PersonEvidence.retrieved_at.desc())
            )
        )
        .scalars()
        .all()
    )

    seen_alias: set[tuple[str, str]] = set()
    alias_out: list[AliasOut] = []
    for a in aliases:
        key = (a.normalized_alias, a.alias_type)
        if key in seen_alias:
            continue
        seen_alias.add(key)
        alias_out.append(
            AliasOut(
                alias_text=a.alias_text,
                alias_type=a.alias_type,
                source=a.source,
                created_at=a.created_at,
            )
        )

    return PersonProfile(
        id=person.id,
        canonical_name=person.canonical_name,
        primary_kind=person.primary_kind,
        jurisdiction=person.jurisdiction,
        legislator_id=person.legislator_id,
        bio_summary=person.bio_summary,
        public_urls=person.public_urls or [],
        verification_status=person.verification_status,
        merged_ids=[f for f in family if f != canonical],
        aliases=alias_out,
        affiliations=[_aff_out(aff, o) for aff, o in aff_rows],
        appearances=[
            AppearanceOut(
                id=ta.id,
                hearing_id=ta.hearing_id,
                scheduled_meeting_id=ta.scheduled_meeting_id,
                meeting_date=mdate,
                bill_id=ta.bill_id,
                bill_number=bill_number,
                representing_org_id=ta.representing_org_id,
                representing_org_name=org_name,
                stated_capacity=ta.stated_capacity,
                position=ta.position,
                start_ms=ta.start_ms,
                end_ms=ta.end_ms,
                attribution_status=ta.attribution_status,
                receipts=ta.receipts or [],
            )
            for ta, mdate, bill_number, org_name in app_rows
        ],
        evidence=[
            EvidenceOut(
                id=e.id,
                claim_kind=e.claim_kind,
                claim_value=e.claim_value or {},
                source_type=e.source_type,
                source_url=e.source_url,
                source_date=e.source_date,
                retrieved_at=e.retrieved_at,
                excerpt=e.excerpt,
                verification_state=e.verification_state,
                superseded_by_id=e.superseded_by_id,
            )
            for e in evidence
        ],
    )


@router.get("/hearings/{scheduled_meeting_id}/context-pack", response_model=ContextPack)
async def hearing_context_pack(scheduled_meeting_id: UUID, db: DbSession) -> ContextPack:
    pack = await build_context_pack(db, scheduled_meeting_id)
    if pack is None:
        raise HTTPException(status_code=404, detail="meeting not found")
    return ContextPack(**pack)


# ---------------------------------------------------------------------------
# Service writes
# ---------------------------------------------------------------------------


@router.post(
    "/internal/people/upsert-from-hearing",
    response_model=HearingUpsertOut,
    dependencies=[Depends(require_platform_service_token)],
)
async def upsert_from_hearing(body: HearingUpsertIn, db: DbSession) -> HearingUpsertOut:
    jurisdiction = body.jurisdiction.strip().upper()
    if body.scheduled_meeting_id is not None:
        meeting = await db.get(ScheduledMeeting, body.scheduled_meeting_id)
        if meeting is None:
            raise HTTPException(status_code=422, detail="unknown scheduled_meeting_id")
        jurisdiction = meeting.jurisdiction
    results: list[WitnessUpsertOut] = []
    for w in body.witnesses:
        if w.bill_id is not None and await db.get(Bill, w.bill_id) is None:
            raise HTTPException(status_code=422, detail=f"unknown bill_id {w.bill_id}")
        out = await people_store.upsert_hearing_witness(
            db,
            people_store.WitnessIn(**w.model_dump()),
            hearing_id=body.hearing_id,
            scheduled_meeting_id=body.scheduled_meeting_id,
            jurisdiction=jurisdiction,
            source=body.source,
        )
        results.append(WitnessUpsertOut(**out.__dict__))
    await db.commit()
    return HearingUpsertOut(hearing_id=body.hearing_id, results=results)


@router.post(
    "/internal/people/merge",
    status_code=204,
    dependencies=[Depends(require_platform_service_token)],
)
async def merge(body: MergeIn, db: DbSession) -> None:
    if body.into_person_id is None:
        raise HTTPException(status_code=422, detail="into_person_id is required")
    try:
        await people_store.merge_people(
            db, body.person_id, body.into_person_id, source=body.source, reason=body.reason
        )
    except people_store.MergeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    await db.commit()


@router.post(
    "/internal/people/unmerge",
    status_code=204,
    dependencies=[Depends(require_platform_service_token)],
)
async def unmerge(body: MergeIn, db: DbSession) -> None:
    try:
        await people_store.unmerge_person(
            db, body.person_id, source=body.source, reason=body.reason
        )
    except people_store.MergeError as e:
        raise HTTPException(status_code=409, detail=str(e)) from e
    await db.commit()
