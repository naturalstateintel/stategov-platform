"""People DB against Postgres: constraints, store rules, seeder, researcher,
Hearing Context Pack, and the /api/people + internal upsert endpoints.

Every test runs in its own throwaway jurisdiction code so rows never collide
with other suites; anything committed is deleted by jurisdiction afterwards.
"""

from __future__ import annotations

import types
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from legtrack_platform import people_store
from legtrack_platform.api import legislator_links
from legtrack_platform.models import (
    Bill,
    BillSponsor,
    Committee,
    CommitteeAgenda,
    CommitteeMember,
    Legislator,
    Organization,
    Person,
    PersonAffiliation,
    PersonAlias,
    PersonEvidence,
    ScheduledMeeting,
    Session,
    TestimonyAppearance,
)
from legtrack_platform.people_context import build_context_pack
from legtrack_platform.workers import people_research, people_seed
from legtrack_platform.workers.people_research import SearchHit, SelfIntro, VerifiedClaim
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

PLATFORM_TOKEN = "p" * 40


@pytest_asyncio.fixture
async def juris():
    j = "T" + uuid.uuid4().hex[:7].upper()
    yield j
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "DELETE FROM testimony_appearances WHERE person_id IN "
            "(SELECT id FROM people WHERE jurisdiction=$1) OR scheduled_meeting_id IN "
            "(SELECT id FROM scheduled_meetings WHERE jurisdiction=$1) OR representing_org_id IN "
            "(SELECT id FROM organizations WHERE jurisdiction=$1)",
            j,
        )
        await conn.execute("UPDATE people SET merged_into_person_id=NULL WHERE jurisdiction=$1", j)
        await conn.execute("DELETE FROM people WHERE jurisdiction=$1", j)
        await conn.execute("UPDATE organizations SET parent_org_id=NULL WHERE jurisdiction=$1", j)
        await conn.execute("DELETE FROM organizations WHERE jurisdiction=$1", j)
        await conn.execute("DELETE FROM scheduled_meetings WHERE jurisdiction=$1", j)
        await conn.execute(
            "DELETE FROM committees WHERE session_id IN (SELECT id FROM sessions WHERE jurisdiction=$1)",
            j,
        )
        await conn.execute(
            "DELETE FROM bills WHERE session_id IN (SELECT id FROM sessions WHERE jurisdiction=$1)",
            j,
        )
        await conn.execute("DELETE FROM sessions WHERE jurisdiction=$1", j)
        await conn.execute("DELETE FROM legislators WHERE jurisdiction=$1", j)
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Seed helpers
# ---------------------------------------------------------------------------


async def _session_row(db: AsyncSession, j: str) -> Session:
    s = Session(
        id=uuid.uuid4(),
        jurisdiction=j,
        code=f"{j}2027R",
        year=2027,
        session_type="regular",
        name="2027 Regular",
        start_date=date(2027, 1, 11),
    )
    db.add(s)
    await db.flush()
    return s


async def _legislator(
    db: AsyncSession, j: str, first: str, last: str, chamber: str = "S"
) -> Legislator:
    leg = Legislator(
        id=uuid.uuid4(),
        jurisdiction=j,
        arkleg_member_id=uuid.uuid4().hex[:8],
        first_name=first,
        last_name=last,
        full_name=f"{first} {last}",
        chamber=chamber,
        sponsor_name=f"{first[0]}. {last}",
    )
    db.add(leg)
    await db.flush()
    return leg


async def _agency_person(
    db: AsyncSession,
    j: str,
    name: str,
    org_name: str,
    title: str,
    aliases=(),
    kind="agency_official",
) -> tuple[Person, Organization]:
    org = await people_store.upsert_org(
        db, org_name, org_type="state_agency", jurisdiction=j, aliases=aliases
    )
    p, _ = await people_store.upsert_person(
        db, name, primary_kind=kind, jurisdiction=j, verification_status="verified", source="test"
    )
    await people_store.upsert_affiliation(
        db,
        person_id=p.id,
        organization_id=org.id,
        rel_type="employee",
        role_title=title,
        jurisdiction=j,
        source_type="test",
    )
    return p, org


class FakeSearcher:
    def __init__(self, hits: list[SearchHit]):
        self.hits = hits
        self.calls: list[str] = []

    async def search(self, query: str, *, max_results: int) -> list[SearchHit]:
        self.calls.append(query)
        return self.hits[:max_results]


DHS_URL = "https://humanservices.arkansas.gov/about-dhs/leadership"
DHS_HIT = SearchHit(
    DHS_URL,
    "Leadership | Arkansas Department of Human Services",
    "Jane Doe serves as Deputy Director of the Arkansas Department of Human Services.",
)


# ---------------------------------------------------------------------------
# Constraints
# ---------------------------------------------------------------------------


async def test_check_constraints_reject_bad_enums(db: AsyncSession, juris: str) -> None:
    db.add(
        Person(
            id=uuid.uuid4(),
            canonical_name="X Y",
            normalized_name="x y",
            primary_kind="wizard",
            jurisdiction=juris,
            public_urls=[],
        )
    )
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()


