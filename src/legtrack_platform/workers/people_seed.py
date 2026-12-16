"""Proactive People DB seeder (Public scope). Arkansas first; states plug in.

    python -m legtrack_platform.workers.people_seed                 # dry run (default)
    python -m legtrack_platform.workers.people_seed --apply
    python -m legtrack_platform.workers.people_seed --apply \\
        --lobbyists-csv sos_lobbyists.csv --agencies-file agency_leaders.csv

Designed for `stategov-workers-1` (`--memory=2g --cpus=2`): streams source
rows, one transaction per run, idempotent (a second --apply writes nothing
new). Dry run executes the same code and rolls back, so its counts are exact.

Steps:
 1. Legislators -> people (kind legislator, verified) + current committee
    seats -> person_affiliations (committee_chair / committee_member). Seats
    no longer on the roster are closed (valid_to), never deleted.
 2. Lobbyist registrations -> people (lobbyist) + `employee` affiliation to
    the lobbyist's own firm + one `registered_lobbyist_for` per disclosed
    client. Adapters: SOS CSV export, SOS export URL, the existing
    `stakeholder_registrations` table.
 3. Agency directory -> organizations (curated AR core list, no people) +
    sourced leadership rows from a JSON / CSV / HTML directory adapter.

Every write carries its source_type + source_url; leadership and
registrations also leave a `person_evidence` receipt.
"""

from __future__ import annotations

import argparse
import asyncio
import csv
import io
import json
import logging
import re
import uuid
from collections.abc import Iterable, Iterator
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Protocol

from bs4 import BeautifulSoup
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import (
    Committee,
    CommitteeMember,
    Legislator,
    Organization,
    PersonAffiliation,
    Session,
    StakeholderRegistration,
)
from ..people_identity import normalize_name
from ..people_store import (
    add_alias,
    record_evidence,
    upsert_affiliation,
    upsert_org,
    upsert_person,
)

log = logging.getLogger(__name__)

ROSTER_SOURCE = "arkleg_committee_roster"
LEGISLATOR_SOURCE = "arkleg_legislators"


@dataclass
class SeedStats:
    people_created: int = 0
    people_seen: int = 0
    orgs_seen: int = 0
    affiliations_created: int = 0
    affiliations_closed: int = 0
    aliases_created: int = 0
    evidence_written: int = 0
    skipped: list[str] = field(default_factory=list)

    def as_dict(self) -> dict:
        d = dict(self.__dict__)
        d["skipped"] = len(self.skipped)
        return d


def _clean(value: object) -> str:
    return " ".join(str(value or "").split())


def _parse_date(value: object) -> date | None:
    text = _clean(value)
    if not text:
        return None
    for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%m/%d/%y", "%Y/%m/%d", "%m-%d-%Y"):
        try:
            return datetime.strptime(text[:10] if fmt == "%Y-%m-%d" else text, fmt).date()
        except ValueError:
            continue
    return None


def _norm_headers(row: dict) -> dict[str, str]:
    return {re.sub(r"[^a-z0-9]", "", (k or "").lower()): _clean(v) for k, v in row.items() if k}


def _first(row: dict[str, str], *keys: str) -> str:
    for k in keys:
        if row.get(k):
            return row[k]
    return ""


# ---------------------------------------------------------------------------
# 1. Legislators + committee seats
# ---------------------------------------------------------------------------

_CHAIR_ROLES = {"chair": "Chair", "co_chair": "Co-Chair", "vice_chair": "Vice Chair"}


def chamber_org_name(chamber: str | None) -> str | None:
    c = (chamber or "").upper()[:1]
    return {"S": "Arkansas Senate", "H": "Arkansas House of Representatives"}.get(c)


def _title_ref(leg: Legislator) -> str | None:
    last = leg.last_name or (leg.full_name.split()[-1] if leg.full_name else "")
    title = {"S": "Senator", "H": "Representative"}.get((leg.chamber or "").upper()[:1])
    return f"{title} {last}" if title and last else None


async def _latest_session(db: AsyncSession, jurisdiction: str) -> Session | None:
    return (
        await db.execute(
            select(Session)
            .where(Session.jurisdiction == jurisdiction)
            .order_by(Session.year.desc(), Session.start_date.desc().nulls_last())
            .limit(1)
        )
    ).scalar_one_or_none()


