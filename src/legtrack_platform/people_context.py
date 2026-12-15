"""Stage 0 Hearing Context Pack: deterministic ASR keyterms + speaker candidates.

Given one `scheduled_meetings` row, assemble from canonical platform data only
(no model, no network):

  committee chair / co-chairs / vice chair  > members > agenda bill numbers >
  agenda bill sponsors > recurring witnesses before this committee >
  state agencies > registered lobbyists active today

Each source yields `KeyItem`s with a fixed base weight; `rank_keyterms` folds
them into one ordered, de-duplicated list capped at `MAX_KEYTERMS`. Same input,
same output, every time, so the media pipeline can cache by meeting.
"""

from __future__ import annotations

import uuid
from collections import Counter
from dataclasses import dataclass, field
from datetime import date

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from .models import (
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
    ScheduledMeeting,
    TestimonyAppearance,
)
from .people_identity import normalize_name
from .people_store import active_affiliation_clause

MAX_KEYTERMS = 1000
RECURRING_LOOKBACK = 25  # prior meetings of the same committee
MAX_LOBBYISTS = 400

WEIGHTS = {
    "chair": 100,
    "co_chair": 98,
    "vice_chair": 96,
    "member": 90,
    "bill": 85,
    "sponsor": 80,
    "witness": 60,  # + recurrence count
    "agency": 50,
    "lobbyist": 30,
}

_ROLE_LABEL = {
    "chair": "Chair",
    "co_chair": "Co-Chair",
    "vice_chair": "Vice Chair",
    "member": "Member",
}


@dataclass
class KeyItem:
    term: str
    weight: float
    source: str


@dataclass
class PackCandidate:
    person_id: uuid.UUID | None
    legislator_id: uuid.UUID | None
    canonical_name: str
    role: str
    kind: str
    org_names: list[str] = field(default_factory=list)
    aliases: list[str] = field(default_factory=list)
    weight: float = 0.0


def rank_keyterms(items: list[KeyItem], limit: int = MAX_KEYTERMS) -> list[str]:
    """Highest weight wins per normalized term; ties break alphabetically."""
    best: dict[str, KeyItem] = {}
    for it in items:
        term = " ".join(it.term.split())
        if len(term) < 2:
            continue
        key = term.casefold()
        cur = best.get(key)
        if cur is None or it.weight > cur.weight:
            best[key] = KeyItem(term, it.weight, it.source)
    ordered = sorted(best.values(), key=lambda i: (-i.weight, i.term.casefold()))
    return [i.term for i in ordered[:limit]]


def legislator_terms(leg: Legislator, weight: float, source: str) -> list[KeyItem]:
    """Full name plus the spoken forms a chair uses ("Senator Dismang")."""
    out = [KeyItem(leg.full_name, weight, source)]
    last = leg.last_name or (leg.full_name.split()[-1] if leg.full_name else "")
    if last:
        title = {"S": "Senator", "H": "Representative"}.get((leg.chamber or "").upper()[:1])
        if title:
            out.append(KeyItem(f"{title} {last}", weight - 0.5, source))
        out.append(KeyItem(last, weight - 1, source))
    return out


def _bill_label(bill: Bill) -> str:
    return " ".join(bill.bill_id.split())


async def _people_by_legislator(
    db: AsyncSession, legislator_ids: list[uuid.UUID]
) -> dict[uuid.UUID, Person]:
    if not legislator_ids:
        return {}
    rows = (
        (await db.execute(select(Person).where(Person.legislator_id.in_(legislator_ids))))
        .scalars()
        .all()
    )
    return {p.legislator_id: p for p in rows if p.legislator_id is not None}


async def _aliases(db: AsyncSession, person_ids: list[uuid.UUID]) -> dict[uuid.UUID, list[str]]:
    out: dict[uuid.UUID, list[str]] = {}
    if not person_ids:
        return out
    rows = (
        await db.execute(
            select(PersonAlias.person_id, PersonAlias.alias_text)
            .where(PersonAlias.person_id.in_(person_ids))
            .order_by(PersonAlias.alias_text)
        )
    ).all()
    for pid, text in rows:
        out.setdefault(pid, []).append(text)
    return out