async def test_appearance_requires_person_or_unresolved_name(db: AsyncSession) -> None:
    db.add(TestimonyAppearance(id=uuid.uuid4(), hearing_id=uuid.uuid4(), receipts=[]))
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()


async def test_legislator_link_is_unique(db: AsyncSession, juris: str) -> None:
    leg = await _legislator(db, juris, "Ann", "Able")
    p1, created = await people_store.upsert_person(
        db,
        leg.full_name,
        primary_kind="legislator",
        jurisdiction=juris,
        legislator_id=leg.id,
        source="t",
    )
    assert created
    p2, created2 = await people_store.upsert_person(
        db,
        "Ann B. Able",
        primary_kind="legislator",
        jurisdiction=juris,
        legislator_id=leg.id,
        source="t",
    )
    assert not created2 and p2.id == p1.id
    db.add(
        Person(
            id=uuid.uuid4(),
            canonical_name="Dup",
            normalized_name="dup",
            primary_kind="legislator",
            jurisdiction=juris,
            legislator_id=leg.id,
            public_urls=[],
        )
    )
    with pytest.raises(IntegrityError):
        await db.flush()
    await db.rollback()


async def test_alias_insert_is_idempotent_and_self_merge_blocked(
    db: AsyncSession, juris: str
) -> None:
    p, _ = await people_store.upsert_person(
        db, "Jane Doe", primary_kind="advocate", jurisdiction=juris, source="t"
    )
    assert await people_store.add_alias(db, p.id, "Jane Dough", "phonetic_asr", "t")
    assert not await people_store.add_alias(db, p.id, "JANE DOUGH", "phonetic_asr", "t")
    assert await people_store.add_alias(db, p.id, "Jane Dough", "nickname", "t")
    with pytest.raises(people_store.MergeError):
        await people_store.merge_people(db, p.id, p.id, source="t", reason="x")
    await db.rollback()


async def test_upsert_person_verification_only_moves_up(db: AsyncSession, juris: str) -> None:
    p, _ = await people_store.upsert_person(
        db,
        "Sam Roe",
        primary_kind="lobbyist",
        jurisdiction=juris,
        verification_status="verified",
        source="t",
    )
    p2, created = await people_store.upsert_person(
        db,
        "Sam Roe",
        primary_kind="lobbyist",
        jurisdiction=juris,
        verification_status="inferred",
        source="t",
    )
    assert not created and p2.id == p.id and p2.verification_status == "verified"
    # Same name, different kind: never silently fused.
    p3, created3 = await people_store.upsert_person(
        db, "Sam Roe", primary_kind="advocate", jurisdiction=juris, source="t"
    )
    assert created3 and p3.id != p.id
    await db.rollback()


# ---------------------------------------------------------------------------
# Merge + resolution
# ---------------------------------------------------------------------------


async def test_reversible_merge(db: AsyncSession, juris: str) -> None:
    a, _org = await _agency_person(
        db,
        juris,
        "Jane Doe",
        "Arkansas Department of Human Services",
        "Deputy Director",
        aliases=["DHS"],
    )
    b, _ = await people_store.upsert_person(
        db, "Janie Doe", primary_kind="public_witness", jurisdiction=juris, source="t"
    )
    await people_store.add_alias(db, b.id, "Jane Dough", "phonetic_asr", "t")

    await people_store.merge_people(db, b.id, a.id, source="ops", reason="same person")
    assert await people_store.canonical_person_id(db, b.id) == a.id
    assert set(await people_store.merged_family(db, a.id)) == {a.id, b.id}
    # The merged-away alias now resolves to the survivor.
    res = await people_store.resolve_person(db, "Jane Dough", juris, stated_org="DHS")
    assert res.person_id == a.id
    with pytest.raises(people_store.MergeError):
        await people_store.merge_people(db, a.id, b.id, source="ops", reason="cycle")

    await people_store.unmerge_person(db, b.id, source="ops", reason="different people")
    assert await people_store.canonical_person_id(db, b.id) == b.id
    states = (
        await db.execute(
            select(PersonEvidence.claim_value, PersonEvidence.verification_state).where(
                PersonEvidence.person_id == b.id
            )
        )
    ).all()
    merged = [s for v, s in states if "merged_into" in v]
    assert merged == ["superseded"]
    assert any("unmerged_from" in v for v, _ in states)
    # b's own alias stayed with b throughout.
    aliases = (
        (await db.execute(select(PersonAlias.alias_text).where(PersonAlias.person_id == b.id)))
        .scalars()
        .all()
    )
    assert "Jane Dough" in aliases
    await db.rollback()