async def sync_legislators(db: AsyncSession, jurisdiction: str, stats: SeedStats) -> None:
    legs = (
        (await db.execute(select(Legislator).where(Legislator.jurisdiction == jurisdiction)))
        .scalars()
        .all()
    )
    person_by_leg: dict[uuid.UUID, uuid.UUID] = {}
    for leg in legs:
        person, created = await upsert_person(
            db,
            leg.full_name,
            primary_kind="legislator",
            jurisdiction=jurisdiction,
            legislator_id=leg.id,
            verification_status="verified",
            source=LEGISLATOR_SOURCE,
        )
        stats.people_seen += 1
        stats.people_created += int(created)
        person_by_leg[leg.id] = person.id
        if leg.sponsor_name:
            stats.aliases_created += int(
                await add_alias(db, person.id, leg.sponsor_name, "formal", LEGISLATOR_SOURCE)
            )
        if ref := _title_ref(leg):
            stats.aliases_created += int(
                await add_alias(db, person.id, ref, "title_ref", LEGISLATOR_SOURCE)
            )

    # Current committee seats: the roster table is the live roster.
    session = await _latest_session(db, jurisdiction)
    if session is None:
        return
    seats = (
        await db.execute(
            select(CommitteeMember, Committee)
            .join(Committee, Committee.id == CommitteeMember.committee_id)
            .where(Committee.session_id == session.id)
        )
    ).all()
    chamber_orgs: dict[str, uuid.UUID] = {}
    seen: set[tuple[uuid.UUID, uuid.UUID, str]] = set()
    for member, committee in seats:
        pid = person_by_leg.get(member.legislator_id)
        if pid is None:
            continue
        parent_id = None
        if (cname := chamber_org_name(committee.chamber)) is not None:
            if cname not in chamber_orgs:
                chamber_orgs[cname] = (
                    await upsert_org(db, cname, org_type="legislature", jurisdiction=jurisdiction)
                ).id
            parent_id = chamber_orgs[cname]
        org = await upsert_org(
            db,
            committee.name,
            org_type="legislature",
            jurisdiction=jurisdiction,
            parent_org_id=parent_id,
        )
        stats.orgs_seen += 1
        rel = "committee_chair" if member.role in _CHAIR_ROLES else "committee_member"
        title = _CHAIR_ROLES.get(member.role, "Member")
        seen.add((pid, org.id, rel))
        stats.affiliations_created += int(
            await upsert_affiliation(
                db,
                person_id=pid,
                organization_id=org.id,
                rel_type=rel,
                role_title=title,
                jurisdiction=jurisdiction,
                source_type=ROSTER_SOURCE,
                source_url="https://www.arkleg.state.ar.us/Committees",
            )
        )

    # Close roster-sourced seats that are no longer on the roster.
    open_rows = (
        (
            await db.execute(
                select(PersonAffiliation).where(
                    PersonAffiliation.jurisdiction == jurisdiction,
                    PersonAffiliation.source_type == ROSTER_SOURCE,
                    PersonAffiliation.valid_to.is_(None),
                )
            )
        )
        .scalars()
        .all()
    )
    today = datetime.now(UTC).date()
    for aff in open_rows:
        if (aff.person_id, aff.organization_id, aff.rel_type) not in seen and seats:
            await db.execute(
                update(PersonAffiliation)
                .where(PersonAffiliation.id == aff.id)
                .values(valid_to=max(today, aff.valid_from or today))
            )
            stats.affiliations_closed += 1


# ---------------------------------------------------------------------------
# 2. Lobbyist registrations
# ---------------------------------------------------------------------------


@dataclass
class ClientDisclosure:
    name: str
    org_type: str = "other"


@dataclass
class LobbyistRegistration:
    lobbyist_name: str
    employer: str | None  # the lobbyist's own firm / employer
    clients: list[ClientDisclosure]
    registration_year: int | None
    valid_from: date | None
    valid_to: date | None
    source_url: str | None
    source_type: str
    jurisdiction: str = "AR"


class LobbyistSource(Protocol):
    """One state's lobbyist registry. Implement `fetch` to plug in a state."""

    jurisdiction: str
    source_type: str

    async def fetch(self) -> list[LobbyistRegistration]: ...


_LOBBY_FIRM_HINT = re.compile(
    r"\b(consult\w*|strateg\w*|government relations|public affairs|advocacy group|"
    r"law firm|pllc|llp|partners|lobby\w*|associates)\b",
    re.I,
)


def guess_org_type(name: str) -> str:
    n = name.lower()
    if re.search(r"\b(university|college|community college)\b", n):
        return "university"
    if re.search(
        r"\b(association|assn|federation|league|alliance|coalition|council|society|chamber of commerce)\b",
        n,
    ):
        return "association"
    if re.search(r"\b(city of|county|town of|municipal)\b", n):
        return "municipality"
    if _LOBBY_FIRM_HINT.search(n):
        return "lobbying_firm"
    if re.search(r"\b(department|division|commission|agency|office of|authority)\b", n):
        return "state_agency" if "arkansas" in n else "other"
    if re.search(r"\b(inc|llc|corp|corporation|company|co\.)\b", n):
        return "corporation"
    return "other"


