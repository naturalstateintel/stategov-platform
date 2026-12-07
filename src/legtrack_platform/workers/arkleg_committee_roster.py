"""ArkLeg committee-roster scraper.

Committee membership (who sits on each committee + their role) is NOT in the
ArkLeg FTP feed — it lives on the public web roster pages:

    /Committees/List?type=<type>&ddBienniumSession=<biennium>/<session> → codes
    /Committees/Roster?code=<code>&ddBienniumSession=...                → members

The List page is SEGMENTED BY TYPE — the default view returns Joint committees
only, so the standing House/Senate committees (Education, Judiciary, …) are
invisible unless you fetch each type (Joint / Senate / House / Task Force) and
aggregate. Missing that segmentation is why only the ~17 joint committees had
rosters; everything standing was silently absent from the scrape.

We match each scraped committee to a DB row by its ArkLeg CODE first (the web
`code=` equals `committees.arkleg_committee_id`), falling back to normalized
name. Each roster row is three gridcells: role (col 1), chamber (col 2), and the
member cell (col 3) whose anchor TEXT is the legislator's full name. We resolve
that full name to a platform legislator by EXACT (case-insensitive) full_name
match, then by surname+chamber when that pair is unique; members we can't
resolve unambiguously are skipped, never guessed (canonical-fact / trust
contract — a wrong committee assignment is worse than a missing one).

Rosters are per SESSION. ArkLeg serves a different roster for each session of
a biennium (the 2026 fiscal session ALC lists two co-chairs, the 2025 regular
session lists one), and our committee rows are per session too. Each Arkansas
session is scraped with its own `ddBienniumSession` and written only to that
session's committee rows. Before 2026-10-26 one 2025R scrape was written to
whichever session's row happened to share the committee name, so the same
roster bled across 2025R, 2026F, 2026S1 and 2027R.

Changes are reconciled, not overwritten: each added, removed or changed seat
is written to `committee_member_history` with its old and new role and chamber
(repo reconciliation policy).

Mirrors arkleg_html_calendar.py (httpx fetch + BeautifulSoup parse).
"""

from __future__ import annotations

import asyncio
import logging
import re
from dataclasses import dataclass

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from ..models import Committee, Legislator, Session

logger = logging.getLogger(__name__)

_ARKLEG_BASE = "https://arkleg.state.ar.us"
_DEFAULT_SESSION = "2025/2025R"
_AUDIT_SOURCE = "arkleg_roster"
# Pause between live roster fetches; a full run is a few hundred pages.
_FETCH_PAUSE_S = 0.25
_SESSION_CODE_RE = re.compile(r"(\d{4})(R|F|S\d+)")
_NORMALIZE_WS = re.compile(r"\s+")

# ArkLeg's committee List page is filtered by type; the default view is Joint
# only. Fetch every active type so standing House/Senate committees are scraped.
_COMMITTEE_TYPES = ("Joint", "Senate", "House", "Task Force")

# Generational suffixes dropped when deriving a surname for the fallback match.
_NAME_SUFFIXES = {"JR", "SR", "II", "III", "IV", "V"}


@dataclass(frozen=True)
class RosterMember:
    full_name: str
    role: str  # chair | vice_chair | co_chair | member
    chamber: str | None  # 'H' | 'S' | None


def _normalize_name(name: str) -> str:
    return _NORMALIZE_WS.sub(" ", name.strip()).upper()


def _norm_role(raw: str) -> str:
    r = raw.strip().lower()
    if "co-chair" in r or "co chair" in r:
        return "co_chair"
    if "vice" in r:
        return "vice_chair"
    if "chair" in r:
        return "chair"
    return "member"


def _norm_chamber(raw: str) -> str | None:
    r = raw.strip().lower()
    if r.startswith("senate") or r.startswith("senator") or r == "s":
        return "S"
    if r.startswith("house") or r.startswith("representative") or r == "h":
        return "H"
    return None


def biennium_param(session_code: str) -> str | None:
    """ArkLeg's `ddBienniumSession` value for a platform session code.

    A biennium starts in the odd year: 2025R -> 2025/2025R, 2026F ->
    2025/2026F, 2026S1 -> 2025/2026S1. Codes ArkLeg doesn't use return None.
    """
    m = _SESSION_CODE_RE.fullmatch(session_code.strip())
    if not m:
        return None
    year = int(m.group(1))
    return f"{year if year % 2 else year - 1}/{session_code.strip()}"