async def test_phonetic_resolution_needs_two_keys(db: AsyncSession, juris: str) -> None:
    jane, _ = await _agency_person(
        db,
        juris,
        "Jane Doe",
        "Arkansas Department of Human Services",
        "Deputy Director",
        aliases=["DHS"],
    )
    other, _ = await _agency_person(
        db,
        juris,
        "Jane Doe",
        "Arkansas Department of Health",
        "Epidemiologist",
        aliases=["ADH"],
        kind="advocate",
    )

    # ASR spelling + org acronym -> unique two-key match.
    res = await people_store.resolve_person(db, "Jane Dough", juris, stated_org="DHS")
    assert res.person_id == jane.id
    # Title as the second key.
    res = await people_store.resolve_person(db, "Jane Doe", juris, stated_title="epidemiologist")
    assert res.person_id == other.id
    # Name alone: two namesakes, nothing attached.
    res = await people_store.resolve_person(db, "Jane Doe", juris)
    assert res.person_id is None and res.ambiguous and len(res.candidates) == 2
    # Surname-only never counts as a name key even with the org.
    res = await people_store.resolve_person(db, "Doe", juris, stated_org="DHS")
    assert res.person_id is None
    await db.rollback()


async def test_affiliation_upsert_is_idempotent_and_reopens(db: AsyncSession, juris: str) -> None:
    p, org = await _agency_person(
        db, juris, "Pat Example", "Arkansas Department of Health", "Secretary"
    )
    assert not await people_store.upsert_affiliation(
        db,
        person_id=p.id,
        organization_id=org.id,
        rel_type="employee",
        role_title="Secretary",
        jurisdiction=juris,
        source_type="test",
    )
    aff = (
        await db.execute(select(PersonAffiliation).where(PersonAffiliation.person_id == p.id))
    ).scalar_one()
    await people_store.close_affiliation(db, aff.id, date(2026, 1, 1))
    # Seen active again later: a new interval, the closed one is untouched.
    assert await people_store.upsert_affiliation(
        db,
        person_id=p.id,
        organization_id=org.id,
        rel_type="employee",
        role_title="Secretary",
        jurisdiction=juris,
        source_type="test",
    )
    rows = (
        (
            await db.execute(
                select(PersonAffiliation)
                .where(PersonAffiliation.person_id == p.id)
                .order_by(PersonAffiliation.created_at)
            )
        )
        .scalars()
        .all()
    )
    await db.refresh(rows[0])
    assert len(rows) == 2
    assert rows[0].valid_to == date(2026, 1, 1)
    assert rows[1].valid_to is None and rows[1].valid_from == datetime.now(UTC).date()
    await db.rollback()


# ---------------------------------------------------------------------------
# Hearing upsert (store level)
# ---------------------------------------------------------------------------


async def test_hearing_witness_privacy_creation_and_repeat(db: AsyncSession, juris: str) -> None:
    hearing = uuid.uuid4()
    kw = dict(hearing_id=hearing, scheduled_meeting_id=None, jurisdiction=juris, source="media")

    private = await people_store.upsert_hearing_witness(
        db,
        people_store.WitnessIn(
            stated_name="Mary Citizen",
            stated_capacity="a concerned parent",
            stated_title="concerned parent",
            attribution_status="self_identified",
            first_seg_idx=1,
        ),
        **kw,
    )
    assert private.status == "hearing_local" and private.person_id is None
    assert (
        await db.execute(
            select(func.count()).select_from(Person).where(Person.jurisdiction == juris)
        )
    ).scalar() == 0

    pro = await people_store.upsert_hearing_witness(
        db,
        people_store.WitnessIn(
            stated_name="Ron Speaker",
            stated_org="WorkEd Consulting",
            stated_title="principal",
            stated_capacity="on behalf of WorkEd Consulting",
            position="for",
            attribution_status="self_identified",
            first_seg_idx=5,
        ),
        **kw,
    )
    assert pro.status == "created" and pro.person_id is not None
    person = await db.get(Person, pro.person_id)
    assert person.verification_status == "self_identified"
    # A stated capacity is not an employment claim.
    affs = (
        await db.execute(
            select(PersonAffiliation).where(PersonAffiliation.person_id == pro.person_id)
        )
    ).all()
    assert affs == []

    # Re-pushing the same segment updates in place (idempotent).
    again = await people_store.upsert_hearing_witness(
        db,
        people_store.WitnessIn(
            stated_name="Ron Speaker",
            stated_org="WorkEd Consulting",
            stated_title="principal",
            position="against",
            attribution_status="self_identified",
            first_seg_idx=5,
        ),
        **kw,
    )
    assert again.appearance_id == pro.appearance_id and again.status == "resolved"
    ta = await db.get(TestimonyAppearance, pro.appearance_id)
    await db.refresh(ta)
    assert ta.position == "against"

    # Repeat witness at another hearing, ASR-mangled: resolves via phonetic + org, alias learned.
    nxt = await people_store.upsert_hearing_witness(
        db,
        people_store.WitnessIn(
            stated_name="Ron Speeker",
            stated_org="WorkEd Consulting",
            attribution_status="inferred",
            first_seg_idx=2,
            asr_aliases=["Ronn Speaker"],
        ),
        hearing_id=uuid.uuid4(),
        scheduled_meeting_id=None,
        jurisdiction=juris,
        source="media",
    )
    assert nxt.status == "resolved" and nxt.person_id == pro.person_id
    asr = (
        (
            await db.execute(
                select(PersonAlias.alias_text).where(
                    PersonAlias.person_id == pro.person_id, PersonAlias.alias_type == "phonetic_asr"
                )
            )
        )
        .scalars()
        .all()
    )
    assert "Ronn Speaker" in asr
    await db.rollback()