def parse_ar_sos_lobbyist_rows(
    rows: Iterable[dict], *, source_url: str | None = None, jurisdiction: str = "AR"
) -> list[LobbyistRegistration]:
    """Parse an AR SOS lobbyist registration / client disclosure export.

    Accepts one row per lobbyist-client pair (the SOS export shape) or one row
    per lobbyist with a delimited client list. Header names are normalized
    ("Lobbyist Name", "lobbyist_name", "LobbyistName" all work). Rows for the
    same (lobbyist, employer, year) are grouped. The employer (who pays the
    lobbyist) and the clients (on whose behalf they lobby) stay separate; a
    client equal to the employer is an in-house lobbyist and is kept as a
    client too, since the registration discloses it that way.
    """
    grouped: dict[tuple[str, str, int | None], LobbyistRegistration] = {}
    for raw in rows:
        row = _norm_headers(raw)
        name = _first(row, "lobbyistname", "lobbyist", "name", "registrantname", "fullname")
        if not name:
            first = _first(row, "lobbyistfirstname", "firstname", "first")
            last = _first(row, "lobbyistlastname", "lastname", "last")
            name = _clean(f"{first} {last}")
        if not name:
            continue
        employer = (
            _first(
                row, "employer", "lobbyistemployer", "firm", "firmname", "employername", "company"
            )
            or None
        )
        year_text = _first(row, "registrationyear", "year", "reportingyear")
        year = int(year_text) if year_text.isdigit() else None
        start = _parse_date(
            _first(row, "registrationdate", "begindate", "startdate", "datefiled", "effectivedate")
        )
        end = _parse_date(
            _first(row, "terminationdate", "enddate", "expirationdate", "terminateddate")
        )
        if year is None and start is not None:
            year = start.year
        if start is None and year is not None:
            start = date(year, 1, 1)
        if end is None and year is not None:
            end = date(year, 12, 31)
        url = _first(row, "sourceurl", "url", "link") or source_url
        key = (normalize_name(name), (employer or "").lower(), year)
        reg = grouped.get(key)
        if reg is None:
            reg = LobbyistRegistration(
                lobbyist_name=name,
                employer=employer,
                clients=[],
                registration_year=year,
                valid_from=start,
                valid_to=end,
                source_url=url,
                source_type="ar_sos_lobbyist_registration",
                jurisdiction=jurisdiction,
            )
            grouped[key] = reg
        client_field = _first(
            row,
            "client",
            "clientname",
            "principal",
            "principalname",
            "clients",
            "lobbyingfor",
            "represents",
        )
        names = re.split(r"\s*[;|\n]\s*", client_field) if client_field else []
        for cname in names:
            cname = _clean(cname)
            if cname and cname.lower() not in {c.name.lower() for c in reg.clients}:
                reg.clients.append(ClientDisclosure(cname, guess_org_type(cname)))
    return list(grouped.values())


@dataclass
class ArSosLobbyistCsv:
    """AR SOS lobbyist export saved to disk (CSV, UTF-8 or UTF-16)."""

    path: Path
    source_url: str | None = None
    jurisdiction: str = "AR"
    source_type: str = "ar_sos_lobbyist_registration"

    async def fetch(self) -> list[LobbyistRegistration]:
        raw = self.path.read_bytes()
        text = (
            raw.decode("utf-16")
            if raw[:2] in (b"\xff\xfe", b"\xfe\xff")
            else raw.decode("utf-8-sig")
        )
        return parse_ar_sos_lobbyist_rows(
            csv.DictReader(io.StringIO(text)),
            source_url=self.source_url or self.path.as_uri(),
            jurisdiction=self.jurisdiction,
        )


@dataclass
class ArSosLobbyistExportUrl:
    """A public SOS CSV export URL (configured by ops; no URL is assumed)."""

    url: str
    jurisdiction: str = "AR"
    source_type: str = "ar_sos_lobbyist_registration"

    async def fetch(self) -> list[LobbyistRegistration]:
        import httpx

        async with httpx.AsyncClient(timeout=60, follow_redirects=True) as client:
            resp = await client.get(
                self.url, headers={"User-Agent": "StateGov public-records seeder"}
            )
            resp.raise_for_status()
        return parse_ar_sos_lobbyist_rows(
            csv.DictReader(io.StringIO(resp.text)),
            source_url=self.url,
            jurisdiction=self.jurisdiction,
        )


AR_SOS_API_BASE = "https://api-ethics-disclosures.sos.arkansas.gov/api"
AR_SOS_PORTAL_BASE = "https://ethics-disclosures.sos.arkansas.gov"

_TITLE_PREFIX_RE = re.compile(
    r"^(?:mr|mrs|ms|miss|dr|prof|hon|rev|sen|rep|government)\.?\s+", re.I
)


def _format_ar_sos_person_name(item: dict) -> str:
    """Build 'First Last [Suffix]' from an AR SOS lobbyist record."""
    first = _clean(item.get("firstName"))
    last = _clean(item.get("lastName"))
    suffix = _clean(item.get("suffix"))
    if first and last:
        first = _TITLE_PREFIX_RE.sub("", first).strip()
        parts = [first, last]
        if suffix and suffix.lower() not in {"none", "n/a"}:
            parts.append(suffix)
        return _clean(" ".join(parts))
    raw = _clean(item.get("lobbyistName") or item.get("name"))
    if "," in raw:
        tail, head = (p.strip() for p in raw.split(",", 1))
        head = _TITLE_PREFIX_RE.sub("", head).strip()
        return _clean(f"{head} {tail}")
    return _TITLE_PREFIX_RE.sub("", raw).strip()


def _parse_iso_date(value: object) -> date | None:
    text = _clean(value)
    if not text:
        return None
    return _parse_date(text[:10])