def _surname_key(full_name: str) -> str | None:
    """Best-effort surname (UPPER) from a roster full name, for the
    surname+chamber fallback. Drops a trailing generational suffix (Jr./III).
    Returns None if nothing usable remains."""
    parts = [p for p in _NORMALIZE_WS.sub(" ", full_name.strip()).split(" ") if p]
    while parts and parts[-1].rstrip(".").upper() in _NAME_SUFFIXES:
        parts.pop()
    return parts[-1].upper() if parts else None


def parse_committee_list(html: str) -> list[tuple[str, str]]:
    """Return [(code, committee_name)] from the committee List page."""
    soup = BeautifulSoup(html, "html.parser")
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for a in soup.select('a[href*="/Committees/Detail"]'):
        href = a.get("href", "")
        m = re.search(r"[?&]code=([^&]+)", href)
        if not m:
            continue
        code = m.group(1)
        name = a.get_text(strip=True)
        if not name or code in seen:
            continue
        seen.add(code)
        out.append((code, name))
    return out


def parse_roster(html: str) -> list[RosterMember]:
    """Return the members on a committee Roster page (deduped by full name)."""
    soup = BeautifulSoup(html, "html.parser")
    members: list[RosterMember] = []
    seen: set[str] = set()
    for a in soup.select('a[href*="/Legislators/Detail"]'):
        full_name = _NORMALIZE_WS.sub(" ", a.get_text(" ", strip=True)).strip()
        if not full_name:
            continue
        cell = a.find_parent(attrs={"role": "gridcell"})
        row = cell.find_parent() if cell is not None else None
        role_raw = ""
        chamber_raw = ""
        title_raw = ""
        if row is not None:
            for gc in row.find_all(attrs={"role": "gridcell"}):
                idx = gc.get("aria-colindex")
                txt = gc.get_text(" ", strip=True)
                if idx == "1":
                    role_raw = txt
                elif idx == "2":
                    chamber_raw = txt
                elif idx == "3":
                    title_raw = txt
        key = _normalize_name(full_name)
        if key in seen:
            continue
        seen.add(key)
        # The chamber column is only filled on the first row of each chamber
        # group; the member cell's title ("Senator" / "Representative") is on
        # every row, so it fills the gaps.
        members.append(
            RosterMember(
                full_name=full_name,
                role=_norm_role(role_raw),
                chamber=_norm_chamber(chamber_raw) or _norm_chamber(title_raw),
            )
        )
    return members


async def _fetch(client: httpx.AsyncClient, path: str, params: dict) -> str:
    resp = await client.get(f"{_ARKLEG_BASE}{path}", params=params)
    resp.raise_for_status()
    return resp.text


async def _arkleg_sessions(db: AsyncSession) -> list[tuple[object, str, str]]:
    """[(session_id, platform code, ArkLeg biennium param)] for every Arkansas
    session that has committee rows and a code ArkLeg understands."""
    rows = (
        await db.execute(
            select(Session.id, Session.code)
            .where(Session.jurisdiction == "AR")
            .where(select(Committee.id).where(Committee.session_id == Session.id).exists())
            .order_by(Session.code)
        )
    ).all()
    out = []
    for sid, code in rows:
        param = biennium_param(code)
        if param is not None:
            out.append((sid, code, param))
    return out