# ---------------------------------------------------------------------------
# Research worker
# ---------------------------------------------------------------------------


async def test_research_db_hit_makes_zero_web_calls(db: AsyncSession, juris: str) -> None:
    await _agency_person(
        db,
        juris,
        "Jane Doe",
        "Arkansas Department of Human Services",
        "Deputy Director",
        aliases=["DHS"],
    )
    searcher = FakeSearcher([DHS_HIT])
    out = await people_research.research_witness(
        db, SelfIntro("Jane Dough", "DHS", "deputy director", juris), searcher=searcher
    )
    assert out.status == "resolved_db" and out.web_calls == 0 and searcher.calls == []
    await db.rollback()


@pytest.mark.parametrize(
    ("org", "title"),
    [(None, None), (None, "concerned parent"), ("myself", None), (None, "resident of Conway")],
)
async def test_research_never_searches_private_citizens(
    db: AsyncSession, juris: str, org, title
) -> None:
    searcher = FakeSearcher([DHS_HIT])
    out = await people_research.research_witness(
        db, SelfIntro("Jane Doe", org, title, juris), searcher=searcher
    )
    assert out.status == "skipped_private"
    assert searcher.calls == []
    await db.rollback()


async def test_research_verifies_against_authoritative_source(db: AsyncSession, juris: str) -> None:
    searcher = FakeSearcher(
        [
            SearchHit(
                "https://www.linkedin.com/in/janedoe", "Jane Doe", "Jane Doe Deputy Director DHS"
            ),
            DHS_HIT,
        ]
    )
    out = await people_research.research_witness(
        db,
        SelfIntro(
            "Jane Dough",
            "Department of Human Services",
            "deputy director",
            juris,
            hearing_date=date(2027, 2, 3),
        ),
        searcher=searcher,
    )
    assert out.status == "verified_new" and out.canonical_name == "Jane Doe"
    assert 1 <= out.web_calls <= people_research.MAX_QUERIES
    person = await db.get(Person, out.person_id)
    assert person.canonical_name == "Jane Doe" and person.verification_status == "verified"
    ev = (
        (await db.execute(select(PersonEvidence).where(PersonEvidence.person_id == person.id)))
        .scalars()
        .all()
    )
    assert {e.claim_kind for e in ev} == {"spelling", "role"}
    for e in ev:
        assert e.source_url == DHS_URL  # never the LinkedIn hit
        assert e.retrieved_at is not None and "Jane Doe" in e.excerpt
    asr = (
        (
            await db.execute(
                select(PersonAlias.alias_text).where(
                    PersonAlias.person_id == person.id, PersonAlias.alias_type == "phonetic_asr"
                )
            )
        )
        .scalars()
        .all()
    )
    assert asr == ["Jane Dough"]
    # Next time the same mishearing resolves from the DB with no web calls.
    searcher2 = FakeSearcher([DHS_HIT])
    again = await people_research.research_witness(
        db, SelfIntro("Jane Dough", "Department of Human Services", None, juris), searcher=searcher2
    )
    assert again.status == "resolved_db" and again.person_id == person.id and searcher2.calls == []
    await db.rollback()


async def test_research_non_authoritative_only_stays_local(db: AsyncSession, juris: str) -> None:
    searcher = FakeSearcher(
        [SearchHit("https://someblog.example.com/x", "Jane Doe", "Jane Doe, Deputy Director, DHS")]
    )
    out = await people_research.research_witness(
        db, SelfIntro("Jane Doe", "DHS", "deputy director", juris), searcher=searcher
    )
    assert out.status == "hearing_local" and out.person_id is None
    assert (
        await db.execute(
            select(func.count()).select_from(Person).where(Person.jurisdiction == juris)
        )
    ).scalar() == 0
    await db.rollback()


async def test_research_rejects_invented_urls(db: AsyncSession, juris: str) -> None:
    class LyingVerifier:
        async def verify(self, intro, hits):
            return [
                VerifiedClaim(
                    "Jane Doe",
                    "Deputy Director",
                    "Department of Human Services",
                    "https://humanservices.arkansas.gov/made-up",
                    "Jane Doe, Deputy Director",
                )
            ]

    out = await people_research.research_witness(
        db,
        SelfIntro("Jane Doe", "Department of Human Services", "deputy director", juris),
        searcher=FakeSearcher([DHS_HIT]),
        verifier=LyingVerifier(),
    )
    assert out.status == "hearing_local"
    await db.rollback()


