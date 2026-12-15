"""Database operations for the Public-scope People DB.

Shared by the API (`api/people.py`), the AR seeder (`workers/people_seed.py`)
and the witness researcher (`workers/people_research.py`), so every writer
follows the same rules:

- Idempotent upserts keyed on normalized names (re-running a seed is a no-op).
- Reversible merges: the losing row points at the survivor via
  `merged_into_person_id` and keeps its own aliases and evidence, so
  `unmerge_person` restores it exactly. Reads follow the pointer.
- Two-key identity: a stated name is only attached to an existing person when
  the name AND (organization OR title) agree, and exactly one person does.
  Anything weaker stays hearing-local.
- Corrections never overwrite evidence; they supersede it.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime

from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
    Legislator,
    Organization,
    Person,
    PersonAffiliation,
    PersonAlias,
    PersonEvidence,
    TestimonyAppearance,
)
from .people_identity import (
    NameMatch,
    _phonetic_token,
    is_professional_anchor,
    name_match,
    normalize_name,
    normalize_org,
    org_matches,
    phonetic_key,
    surname,
    title_matches,
)

MAX_MERGE_DEPTH = 16
# A name key needs at least this score; 'surname'-only never qualifies.
NAME_KEY_MIN_SCORE = 0.8


class MergeError(ValueError):
    pass


def _now() -> datetime:
    return datetime.now(UTC)


# ---------------------------------------------------------------------------
# Organizations
# ---------------------------------------------------------------------------


async def find_org(db: AsyncSession, name: str, jurisdiction: str) -> Organization | None:
    """Exact normalized-name match first, then an alias match within the state."""
    norm = normalize_org(name)
    if not norm:
        return None
    org = (
        await db.execute(
            select(Organization).where(
                Organization.jurisdiction == jurisdiction,
                Organization.normalized_name == norm,
            )
        )
    ).scalar_one_or_none()
    if org is not None:
        return org
    with_aliases = (
        await db.execute(
            select(Organization).where(
                Organization.jurisdiction == jurisdiction,
                func.jsonb_array_length(Organization.aliases) > 0,
            )
        )
    ).scalars()
    for cand in with_aliases:
        if any(
            normalize_org(a) == norm or a.strip().lower() == name.strip().lower()
            for a in cand.aliases or []
        ):
            return cand
    return None


async def upsert_org(
    db: AsyncSession,
    name: str,
    *,
    org_type: str = "other",
    jurisdiction: str = "AR",
    aliases: Iterable[str] = (),
    official_url: str | None = None,
    parent_org_id: uuid.UUID | None = None,
) -> Organization:
    """Insert or return the org keyed on (jurisdiction, normalized name).

    Aliases are unioned; a known org_type is never downgraded to 'other';
    official_url / parent are filled only when empty (never overwritten).
    """
    org = await find_org(db, name, jurisdiction)
    alias_list = [a for a in dict.fromkeys(a.strip() for a in aliases) if a]
    if org is None:
        org = Organization(
            id=uuid.uuid4(),
            name=name.strip(),
            normalized_name=normalize_org(name),
            org_type=org_type,
            jurisdiction=jurisdiction,
            aliases=alias_list,
            official_url=official_url,
            parent_org_id=parent_org_id,
        )
        db.add(org)
        await db.flush()
        return org
    merged = list(dict.fromkeys([*(org.aliases or []), *alias_list]))
    if merged != list(org.aliases or []):
        org.aliases = merged
    if org.org_type == "other" and org_type != "other":
        org.org_type = org_type
    if not org.official_url and official_url:
        org.official_url = official_url
    if org.parent_org_id is None and parent_org_id is not None and parent_org_id != org.id:
        org.parent_org_id = parent_org_id
    await db.flush()
    return org


# ---------------------------------------------------------------------------
# People + aliases
# ---------------------------------------------------------------------------


async def canonical_person_id(db: AsyncSession, person_id: uuid.UUID) -> uuid.UUID:
    """Follow merged_into_person_id to the surviving record."""
    current = person_id
    for _ in range(MAX_MERGE_DEPTH):
        nxt = (
            await db.execute(select(Person.merged_into_person_id).where(Person.id == current))
        ).scalar_one_or_none()
        if nxt is None:
            return current
        current = nxt
    raise MergeError(f"merge chain from {person_id} exceeds {MAX_MERGE_DEPTH}")


async def add_alias(
    db: AsyncSession,
    person_id: uuid.UUID,
    alias_text: str,
    alias_type: str,
    source: str,
) -> bool:
    """Idempotent alias insert. Returns True when a new row was written."""
    norm = normalize_name(alias_text)
    if not norm:
        return False
    res = await db.execute(
        pg_insert(PersonAlias)
        .values(
            id=uuid.uuid4(),
            person_id=person_id,
            alias_text=alias_text.strip()[:256],
            normalized_alias=norm[:256],
            phonetic_key=phonetic_key(alias_text)[:128] or None,
            alias_type=alias_type,
            source=source[:64],
        )
        .on_conflict_do_nothing(constraint="uq_person_aliases_natural")
        .returning(PersonAlias.id)
    )
    return res.scalar_one_or_none() is not None


async def upsert_person(
    db: AsyncSession,
    canonical_name: str,
    *,
    primary_kind: str,
    jurisdiction: str = "AR",
    legislator_id: uuid.UUID | None = None,
    verification_status: str = "inferred",
    source: str,
    entity_id: uuid.UUID | None = None,
) -> tuple[Person, bool]:
    """Return (person, created).

    Keyed on legislator_id when given, else on (jurisdiction, normalized name,
    primary_kind) among unmerged rows. Kind is part of the key so a lobbyist
    and a legislator who share a name are never silently fused; a deliberate
    merge is `merge_people`. Verification only ever moves up
    (inferred -> self_identified -> verified).
    """
    norm = normalize_name(canonical_name)
    person: Person | None = None
    if legislator_id is not None:
        person = (
            await db.execute(select(Person).where(Person.legislator_id == legislator_id))
        ).scalar_one_or_none()
    if person is None:
        conds = [
            Person.jurisdiction == jurisdiction,
            Person.normalized_name == norm,
            Person.primary_kind == primary_kind,
            Person.merged_into_person_id.is_(None),
        ]
        if legislator_id is not None:
            conds.append(Person.legislator_id.is_(None))
        person = (
            (await db.execute(select(Person).where(*conds).order_by(Person.created_at).limit(1)))
            .scalars()
            .first()
        )
    created = False
    if person is None:
        person = Person(
            id=uuid.uuid4(),
            canonical_name=canonical_name.strip(),
            normalized_name=norm,
            primary_kind=primary_kind,
            jurisdiction=jurisdiction,
            legislator_id=legislator_id,
            verification_status=verification_status,
            entity_id=entity_id,
            public_urls=[],
        )
        db.add(person)
        await db.flush()
        created = True
    else:
        if legislator_id is not None and person.legislator_id is None:
            person.legislator_id = legislator_id
        if _rank(verification_status) > _rank(person.verification_status):
            person.verification_status = verification_status
        if entity_id is not None and person.entity_id is None:
            person.entity_id = entity_id
        await db.flush()
    await add_alias(db, person.id, canonical_name, "formal", source)
    return person, created


def _rank(status: str) -> int:
    return {"inferred": 0, "self_identified": 1, "verified": 2}.get(status, 0)


async def merge_people(
    db: AsyncSession, loser_id: uuid.UUID, survivor_id: uuid.UUID, *, source: str, reason: str
) -> None:
    """Point loser at survivor. Reversible with `unmerge_person`.

    Nothing is moved or deleted: the loser keeps its aliases, affiliations,
    appearances and evidence, and reads fold them into the survivor.
    """
    survivor = await canonical_person_id(db, survivor_id)
    if survivor == loser_id:
        raise MergeError("merge would create a cycle")
    loser = await db.get(Person, loser_id)
    if loser is None or await db.get(Person, survivor) is None:
        raise MergeError("unknown person")
    if loser.merged_into_person_id is not None:
        raise MergeError("person is already merged; unmerge first")
    loser.merged_into_person_id = survivor
    db.add(
        PersonEvidence(
            id=uuid.uuid4(),
            person_id=loser_id,
            claim_kind="identity",
            claim_value={"merged_into": str(survivor), "reason": reason},
            source_type=source,
            verification_state="verified",
        )
    )
    await db.flush()


async def unmerge_person(
    db: AsyncSession, loser_id: uuid.UUID, *, source: str, reason: str
) -> None:
    loser = await db.get(Person, loser_id)
    if loser is None or loser.merged_into_person_id is None:
        raise MergeError("person is not merged")
    previous = loser.merged_into_person_id
    loser.merged_into_person_id = None
    # The merge receipt is superseded, not deleted.
    receipt = PersonEvidence(
        id=uuid.uuid4(),
        person_id=loser_id,
        claim_kind="identity",
        claim_value={"unmerged_from": str(previous), "reason": reason},
        source_type=source,
        verification_state="verified",
    )
    db.add(receipt)
    await db.flush()
    await db.execute(
        update(PersonEvidence)
        .where(
            PersonEvidence.person_id == loser_id,
            PersonEvidence.claim_kind == "identity",
            PersonEvidence.claim_value["merged_into"].astext == str(previous),
            PersonEvidence.verification_state != "superseded",
        )
        .values(verification_state="superseded", superseded_by_id=receipt.id)
    )


async def merged_family(db: AsyncSession, person_id: uuid.UUID) -> list[uuid.UUID]:
    """The canonical id plus every row (transitively) merged into it."""
    family = [person_id]
    frontier = [person_id]
    for _ in range(MAX_MERGE_DEPTH):
        if not frontier:
            break
        children = (
            (await db.execute(select(Person.id).where(Person.merged_into_person_id.in_(frontier))))
            .scalars()
            .all()
        )
        frontier = [c for c in children if c not in family]
        family.extend(frontier)
    return family


# ---------------------------------------------------------------------------
# Affiliations + evidence
# ---------------------------------------------------------------------------


async def upsert_affiliation(
    db: AsyncSession,
    *,
    person_id: uuid.UUID,
    organization_id: uuid.UUID,
    rel_type: str,
    source_type: str,
    role_title: str | None = None,
    jurisdiction: str = "AR",
    valid_from: date | None = None,
    valid_to: date | None = None,
    source_url: str | None = None,
    observed_at: datetime | None = None,
) -> bool:
    """Idempotent on (person, org, rel_type, role_title, valid_from).

    A re-observation refreshes observed_at and may close the interval
    (valid_to) but never reopens or rewrites history. Returns True if new.
    """
    observed = observed_at or _now()
    res = await db.execute(
        pg_insert(PersonAffiliation)
        .values(
            id=uuid.uuid4(),
            person_id=person_id,
            organization_id=organization_id,
            rel_type=rel_type,
            role_title=role_title,
            jurisdiction=jurisdiction,
            valid_from=valid_from,
            valid_to=valid_to,
            observed_at=observed,
            source_type=source_type[:64],
            source_url=source_url,
        )
        .on_conflict_do_nothing()
        .returning(PersonAffiliation.id)
    )
    if res.scalar_one_or_none() is not None:
        return True
    conds = [
        PersonAffiliation.person_id == person_id,
        PersonAffiliation.organization_id == organization_id,
        PersonAffiliation.rel_type == rel_type,
        func.coalesce(PersonAffiliation.role_title, "") == (role_title or ""),
        func.coalesce(PersonAffiliation.valid_from, date(1, 1, 1)) == (valid_from or date(1, 1, 1)),
    ]
    values: dict = {"observed_at": observed}
    if valid_to is None:
        still_open = (
            await db.execute(
                select(PersonAffiliation.id)
                .where(
                    PersonAffiliation.person_id == person_id,
                    PersonAffiliation.organization_id == organization_id,
                    PersonAffiliation.rel_type == rel_type,
                    func.coalesce(PersonAffiliation.role_title, "") == (role_title or ""),
                    PersonAffiliation.valid_to.is_(None),
                )
                .limit(1)
            )
        ).scalar_one_or_none()
        if still_open is None and valid_from != observed.date():
            # The only matching row was closed (seat lost, registration
            # lapsed). Seen active again: open a new interval from today
            # rather than rewriting the closed one.
            return await upsert_affiliation(
                db,
                person_id=person_id,
                organization_id=organization_id,
                rel_type=rel_type,
                source_type=source_type,
                role_title=role_title,
                jurisdiction=jurisdiction,
                valid_from=observed.date(),
                source_url=source_url,
                observed_at=observed,
            )
    if valid_to is not None:
        await db.execute(
            update(PersonAffiliation)
            .where(*conds, PersonAffiliation.valid_to.is_(None))
            .values(valid_to=valid_to)
        )
    await db.execute(update(PersonAffiliation).where(*conds).values(**values))
    return False


async def close_affiliation(db: AsyncSession, affiliation_id: uuid.UUID, valid_to: date) -> None:
    await db.execute(
        update(PersonAffiliation)
        .where(PersonAffiliation.id == affiliation_id, PersonAffiliation.valid_to.is_(None))
        .values(valid_to=valid_to)
    )


async def record_evidence(
    db: AsyncSession,
    *,
    person_id: uuid.UUID,
    claim_kind: str,
    claim_value: dict,
    source_type: str,
    source_url: str | None = None,
    source_date: date | None = None,
    excerpt: str | None = None,
    verification_state: str = "inferred",
    retrieved_at: datetime | None = None,
    supersedes: uuid.UUID | None = None,
) -> uuid.UUID:
    """Insert one receipt; identical (person, kind, value, url) is a no-op."""
    existing = (
        await db.execute(
            select(PersonEvidence.id)
            .where(
                PersonEvidence.person_id == person_id,
                PersonEvidence.claim_kind == claim_kind,
                PersonEvidence.claim_value == claim_value,
                (PersonEvidence.source_url == source_url)
                if source_url is not None
                else PersonEvidence.source_url.is_(None),
                PersonEvidence.verification_state != "superseded",
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if existing is not None:
        return existing
    ev = PersonEvidence(
        id=uuid.uuid4(),
        person_id=person_id,
        claim_kind=claim_kind,
        claim_value=claim_value,
        source_type=source_type[:64],
        source_url=source_url,
        source_date=source_date,
        excerpt=(excerpt or None) and excerpt[:2000],
        verification_state=verification_state,
        retrieved_at=retrieved_at or _now(),
    )
    db.add(ev)
    await db.flush()
    if supersedes is not None:
        await db.execute(
            update(PersonEvidence)
            .where(PersonEvidence.id == supersedes)
            .values(verification_state="superseded", superseded_by_id=ev.id)
        )
    return ev.id


# ---------------------------------------------------------------------------
# Resolution (deterministic, zero network)
# ---------------------------------------------------------------------------


@dataclass
class Candidate:
    person_id: uuid.UUID
    canonical_name: str
    primary_kind: str
    match: NameMatch
    org_names: list[str] = field(default_factory=list)
    role_titles: list[str] = field(default_factory=list)
    org_key: bool = False
    title_key: bool = False

    @property
    def keys(self) -> int:
        name_key = self.match.kind != "surname" and self.match.score >= NAME_KEY_MIN_SCORE
        return int(name_key) + int(self.org_key) + int(self.title_key)


@dataclass
class Resolution:
    person_id: uuid.UUID | None
    candidates: list[Candidate]
    ambiguous: bool

    @property
    def resolved(self) -> bool:
        return self.person_id is not None


async def _person_orgs(
    db: AsyncSession, person_ids: list[uuid.UUID]
) -> dict[uuid.UUID, tuple[list[str], list[str]]]:
    """person_id -> (org names incl. aliases, role titles), over all affiliations."""
    out: dict[uuid.UUID, tuple[list[str], list[str]]] = {p: ([], []) for p in person_ids}
    if not person_ids:
        return out
    rows = (
        await db.execute(
            select(PersonAffiliation.person_id, PersonAffiliation.role_title, Organization)
            .join(Organization, Organization.id == PersonAffiliation.organization_id)
            .where(PersonAffiliation.person_id.in_(person_ids))
        )
    ).all()
    for pid, title, org in rows:
        names, titles = out[pid]
        names.append(org.name)
        names.extend(org.aliases or [])
        if title:
            titles.append(title)
    # Orgs the person has represented at prior hearings count as an org key:
    # "Ron Speaker for WorkEd Consulting" again is the same witness. A stated
    # capacity never becomes an affiliation, but it is still a public record
    # of who they spoke for.
    represented = (
        await db.execute(
            select(TestimonyAppearance.person_id, Organization)
            .join(Organization, Organization.id == TestimonyAppearance.representing_org_id)
            .where(TestimonyAppearance.person_id.in_(person_ids))
        )
    ).all()
    for pid, org in represented:
        names = out[pid][0]
        if org.name not in names:
            names.append(org.name)
            names.extend(org.aliases or [])
    roles = (
        await db.execute(
            select(PersonEvidence.person_id, PersonEvidence.claim_value).where(
                PersonEvidence.person_id.in_(person_ids),
                PersonEvidence.claim_kind == "role",
                PersonEvidence.verification_state != "superseded",
            )
        )
    ).all()
    for pid, value in roles:
        if isinstance(value, dict) and isinstance(value.get("title"), str):
            out[pid][1].append(value["title"])
    return out


async def lookup_candidates(
    db: AsyncSession,
    stated_name: str,
    jurisdiction: str,
    *,
    stated_org: str | None = None,
    stated_title: str | None = None,
    limit: int = 50,
) -> list[Candidate]:
    """Every canonical person whose name or alias plausibly matches.

    Indexed prefilter on normalized alias / phonetic key / surname, then the
    pure `name_match` scorer. Merged rows fold into their survivor.
    """
    norm = normalize_name(stated_name)
    if not norm:
        return []
    ph = phonetic_key(stated_name)
    last = surname(norm)
    last_ph = _phonetic_token(last)
    conds = [PersonAlias.normalized_alias == norm, PersonAlias.normalized_alias.like(f"% {last}")]
    if ph:
        conds.append(PersonAlias.phonetic_key == ph)
    if last_ph:
        conds.append(PersonAlias.phonetic_key.like(f"% {last_ph}"))
        conds.append(PersonAlias.phonetic_key == last_ph)
    conds.append(PersonAlias.normalized_alias == last)
    hits = (
        (
            await db.execute(
                select(PersonAlias.person_id)
                .join(Person, Person.id == PersonAlias.person_id)
                .where(Person.jurisdiction == jurisdiction, or_(*conds))
                .distinct()
                .limit(500)
            )
        )
        .scalars()
        .all()
    )
    canon: dict[uuid.UUID, None] = {}
    for pid in hits:
        canon[await canonical_person_id(db, pid)] = None
    if not canon:
        return []
    out: list[Candidate] = []
    for pid in canon:
        family = await merged_family(db, pid)
        person = await db.get(Person, pid)
        aliases = (
            (
                await db.execute(
                    select(PersonAlias.alias_text).where(PersonAlias.person_id.in_(family))
                )
            )
            .scalars()
            .all()
        )
        names = [person.canonical_name, *[a for a in aliases if a != person.canonical_name]]
        m = name_match(stated_name, names)
        if m is None:
            continue
        orgs = await _person_orgs(db, family)
        org_names = [n for f in family for n in orgs[f][0]]
        titles = [t for f in family for t in orgs[f][1]]
        out.append(
            Candidate(
                person_id=pid,
                canonical_name=person.canonical_name,
                primary_kind=person.primary_kind,
                match=m,
                org_names=list(dict.fromkeys(org_names)),
                role_titles=list(dict.fromkeys(titles)),
                org_key=org_matches(stated_org, org_names),
                title_key=title_matches(stated_title, titles),
            )
        )
    out.sort(key=lambda c: (-c.keys, -c.match.score, c.canonical_name))
    return out[:limit]


async def resolve_person(
    db: AsyncSession,
    stated_name: str,
    jurisdiction: str,
    *,
    stated_org: str | None = None,
    stated_title: str | None = None,
) -> Resolution:
    """Two-key rule: exactly one candidate with name + (org or title)."""
    cands = await lookup_candidates(
        db, stated_name, jurisdiction, stated_org=stated_org, stated_title=stated_title
    )
    strong = [c for c in cands if c.keys >= 2 and c.match.kind != "surname"]
    if len(strong) == 1:
        return Resolution(strong[0].person_id, cands, ambiguous=False)
    return Resolution(None, cands, ambiguous=len(strong) > 1 or bool(cands))


# ---------------------------------------------------------------------------
# Hearing upsert (media -> platform)
# ---------------------------------------------------------------------------


@dataclass
class WitnessIn:
    stated_name: str
    stated_org: str | None = None
    stated_title: str | None = None
    stated_capacity: str | None = None
    person_id: uuid.UUID | None = None
    legislator_id: uuid.UUID | None = None
    canonical_name: str | None = None
    primary_kind: str | None = None
    position: str = "unknown"
    bill_id: uuid.UUID | None = None
    first_seg_idx: int | None = None
    start_ms: int | None = None
    end_ms: int | None = None
    attribution_status: str = "inferred"
    asr_aliases: list[str] = field(default_factory=list)
    receipts: list[dict] = field(default_factory=list)


@dataclass
class WitnessOut:
    stated_name: str
    status: str  # resolved | created | hearing_local
    person_id: uuid.UUID | None
    appearance_id: uuid.UUID
    representing_org_id: uuid.UUID | None
    candidate_ids: list[uuid.UUID]


_KIND_FROM_TITLE = (
    ("lobbyist", "lobbyist"),
    ("director", "agency_official"),
    ("secretary", "agency_official"),
    ("commissioner", "agency_official"),
    ("mayor", "local_official"),
    ("judge", "local_official"),
    ("sheriff", "local_official"),
)


def infer_kind(stated_title: str | None, org_type: str | None) -> str:
    t = (stated_title or "").lower()
    for word, kind in _KIND_FROM_TITLE:
        if word in t:
            if kind == "agency_official" and org_type not in (
                None,
                "state_agency",
                "board_commission",
            ):
                return "advocate"
            return kind
    if org_type in ("state_agency", "board_commission"):
        return "agency_official"
    if org_type == "lobbying_firm":
        return "lobbyist"
    if org_type == "municipality":
        return "local_official"
    if org_type == "legislature":
        return "legislative_staff"
    return "advocate"


async def upsert_hearing_witness(
    db: AsyncSession,
    w: WitnessIn,
    *,
    hearing_id: uuid.UUID,
    scheduled_meeting_id: uuid.UUID | None,
    jurisdiction: str,
    source: str,
) -> WitnessOut:
    status = "hearing_local"
    person_id: uuid.UUID | None = None
    candidate_ids: list[uuid.UUID] = []

    if w.person_id is not None:
        if await db.get(Person, w.person_id) is not None:
            person_id = await canonical_person_id(db, w.person_id)
            status = "resolved"
    elif w.legislator_id is not None:
        leg = await db.get(Legislator, w.legislator_id)
        if leg is not None:
            person, _ = await upsert_person(
                db,
                leg.full_name,
                primary_kind="legislator",
                jurisdiction=leg.jurisdiction,
                legislator_id=leg.id,
                verification_status="verified",
                source="legislators",
            )
            person_id = await canonical_person_id(db, person.id)
            status = "resolved"

    representing_org: Organization | None = None
    if w.stated_org and is_professional_anchor(w.stated_org, None):
        representing_org = await find_org(db, w.stated_org, jurisdiction)
        if representing_org is None:
            representing_org = await upsert_org(db, w.stated_org, jurisdiction=jurisdiction)

    if person_id is None:
        res = await resolve_person(
            db, w.stated_name, jurisdiction, stated_org=w.stated_org, stated_title=w.stated_title
        )
        candidate_ids = [c.person_id for c in res.candidates]
        if res.resolved:
            person_id = res.person_id
            status = "resolved"
        elif (
            not res.ambiguous
            and w.attribution_status in ("confirmed", "self_identified")
            and is_professional_anchor(w.stated_org, w.stated_title)
        ):
            # A new professional witness with no near-namesake: create a
            # self-identified record. Private citizens never get one.
            kind = w.primary_kind or infer_kind(
                w.stated_title, representing_org.org_type if representing_org else None
            )
            person, _ = await upsert_person(
                db,
                w.canonical_name or w.stated_name,
                primary_kind=kind,
                jurisdiction=jurisdiction,
                verification_status="self_identified",
                source=source,
            )
            person_id = person.id
            status = "created"
            if representing_org is not None and w.stated_title:
                # A stated title at a named org is a self-identified role, not
                # a verified employment claim; it is recorded as evidence only.
                await record_evidence(
                    db,
                    person_id=person_id,
                    claim_kind="role",
                    claim_value={"title": w.stated_title, "org": representing_org.name},
                    source_type="hearing_self_intro",
                    excerpt=w.stated_capacity,
                    verification_state="inferred",
                )

    if person_id is not None:
        if w.canonical_name and normalize_name(w.stated_name) != normalize_name(w.canonical_name):
            await add_alias(db, person_id, w.stated_name, "phonetic_asr", source)
        for alias in w.asr_aliases:
            await add_alias(db, person_id, alias, "phonetic_asr", source)

    values = dict(
        person_id=person_id,
        unresolved_name=None if person_id else w.stated_name[:256],
        hearing_id=hearing_id,
        scheduled_meeting_id=scheduled_meeting_id,
        bill_id=w.bill_id,
        representing_org_id=representing_org.id if representing_org else None,
        stated_capacity=w.stated_capacity,
        position=w.position,
        first_seg_idx=w.first_seg_idx,
        start_ms=w.start_ms,
        end_ms=w.end_ms,
        attribution_status=w.attribution_status,
        receipts=w.receipts,
    )
    stmt = pg_insert(TestimonyAppearance).values(id=uuid.uuid4(), **values)
    if w.first_seg_idx is not None:
        update_cols = {
            k: stmt.excluded[k]
            for k in values
            if k not in ("hearing_id", "first_seg_idx", "person_id", "unresolved_name")
        }
        # A re-push never downgrades a resolved appearance back to unresolved.
        kept_person = func.coalesce(stmt.excluded.person_id, TestimonyAppearance.person_id)
        update_cols["person_id"] = kept_person
        update_cols["unresolved_name"] = case(
            (kept_person.is_(None), stmt.excluded.unresolved_name), else_=None
        )
        stmt = stmt.on_conflict_do_update(
            index_elements=["hearing_id", "first_seg_idx"],
            index_where=TestimonyAppearance.first_seg_idx.isnot(None),
            set_=update_cols,
        )
    appearance_id = (await db.execute(stmt.returning(TestimonyAppearance.id))).scalar_one()

    if person_id is not None:
        receipt_url = next(
            (r.get("url") for r in w.receipts if isinstance(r, dict) and r.get("url")), None
        )
        await record_evidence(
            db,
            person_id=person_id,
            claim_kind="appearance",
            claim_value={
                "hearing_id": str(hearing_id),
                "first_seg_idx": w.first_seg_idx,
                "stated_name": w.stated_name,
            },
            source_type="hearing_transcript",
            source_url=receipt_url,
            excerpt=w.stated_capacity,
            verification_state="verified" if w.attribution_status == "confirmed" else "inferred",
        )

    return WitnessOut(
        stated_name=w.stated_name,
        status=status,
        person_id=person_id,
        appearance_id=appearance_id,
        representing_org_id=representing_org.id if representing_org else None,
        candidate_ids=candidate_ids,
    )


def active_affiliation_clause(on: date | None = None):
    on = on or date.today()
    return and_(
        or_(PersonAffiliation.valid_from.is_(None), PersonAffiliation.valid_from <= on),
        or_(PersonAffiliation.valid_to.is_(None), PersonAffiliation.valid_to >= on),
    )