def build_ar_sos_api_registrations(
    year: int,
    entries: list[dict],
    clients_by_guid: dict[str, list[dict]],
    employed_by_guid: dict[str, list[dict]],
    *,
    jurisdiction: str = "AR",
    source_type: str = "ar_sos_lobbyist_registration",
) -> list[LobbyistRegistration]:
    """Convert raw AR SOS public API records into LobbyistRegistration objects.

    Separates employer (for FIRM registrations) from disclosed clients
    (registered_lobbyist_for). Skips FIRM rows with zero listed employed
    individuals so LLCs are never minted as People.
    """
    out: list[LobbyistRegistration] = []
    for entry in entries:
        guid = _clean(entry.get("guid"))
        ftype = _clean(entry.get("filerTypeCode")).upper()
        source_url = (
            f"{AR_SOS_PORTAL_BASE}/public/lobbyist/lobbyistProfile?guid={guid}"
            if guid
            else f"{AR_SOS_PORTAL_BASE}/public/lobbyist"
        )
        raw_clients = clients_by_guid.get(guid, [])
        clients: list[ClientDisclosure] = []
        seen_clients: set[str] = set()
        client_starts: list[date] = []
        for c in raw_clients:
            cname = _clean(c.get("clientName"))
            if not cname or cname.casefold() in seen_clients:
                continue
            seen_clients.add(cname.casefold())
            clients.append(ClientDisclosure(cname, guess_org_type(cname)))
            if st := _parse_iso_date(c.get("affiliatedStartDate")):
                client_starts.append(st)

        term_date = _parse_iso_date(entry.get("terminationDate"))
        default_start = min(client_starts) if client_starts else date(year, 1, 1)
        default_end = term_date or date(year, 12, 31)

        if ftype == "FIRM" or _clean(entry.get("lobbyistType")).lower() == "firm":
            firm_name = _clean(entry.get("name")) or None
            for emp in employed_by_guid.get(guid, []):
                emp_name = _format_ar_sos_person_name(emp)
                if not emp_name:
                    continue
                emp_start = _parse_iso_date(emp.get("affiliatedStartDate")) or default_start
                emp_end = _parse_iso_date(emp.get("affiliatedEndDate")) or default_end
                out.append(
                    LobbyistRegistration(
                        lobbyist_name=emp_name,
                        employer=firm_name,
                        clients=list(clients),
                        registration_year=year,
                        valid_from=emp_start,
                        valid_to=emp_end,
                        source_url=source_url,
                        source_type=source_type,
                        jurisdiction=jurisdiction,
                    )
                )
        else:
            person_name = _format_ar_sos_person_name(entry)
            if not person_name:
                continue
            out.append(
                LobbyistRegistration(
                    lobbyist_name=person_name,
                    employer=None,
                    clients=clients,
                    registration_year=year,
                    valid_from=default_start,
                    valid_to=default_end,
                    source_url=source_url,
                    source_type=source_type,
                    jurisdiction=jurisdiction,
                )
            )
    return out