async def test_research_namesake_without_second_key_is_not_merged(
    db: AsyncSession, juris: str
) -> None:
    existing, _ = await _agency_person(
        db, juris, "Jane Doe", "Arkansas Department of Parks", "Ranger"
    )
    out = await people_research.research_witness(
        db,
        SelfIntro("Jane Doe", "Department of Human Services", "deputy director", juris),
        searcher=FakeSearcher([DHS_HIT]),
    )
    assert out.status == "hearing_local" and "namesake" in out.reason
    count = (
        await db.execute(
            select(func.count()).select_from(Person).where(Person.jurisdiction == juris)
        )
    ).scalar()
    assert count == 1
    assert (await db.get(Person, existing.id)).merged_into_person_id is None
    await db.rollback()


# ---------------------------------------------------------------------------
# Seeder
# ---------------------------------------------------------------------------


async def test_seeder_is_idempotent_and_closes_lost_seats(
    db: AsyncSession, juris: str, tmp_path
) -> None:
    s = await _session_row(db, juris)
    chair = await _legislator(db, juris, "Jonathan", "Dismang", "S")
    member = await _legislator(db, juris, "Missy", "Irvin", "S")
    com = Committee(id=uuid.uuid4(), session_id=s.id, name="Senate Education", chamber="S")
    db.add(com)
    await db.flush()
    db.add_all(
        [
            CommitteeMember(
                id=uuid.uuid4(), committee_id=com.id, legislator_id=chair.id, role="chair"
            ),
            CommitteeMember(
                id=uuid.uuid4(), committee_id=com.id, legislator_id=member.id, role="member"
            ),
        ]
    )
    await db.flush()
    csv_path = tmp_path / "sos.csv"
    csv_path.write_text(
        "Lobbyist Name,Employer,Client Name,Registration Year\n"
        "Sam Roe,Capitol Strategies LLC,Arkansas Hospital Association,2027\n"
        "Sam Roe,Capitol Strategies LLC,Acme Widgets Inc.,2027\n"
    )
    dir_path = tmp_path / "leaders.csv"
    dir_path.write_text(
        "Agency,Name,Title,Source URL\n"
        "Bureau of Legislative Research,Alex Staffer,Director,https://www.arkleg.state.ar.us/blr\n"
    )

    async def go():
        return await people_seed.run(
            db,
            jurisdiction=juris,
            curated_agencies=False,
            registrations_table=False,
            lobbyist_sources=[people_seed.ArSosLobbyistCsv(csv_path, jurisdiction=juris)],
            directories=[people_seed.CsvDirectory(dir_path)],
        )

    first = await go()
    assert first.people_created == 4  # 2 legislators, 1 lobbyist, 1 staffer
    assert first.affiliations_created == 2 + 3 + 1  # seats, employer + 2 clients, staff

    second = await go()
    assert second.people_created == 0 and second.affiliations_created == 0

    roe = (
        await db.execute(
            select(Person).where(Person.jurisdiction == juris, Person.normalized_name == "sam roe")
        )
    ).scalar_one()
    rels = (
        await db.execute(
            select(PersonAffiliation.rel_type, Organization.name)
            .join(Organization, Organization.id == PersonAffiliation.organization_id)
            .where(PersonAffiliation.person_id == roe.id)
        )
    ).all()
    assert ("employee", "Capitol Strategies LLC") in rels
    assert ("registered_lobbyist_for", "Arkansas Hospital Association") in rels
    assert ("registered_lobbyist_for", "Acme Widgets Inc.") in rels
    assert ("employee", "Arkansas Hospital Association") not in rels

    staffer = (
        await db.execute(
            select(Person).where(
                Person.jurisdiction == juris, Person.normalized_name == "alex staffer"
            )
        )
    ).scalar_one()
    assert staffer.primary_kind == "legislative_staff"

    chair_person = (
        await db.execute(select(Person).where(Person.legislator_id == chair.id))
    ).scalar_one()
    chair_aliases = (
        (
            await db.execute(
                select(PersonAlias.alias_text).where(PersonAlias.person_id == chair_person.id)
            )
        )
        .scalars()
        .all()
    )
    assert {"Jonathan Dismang", "J. Dismang", "Senator Dismang"} <= set(chair_aliases)

    # Member loses the seat: the affiliation is closed, not deleted.
    await db.execute(
        CommitteeMember.__table__.delete().where(CommitteeMember.legislator_id == member.id)
    )
    third = await go()
    assert third.affiliations_closed == 1
    member_person = (
        await db.execute(select(Person).where(Person.legislator_id == member.id))
    ).scalar_one()
    aff = (
        await db.execute(
            select(PersonAffiliation).where(PersonAffiliation.person_id == member_person.id)
        )
    ).scalar_one()
    await db.refresh(aff)
    assert aff.valid_to is not None
    await db.rollback()


async def test_curated_agencies_seed_parents(db: AsyncSession, juris: str) -> None:
    stats = people_seed.SeedStats()
    orgs = await people_seed.seed_core_agencies(db, juris, stats)
    medicaid = orgs["Division of Medical Services"]
    assert medicaid.parent_org_id == orgs["Arkansas Department of Human Services"].id
    assert await people_store.find_org(db, "Arkansas Medicaid", juris) == medicaid
    assert await people_store.find_org(db, "BLR", juris) == orgs["Bureau of Legislative Research"]
    # No people from the curated list.
    assert (
        await db.execute(
            select(func.count()).select_from(Person).where(Person.jurisdiction == juris)
        )
    ).scalar() == 0
    await db.rollback()