async def _reconcile_committee(
    db: AsyncSession,
    committee_id: object,
    resolved: list[tuple[object, str, str | None]],
    source_url: str,
) -> int:
    """Make one committee's seats match the scraped roster, writing every
    added, removed or changed seat to committee_member_history first.
    Returns the number of seats changed."""
    current = {
        str(lid): (role, chamber)
        for lid, role, chamber in (
            await db.execute(
                text(
                    "SELECT legislator_id, role, chamber FROM committee_members "
                    "WHERE committee_id = :cid"
                ),
                {"cid": str(committee_id)},
            )
        ).all()
    }
    scraped = {str(lid): (role, chamber) for lid, role, chamber in resolved}
    changes: list[dict] = []
    for lid, (role, chamber) in scraped.items():
        old = current.get(lid)
        if old is None:
            changes.append(
                {
                    "lid": lid,
                    "change": "added",
                    "old_role": None,
                    "new_role": role,
                    "old_chamber": None,
                    "new_chamber": chamber,
                }
            )
        elif old != (role, chamber):
            changes.append(
                {
                    "lid": lid,
                    "change": "changed",
                    "old_role": old[0],
                    "new_role": role,
                    "old_chamber": old[1],
                    "new_chamber": chamber,
                }
            )
    for lid, (role, chamber) in current.items():
        if lid not in scraped:
            changes.append(
                {
                    "lid": lid,
                    "change": "removed",
                    "old_role": role,
                    "new_role": None,
                    "old_chamber": chamber,
                    "new_chamber": None,
                }
            )

    for ch in changes:
        await db.execute(
            text(
                "INSERT INTO committee_member_history "
                "  (committee_id, legislator_id, change, old_role, new_role, "
                "   old_chamber, new_chamber, source, source_url) "
                "VALUES (:cid, :lid, :change, :old_role, :new_role, "
                "        :old_chamber, :new_chamber, :source, :url)"
            ),
            {**ch, "cid": str(committee_id), "source": _AUDIT_SOURCE, "url": source_url},
        )
        if ch["change"] == "removed":
            await db.execute(
                text(
                    "DELETE FROM committee_members "
                    "WHERE committee_id = :cid AND legislator_id = :lid"
                ),
                {"cid": str(committee_id), "lid": ch["lid"]},
            )
        else:
            await db.execute(
                text(
                    "INSERT INTO committee_members "
                    "  (committee_id, legislator_id, role, chamber) "
                    "VALUES (:cid, :lid, :role, :chamber) "
                    "ON CONFLICT (committee_id, legislator_id) DO UPDATE "
                    "  SET role = EXCLUDED.role, chamber = EXCLUDED.chamber"
                ),
                {
                    "cid": str(committee_id),
                    "lid": ch["lid"],
                    "role": ch["new_role"],
                    "chamber": ch["new_chamber"],
                },
            )
    # Every seat on a reconciled roster was confirmed now ("last updated").
    await db.execute(
        text("UPDATE committee_members SET synced_at = now() WHERE committee_id = :cid"),
        {"cid": str(committee_id)},
    )
    return len(changes)