async def _org_names(
    db: AsyncSession, person_ids: list[uuid.UUID], on: date
) -> dict[uuid.UUID, list[str]]:
    out: dict[uuid.UUID, list[str]] = {}
    if not person_ids:
        return out
    rows = (
        await db.execute(
            select(PersonAffiliation.person_id, Organization.name)
            .join(Organization, Organization.id == PersonAffiliation.organization_id)
            .where(PersonAffiliation.person_id.in_(person_ids), active_affiliation_clause(on))
            .order_by(Organization.name)
        )
    ).all()
    for pid, name in rows:
        lst = out.setdefault(pid, [])
        if name not in lst:
            lst.append(name)
    return out


async def build_context_pack(db: AsyncSession, meeting_id: uuid.UUID) -> dict | None:
    meeting = await db.get(ScheduledMeeting, meeting_id)
    if meeting is None:
        return None
    jurisdiction = meeting.jurisdiction
    meeting_day = meeting.meeting_date.date()
    items: list[KeyItem] = []
    cands: dict[str, PackCandidate] = {}

    def add_cand(key: str, cand: PackCandidate) -> None:
        cur = cands.get(key)
        if cur is None or cand.weight > cur.weight:
            if cur is not None:
                cand.org_names = list(dict.fromkeys([*cand.org_names, *cur.org_names]))
            cands[key] = cand

    committee: Committee | None = None
    if meeting.committee_id is not None:
        committee = await db.get(Committee, meeting.committee_id)
    if committee is not None:
        items.append(KeyItem(committee.name, WEIGHTS["chair"] + 1, "committee"))

    # 1. Committee roster.
    roster: list[tuple[CommitteeMember, Legislator]] = []
    if committee is not None:
        roster = list(
            (
                await db.execute(
                    select(CommitteeMember, Legislator)
                    .join(Legislator, Legislator.id == CommitteeMember.legislator_id)
                    .where(CommitteeMember.committee_id == committee.id)
                )
            ).all()
        )

    # 2. Agenda bills + sponsors (same (committee, calendar date) join as hearings.py).
    agenda_bills: list[Bill] = []
    if committee is not None:
        agenda_bills = list(
            (
                await db.execute(
                    select(Bill)
                    .join(CommitteeAgenda, CommitteeAgenda.bill_id == Bill.id)
                    .where(
                        CommitteeAgenda.committee_id == committee.id,
                        func.date(CommitteeAgenda.meeting_date) == func.date(meeting.meeting_date),
                        CommitteeAgenda.is_deferred.is_(False),
                    )
                    .order_by(CommitteeAgenda.item_order)
                )
            )
            .scalars()
            .unique()
        )
    sponsors: list[tuple[BillSponsor, Legislator]] = []
    if agenda_bills:
        sponsors = list(
            (
                await db.execute(
                    select(BillSponsor, Legislator)
                    .join(Legislator, Legislator.id == BillSponsor.legislator_id)
                    .where(BillSponsor.bill_id.in_([b.id for b in agenda_bills]))
                )
            ).all()
        )

    leg_ids = list({leg.id for _, leg in roster} | {leg.id for _, leg in sponsors})
    people_by_leg = await _people_by_legislator(db, leg_ids)

    for member, leg in roster:
        role = member.role if member.role in WEIGHTS else "member"
        w = WEIGHTS[role]
        items.extend(legislator_terms(leg, w, f"committee_{role}"))
        p = people_by_leg.get(leg.id)
        add_cand(
            f"leg:{leg.id}",
            PackCandidate(
                person_id=p.id if p else None,
                legislator_id=leg.id,
                canonical_name=p.canonical_name if p else leg.full_name,
                role=f"Committee {_ROLE_LABEL.get(role, 'Member')}",
                kind="legislator",
                weight=w,
            ),
        )

    for bill in agenda_bills:
        items.append(KeyItem(_bill_label(bill), WEIGHTS["bill"], "agenda_bill"))
    for sp, leg in sponsors:
        items.extend(legislator_terms(leg, WEIGHTS["sponsor"], "agenda_sponsor"))
        p = people_by_leg.get(leg.id)
        add_cand(
            f"leg:{leg.id}",
            PackCandidate(
                person_id=p.id if p else None,
                legislator_id=leg.id,
                canonical_name=p.canonical_name if p else leg.full_name,
                role=f"Bill {sp.sponsor_type or 'sponsor'}".strip(),
                kind="legislator",
                weight=WEIGHTS["sponsor"],
            ),
        )

    # 3. Recurring witnesses before this committee (prior meetings only).
    if committee is not None:
        prior_meetings = (
            select(ScheduledMeeting.id)
            .where(
                ScheduledMeeting.committee_id == committee.id,
                ScheduledMeeting.meeting_date < meeting.meeting_date,
            )
            .order_by(ScheduledMeeting.meeting_date.desc())
            .limit(RECURRING_LOOKBACK)
            .scalar_subquery()
        )
        rows = (
            await db.execute(
                select(TestimonyAppearance.person_id, Person)
                .join(Person, Person.id == TestimonyAppearance.person_id)
                .where(
                    TestimonyAppearance.scheduled_meeting_id.in_(prior_meetings),
                    Person.merged_into_person_id.is_(None),
                )
            )
        ).all()
        counts = Counter(pid for pid, _ in rows)
        persons = {p.id: p for _, p in rows}
        for pid, n in counts.items():
            p = persons[pid]
            w = WEIGHTS["witness"] + min(n, 20)
            items.append(KeyItem(p.canonical_name, w, "recurring_witness"))
            if p.legislator_id is None:
                add_cand(
                    f"person:{pid}",
                    PackCandidate(
                        person_id=pid,
                        legislator_id=None,
                        canonical_name=p.canonical_name,
                        role=f"Witness ({n} prior)",
                        kind=p.primary_kind,
                        weight=w,
                    ),
                )

    # 4. State agencies in this jurisdiction (names + acronyms).
    agencies = (
        (
            await db.execute(
                select(Organization).where(
                    Organization.jurisdiction == jurisdiction,
                    Organization.org_type.in_(("state_agency", "board_commission", "legislature")),
                )
            )
        )
        .scalars()
        .all()
    )
    for org in agencies:
        items.append(KeyItem(org.name, WEIGHTS["agency"], "agency"))
        for alias in org.aliases or []:
            items.append(KeyItem(alias, WEIGHTS["agency"] - 1, "agency"))

    # 5. Registered lobbyists active on the meeting date.
    lobbyists = (
        (
            await db.execute(
                select(Person)
                .join(PersonAffiliation, PersonAffiliation.person_id == Person.id)
                .where(
                    Person.jurisdiction == jurisdiction,
                    Person.merged_into_person_id.is_(None),
                    PersonAffiliation.rel_type == "registered_lobbyist_for",
                    active_affiliation_clause(meeting_day),
                )
                .order_by(Person.normalized_name)
                .distinct()
                .limit(MAX_LOBBYISTS)
            )
        )
        .scalars()
        .all()
    )
    for p in lobbyists:
        items.append(KeyItem(p.canonical_name, WEIGHTS["lobbyist"], "registered_lobbyist"))
        add_cand(
            f"person:{p.id}",
            PackCandidate(
                person_id=p.id,
                legislator_id=None,
                canonical_name=p.canonical_name,
                role="Registered lobbyist",
                kind="lobbyist",
                weight=WEIGHTS["lobbyist"],
            ),
        )

    person_ids = [c.person_id for c in cands.values() if c.person_id is not None]
    alias_map = await _aliases(db, person_ids)
    org_map = await _org_names(db, person_ids, meeting_day)
    for c in cands.values():
        if c.person_id is None:
            continue
        c.aliases = [
            a
            for a in alias_map.get(c.person_id, [])
            if normalize_name(a) != normalize_name(c.canonical_name)
        ]
        c.org_names = list(dict.fromkeys([*c.org_names, *org_map.get(c.person_id, [])]))
        # Learned ASR spellings are keyterms too (lower weight than the canonical).
        for a in c.aliases:
            items.append(KeyItem(a, c.weight - 2, "alias"))

    ordered = sorted(cands.values(), key=lambda c: (-c.weight, c.canonical_name.casefold()))
    return {
        "meeting_id": meeting.id,
        "committee_id": meeting.committee_id,
        "committee_name": committee.name if committee else None,
        "jurisdiction": jurisdiction,
        "date": meeting_day,
        "keyterms": rank_keyterms(items),
        "candidates": [
            {
                "person_id": c.person_id,
                "legislator_id": c.legislator_id,
                "canonical_name": c.canonical_name,
                "role": c.role,
                "kind": c.kind,
                "org_names": c.org_names,
                "aliases": c.aliases,
            }
            for c in ordered
        ],
    }


__all__ = ["KeyItem", "build_context_pack", "legislator_terms", "rank_keyterms"]