# ---------------------------------------------------------------------------
# Context pack
# ---------------------------------------------------------------------------


async def _hearing_fixture(db: AsyncSession, j: str) -> dict:
    s = await _session_row(db, j)
    chair = await _legislator(db, j, "Jonathan", "Dismang", "S")
    member = await _legislator(db, j, "Missy", "Irvin", "S")
    sponsor = await _legislator(db, j, "Bob", "Sponsor", "H")
    await people_store.upsert_person(
        db,
        chair.full_name,
        primary_kind="legislator",
        jurisdiction=j,
        legislator_id=chair.id,
        verification_status="verified",
        source="t",
    )
    com = Committee(id=uuid.uuid4(), session_id=s.id, name="Senate Education", chamber="S")
    db.add(com)
    await db.flush()
    db.add_all(
        [
            CommitteeMember(
                id=uuid.uuid4(), committee_id=com.id, legislator_id=chair.id, role="chair"
            ),
            CommitteeMember(
                id=uuid.uuid4(), committee_id=com.id, legislator_id=member.id, role="member"
            ),
        ]
    )
    when = datetime(2027, 2, 10, 15, tzinfo=UTC)
    bill = Bill(
        id=uuid.uuid4(),
        session_id=s.id,
        bill_id="SB101",
        chamber="S",
        bill_type="SB",
        bill_number=101,
    )
    deferred = Bill(
        id=uuid.uuid4(),
        session_id=s.id,
        bill_id="SB999",
        chamber="S",
        bill_type="SB",
        bill_number=999,
    )
    db.add_all([bill, deferred])
    await db.flush()
    db.add_all(
        [
            BillSponsor(
                id=uuid.uuid4(), bill_id=bill.id, legislator_id=sponsor.id, sponsor_type="primary"
            ),
            CommitteeAgenda(
                id=uuid.uuid4(),
                committee_id=com.id,
                meeting_date=when,
                bill_id=bill.id,
                item_order=1,
            ),
            CommitteeAgenda(
                id=uuid.uuid4(),
                committee_id=com.id,
                meeting_date=when,
                bill_id=deferred.id,
                item_order=2,
                is_deferred=True,
            ),
        ]
    )
    prior = ScheduledMeeting(
        id=uuid.uuid4(),
        jurisdiction=j,
        arkleg_meeting_id=uuid.uuid4().hex[:8],
        committee_id=com.id,
        meeting_date=when - timedelta(days=7),
    )
    meeting = ScheduledMeeting(
        id=uuid.uuid4(),
        jurisdiction=j,
        arkleg_meeting_id=uuid.uuid4().hex[:8],
        committee_id=com.id,
        meeting_date=when,
    )
    db.add_all([prior, meeting])
    await db.flush()
    witness, _ = await _agency_person(
        db,
        j,
        "Jane Doe",
        "Arkansas Department of Human Services",
        "Deputy Director",
        aliases=["DHS"],
    )
    await people_store.add_alias(db, witness.id, "Jane Dough", "phonetic_asr", "t")
    db.add(
        TestimonyAppearance(
            id=uuid.uuid4(),
            person_id=witness.id,
            hearing_id=uuid.uuid4(),
            scheduled_meeting_id=prior.id,
            receipts=[],
        )
    )
    lob, _ = await people_store.upsert_person(
        db, "Sam Roe", primary_kind="lobbyist", jurisdiction=j, source="t"
    )
    client = await people_store.upsert_org(
        db, "Arkansas Hospital Association", org_type="association", jurisdiction=j
    )
    await people_store.upsert_affiliation(
        db,
        person_id=lob.id,
        organization_id=client.id,
        rel_type="registered_lobbyist_for",
        jurisdiction=j,
        valid_from=date(2027, 1, 1),
        valid_to=date(2027, 12, 31),
        source_type="t",
    )
    lapsed, _ = await people_store.upsert_person(
        db, "Old Lobbyist", primary_kind="lobbyist", jurisdiction=j, source="t"
    )
    await people_store.upsert_affiliation(
        db,
        person_id=lapsed.id,
        organization_id=client.id,
        rel_type="registered_lobbyist_for",
        jurisdiction=j,
        valid_from=date(2025, 1, 1),
        valid_to=date(2025, 12, 31),
        source_type="t",
    )
    await db.flush()
    return {
        "meeting": meeting,
        "chair": chair,
        "member": member,
        "sponsor": sponsor,
        "witness": witness,
        "lobbyist": lob,
    }