def export_registrations_csv(regs: Iterable[LobbyistRegistration], path: Path) -> int:
    """Write fetched registrations as a dated CSV snapshot (one row per lobbyist-client)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fields = [
        "Lobbyist Name",
        "Employer",
        "Client",
        "Registration Year",
        "Start Date",
        "End Date",
        "Source URL",
    ]
    rows_written = 0
    with path.open("w", newline="", encoding="utf-8") as fp:
        writer = csv.DictWriter(fp, fieldnames=fields)
        writer.writeheader()
        for r in regs:
            client_list = [c.name for c in r.clients] or [""]
            for cname in client_list:
                writer.writerow(
                    {
                        "Lobbyist Name": r.lobbyist_name,
                        "Employer": r.employer or "",
                        "Client": cname,
                        "Registration Year": r.registration_year or "",
                        "Start Date": r.valid_from.isoformat() if r.valid_from else "",
                        "End Date": r.valid_to.isoformat() if r.valid_to else "",
                        "Source URL": r.source_url or "",
                    }
                )
                rows_written += 1
    return rows_written


@dataclass
class ArSosLobbyistApi:
    """Live Arkansas Secretary of State Ethics Disclosure public REST adapter."""

    years: tuple[int, ...] = (2025, 2026)
    api_base: str = AR_SOS_API_BASE
    concurrency: int = 8
    export_csv: Path | None = None
    jurisdiction: str = "AR"
    source_type: str = "ar_sos_lobbyist_registration"

    async def _post_all_pages(
        self, client: object, path: str, payload: dict, *, page_size: int = 500
    ) -> list[dict]:
        items: list[dict] = []
        page = 1
        while True:
            resp = await client.post(  # type: ignore[attr-defined]
                f"{self.api_base.rstrip('/')}/{path}",
                json={**payload, "pageNumber": page, "pageSize": page_size},
            )
            resp.raise_for_status()
            data = (resp.json() or {}).get("data") or {}
            batch = data.get("items") or []
            items.extend(batch)
            total = int(data.get("totalItems") or (batch[0].get("totalRows") if batch else 0) or 0)
            if not batch or len(items) >= total or len(batch) < page_size:
                break
            page += 1
        return items

    async def fetch(self) -> list[LobbyistRegistration]:
        import httpx

        all_regs: list[LobbyistRegistration] = []
        sem = asyncio.Semaphore(max(1, self.concurrency))
        headers = {
            "Content-Type": "application/json",
            "User-Agent": "StateGov public-records seeder",
        }
        async with httpx.AsyncClient(timeout=30, headers=headers) as client:
            for year in self.years:
                entries = await self._post_all_pages(
                    client, "PublicLobbyist/GetPublicLobbyist", {"lobbyingYear": str(year)}
                )
                clients_by_guid: dict[str, list[dict]] = {}
                employed_by_guid: dict[str, list[dict]] = {}

                async def _fetch_clients(
                    guid: str, y: int, target: dict[str, list[dict]] = clients_by_guid
                ) -> None:
                    async with sem:
                        target[guid] = await self._post_all_pages(
                            client,
                            "PublicSiteProfile/GetPublicSiteProfileViewClientList",
                            {"filerRegistrationGuid": guid, "lobbyingYear": str(y)},
                            page_size=200,
                        )

                async def _fetch_employed(
                    guid: str, y: int, target: dict[str, list[dict]] = employed_by_guid
                ) -> None:
                    async with sem:
                        target[guid] = await self._post_all_pages(
                            client,
                            "PublicSiteProfile/GetPublicSiteProfileViewLobbyistList",
                            {"filerRegistrationGuid": guid, "lobbyingYear": str(y)},
                            page_size=200,
                        )

                tasks = []
                for e in entries:
                    guid = _clean(e.get("guid"))
                    if not guid:
                        continue
                    if int(e.get("noOfClients") or 0) > 0:
                        tasks.append(_fetch_clients(guid, year))
                    if (
                        _clean(e.get("filerTypeCode")).upper() == "FIRM"
                        and int(e.get("lobbyistEmployed") or 0) > 0
                    ):
                        tasks.append(_fetch_employed(guid, year))
                if tasks:
                    await asyncio.gather(*tasks)

                year_regs = build_ar_sos_api_registrations(
                    year,
                    entries,
                    clients_by_guid,
                    employed_by_guid,
                    jurisdiction=self.jurisdiction,
                    source_type=self.source_type,
                )
                log.info(
                    "ar_sos_api year=%d entries=%d registrations=%d",
                    year,
                    len(entries),
                    len(year_regs),
                )
                all_regs.extend(year_regs)

        if self.export_csv is not None:
            n = export_registrations_csv(all_regs, self.export_csv)
            log.info("ar_sos_api exported %d rows to %s", n, self.export_csv)
        return all_regs


@dataclass
class StakeholderRegistrationsSource:
    """Reuse lobbyist rows already imported into `stakeholder_registrations`."""

    db: AsyncSession
    jurisdiction: str = "AR"
    source_type: str = "stakeholder_registrations"

    async def fetch(self) -> list[LobbyistRegistration]:
        rows = (
            (
                await self.db.execute(
                    select(StakeholderRegistration).where(
                        StakeholderRegistration.kind == "lobbyist"
                    )
                )
            )
            .scalars()
            .all()
        )
        out = []
        for r in rows:
            year = r.registration_year
            out.append(
                LobbyistRegistration(
                    lobbyist_name=r.name,
                    employer=None,
                    clients=[ClientDisclosure(c, guess_org_type(c)) for c in (r.clients or [])],
                    registration_year=year,
                    valid_from=date(year, 1, 1) if year else None,
                    valid_to=date(year, 12, 31) if year else None,
                    source_url=r.source_url,
                    source_type=self.source_type,
                    jurisdiction=self.jurisdiction,
                )
            )
        return out


async def seed_lobbyists(
    db: AsyncSession, regs: Iterable[LobbyistRegistration], stats: SeedStats
) -> None:
    for reg in regs:
        person, created = await upsert_person(
            db,
            reg.lobbyist_name,
            primary_kind="lobbyist",
            jurisdiction=reg.jurisdiction,
            verification_status="verified",
            source=reg.source_type,
        )
        stats.people_seen += 1
        stats.people_created += int(created)
        if reg.employer:
            firm = await upsert_org(
                db,
                reg.employer,
                org_type=guess_org_type(reg.employer),
                jurisdiction=reg.jurisdiction,
            )
            stats.orgs_seen += 1
            stats.affiliations_created += int(
                await upsert_affiliation(
                    db,
                    person_id=person.id,
                    organization_id=firm.id,
                    rel_type="employee",
                    role_title="Lobbyist",
                    jurisdiction=reg.jurisdiction,
                    valid_from=reg.valid_from,
                    valid_to=reg.valid_to,
                    source_type=reg.source_type,
                    source_url=reg.source_url,
                )
            )
        for client in reg.clients:
            org = await upsert_org(
                db, client.name, org_type=client.org_type, jurisdiction=reg.jurisdiction
            )
            stats.orgs_seen += 1
            stats.affiliations_created += int(
                await upsert_affiliation(
                    db,
                    person_id=person.id,
                    organization_id=org.id,
                    rel_type="registered_lobbyist_for",
                    jurisdiction=reg.jurisdiction,
                    valid_from=reg.valid_from,
                    valid_to=reg.valid_to,
                    source_type=reg.source_type,
                    source_url=reg.source_url,
                )
            )
        await record_evidence(
            db,
            person_id=person.id,
            claim_kind="affiliation",
            claim_value={
                "registration_year": reg.registration_year,
                "employer": reg.employer,
                "clients": [c.name for c in reg.clients],
            },
            source_type=reg.source_type,
            source_url=reg.source_url,
            source_date=reg.valid_from,
            verification_state="verified",
        )
        stats.evidence_written += 1


# ---------------------------------------------------------------------------
# 3. Agency directory + legislative staff
# ---------------------------------------------------------------------------


@dataclass
class AgencySeed:
    name: str
    aliases: list[str]
    org_type: str = "state_agency"
    official_url: str | None = None
    parent: str | None = None


# Curated AR core directory: organizations only. People come from sourced
# directory files, never from this list. URLs only where they are the
# agency's own domain; None where not confirmed.
AR_CORE_AGENCIES: tuple[AgencySeed, ...] = (
    AgencySeed(
        "Arkansas Department of Human Services",
        ["DHS", "ADHS", "Human Services"],
        official_url="https://humanservices.arkansas.gov",
    ),
    AgencySeed(
        "Division of Medical Services",
        ["DMS", "Arkansas Medicaid", "Medicaid"],
        parent="Arkansas Department of Human Services",
    ),
    AgencySeed(
        "Arkansas Department of Education",
        ["ADE", "Department of Education"],
        official_url="https://ade.arkansas.gov",
    ),
    AgencySeed(
        "Division of Elementary and Secondary Education",
        ["DESE"],
        parent="Arkansas Department of Education",
    ),
    AgencySeed("Division of Higher Education", ["ADHE"], parent="Arkansas Department of Education"),
    AgencySeed(
        "Arkansas Department of Health",
        ["ADH", "Department of Health"],
        official_url="https://healthy.arkansas.gov",
    ),
    AgencySeed(
        "Arkansas Department of Finance and Administration",
        ["DFA"],
        official_url="https://www.dfa.arkansas.gov",
    ),
    AgencySeed(
        "Arkansas Department of Transportation",
        ["ARDOT", "AHTD"],
        official_url="https://www.ardot.gov",
    ),
    AgencySeed(
        "Arkansas Game and Fish Commission",
        ["AGFC", "Game and Fish"],
        org_type="board_commission",
        official_url="https://www.agfc.com",
    ),
    AgencySeed("Arkansas Department of Public Safety", ["DPS", "ADPS"]),
    AgencySeed(
        "Arkansas State Police",
        ["ASP", "State Police"],
        parent="Arkansas Department of Public Safety",
    ),
    AgencySeed("Arkansas Department of Corrections", ["ADC", "Department of Corrections"]),
    AgencySeed("Arkansas Department of Agriculture", ["Department of Agriculture"]),
    AgencySeed("Arkansas Department of Commerce", ["Department of Commerce"]),
    AgencySeed("Arkansas Department of Energy and Environment", ["E&E", "ADEQ"]),
    AgencySeed("Arkansas Department of Labor and Licensing", ["Labor and Licensing"]),
    AgencySeed(
        "Arkansas Department of Parks, Heritage and Tourism", ["Parks Heritage and Tourism"]
    ),
    AgencySeed("Arkansas Department of Veterans Affairs", ["ADVA"]),
    AgencySeed("Arkansas Department of the Military", ["Arkansas National Guard"]),
    AgencySeed("Arkansas Department of Inspector General", ["Inspector General"]),
    AgencySeed("Arkansas Department of Transformation and Shared Services", ["TSS"]),
    AgencySeed("Arkansas Insurance Department", ["AID"]),
    AgencySeed("Arkansas Public Service Commission", ["PSC"], org_type="board_commission"),
    AgencySeed("Arkansas Ethics Commission", ["Ethics Commission"], org_type="board_commission"),
    AgencySeed("Office of the Arkansas Attorney General", ["Attorney General", "AG's Office"]),
    AgencySeed(
        "Arkansas Secretary of State",
        ["SOS", "Secretary of State"],
        official_url="https://www.sos.arkansas.gov",
    ),
    AgencySeed("Office of the Governor of Arkansas", ["Governor's Office"]),
    AgencySeed(
        "Arkansas Senate",
        ["Senate"],
        org_type="legislature",
        official_url="https://www.arkleg.state.ar.us",
    ),
    AgencySeed(
        "Arkansas House of Representatives",
        ["House"],
        org_type="legislature",
        official_url="https://www.arkleg.state.ar.us",
    ),
    AgencySeed(
        "Bureau of Legislative Research",
        ["BLR"],
        org_type="legislature",
        official_url="https://www.arkleg.state.ar.us",
    ),
    AgencySeed("Arkansas Legislative Audit", ["ALA", "Legislative Audit"], org_type="legislature"),
    AgencySeed(
        "Arkansas Legislative Council",
        ["ALC"],
        org_type="legislature",
        official_url="https://www.arkleg.state.ar.us",
    ),
)


@dataclass
class LeaderRecord:
    person_name: str
    title: str
    agency: str
    source_url: str | None
    as_of: date | None = None
    agency_aliases: list[str] = field(default_factory=list)
    official_url: str | None = None
    org_type: str | None = None


class AgencyDirectorySource(Protocol):
    source_type: str

    def records(self) -> Iterator[LeaderRecord]: ...


_STAFF_ORGS = {
    "bureau of legislative research",
    "arkansas legislative audit",
    "arkansas senate",
    "arkansas house of representatives",
    "arkansas legislative council",
}


def leader_from_row(row: dict, default_source_url: str | None = None) -> LeaderRecord | None:
    r = _norm_headers(row)
    name = _first(r, "name", "personname", "fullname", "official", "leader", "director")
    title = _first(r, "title", "position", "role", "jobtitle")
    agency = _first(r, "agency", "agencyname", "organization", "department", "division", "office")
    if not (name and agency):
        return None
    aliases = [
        a for a in re.split(r"\s*[;|,]\s*", _first(r, "acronym", "aliases", "abbreviation")) if a
    ]
    return LeaderRecord(
        person_name=name,
        title=title or "Staff",
        agency=agency,
        source_url=_first(r, "sourceurl", "url", "source", "link") or default_source_url,
        as_of=_parse_date(_first(r, "asof", "date", "retrieved", "effectivedate")),
        agency_aliases=aliases,
        official_url=_first(r, "agencyurl", "website", "officialurl") or None,
        org_type=_first(r, "orgtype", "type") or None,
    )


@dataclass
class CsvDirectory:
    path: Path
    source_type: str = "agency_directory_csv"
    source_url: str | None = None

    def records(self) -> Iterator[LeaderRecord]:
        with self.path.open(newline="", encoding="utf-8-sig") as fh:
            for row in csv.DictReader(fh):
                if rec := leader_from_row(row, self.source_url):
                    yield rec


@dataclass
class JsonDirectory:
    """`[{"agency": ..., "name": ..., "title": ..., "source_url": ...}, ...]`
    or `{"agencies": [{"agency": ..., "acronym": ..., "leaders": [{name,title}], "source_url": ...}]}`."""

    path: Path
    source_type: str = "agency_directory_json"

    def records(self) -> Iterator[LeaderRecord]:
        data = json.loads(self.path.read_text(encoding="utf-8"))
        if isinstance(data, dict):
            for ag in data.get("agencies", []):
                for leader in ag.get("leaders", []):
                    row = {**{k: v for k, v in ag.items() if k != "leaders"}, **leader}
                    if isinstance(row.get("acronym"), list):
                        row["acronym"] = ";".join(row["acronym"])
                    if rec := leader_from_row(row):
                        yield rec
        else:
            for row in data:
                if rec := leader_from_row(row):
                    yield rec


@dataclass
class HtmlTableDirectory:
    """Any public HTML directory laid out as a table with Name / Title /
    Agency-ish headers (transparency portal, BLR staff page saved to disk)."""

    html: str
    source_url: str | None
    default_agency: str | None = None
    source_type: str = "agency_directory_html"

    def records(self) -> Iterator[LeaderRecord]:
        soup = BeautifulSoup(self.html, "html.parser")
        for table in soup.find_all("table"):
            header_row = table.find("tr")
            if header_row is None:
                continue
            headers = [_clean(th.get_text()) for th in header_row.find_all(["th", "td"])]
            for tr in header_row.find_next_siblings("tr"):
                cells = [_clean(td.get_text()) for td in tr.find_all(["td", "th"])]
                if len(cells) != len(headers):
                    continue
                row = dict(zip(headers, cells, strict=True))
                if self.default_agency and not any(
                    k in _norm_headers(row)
                    for k in (
                        "agency",
                        "agencyname",
                        "organization",
                        "department",
                        "division",
                        "office",
                    )
                ):
                    row["agency"] = self.default_agency
                if rec := leader_from_row(row, self.source_url):
                    yield rec


async def seed_core_agencies(
    db: AsyncSession,
    jurisdiction: str,
    stats: SeedStats,
    agencies: Iterable[AgencySeed] = AR_CORE_AGENCIES,
) -> dict[str, Organization]:
    out: dict[str, Organization] = {}
    pending = list(agencies)
    # Parents first so children can point at them.
    pending.sort(key=lambda a: a.parent is not None)
    for ag in pending:
        parent_id = out[ag.parent].id if ag.parent and ag.parent in out else None
        org = await upsert_org(
            db,
            ag.name,
            org_type=ag.org_type,
            jurisdiction=jurisdiction,
            aliases=ag.aliases,
            official_url=ag.official_url,
            parent_org_id=parent_id,
        )
        out[ag.name] = org
        stats.orgs_seen += 1
    return out


def _leader_kind(rec: LeaderRecord, org_type: str) -> tuple[str, str]:
    """(person kind, rel_type) for a directory row."""
    if org_type == "legislature" or rec.agency.lower() in _STAFF_ORGS:
        return "legislative_staff", "staff"
    if org_type == "board_commission" and re.search(
        r"\b(commissioner|board member|member)\b", rec.title, re.I
    ):
        return "agency_official", "board_member"
    return "agency_official", "employee"


async def seed_directory(
    db: AsyncSession, source: AgencyDirectorySource, jurisdiction: str, stats: SeedStats
) -> None:
    for rec in source.records():
        org_type = rec.org_type or guess_org_type(rec.agency)
        if org_type == "other":
            org_type = "state_agency"  # a leadership directory lists agencies
        org = await upsert_org(
            db,
            rec.agency,
            org_type=org_type,
            jurisdiction=jurisdiction,
            aliases=rec.agency_aliases,
            official_url=rec.official_url,
        )
        stats.orgs_seen += 1
        kind, rel = _leader_kind(rec, org.org_type)
        person, created = await upsert_person(
            db,
            rec.person_name,
            primary_kind=kind,
            jurisdiction=jurisdiction,
            verification_status="verified" if rec.source_url else "inferred",
            source=source.source_type,
        )
        stats.people_seen += 1
        stats.people_created += int(created)
        stats.affiliations_created += int(
            await upsert_affiliation(
                db,
                person_id=person.id,
                organization_id=org.id,
                rel_type=rel,
                role_title=rec.title,
                jurisdiction=jurisdiction,
                valid_from=rec.as_of,
                source_type=source.source_type,
                source_url=rec.source_url,
            )
        )
        await record_evidence(
            db,
            person_id=person.id,
            claim_kind="role",
            claim_value={"title": rec.title, "org": org.name},
            source_type=source.source_type,
            source_url=rec.source_url,
            source_date=rec.as_of,
            excerpt=f"{rec.person_name}, {rec.title}, {rec.agency}",
            verification_state="verified" if rec.source_url else "inferred",
        )
        stats.evidence_written += 1


def directory_from_path(path: Path, source_url: str | None = None) -> AgencyDirectorySource:
    suffix = path.suffix.lower()
    if suffix == ".json":
        return JsonDirectory(path)
    if suffix in (".html", ".htm"):
        return HtmlTableDirectory(path.read_text(encoding="utf-8", errors="replace"), source_url)
    return CsvDirectory(path, source_url=source_url)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


async def run(
    db: AsyncSession,
    *,
    jurisdiction: str = "AR",
    legislators: bool = True,
    curated_agencies: bool = True,
    registrations_table: bool = True,
    lobbyist_sources: Iterable[LobbyistSource] = (),
    directories: Iterable[AgencyDirectorySource] = (),
) -> SeedStats:
    stats = SeedStats()
    if curated_agencies and jurisdiction == "AR":
        await seed_core_agencies(db, jurisdiction, stats)
    if legislators:
        await sync_legislators(db, jurisdiction, stats)
    sources = list(lobbyist_sources)
    if registrations_table and jurisdiction == "AR":
        sources.append(StakeholderRegistrationsSource(db, jurisdiction))
    for src in sources:
        await seed_lobbyists(db, await src.fetch(), stats)
    for d in directories:
        await seed_directory(db, d, jurisdiction, stats)
    await db.flush()
    return stats


async def _main(args: argparse.Namespace) -> SeedStats:
    from ..db import sessionmaker

    lobby: list[LobbyistSource] = [ArSosLobbyistCsv(Path(p)) for p in args.lobbyists_csv]
    lobby += [ArSosLobbyistExportUrl(u) for u in args.lobbyists_url]
    if args.ar_sos_years:
        years = tuple(int(y.strip()) for y in args.ar_sos_years.split(",") if y.strip())
        export_path = Path(args.export_lobbyists_csv) if args.export_lobbyists_csv else None
        lobby.append(
            ArSosLobbyistApi(
                years=years,
                export_csv=export_path,
                jurisdiction=args.jurisdiction.upper(),
            )
        )
    dirs = [directory_from_path(Path(p), args.directory_source_url) for p in args.agencies_file]
    async with sessionmaker()() as db:
        stats = await run(
            db,
            jurisdiction=args.jurisdiction.upper(),
            legislators=not args.skip_legislators,
            curated_agencies=not args.skip_curated_agencies,
            registrations_table=not args.skip_registrations_table,
            lobbyist_sources=lobby,
            directories=dirs,
        )
        if args.apply:
            await db.commit()
        else:
            await db.rollback()
    return stats


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    mode = p.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true", default=True, help="roll back (default)")
    mode.add_argument("--apply", action="store_true", help="commit the writes")
    p.add_argument("--jurisdiction", default="AR")
    p.add_argument("--lobbyists-csv", action="append", default=[], metavar="PATH")
    p.add_argument("--lobbyists-url", action="append", default=[], metavar="URL")
    p.add_argument(
        "--ar-sos-years",
        default="",
        metavar="YEARS",
        help="comma-separated years (e.g. 2025,2026) to pull live from AR SOS Ethics Disclosure API",
    )
    p.add_argument(
        "--export-lobbyists-csv",
        default=None,
        metavar="PATH",
        help="optional path to save a CSV snapshot when using --ar-sos-years",
    )
    p.add_argument(
        "--agencies-file",
        action="append",
        default=[],
        metavar="PATH",
        help=".csv / .json / .html leadership or staff directory",
    )
    p.add_argument(
        "--directory-source-url",
        default=None,
        help="public URL the --agencies-file was saved from (receipt)",
    )
    p.add_argument("--skip-legislators", action="store_true")
    p.add_argument("--skip-curated-agencies", action="store_true")
    p.add_argument("--skip-registrations-table", action="store_true")
    return p


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(message)s")
    args = build_parser().parse_args(argv)
    stats = asyncio.run(_main(args))
    log.info(
        "people_seed %s %s", "APPLIED" if args.apply else "DRY RUN", json.dumps(stats.as_dict())
    )


if __name__ == "__main__":
    main()