async def ingest_committee_rosters(
    db: AsyncSession,
    *,
    session_code: str | None = None,
    list_fetcher=None,
    roster_fetcher=None,
) -> int:
    """Scrape committee rosters per session and reconcile committee_members
    for matched committees. `session_code` limits the run to one session
    (platform code like "2026F", or the ArkLeg form "2025/2026F"); by default
    every Arkansas session with committee rows is scraped.
    `list_fetcher(committee_type, param)` / `roster_fetcher(code, param)` are
    injectable for tests (`param` is the ArkLeg ddBienniumSession); default to
    live ArkLeg over httpx.
    Returns members written for the matched committees.

    Resolution rules (trust contract):
      - each session is scraped with its own ddBienniumSession and written only
        to that session's committee rows. A session ArkLeg lists no committees
        for (e.g. a General Assembly that hasn't organized yet) is left as is.
      - the committee List is fetched per type (Joint/Senate/House/Task Force)
        and aggregated (dedupe by code) — otherwise standing committees are
        never scraped.
      - committee matched to the session's row by ArkLeg CODE
        (== arkleg_committee_id, unique per session), falling back to EXACT
        normalized name within the session; else skipped.
      - member matched to a legislator by EXACT case-insensitive full_name, then
        by surname+chamber when that pair is unique; ambiguous or unmatched
        names are skipped (logged), never guessed.
      - a roster page that parses to no members never empties a committee.
    """
    owns_client = list_fetcher is None or roster_fetcher is None
    client: httpx.AsyncClient | None = None
    if owns_client:
        client = httpx.AsyncClient(timeout=30.0, follow_redirects=True)

    try:
        sessions = await _arkleg_sessions(db)
        if session_code is not None:
            want = session_code.strip().split("/")[-1]
            sessions = [s for s in sessions if s[1] == want]

        # legislator lookups: exact full_name (+ ambiguity), and surname+chamber
        # (unique pairs only) as a safe fallback for name-format drift.
        leg_rows = (
            await db.execute(
                select(
                    Legislator.id,
                    Legislator.full_name,
                    Legislator.last_name,
                    Legislator.chamber,
                )
            )
        ).all()
        leg_by_name: dict[str, object] = {}
        name_ambiguous: set[str] = set()
        leg_by_surname_ch: dict[tuple[str, str], object] = {}
        surname_ch_ambiguous: set[tuple[str, str]] = set()
        for lid, lname, llast, lch in leg_rows:
            k = _normalize_name(lname)
            if k in leg_by_name:
                name_ambiguous.add(k)
            else:
                leg_by_name[k] = lid
            surname = (llast or "").strip().upper()
            ch = _norm_chamber(lch or "")
            if surname and ch:
                pair = (surname, ch)
                if pair in leg_by_surname_ch:
                    surname_ch_ambiguous.add(pair)
                else:
                    leg_by_surname_ch[pair] = lid
        for pair in surname_ch_ambiguous:
            leg_by_surname_ch.pop(pair, None)

        def _resolve_member(m: RosterMember) -> object | None:
            k = _normalize_name(m.full_name)
            if k in leg_by_name and k not in name_ambiguous:
                return leg_by_name[k]
            surname = _surname_key(m.full_name)
            if surname and m.chamber:
                return leg_by_surname_ch.get((surname, m.chamber))  # None if absent/ambiguous
            return None

        async def _list(committee_type: str, param: str) -> str:
            if list_fetcher is not None:
                return await list_fetcher(committee_type, param)
            return await _fetch(
                client,
                "/Committees/List",
                {"type": committee_type, "ddBienniumSession": param},
            )

        async def _roster(code: str, param: str) -> str:
            if roster_fetcher is not None:
                return await roster_fetcher(code, param)
            await asyncio.sleep(_FETCH_PAUSE_S)
            return await _fetch(
                client,
                "/Committees/Roster",
                {"code": code, "ddBienniumSession": param},
            )

        written = 0
        changed = 0
        for session_id, code_s, param in sessions:
            # Aggregate committees across every type view (dedupe by code; first
            # type to list a code wins its name).
            committees_by_code: dict[str, str] = {}
            for ctype in _COMMITTEE_TYPES:
                try:
                    for code, cname in parse_committee_list(await _list(ctype, param)):
                        committees_by_code.setdefault(code, cname)
                except Exception as exc:  # one bad type view shouldn't sink the rest
                    logger.warning(
                        "committee list fetch failed for %s type=%s: %s", code_s, ctype, exc
                    )
            if not committees_by_code:
                logger.info(
                    "committee rosters: ArkLeg lists no committees for %s; left as is", code_s
                )
                continue

            # This session's committee rows, by code (unique per session) and name.
            comm_rows = (
                await db.execute(
                    select(Committee.id, Committee.arkleg_committee_id, Committee.name).where(
                        Committee.session_id == session_id
                    )
                )
            ).all()
            comm_by_code: dict[str, object] = {}
            comm_by_name: dict[str, object] = {}
            name_dupes: set[str] = set()
            for cid, ccode, cname in comm_rows:
                nk = _normalize_name(cname)
                if nk in comm_by_name:
                    name_dupes.add(nk)
                else:
                    comm_by_name[nk] = cid
                if ccode:
                    comm_by_code[ccode.strip()] = cid
            for nk in name_dupes:
                comm_by_name.pop(nk, None)

            skipped_committees = 0
            skipped_members = 0
            matched = 0
            for code, cname in committees_by_code.items():
                committee_id = comm_by_code.get(code.strip()) or comm_by_name.get(
                    _normalize_name(cname)
                )
                if committee_id is None:
                    skipped_committees += 1
                    continue
                try:
                    members = parse_roster(await _roster(code, param))
                except Exception as exc:  # one bad committee shouldn't sink the rest
                    logger.warning(
                        "roster fetch failed for %s %s (%s): %s", code_s, cname, code, exc
                    )
                    continue
                if not members:
                    logger.warning(
                        "roster for %s %s (%s) parsed empty; left as is", code_s, cname, code
                    )
                    continue
                matched += 1

                resolved: list[tuple[object, str, str | None]] = []
                for m in members:
                    legislator_id = _resolve_member(m)
                    if legislator_id is None:
                        skipped_members += 1
                        continue
                    resolved.append((legislator_id, m.role, m.chamber))

                source_url = (
                    f"{_ARKLEG_BASE}/Committees/Roster?code={code}&ddBienniumSession={param}"
                )
                changed += await _reconcile_committee(db, committee_id, resolved, source_url)
                written += len(resolved)

            logger.info(
                "committee rosters %s: %d committees reconciled "
                "(%d unmatched, %d members unresolved-skipped)",
                code_s,
                matched,
                skipped_committees,
                skipped_members,
            )

        await db.commit()
        logger.info("committee rosters: %d members written, %d seats changed", written, changed)
        return written
    finally:
        if client is not None:
            await client.aclose()