async def test_context_pack_ranking(db: AsyncSession, juris: str) -> None:
    f = await _hearing_fixture(db, juris)
    pack = await build_context_pack(db, f["meeting"].id)
    kt = pack["keyterms"]
    assert pack["date"] == date(2027, 2, 10)
    assert len(kt) == len({k.casefold() for k in kt}) <= 1000

    def pos(term: str) -> int:
        return kt.index(term)

    assert pos("Senate Education") < pos("Jonathan Dismang") < pos("Missy Irvin") < pos("SB101")
    assert (
        pos("SB101")
        < pos("Bob Sponsor")
        < pos("Jane Doe")
        < pos("Arkansas Department of Human Services")
    )
    assert pos("Arkansas Department of Human Services") < pos("Sam Roe")
    assert "Senator Dismang" in kt and "Representative Sponsor" in kt
    assert "Jane Dough" in kt  # learned ASR spelling
    assert "DHS" in kt
    assert "SB999" not in kt  # deferred
    assert "Old Lobbyist" not in kt  # registration lapsed before the meeting

    cands = pack["candidates"]
    names = [c["canonical_name"] for c in cands]
    assert names[:2] == ["Jonathan Dismang", "Missy Irvin"]
    chair = cands[0]
    assert chair["role"] == "Committee Chair" and chair["person_id"] is not None
    assert chair["legislator_id"] == f["chair"].id
    assert cands[1]["person_id"] is None  # not yet seeded: still a candidate by legislator_id
    jane = next(c for c in cands if c["canonical_name"] == "Jane Doe")
    assert jane["org_names"] == ["Arkansas Department of Human Services"]
    assert "Jane Dough" in jane["aliases"]
    assert jane["role"] == "Witness (1 prior)"
    assert next(c for c in cands if c["canonical_name"] == "Sam Roe")["kind"] == "lobbyist"
    await db.rollback()


async def test_context_pack_unknown_meeting(db: AsyncSession) -> None:
    assert await build_context_pack(db, uuid.uuid4()) is None


# ---------------------------------------------------------------------------
# HTTP endpoints
# ---------------------------------------------------------------------------


async def _committed(seed):
    engine = create_async_engine(TEST_DB_URL, future=True)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            out = await seed(s)
            await s.commit()
            return out
    finally:
        await engine.dispose()


@pytest.fixture
def svc_client(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        legislator_links,
        "get_settings",
        lambda: types.SimpleNamespace(platform_service_token=PLATFORM_TOKEN),
    )
    return endpoint_client


async def test_people_search_and_profile_endpoints(svc_client, juris: str) -> None:
    async def seed(s):
        a, _ = await _agency_person(
            s,
            juris,
            "Jane Doe",
            "Arkansas Department of Human Services",
            "Deputy Director",
            aliases=["DHS"],
        )
        b, _ = await people_store.upsert_person(
            s, "Janie Doe", primary_kind="public_witness", jurisdiction=juris, source="t"
        )
        await people_store.add_alias(s, b.id, "Jane Dough", "phonetic_asr", "t")
        await people_store.record_evidence(
            s,
            person_id=a.id,
            claim_kind="role",
            claim_value={"title": "Deputy Director"},
            source_type="t",
            source_url=DHS_URL,
            verification_state="verified",
        )
        await people_store.merge_people(s, b.id, a.id, source="ops", reason="same")
        return a.id, b.id

    a_id, b_id = await _committed(seed)

    r = svc_client.get("/api/people", params={"q": "dough", "jurisdiction": juris})
    assert r.status_code == 200
    body = r.json()
    assert [p["id"] for p in body] == [str(a_id)]  # alias of merged row folds to survivor
    assert (
        body[0]["active_affiliations"][0]["organization_name"]
        == "Arkansas Department of Human Services"
    )
    assert body[0]["evidence_count"] == 1

    r = svc_client.get("/api/people", params={"org": "DHS", "jurisdiction": juris})
    assert [p["id"] for p in r.json()] == [str(a_id)]
    r = svc_client.get("/api/people", params={"kind": "lobbyist", "jurisdiction": juris})
    assert r.json() == []

    r = svc_client.get(f"/api/people/{b_id}")  # merged id answers with the survivor
    assert r.status_code == 200
    prof = r.json()
    assert prof["id"] == str(a_id) and prof["merged_ids"] == [str(b_id)]
    assert {"Jane Doe", "Jane Dough", "Janie Doe"} <= {a["alias_text"] for a in prof["aliases"]}
    assert prof["affiliations"][0]["role_title"] == "Deputy Director"
    assert any(e["source_url"] == DHS_URL for e in prof["evidence"])
    assert svc_client.get(f"/api/people/{uuid.uuid4()}").status_code == 404


async def test_context_pack_endpoint(svc_client, juris: str) -> None:
    f = await _committed(lambda s: _hearing_fixture(s, juris))
    r = svc_client.get(f"/api/hearings/{f['meeting'].id}/context-pack")
    assert r.status_code == 200
    body = r.json()
    assert body["meeting_id"] == str(f["meeting"].id) and body["date"] == "2027-02-10"
    assert body["keyterms"][0] == "Senate Education"
    assert body["candidates"][0]["canonical_name"] == "Jonathan Dismang"
    assert svc_client.get(f"/api/hearings/{uuid.uuid4()}/context-pack").status_code == 404


async def test_upsert_from_hearing_auth(endpoint_client, monkeypatch) -> None:
    body = {"hearing_id": str(uuid.uuid4()), "witnesses": []}
    monkeypatch.setattr(
        legislator_links, "get_settings", lambda: types.SimpleNamespace(platform_service_token="")
    )
    assert (
        endpoint_client.post("/api/internal/people/upsert-from-hearing", json=body).status_code
        == 503
    )
    monkeypatch.setattr(
        legislator_links,
        "get_settings",
        lambda: types.SimpleNamespace(platform_service_token=PLATFORM_TOKEN),
    )
    assert (
        endpoint_client.post("/api/internal/people/upsert-from-hearing", json=body).status_code
        == 401
    )
    assert (
        endpoint_client.post(
            "/api/internal/people/upsert-from-hearing",
            json=body,
            headers={"x-stategov-service-token": "wrong" * 10},
        ).status_code
        == 401
    )


async def test_upsert_from_hearing_writes_appearances(svc_client, juris: str) -> None:
    f = await _committed(lambda s: _hearing_fixture(s, juris))
    hearing_id = uuid.uuid4()
    payload = {
        "hearing_id": str(hearing_id),
        "scheduled_meeting_id": str(f["meeting"].id),
        "witnesses": [
            {
                "stated_name": "Jane Dough",
                "stated_org": "DHS",
                "stated_title": "deputy director",
                "position": "informational",
                "first_seg_idx": 10,
                "start_ms": 1000,
                "end_ms": 9000,
                "attribution_status": "self_identified",
                "receipts": [{"url": "https://media.example/h/1#t=1", "seg_idx": 10}],
            },
            {
                "stated_name": "Jonathan Dismang",
                "legislator_id": str(f["chair"].id),
                "attribution_status": "confirmed",
                "first_seg_idx": 0,
            },
            {
                "stated_name": "Mary Citizen",
                "stated_title": "concerned parent",
                "position": "against",
                "attribution_status": "self_identified",
                "first_seg_idx": 20,
            },
        ],
    }
    headers = {"x-stategov-service-token": PLATFORM_TOKEN}
    r = svc_client.post("/api/internal/people/upsert-from-hearing", json=payload, headers=headers)
    assert r.status_code == 200, r.text
    res = r.json()["results"]
    assert res[0]["status"] == "resolved" and res[0]["person_id"] == str(f["witness"].id)
    assert res[1]["status"] == "resolved"
    assert res[2]["status"] == "hearing_local" and res[2]["person_id"] is None

    # Idempotent re-push.
    r2 = svc_client.post("/api/internal/people/upsert-from-hearing", json=payload, headers=headers)
    assert [x["appearance_id"] for x in r2.json()["results"]] == [x["appearance_id"] for x in res]

    prof = svc_client.get(f"/api/people/{f['witness'].id}").json()
    (app,) = [a for a in prof["appearances"] if a["hearing_id"] == str(hearing_id)]
    assert (
        app["position"] == "informational"
        and app["representing_org_name"] == "Arkansas Department of Human Services"
    )
    assert app["receipts"][0]["seg_idx"] == 10

    bad = dict(payload, scheduled_meeting_id=str(uuid.uuid4()))
    assert (
        svc_client.post(
            "/api/internal/people/upsert-from-hearing", json=bad, headers=headers
        ).status_code
        == 422
    )

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        n = await conn.fetchval(
            "SELECT count(*) FROM testimony_appearances WHERE hearing_id=$1 AND unresolved_name='Mary Citizen'",
            hearing_id,
        )
    finally:
        await conn.close()
    assert n == 1


async def test_merge_endpoints(svc_client, juris: str) -> None:
    async def seed(s):
        a, _ = await people_store.upsert_person(
            s, "Ann Able", primary_kind="advocate", jurisdiction=juris, source="t"
        )
        b, _ = await people_store.upsert_person(
            s, "Annie Able", primary_kind="advocate", jurisdiction=juris, source="t"
        )
        return a.id, b.id

    a_id, b_id = await _committed(seed)
    h = {"x-stategov-service-token": PLATFORM_TOKEN}
    url = "/api/internal/people/"
    assert (
        svc_client.post(
            url + "merge",
            json={"person_id": str(b_id), "into_person_id": str(a_id), "reason": "same"},
            headers=h,
        ).status_code
        == 204
    )
    assert svc_client.get(f"/api/people/{b_id}").json()["id"] == str(a_id)
    assert (
        svc_client.post(
            url + "merge",
            json={"person_id": str(a_id), "into_person_id": str(b_id), "reason": "cycle"},
            headers=h,
        ).status_code
        == 409
    )
    assert (
        svc_client.post(
            url + "unmerge", json={"person_id": str(b_id), "reason": "different"}, headers=h
        ).status_code
        == 204
    )
    assert svc_client.get(f"/api/people/{b_id}").json()["id"] == str(b_id)
