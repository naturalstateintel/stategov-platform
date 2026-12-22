"""ArkLeg FTP ingester.

Polls secureftp.arkleg.state.ar.us:990 every 15 minutes, downloads the
pipe-delimited files in `/Session Information`, parses them, upserts
into Postgres. Runs as a separate Railway service.

Files used (UTF-16 LE w/ BOM, pipe-delimited, no header row):
  LegislativeMembers.txt   → legislators
  Committees.txt           → committees
  LegislativeMeasures.txt  → bills
  BillSponsors.txt         → bill_sponsors
  ChamberActions.txt       → bill_actions
  Amendments.txt           → amendments
  CommitteeAgendas.txt     → committee_agendas
  ScheduledMeetings.txt    → scheduled_meetings

Schema reference: /Session Information/ReadMeTextFileFields.txt on FTP.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import logging
import re
import time
from collections import defaultdict, deque
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit
from uuid import uuid4
from zoneinfo import ZoneInfo

from sqlalchemy import delete, func, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import storage
from ..action_signals import amendment_refs, classify_amendment_action
from ..acts_register import ACT_NOTICE_PATTERN, ACTS_RULE
from ..agenda_positions import HTML_ITEM_ORDER_OFFSET
from ..arkleg_committees import CODE_ALIAS_PREFIX, COMMITTEES, committee_code, known_names
from ..bill_outcome import REVIVAL_PATTERN, WITHDRAWAL_PATTERN
from ..config import get_settings
from ..db import session_scope
from ..meeting_filters import real_meeting_sql
from ..models import (
    Amendment,
    Bill,
    BillAction,
    BillSponsor,
    Committee,
    CommitteeAgenda,
    CommitteeAlias,
    Legislator,
    MeetingDocument,
    ScheduledMeeting,
    ScheduledMeetingChange,
    Session,
)
from ..scripts.seed_committee_aliases import seed_feed_aliases
from . import (
    arkleg_bill_pdf,
    arkleg_fiscal_impacts,
    arkleg_ftp,
    arkleg_html_calendar,
    blr_validator,
    cadence,
    sos_acts_reconciler,
)
from .action_completeness import hold_destructive_snapshot, missing_occurrences
from .agenda_pdf_extractor import (
    clean_agenda_text,
    extract_bills_from_text,
    extract_text,
)
from .alert_events import emit_alert_events, emit_document_revised_events
from .alert_router_cutover import CutoverConfigError, sync_router_window
from .anomaly_detect import run_anomaly_detectors
from .arkleg_html_calendar import (
    DocumentDiscovery,
    _decoded_document_path,
    _doc_url_key,
    download_pdf,
    normalize_document_label,
)
from .hearing_slug import arkleg_hearing_slug
from .notification_router import run_notification_router, run_policy_alert_router
from .notifier import dispatch_pending_alerts

logger = logging.getLogger(__name__)


async def _sync_alert_router_window(db: AsyncSession) -> None:
    """Turn ALERT_ROUTER_ENABLED into the router window every sender reads
    (workers/alert_router_cutover.py): on opens one, off closes it. Runs before
    either sender, on the poll's session, so both see the same boundary and the
    events this poll just wrote are on the right side of it.

    This service is the only one that opens or closes a window. A cutover
    instant that cannot be read opens nothing, so the legacy notifier keeps
    every event; that is logged on every poll until it is fixed. A database
    error is not caught: both senders read the same table, so neither could
    run safely without it.
    """
    try:
        await sync_router_window(db)
    except CutoverConfigError:
        logger.exception(
            "alert router cutover: no window opened; the legacy notifier keeps delivering"
        )


async def _run_notification_router() -> None:
    """The unified router pass, in its own session so it commits on its own
    schedule. With ALERT_ROUTER_ENABLED off it still runs for the policy-routed
    alert types (a bill added to a watch list, every new bill filed), which no
    other pass delivers. With it on, the pass also routes every event created
    inside the router window; the legacy notifier, which ran just before,
    selected none of those. Fail-isolated: a router problem never fails the
    poll or the legacy notifier."""
    try:
        async with session_scope() as rdb:
            if get_settings().alert_router_enabled:
                await run_notification_router(rdb)
            else:
                await run_policy_alert_router(rdb)
    except Exception:
        logger.exception("notification router failed; continuing")

# ArkLeg datetimes are local Arkansas time, naive in the file. Storing
# them naive ends up as UTC in TIMESTAMPTZ columns, which then displays
# 5-6 hours wrong in the UI. Attach this tz at parse so storage round-
# trips correctly.
_AR_TZ = ZoneInfo("America/Chicago")

# The full poll: every FTP file plus the web scrapes (HTML agendas, meeting
# documents, committee rosters) and the daily sweeps. It runs at least this
# often, day or night.
POLL_INTERVAL_SECONDS = cadence.env_seconds("ARKLEG_FULL_POLL_SECONDS", 15 * 60)
# Between full polls the worker reads the FTP directory listing (size and
# modify time of each file, no download) this often. When an entry moved it
# downloads those files, and ingests them if their content changed: a posted
# action reaches the API minutes after ArkLeg exports it, not up to 15 minutes
# later. A listing costs ArkLeg a login and 16 small commands.
LISTING_DAY_SECONDS = cadence.env_seconds("ARKLEG_LISTING_DAY_SECONDS", 3 * 60)
LISTING_NIGHT_SECONDS = cadence.env_seconds("ARKLEG_LISTING_NIGHT_SECONDS", 15 * 60)

FILES_TO_SYNC = (
    "LegislativeMembers.txt",
    "Committees.txt",
    "LegislativeMeasures.txt",
    "BillSponsors.txt",
    "ChamberActions.txt",
    "Amendments.txt",
    "CommitteeAgendas.txt",
    "ScheduledMeetings.txt",
)

UPSERT_BATCH = 1000


# ---------------------------------------------------------------------------
# Parsing helpers
# ---------------------------------------------------------------------------


def _decode(b: bytes) -> str:
    # Files are UTF-16 LE with BOM. The 'utf-16' codec consumes the BOM.
    # Strip NUL chars — Postgres TEXT/VARCHAR rejects 0x00 even though
    # they're valid Unicode codepoints.
    return b.decode("utf-16").replace("\x00", "")


def _rows(text: str) -> Iterator[list[str]]:
    for raw in text.splitlines():
        line = raw.strip("\r\n").strip()
        if not line:
            continue
        yield [field.strip() for field in line.split("|")]


def _opt(s: str) -> str | None:
    return s if s else None


def _parse_dt(s: str) -> datetime | None:
    s = s.strip()
    if not s:
        return None
    # ArkLeg format: "2024-11-15 15:33:10.347" or "2025-01-15 09:34:18.000"
    dt: datetime | None = None
    try:
        dt = datetime.fromisoformat(s)
    except ValueError:
        for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S"):
            try:
                dt = datetime.strptime(s, fmt)
                break
            except ValueError:
                continue
    if dt is None:
        return None
    # Naive datetime → assume Arkansas local (the ArkLeg source-of-truth).
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=_AR_TZ)
    return dt


def _parse_date(s: str) -> date | None:
    dt = _parse_dt(s)
    return dt.date() if dt else None


def _chamber_from_member_type(member_type: str) -> str | None:
    t = member_type.strip().lower()
    if "senator" in t:
        return "S"
    if "representative" in t:
        return "H"
    return None


def _committee_chamber(name: str, comm_type: str) -> str | None:
    n = name.upper()
    if comm_type.strip().upper() == "J" or "JOINT" in n or ("HOUSE" in n and "SENATE" in n):
        return "J"
    if "- HOUSE" in n or "HOUSE" in n.split("-")[-1]:
        return "H"
    if "- SENATE" in n or "SENATE" in n.split("-")[-1]:
        return "S"
    if comm_type.strip().upper() in {"H", "S"}:
        return comm_type.strip().upper()
    return None


# ---------------------------------------------------------------------------
# Upsert helper
# ---------------------------------------------------------------------------


async def _upsert(
    db: AsyncSession,
    model: Any,
    rows: list[dict[str, Any]],
    *,
    index_elements: list[str],
    update_columns: list[str],
    touch_updated_at: bool = False,
) -> None:
    """Insert or update rows on their natural key.

    The ORM's onupdate does not fire for a Core upsert, so updated_at moves
    only with ``touch_updated_at``. Use it only where updated_at means "last
    read from ArkLeg": bills.updated_at must move only on a real change,
    because the embeddings sync re-embeds every bill newer than its vector.
    """
    if not rows:
        return
    for i in range(0, len(rows), UPSERT_BATCH):
        batch = rows[i : i + UPSERT_BATCH]
        stmt = pg_insert(model).values(batch)
        set_: dict[str, Any] = {c: stmt.excluded[c] for c in update_columns}
        if touch_updated_at:
            set_["updated_at"] = func.now()
        stmt = stmt.on_conflict_do_update(
            index_elements=index_elements,
            set_=set_,
        )
        await db.execute(stmt)


# ---------------------------------------------------------------------------
# Per-table ingest
# ---------------------------------------------------------------------------


# This is the ArkLeg adapter — everything it writes is Arkansas. The platform
# schema is multi-jurisdiction (migration 0025): session code, member id and
# meeting id are unique per-jurisdiction, so all writes here scope to 'AR'.
JURISDICTION = "AR"


async def _ensure_session(db: AsyncSession, code: str) -> Session:
    result = await db.execute(
        select(Session).where(
            Session.jurisdiction == JURISDICTION, Session.code == code
        )
    )
    sess = result.scalar_one_or_none()
    if sess is not None:
        return sess
    # ArkLeg session codes look like "2025R" (regular), "2026F" (fiscal),
    # "2026S1" (extraordinary).
    year_str = "".join(ch for ch in code if ch.isdigit())[:4]
    year = int(year_str) if year_str else datetime.now().year
    if code.endswith("R"):
        session_type = "regular"
    elif code.endswith("F"):
        session_type = "fiscal"
    else:
        session_type = "extraordinary"
    sess = Session(
        jurisdiction=JURISDICTION,
        code=code,
        year=year,
        session_type=session_type,
        name=f"{year} {session_type.capitalize()} Session",
    )
    db.add(sess)
    await db.flush()
    return sess


# Certified 2026 general-election Senate districts for Senators-Elect whose
# ArkLeg FTP rows temporarily carry District "0" prior to Jan 11, 2027 swearing-in.
# Automatically ignored as soon as ArkLeg publishes a non-zero district.
_ARKLEG_MISSING_DISTRICT_FALLBACK: dict[str, str] = {
    "688": "13",  # Allison Sweatman (D) — Senate District 13
    "689": "16",  # Rodney Wright (R) — Senate District 16
    "691": "21",  # Jeremy Wooldridge (R) — Senate District 21
    "692": "30",  # Denise Garner (D) — Senate District 30
    "693": "9",   # Jessie McGruder (D) — Senate District 9
}

# Members confirmed resigned who ArkLeg still keeps in LegislativeMembers.txt
# alongside their special-election replacement.
_ARKLEG_RESIGNED_MEMBER_IDS: frozenset[str] = frozenset({
    "583",  # Ben Gilmore (S-1) — resigned June 2026, replaced by Harrell Wilson (#687)
})

# Safety floor before marking absent AR members as former, so a truncated or
# single-row test file never wipes an entire chamber roster.
_FULL_ROSTER_PRUNE_THRESHOLD = 100


def _roster_status_from_member_type(member_id: str, member_type: str) -> str:
    if member_id in _ARKLEG_RESIGNED_MEMBER_IDS:
        return "former"
    if "elect" in member_type.strip().lower():
        return "elect"
    return "seated"


def _resolve_arkleg_district(member_id: str, raw_district: str) -> str | None:
    d = _opt(raw_district)
    if (d is None or d == "0") and member_id in _ARKLEG_MISSING_DISTRICT_FALLBACK:
        return _ARKLEG_MISSING_DISTRICT_FALLBACK[member_id]
    return d


async def _ingest_legislators(db: AsyncSession, text: str) -> None:
    now = datetime.now(UTC)
    rows: list[dict[str, Any]] = []
    observed_ids: set[str] = set()
    for r in _rows(text):
        if len(r) < 19:
            continue
        member_id = r[0]
        first, last, _addr, _city, _zip, mtype = r[1], r[2], r[3], r[4], r[5], r[6]
        district = r[8]
        party = r[17]
        sponsor_name = r[18]
        if not member_id:
            continue
        observed_ids.add(member_id)
        full = f"{first} {last}".strip()
        rows.append(
            {
                "jurisdiction": JURISDICTION,
                "arkleg_member_id": member_id,
                "first_name": _opt(first),
                "last_name": _opt(last),
                "full_name": full or member_id,
                "chamber": _chamber_from_member_type(mtype),
                "party": _opt(party),
                "district": _resolve_arkleg_district(member_id, district),
                "sponsor_name": _opt(sponsor_name),
                "member_type": _opt(mtype),
                "roster_status": _roster_status_from_member_type(member_id, mtype),
                "last_seen_in_roster_at": now,
            }
        )
    await _upsert(
        db,
        Legislator.__table__,
        rows,
        index_elements=["jurisdiction", "arkleg_member_id"],
        update_columns=[
            "first_name",
            "last_name",
            "full_name",
            "chamber",
            "party",
            "district",
            "sponsor_name",
            "member_type",
            "roster_status",
            "last_seen_in_roster_at",
        ],
        # The Square shows this as the roster source's retrieved_at, so it
        # must say when the roster was last read, not when it last changed.
        touch_updated_at=True,
    )
    marked_former = 0
    if len(observed_ids) >= _FULL_ROSTER_PRUNE_THRESHOLD:
        res = await db.execute(
            update(Legislator)
            .where(
                Legislator.jurisdiction == JURISDICTION,
                Legislator.arkleg_member_id.notin_(observed_ids),
                Legislator.roster_status != "former",
            )
            .values(roster_status="former")
        )
        marked_former = res.rowcount or 0
    logger.info("legislators: %d rows (marked_former=%d)", len(rows), marked_former)


async def _ingest_committees(
    db: AsyncSession, text: str, session_id: Any
) -> None:
    # Prefer the roster code when present. For alternate feed codes, use a
    # stable tie-break independent of file order.
    records = [r for r in _rows(text) if len(r) >= 3 and r[0] and r[1]]
    observed = {code: name for name, code, *_ in records}
    existing = (await db.execute(
        select(Committee.arkleg_committee_id, Committee.name).where(
            Committee.session_id == session_id,
            Committee.arkleg_committee_id.is_not(None),
            known_names(),
        )
    )).all()
    # An abbreviated poll can omit the official spelling. Keep using the
    # stored row unless this feed explicitly reassigns its code.
    candidates = dict(existing) | observed
    preferred = {}
    for code, name in candidates.items():
        family = committee_code(name)
        if family:
            preferred[family] = min(
                preferred.get(family, code), code,
                key=lambda candidate: (candidate != family, candidate),
            )
    aliases = {}
    rows = {}
    for name, code, comm_type, *_ in records:
        family = committee_code(name)
        target = preferred.get(family, code)
        if family:
            aliases[COMMITTEES[family]] = target
            if code != target:
                aliases[CODE_ALIAS_PREFIX + code] = target
                continue
        rows[code] = {
            "session_id": session_id,
            "arkleg_committee_id": code,
            "name": COMMITTEES[family] if family else name[:256],
            "chamber": "J" if family else _committee_chamber(name, comm_type),
            "committee_type": _opt(comm_type),
        }
    await _upsert(
        db,
        Committee.__table__,
        list(rows.values()),
        index_elements=["session_id", "arkleg_committee_id"],
        update_columns=["name", "chamber", "committee_type"],
    )
    logger.info("committees: %d rows", len(rows))
    await seed_feed_aliases(db, session_id, aliases)


async def _ingest_bills(db: AsyncSession, text: str) -> dict[str, Any]:
    """Parse + upsert bills. Returns lookup indices for downstream joins."""
    settings_rows: list[dict[str, Any]] = []
    session_codes: set[str] = set()
    # Position 10 in LegislativeMeasures = ArkLeg internal Bill ID (e.g.
    # "CRH013"). It's unique across sessions and is the join key used in
    # BillSponsors.txt. We don't store it but cache it per-poll for joins.
    pending_internal_ids: list[str] = []
    for r in _rows(text):
        if len(r) < 18:
            continue
        chamber, btype, bnum = r[0], r[1], r[2]
        title = r[3]
        sub1, sub2, sub3, sub4, sub5, sub6 = r[4], r[5], r[6], r[7], r[8], r[9]
        internal_id = r[10]
        intro = r[13]
        measure_number = r[16]
        session_code = r[17]
        if not measure_number or not session_code:
            continue
        session_codes.add(session_code)
        try:
            bnum_int = int(bnum) if bnum.isdigit() else 0
        except ValueError:
            bnum_int = 0
        subtitle = " ".join(s for s in (sub1, sub2, sub3, sub4, sub5, sub6) if s)
        settings_rows.append(
            {
                "_session_code": session_code,
                "bill_id": measure_number,
                "chamber": chamber or "",
                "bill_type": btype or "",
                "bill_number": bnum_int,
                "title": _opt(title),
                "subtitle": _opt(subtitle),
                "introduced_date": _parse_date(intro),
            }
        )
        pending_internal_ids.append(internal_id)

    # Resolve all sessions referenced in this batch.
    code_to_id: dict[str, Any] = {}
    for code in session_codes:
        sess = await _ensure_session(db, code)
        code_to_id[code] = sess.id

    bill_rows: list[dict[str, Any]] = []
    for r in settings_rows:
        bill_rows.append(
            {
                "session_id": code_to_id[r["_session_code"]],
                **{k: v for k, v in r.items() if k != "_session_code"},
            }
        )
    # BLR-08: an emptied or gutted title or a changed chamber/bill type is a
    # feed defect. Keep the prior clean value and record the anomaly.
    bill_rows = await blr_validator.guard_bill_metadata(db, bill_rows)
    await _upsert(
        db,
        Bill.__table__,
        bill_rows,
        index_elements=["session_id", "bill_id"],
        update_columns=[
            "chamber",
            "bill_type",
            "bill_number",
            "title",
            "subtitle",
            "introduced_date",
        ],
    )
    logger.info("bills: %d rows across %d sessions", len(bill_rows), len(code_to_id))

    # Build the Measure Number → bill UUID map for downstream joins.
    result = await db.execute(
        select(Bill.bill_id, Bill.session_id, Bill.introduced_date, Bill.id).where(
            Bill.session_id.in_(code_to_id.values())
        )
    )
    measure_rows = result.all()
    measure_index = {
        (sess_id, bill_id): bid for bill_id, sess_id, _intro, bid in measure_rows
    }
    # Build internal-id → bid map by zipping the parsed rows with the
    # upserted bills (same order). _ingest_bills inserts in row order, but
    # ON CONFLICT can reorder; instead, look up by (session_id, measure).
    by_internal_id: dict[str, Any] = {}
    for parsed, internal_id in zip(settings_rows, pending_internal_ids, strict=True):
        if not internal_id:
            continue
        sid = code_to_id[parsed["_session_code"]]
        bid = measure_index.get((sid, parsed["bill_id"]))
        if bid is not None:
            by_internal_id[internal_id] = bid
    # Cross-session lookup keyed by measure alone — used by files like
    # CommitteeAgendas.txt that reference bills without a session code.
    # Each measure maps to (introduced_date, bill_id) tuples sorted by
    # intro date descending, so callers can resolve the right bill by
    # comparing against the agenda's meeting_date.
    by_measure: dict[str, list[tuple[date | None, Any]]] = {}
    for bill_id, _sess_id, intro_date, bid in measure_rows:
        by_measure.setdefault(bill_id, []).append((intro_date, bid))
    for lst in by_measure.values():
        lst.sort(key=lambda x: x[0] or date.min, reverse=True)
    return {
        **measure_index,
        "_session_codes": code_to_id,
        "_by_internal_id": by_internal_id,
        "_by_measure": by_measure,
    }


async def _bill_index_from_db(db: AsyncSession) -> dict[str, Any]:
    """The bill lookups `_ingest_bills` returns, built from stored bills.

    Between sessions ArkLeg empties LegislativeMeasures.txt, but agendas and
    meetings keep coming. They still need the cross-session measure lookup
    (`_by_measure`) and the session map, so read both from the database.
    """
    sessions = (
        await db.execute(
            select(Session.code, Session.id).where(
                Session.jurisdiction == JURISDICTION
            )
        )
    ).all()
    code_to_id = {code: sid for code, sid in sessions}
    measure_rows = (
        await db.execute(
            select(Bill.bill_id, Bill.session_id, Bill.introduced_date, Bill.id).where(
                Bill.session_id.in_(code_to_id.values())
            )
        )
    ).all()
    measure_index = {
        (sess_id, bill_id): bid for bill_id, sess_id, _intro, bid in measure_rows
    }
    by_measure: dict[str, list[tuple[date | None, Any]]] = {}
    for bill_id, _sess_id, intro_date, bid in measure_rows:
        by_measure.setdefault(bill_id, []).append((intro_date, bid))
    for lst in by_measure.values():
        lst.sort(key=lambda x: x[0] or date.min, reverse=True)
    return {
        **measure_index,
        "_session_codes": code_to_id,
        "_by_internal_id": {},
        "_by_measure": by_measure,
    }


_SHORT_NAME = re.compile(r"^(?:([A-Za-z])\.?\s+)?([A-Za-z][A-Za-z' -]*[A-Za-z])$")


def _name_key(raw: str | None) -> tuple[str | None, str] | None:
    """(first initial or None, last name), lower case, for a short sponsor name.

    "G. Stubblefield" -> ("g", "stubblefield"); "Wing" -> (None, "wing").
    Anything else (a committee name with three words, digits) -> None."""
    m = _SHORT_NAME.match((raw or "").strip())
    if not m:
        return None
    last = re.sub(r"\s+", " ", m.group(2)).lower()
    if len(last.split(" ")) > 2:
        return None
    return ((m.group(1) or "").lower() or None, last)


@dataclass(frozen=True)
class SponsorAliasPerson:
    """One AR legislator as the alias resolver reads them."""

    id: Any
    first_name: str | None
    last_name: str | None
    sponsor_name: str | None


def build_sponsor_alias_index(
    people: Iterable[SponsorAliasPerson],
) -> dict[str, list[tuple[str | None, Any]]]:
    """{last name: [(first initial, legislator id), ...]} over AR legislators.

    A person is filed under their last_name and under their sponsor_name with
    any initial stripped ("J. Dismang" files under "dismang")."""
    index: dict[str, list[tuple[str | None, Any]]] = {}
    for p in people:
        initial = (p.first_name or "").strip()[:1].lower() or None
        lasts: set[str] = set()
        if p.last_name and p.last_name.strip():
            lasts.add(re.sub(r"\s+", " ", p.last_name.strip()).lower())
        key = _name_key(p.sponsor_name)
        if key is not None:
            lasts.add(key[1])
            initial = initial or key[0]
        for last in lasts:
            entries = index.setdefault(last, [])
            if (initial, p.id) not in entries:
                entries.append((initial, p.id))
    return index


def resolve_sponsor_alias(
    name: str, index: dict[str, list[tuple[str | None, Any]]]
) -> Any | None:
    """The one AR legislator a short or former-member sponsor name means, or None.

    Matches by last name, and by first initial when the name carries one
    ("S. Berry"). Resolves only when exactly one legislator matches; an
    ambiguous or unknown name (or a committee) stays unresolved, so the
    ingester keeps it on bills.filed_by as before."""
    key = _name_key(name)
    if key is None:
        return None
    initial, last = key
    ids = {lid for i, lid in index.get(last, []) if initial is None or i == initial}
    return next(iter(ids)) if len(ids) == 1 else None


async def _sponsor_alias_index(db: AsyncSession) -> dict[str, list[tuple[str | None, Any]]]:
    rows = (
        await db.execute(
            select(
                Legislator.id, Legislator.first_name, Legislator.last_name, Legislator.sponsor_name
            ).where(Legislator.jurisdiction == JURISDICTION)
        )
    ).all()
    return build_sponsor_alias_index(
        SponsorAliasPerson(id=r[0], first_name=r[1], last_name=r[2], sponsor_name=r[3])
        for r in rows
    )


async def _ingest_bill_sponsors(
    db: AsyncSession,
    text: str,
    bill_index: dict[Any, Any],
    legislator_by_sponsor_name: dict[str, Any],
    alias_index: dict[str, list[tuple[str | None, Any]]] | None = None,
) -> None:
    rows: list[dict[str, Any]] = []
    skipped_no_bill = 0
    # Sponsor strings that are not individual members (committee-filed bills:
    # "House Management", "Joint Budget Committee"). Persisted verbatim on
    # bills.filed_by instead of dropped, so committee-filed bills can name
    # their filer. First string per bill wins.
    filed_by: dict[Any, str] = {}
    seen: set[tuple[Any, Any]] = set()
    aliased = 0
    by_internal_id: dict[str, Any] = bill_index["_by_internal_id"]
    for r in _rows(text):
        if len(r) < 7:
            continue
        sponsor = r[4]
        bill_internal_id = r[5]
        sponsor_type = r[6]
        bid = by_internal_id.get(bill_internal_id)
        if bid is None:
            skipped_no_bill += 1
            continue
        lid = legislator_by_sponsor_name.get(sponsor.strip())
        if lid is None and alias_index and sponsor.strip():
            # A former member or a short name ("G. Stubblefield", "Wing").
            lid = resolve_sponsor_alias(sponsor.strip(), alias_index)
            if lid is not None:
                aliased += 1
        if lid is None:
            if sponsor.strip():
                filed_by.setdefault(bid, sponsor.strip()[:256])
            continue
        key = (bid, lid)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "bill_id": bid,
                "legislator_id": lid,
                "sponsor_type": "primary" if sponsor_type == "1" else "cosponsor",
            }
        )
    await _upsert(
        db,
        BillSponsor.__table__,
        rows,
        index_elements=["bill_id", "legislator_id"],
        update_columns=["sponsor_type"],
    )
    # One UPDATE per distinct filer string (a handful of committee names).
    by_filer: dict[str, list[Any]] = {}
    for bid, name in filed_by.items():
        by_filer.setdefault(name, []).append(bid)
    for name, bids in by_filer.items():
        await db.execute(
            update(Bill).where(Bill.id.in_(bids)).values(filed_by=name)
        )
    logger.info(
        "bill_sponsors: %d rows (skipped: %d no-bill; %d committee filers kept; "
        "%d resolved by alias)",
        len(rows),
        skipped_no_bill,
        len(filed_by),
        aliased,
    )


async def _ingest_bill_actions(
    db: AsyncSession,
    text: str,
    bill_index: dict[Any, Any],
    *,
    allow_time_regression: bool = False,
) -> None:
    rows: list[dict[str, Any]] = []
    represented_sessions: set[Any] = set()
    seen: set[tuple[Any, datetime, int]] = set()
    source_rows = list(_rows(text))
    shapes = {len(r) for r in source_rows}
    # The source README documents 10 fields; the historical parser expected
    # 11, with an extra ActionChamber before RCS. Never guess unknown offsets
    # or accept just the good subset of a malformed/mixed-schema snapshot.
    if not source_rows or len(shapes) != 1 or not shapes <= {10, 11}:
        logger.warning(
            "bill_actions: refused empty/unknown/mixed schema snapshot "
            "(rows=%d widths=%s); retaining existing actions",
            len(source_rows), sorted(shapes),
        )
        return
    for r in source_rows:
        has_action_chamber = len(r) == 11
        # In the documented 10-field form r[1] is BILL chamber, not action
        # chamber. Preserve unknown as NULL; do not invent who acted.
        action_chamber = _opt(r[7]) if has_action_chamber else None
        rcs, measure, session_code = r[-3:]
        action_dt = _parse_dt(r[5])
        sid = bill_index["_session_codes"].get(session_code)
        bid = bill_index.get((sid, measure)) if sid is not None else None
        if (action_dt is None or not r[0] or not r[6] or not measure
                or bid is None or len(action_chamber or "") > 8
                or len(r[4]) > 32 or len(rcs) > 32):
            logger.warning(
                "bill_actions: refused invalid/unjoinable snapshot "
                "(rows=%d accepted=%d); retaining existing actions",
                len(source_rows), len(rows),
            )
            return
        represented_sessions.add(sid)
        seq = 0
        while (bid, action_dt, seq) in seen:
            seq += 1
        seen.add((bid, action_dt, seq))
        rows.append({
            "bill_id": bid,
            "action_date": action_dt,
            "chamber": action_chamber,
            "action_code": _opt(r[4]),
            "action_description": r[6],
            "sequence": seq,
            "arkleg_rcs": _opt(rcs),
        })
    session_ids = sorted(represented_sessions, key=str)

    # Preserve UUIDs across full refreshes: action_added's idempotency key is
    # the action UUID. Matching the ordinal natural key alone would mistake
    # reordered actions for corrections. Match exact content as a MULTISET,
    # excluding sequence, so duplicate occurrences remain separate actions.
    existing = (
        await db.execute(
            select(BillAction.__table__)
            .join(Bill, Bill.id == BillAction.bill_id)
            .join(Session, Session.id == Bill.session_id)
            .where(Session.jurisdiction == "AR", Session.id.in_(session_ids))
            .order_by(BillAction.sequence, BillAction.id)
        )
    ).mappings().all()
    # A valid, equally-sized export can still omit an older occurrence or
    # silently replace it. Hold the whole proposed update before any deletion
    # or rollup. Corrections require review, not an inference from absence.
    if await hold_destructive_snapshot(db, text, rows, existing, session_ids):
        return
    # A targeted correction the guard let through removed these rows. They do
    # not count as the newest accepted history in the regression check below.
    corrected = {id(row) for row in missing_occurrences(existing, rows)}
    # A cumulative snapshot whose newest action goes backwards can be a
    # stale retry or truncation. Preserve accepted history until reviewed.
    # The occurrence guard above also protects older rows and records the
    # rejection. allow_time_regression never bypasses that loss guard.
    session_by_bill = {bid: key[0] for key, bid in bill_index.items()
                       if isinstance(key, tuple) and len(key) == 2}
    newest_before: dict[Any, datetime] = {}
    newest_after: dict[Any, datetime] = {}
    for collection, maxima in ((existing, newest_before), (rows, newest_after)):
        for row in collection:
            if id(row) in corrected:
                continue
            sid = session_by_bill.get(row["bill_id"])
            stamp = row["action_date"]
            if sid is not None and stamp is not None:
                maxima[sid] = max(maxima.get(sid, stamp), stamp)
    if not allow_time_regression and any(
        sid in newest_before and latest < newest_before[sid]
        for sid, latest in newest_after.items()
    ):
        logger.warning("bill_actions: refused regressive cumulative snapshot; retaining history for review")
        return
    rows = _reuse_action_identity(rows, existing)
    # Replay every bill through the BLR state machine before the rows land,
    # before the rollups below and before emit_alert_events(). Always records
    # findings; withholds rows only when BLR_QUARANTINE_ENABLED.
    rows = await blr_validator.validate_incoming(db, rows, session_ids)
    # The FTP feed rolls over to a current session: absence of an entire
    # historical session is NOT deletion evidence. Reconcile only sessions
    # explicitly represented in this wholly validated, nonempty snapshot.
    await _wipe_bill_actions(db, session_ids=session_ids)
    if rows:
        for i in range(0, len(rows), UPSERT_BATCH):
            await db.execute(
                pg_insert(BillAction.__table__).values(rows[i : i + UPSERT_BATCH])
            )
    # The latest-action rollup below is an inner join and cannot clear a bill
    # whose final action was removed. Clear only bills that actually lost all
    # their actions in this validated reconciliation, not untouched bills with
    # no action history or historical sessions absent from the export.
    # A bill whose remaining actions are all withheld (quarantined or
    # suppressed) is cleared the same way.
    removed_bill_ids = {row["bill_id"] for row in (*existing, *rows)} - {
        row["bill_id"] for row in rows
        if row.get("validation_status", "clean") in blr_validator.VISIBLE_STATUSES
    }
    if removed_bill_ids:
        await db.execute(
            update(Bill)
            .where(Bill.id.in_(removed_bill_ids))
            .values(status=None, last_action_date=None)
        )
    logger.info(
        "bill_actions: %d rows across %d represented sessions (width=%d)",
        len(rows), len(session_ids), next(iter(shapes)),
    )
    await _refresh_bill_status(db, session_ids=session_ids)
    await _refresh_bill_disposition(db, session_ids=session_ids)


_ACTION_IDENTITY_FIELDS = (
    "bill_id", "action_date", "chamber", "action_code",
    "action_description", "arkleg_rcs",
)


def _reuse_action_identity(
    rows: list[dict[str, Any]], existing: list[Mapping[str, Any]],
) -> list[dict[str, Any]]:
    """Reuse one UUID per exact source occurrence, never collapse duplicates.

    Sequence is an import ordinal, not identity. Changed content gets a new
    UUID (and thus remains visible to action_added). The ingestion boundary
    holds snapshots with missing content for review. Historical alert payloads are NOT
    used as an identity cache: they omit action_code/RCS and occurrence count.
    """
    prior: dict[tuple[Any, ...], deque[Mapping[str, Any]]] = defaultdict(deque)
    for row in existing:
        prior[tuple(row.get(field) for field in _ACTION_IDENTITY_FIELDS)].append(row)
    now = datetime.now(UTC)
    result = []
    for row in rows:
        matches = prior[tuple(row.get(field) for field in _ACTION_IDENTITY_FIELDS)]
        old = matches.popleft() if matches else None
        result.append({
            **row,
            "id": old["id"] if old is not None else uuid4(),
            "created_at": old["created_at"] if old is not None else now,
        })
    return result


async def _wipe_bill_actions(
    db: AsyncSession, jurisdiction: str = "AR", *, session_ids: list[Any],
) -> None:
    """Delete actions only in explicitly validated represented sessions.

    Module-level (not inline in _ingest_bill_actions) because that function's
    `text` parameter shadows sqlalchemy.text — and so the scoping is directly
    testable.
    """
    if not session_ids:
        return
    await db.execute(
        text(
            """
            DELETE FROM bill_actions ba
            USING bills b, sessions s
            WHERE ba.bill_id = b.id
              AND b.session_id = s.id
              AND s.jurisdiction = :juris
              AND s.id = ANY(CAST(:session_ids AS uuid[]))
            """
        ),
        {"juris": jurisdiction, "session_ids": session_ids},
    )


async def _refresh_bill_status(
    db: AsyncSession, jurisdiction: str = "AR", *, session_ids: list[Any] | None = None,
) -> None:
    """Roll up the latest bill_action onto bills.last_action_date + status.

    Runs as a single SQL UPDATE so it's cheap (~one query) and stays
    consistent with whatever bill_actions just landed. Scoped to one
    jurisdiction — the AR poll must not rewrite MS statuses from whatever
    MS actions happen to be in the table (and vice versa).
    """
    await db.execute(
        text(
            """
            UPDATE bills b
            SET last_action_date = la.action_date,
                status = la.action_description
            FROM (
                SELECT DISTINCT ON (bill_id)
                    bill_id, action_date, action_description
                FROM bill_actions
                WHERE validation_status IN ('clean','approved')
                ORDER BY bill_id, action_date DESC, sequence DESC
            ) la, sessions s
            WHERE b.id = la.bill_id
              AND b.session_id = s.id
              AND s.jurisdiction = :juris
              AND (CAST(:session_ids AS uuid[]) IS NULL
                   OR s.id = ANY(CAST(:session_ids AS uuid[])))
            """
        ),
        {"juris": jurisdiction, "session_ids": session_ids},
    )
    logger.info("bills: last_action_date + status refreshed (%s)", jurisdiction)


async def _refresh_bill_disposition(
    db: AsyncSession, jurisdiction: str = "AR", *, session_ids: list[Any] | None = None,
) -> None:
    """Derive bills.disposition from action history.

    Cheap rules-first match per the v1-lessons doc: keyword-match the
    most recent non-procedural action. Produces one of:
      enacted | vetoed | died_in_committee | died_at_sine_die
      | withdrawn | pending

    The order of WHEN clauses matters — first match wins, so put the
    terminal/most-specific outcomes first.

    Scoped to one jurisdiction: the keyword set is ArkLeg phrasing, and an
    unscoped run would clobber every MS disposition back to 'pending' each
    15-minute AR poll (MS dispositions come from LegiScan status_id via the
    MS ingester's own deriver).

    Two rules read more than the latest action. A bill the official Acts
    register lists (acts_register, filled by workers/sos_acts_reconciler) is
    enacted even when the action feed never said so. And a bill its author
    withdrew stays withdrawn until a later action revives it
    (bill_outcome): a stray procedural row after the withdrawal must not put
    a dead bill back among the moving ones. The same goes for a bill whose
    actions say it "is now Act N".
    """
    await db.execute(
        text(
            """
            UPDATE bills b
            SET disposition = CASE
                WHEN EXISTS (
                    SELECT 1 FROM anomalies ar
                    WHERE ar.rule = :acts_rule
                      AND ar.payload->>'bill_uuid' = CAST(b.id AS text))
                    THEN 'enacted'
                -- An Act stays an Act. ArkLeg posts stray rows dated after
                -- "Notification that HB1071 is now Act 159"; the latest
                -- action alone would put the Act back among pending bills.
                WHEN EXISTS (
                    SELECT 1 FROM bill_actions e
                    WHERE e.bill_id = b.id
                      AND e.validation_status IN ('clean','approved')
                      AND e.action_description ~* :act_notice)
                    THEN 'enacted'
                WHEN b.status ILIKE '%vetoed%'
                    THEN 'vetoed'
                WHEN b.status ILIKE '%approved by the governor%'
                  OR b.status ILIKE '%signed by the governor%'
                  OR b.status ILIKE '%delivered to the secretary of state%'
                  OR b.status ILIKE '%is now act %'
                  OR b.status ILIKE '%becomes act %'
                  OR b.status ILIKE '%became act %'
                    THEN 'enacted'
                -- A resolution is "READ AND ADOPTED." An amendment "read and
                -- adopted and the bill ordered engrossed" enacts nothing.
                WHEN b.status ILIKE '%read and adopted%'
                 AND b.status NOT ILIKE '%amendment%'
                    THEN 'enacted'
                WHEN b.status ~* :withdrawal
                    THEN 'withdrawn'
                -- "Withdrawn from Committee and placed on 2nd reading for
                -- purpose of amendment", "Amendment #2 was withdrawn" and
                -- "Objection Withdrawn" are not the bill being withdrawn.
                WHEN b.status ILIKE '%withdrawn%'
                 AND b.status NOT ILIKE 'withdrawn from committee%'
                 AND b.status NOT ILIKE '%amendment%'
                 AND b.status NOT ILIKE '%objection withdrawn%'
                    THEN 'withdrawn'
                WHEN b.status ILIKE '%died in % committee%'
                    THEN 'died_in_committee'
                -- A motion to expunge or reconsider the vote by which a bill
                -- "failed to pass" is the bill coming back, not dying.
                WHEN b.status ILIKE '%recommended for study in the interim%'
                  OR b.status ILIKE '%sine die adjournment%'
                  OR (b.status ILIKE '%failed to pass%'
                      AND b.status NOT ILIKE '%expunge%'
                      AND b.status NOT ILIKE '%reconsidera%')
                    THEN 'died_at_sine_die'
                -- The author withdrew the bill and nothing since revived it,
                -- whatever the latest action says.
                WHEN EXISTS (
                    SELECT 1 FROM bill_actions w
                    WHERE w.bill_id = b.id
                      AND w.validation_status IN ('clean','approved')
                      AND w.action_description ~* :withdrawal
                      AND NOT EXISTS (
                          SELECT 1 FROM bill_actions r
                          WHERE r.bill_id = b.id
                            AND r.validation_status IN ('clean','approved')
                            AND (r.action_date, r.sequence) > (w.action_date, w.sequence)
                            AND r.action_description ~* :revival))
                    THEN 'withdrawn'
                ELSE 'pending'
            END
            FROM sessions s
            WHERE b.session_id = s.id
              AND s.jurisdiction = :juris
              AND (CAST(:session_ids AS uuid[]) IS NULL
                   OR s.id = ANY(CAST(:session_ids AS uuid[])))
            """
        ),
        {
            "juris": jurisdiction,
            "session_ids": session_ids,
            "acts_rule": ACTS_RULE,
            "act_notice": ACT_NOTICE_PATTERN,
            "withdrawal": WITHDRAWAL_PATTERN,
            "revival": REVIVAL_PATTERN,
        },
    )
    logger.info("bills: disposition refreshed (%s)", jurisdiction)


async def _ingest_amendments(
    db: AsyncSession,
    text: str,
    bill_index: dict[Any, Any],
) -> None:
    rows: list[dict[str, Any]] = []
    skipped_no_bill = 0
    seen: set[tuple[Any, str]] = set()
    for r in _rows(text):
        if len(r) < 13:
            continue
        amending_chamber = r[4]
        amend_num = r[5]
        intro = r[9]
        measure = r[10]
        session_code = r[12]
        if not amend_num or not measure:
            continue
        bid = bill_index.get(
            (bill_index["_session_codes"].get(session_code), measure)
        )
        if bid is None:
            skipped_no_bill += 1
            continue
        chamber = _opt(amending_chamber)
        # ArkLeg numbers amendments per chamber: H1 and S1 are different
        # amendments to the same bill.
        key = (bid, chamber, amend_num)
        if key in seen:
            continue
        seen.add(key)
        rows.append(
            {
                "bill_id": bid,
                "amendment_number": amend_num,
                "chamber": chamber,
                "filed_date": _parse_date(intro),
                # `status` is owned by `_refresh_amendment_status` below; do
                # not set it here. New rows take the DB default ('filed').
            }
        )
    await _upsert(
        db,
        Amendment.__table__,
        rows,
        index_elements=["bill_id", "chamber", "amendment_number"],
        update_columns=["filed_date"],
    )
    logger.info(
        "amendments: %d rows (skipped %d no-bill)", len(rows), skipped_no_bill
    )
    await _refresh_amendment_status(db)


async def _refresh_amendment_status(
    db: AsyncSession, bill_ids: list[Any] | None = None
) -> dict[Any, str]:
    """Derive `amendments.status` from BillAction descriptions per amendment.

    The reading of each action lives in `action_signals`: which amendments it
    names (chamber included, so House Amendment 1 and Senate Amendment 1 stay
    apart) and what it says happened to them. A committee's "do pass as
    amended" is `recommended`, not `adopted`; the chamber adopts on the floor.

    Latest-action-wins within a bill: actions are walked chronologically and
    a later 'adopted' overrides an earlier 'recommended', etc.

    `bill_ids` limits the pass to those bills (the archive backfill uses it).
    Returns the derived {amendment id: status} map.
    """
    query = (
        select(
            Amendment.id,
            Amendment.chamber,
            Amendment.amendment_number,
            Amendment.status,
            BillAction.chamber,
            BillAction.action_description,
        )
        .join(BillAction, BillAction.bill_id == Amendment.bill_id)
        .order_by(Amendment.bill_id, BillAction.action_date, BillAction.sequence)
    )
    if bill_ids is not None:
        query = query.where(Amendment.bill_id.in_(bill_ids))
    result = await db.execute(query)
    derived: dict[Any, str] = {}
    current: dict[Any, str] = {}
    for amend_id, amend_chamber, amend_num, status, action_chamber, desc in result.all():
        current[amend_id] = status
        if not desc:
            continue
        n = (amend_num or "").lstrip("0") or "0"
        if (amend_chamber, n) not in amendment_refs(desc, action_chamber):
            continue
        verb = classify_amendment_action(desc)
        if verb is None:
            continue
        derived[amend_id] = verb  # latest-wins via dict reassignment
    derived = {k: v for k, v in derived.items() if current.get(k) != v}

    if not derived:
        logger.info("amendments: no status changes derived this poll")
        return derived

    # Bulk-update in batches keyed by target status to keep the SQL simple.
    # CASE-based single UPDATE would also work but the per-status loop is
    # easier to read and amendments per poll are small.
    by_status: dict[str, list[Any]] = {}
    for amend_id, status in derived.items():
        by_status.setdefault(status, []).append(amend_id)
    for status, ids in by_status.items():
        await db.execute(
            update(Amendment)
            .where(Amendment.id.in_(ids))
            .values(status=status)
        )
    logger.info(
        "amendments: status refreshed (%s)",
        ", ".join(f"{s}={len(ids)}" for s, ids in by_status.items()),
    )
    return derived


class CommitteeLinker:
    """Pick the committee row a meeting or agenda item links to.

    ArkLeg reuses one committee code across sessions, and we keep one
    committee row per (session, code). A row links to the session in effect
    on its Central date: the latest AR session whose start_date is on or
    before it (dates older than every session take the earliest). If that
    session has no row for the code, the latest earlier session that has one
    wins. A code with no row in any of those falls back to the current
    session's row, which is how everything linked before 2026-10-27.
    Sessions without a start_date are skipped.
    """

    def __init__(
        self,
        session_starts: list[date],
        rows_by_code: dict[str, list[tuple[date, Any]]],
        current_index: dict[str, Any],
    ) -> None:
        self._starts = sorted(session_starts)
        self._rows_by_code = {
            code: sorted(rows, key=lambda r: r[0], reverse=True)
            for code, rows in rows_by_code.items()
        }
        self._current = current_index

    def __call__(self, code: str, meeting_dt: datetime) -> Any:
        if self._starts:
            day = meeting_dt.astimezone(_AR_TZ).date()
            target = self._starts[0]
            for start in self._starts:
                if start <= day:
                    target = start
            for start, cid in self._rows_by_code.get(code, []):
                if start <= target:
                    return cid
        return self._current.get(code)


async def _committee_linker(
    db: AsyncSession, current_session_id: Any
) -> CommitteeLinker:
    current = await db.execute(
        select(Committee.arkleg_committee_id, Committee.id).where(
            Committee.session_id == current_session_id,
            Committee.arkleg_committee_id.is_not(None),
        )
    )
    current_index = dict(current.all())
    # Retain existing source IDs so an agenda refresh can still match older
    # agenda items by (committee_id, date, bill) and preserve their UUIDs.
    aliases = (await db.execute(
        select(CommitteeAlias.alias, CommitteeAlias.committee_id, Session.id, Session.start_date)
        .join(Session, Session.id == CommitteeAlias.session_id)
        .where(Session.jurisdiction == JURISDICTION, CommitteeAlias.source == "ftps_canonical",
               CommitteeAlias.alias.startswith(CODE_ALIAS_PREFIX))
    )).all()
    rows = (
        await db.execute(
            select(Committee.arkleg_committee_id, Committee.id, Session.start_date)
            .join(Session, Session.id == Committee.session_id)
            .where(
                Session.jurisdiction == JURISDICTION,
                Session.start_date.is_not(None),
                Committee.arkleg_committee_id.is_not(None),
            )
        )
    ).all()
    starts = (
        await db.execute(
            select(Session.start_date).where(
                Session.jurisdiction == JURISDICTION,
                Session.start_date.is_not(None),
            )
        )
    ).scalars().all()
    by_code: dict[str, list[tuple[date, Any]]] = defaultdict(list)
    for code, cid, start in rows:
        by_code[code].append((start, cid))
    for alias, cid, sid, start in aliases:
        source = alias.removeprefix(CODE_ALIAS_PREFIX)
        if sid == current_session_id:
            current_index.setdefault(source, cid)
        if start is not None and all(day != start for day, _ in by_code[source]):
            by_code[source].append((start, cid))
    return CommitteeLinker(list(starts), by_code, current_index)


def _reuse_agenda_identity(rows, previous):
    """Preserve UUIDs through replacement/reordering of a source snapshot.

    A bill identifies the item within a meeting. Unresolved items need their
    actual caption too; a different bill at the old position must not inherit
    the old target. Consume duplicate occurrences in agenda order.
    """
    def key(row):
        return (row["committee_id"], row["meeting_date"], row["bill_id"],
                None if row["bill_id"] else (row["item_order"], row["bill_subtitle"]))

    prior = defaultdict(deque)
    for item in previous:
        prior[key(item)].append(item)
    adopted = []
    for row in sorted(rows, key=lambda r: r["item_order"]):
        matches = prior.get(key(row))
        if not matches:
            row["id"] = uuid4()
            continue
        old = matches.popleft()
        row["id"] = old["id"]
        if row["source"] != old["source"]:
            adopted.append(old["id"])
    return adopted


async def _ingest_committee_agendas(
    db: AsyncSession,
    text: str,
    link: CommitteeLinker,
    bill_index: dict[Any, Any],
    *,
    write_snapshots: bool = True,
) -> None:
    """Full refresh of the FTP `CommitteeAgendas.txt` rows.

    The FTP feed says nothing about an agenda's deferred list; only the agenda
    PDF does (`_ingest_html_agendas` sets the flags on FTP rows it shares a
    bill with). The flags carry over from the rows this refresh replaces, so a
    fast poll, which skips the PDF pass, does not reset them.

    `write_snapshots=False` leaves the FTP agenda snapshots to the caller: the
    full poll writes them after the PDF pass, so a snapshot never lists a bill
    the same poll's PDF marked deferred.
    """
    by_measure: dict[str, list[tuple[date | None, Any]]] = bill_index.get(
        "_by_measure", {}
    )
    rows: list[dict[str, Any]] = []
    skipped_no_committee = 0
    bills_resolved = 0
    bills_unresolved = 0
    seen: set[tuple[Any, datetime, int]] = set()
    for r in _rows(text):
        if len(r) < 15:
            continue
        committee_code = r[1]
        meeting_dt = _parse_dt(r[3])
        section_order = r[7]
        measure = r[8]
        section_bill_order = r[9]
        bill_subtitle = r[10]
        if meeting_dt is None or not committee_code:
            continue
        cid = link(committee_code, meeting_dt)
        if cid is None:
            skipped_no_committee += 1
            continue
        try:
            order = int(section_bill_order or section_order or 0)
        except ValueError:
            order = 0
        # Resolve order conflicts within batch.
        while (cid, meeting_dt, order) in seen:
            order += 1
        seen.add((cid, meeting_dt, order))
        # Resolve the bill cross-session: agendas don't carry a session
        # code, so pick the most-recently-introduced bill (with this
        # measure number) that existed at or before the meeting date.
        bid = None
        if measure:
            candidates = by_measure.get(measure, [])
            meeting_d = meeting_dt.date()
            for intro_date, cand in candidates:
                if intro_date is None or intro_date <= meeting_d:
                    bid = cand
                    break
            # Fallback for the rare case where no candidate predates the
            # meeting — take the oldest (end of desc-sorted list).
            if bid is None and candidates:
                bid = candidates[-1][1]
            if bid is not None:
                bills_resolved += 1
            elif measure:
                bills_unresolved += 1
        rows.append(
            {
                "committee_id": cid,
                "meeting_date": meeting_dt,
                "bill_id": bid,
                "bill_subtitle": _opt(bill_subtitle),
                "item_order": order,
                "source": "ftp",
                "is_deferred": False,
                "pulled_from_deferred": False,
            }
        )
    # Deferred flags the PDF pass set on the rows about to be replaced.
    previous = (await db.execute(
        select(CommitteeAgenda.__table__).order_by(
            (CommitteeAgenda.source == "ftp").desc(), CommitteeAgenda.item_order, CommitteeAgenda.id)
    )).mappings().all()
    adopted = _reuse_agenda_identity(rows, previous)
    prior_flags = {
        (r["committee_id"], r["meeting_date"], r["bill_id"]):
            (r["is_deferred"], r["pulled_from_deferred"])
        for r in reversed(previous) if r["bill_id"] is not None
    }
    if adopted:
        # FTP now carries a bill first discovered in a PDF. Its single
        # canonical agenda row keeps the UUID readers already reference.
        await db.execute(delete(CommitteeAgenda.__table__).where(CommitteeAgenda.id.in_(adopted)))
    for row in rows:
        flags = prior_flags.get((row["committee_id"], row["meeting_date"], row["bill_id"]))
        if flags is not None:
            row["is_deferred"], row["pulled_from_deferred"] = flags
    # Same story as bill_actions — full refresh is correct. Scope the
    # delete to source='ftp' so HTML-scraped rows (from
    # `_ingest_html_agendas`) survive the refresh.
    await db.execute(
        delete(CommitteeAgenda.__table__).where(
            CommitteeAgenda.__table__.c.source == "ftp"
        )
    )
    if rows:
        for i in range(0, len(rows), UPSERT_BATCH):
            await db.execute(
                pg_insert(CommitteeAgenda.__table__).values(
                    rows[i : i + UPSERT_BATCH]
                )
            )
    # Post-pass: write an agenda_snapshot for each current/future meeting
    # that has FTP-sourced agenda items. This makes emit_agenda_changed_events
    # work for the FTP feed, mirroring the per-meeting write_agenda_snapshot
    # call in _ingest_html_agendas.
    if write_snapshots:
        await _write_agenda_snapshots_for_current_meetings(db)

    logger.info(
        "committee_agendas: %d rows (skipped %d no-committee, "
        "%d bills resolved, %d bills unresolved)",
        len(rows),
        skipped_no_committee,
        bills_resolved,
        bills_unresolved,
    )


async def _write_agenda_snapshots_for_current_meetings(db: AsyncSession) -> None:
    """Post-pass: group freshly-inserted committee_agendas rows by meeting and
    call write_agenda_snapshot for each current / near-future scheduled meeting.

    Called from _ingest_committee_agendas after the bulk DELETE+INSERT so that
    emit_agenda_changed_events can diff successive FTP ingests per meeting.

    Only processes meetings from yesterday onward — no value snapshotting
    meetings that are long past. write_agenda_snapshot is idempotent on
    identical bill_ids so over-calling is harmless.

    Deferred rows are left out: a snapshot is the live agenda, so a deferred
    bill never reads as added, and one pulled back onto the agenda does.
    """
    snap_rows = (
        await db.execute(
            text(f"""
                SELECT sm.id AS meeting_id,
                       array_agg(ca.bill_id ORDER BY ca.item_order)
                         FILTER (WHERE ca.bill_id IS NOT NULL
                                   AND NOT ca.is_deferred) AS bill_ids
                FROM scheduled_meetings sm
                LEFT JOIN committee_agendas ca
                  ON ca.committee_id = sm.committee_id
                 AND ca.meeting_date  = sm.meeting_date
                 AND ca.source        = 'ftp'
                WHERE sm.meeting_date >= now() - interval '1 day'
                  -- Sentinel guard: ArkLeg parks training/placeholder meetings >1yr out or in IT Training Room.
                  AND sm.meeting_date < now() + interval '1 year'
                  AND {real_meeting_sql("sm")}
                GROUP BY sm.id
            """)
        )
    ).all()

    written = 0
    for row in snap_rows:
        bill_ids = row.bill_ids or []
        await arkleg_html_calendar.write_agenda_snapshot(
            db, row.meeting_id, bill_ids, source="ftp"
        )
        written += 1

    logger.debug(
        "ftp agenda snapshots: wrote/checked %d meetings", written
    )


def _deferred_flags(
    is_deferred: bool, prior: tuple[bool, bool] | None
) -> tuple[bool, bool]:
    """`(is_deferred, pulled_from_deferred)` for an agenda item.

    `prior` is the same bill's flags on this meeting's agenda before the
    refresh, or None. An active item is pulled_from_deferred when the bill was
    deferred before, or already pulled: it stays marked until the bill is
    deferred again.
    """
    if is_deferred:
        return True, False
    return False, bool(prior and (prior[0] or prior[1]))


async def _ingest_html_agendas(
    db: AsyncSession,
    bill_index: dict[Any, Any],
    *,
    horizon_days: int = 30,
) -> None:
    """Discover + parse agenda PDFs for upcoming meetings.

    Two-stage gap-fill on top of the FTP `CommitteeAgendas.txt` feed:

    1. Discovery: scrape `arkleg.state.ar.us/Calendars/Meetings` for the
       next `horizon_days`, parse out agenda PDF URLs, write them to
       `scheduled_meetings.agenda_pdf_url`.
    2. Fetch: for meetings whose PDF hasn't been fetched today, download
       and extract bill measures. Insert into `committee_agendas` with
       `source='html_pdf'`, skipping measures FTP already attached.

    Re-poll cadence is two-tier so a last-minute change isn't missed
    without hammering arkleg: meetings >48h out re-fetch once per day;
    meetings within 48h re-fetch on EVERY 15-min poll. A sha256 of the
    PDF bytes short-circuits re-extraction when the agenda is unchanged
    (and catches in-place edits under the same url).
    """
    by_measure: dict[str, list[tuple[date | None, Any]]] = bill_index.get(
        "_by_measure", {}
    )

    today = datetime.now(_AR_TZ).date()
    horizon = today + timedelta(days=horizon_days)

    # Stage 1 — discovery. Pull the calendar in week-sized chunks; one
    # failed week shouldn't lose the rest. Each chunk also carries the
    # meetings' attachment documents (exhibits etc.) — same HTML, no
    # extra fetches.
    discovered: dict[str, str] = {}
    docs_by_mid: dict[str, tuple[Any, ...]] = {}
    chunk_start = today
    while chunk_start <= horizon:
        chunk_end = min(chunk_start + timedelta(days=6), horizon)
        try:
            for d in await arkleg_html_calendar.discover_agendas(
                chunk_start, chunk_end
            ):
                if d.agenda_pdf_url:
                    discovered[d.arkleg_meeting_id] = d.agenda_pdf_url
                if d.documents:
                    docs_by_mid[d.arkleg_meeting_id] = d.documents
        except Exception:
            logger.exception(
                "html agenda discovery failed for %s..%s",
                chunk_start,
                chunk_end,
            )
        chunk_start = chunk_end + timedelta(days=1)

    # Trailing window — documents only. Draft minutes and late exhibits
    # keep appearing on just-passed meetings; agendas stay locked (the
    # discovered-dict and Stage 2 both only ever see future meetings).
    try:
        for d in await arkleg_html_calendar.discover_agendas(
            today - timedelta(days=7), today - timedelta(days=1)
        ):
            if d.documents:
                docs_by_mid[d.arkleg_meeting_id] = d.documents
    except Exception:
        logger.exception("html document discovery failed for trailing window")

    try:
        await _upsert_meeting_documents(db, docs_by_mid)
    except Exception:
        logger.exception("meeting document upsert failed; continuing")

    if discovered:
        for mid, url in discovered.items():
            await db.execute(
                text(
                    "UPDATE scheduled_meetings "
                    "SET agenda_pdf_url = :url "
                    "WHERE arkleg_meeting_id = :mid "
                    "AND (agenda_pdf_url IS NULL OR agenda_pdf_url != :url)"
                ),
                {"url": url, "mid": mid},
            )
    logger.info(
        "html agendas: discovered %d PDFs in %d-day horizon",
        len(discovered),
        horizon_days,
    )

    # Stage 2 — fetch + parse. Pull every meeting due for a refresh.
    # "Due" = has a URL, meeting hasn't passed yet (past meetings have a
    # locked agenda), AND one of: never fetched, last fetch was before
    # today's midnight (daily refresh for far-out meetings), or the meeting
    # is within 48h (imminent → re-fetch on EVERY poll so a same-day /
    # last-minute change isn't missed). The 48h window bounds arkleg load.
    now_ar = datetime.now(_AR_TZ)
    due_rows = (
        await db.execute(
            select(
                ScheduledMeeting.id,
                ScheduledMeeting.arkleg_meeting_id,
                ScheduledMeeting.committee_id,
                ScheduledMeeting.meeting_date,
                ScheduledMeeting.agenda_pdf_url,
                ScheduledMeeting.agenda_pdf_content_hash,
            ).where(
                ScheduledMeeting.agenda_pdf_url.is_not(None),
                ScheduledMeeting.committee_id.is_not(None),
                ScheduledMeeting.meeting_date >= now_ar,
                # Sentinel guard: ArkLeg parks training/placeholder meetings >1yr out.
                ScheduledMeeting.meeting_date < now_ar + timedelta(days=365),
                (
                    ScheduledMeeting.agenda_pdf_fetched_at.is_(None)
                ) | (
                    ScheduledMeeting.agenda_pdf_fetched_at
                    < now_ar.replace(hour=0, minute=0, second=0, microsecond=0)
                ) | (
                    ScheduledMeeting.meeting_date <= now_ar + timedelta(hours=48)
                ),
            )
        )
    ).all()

    bills_inserted = 0
    bills_skipped_ftp_wins = 0
    bills_unresolved = 0
    fetched = 0
    skipped_unchanged = 0
    for sm_id, mid, cid, meeting_dt, url, prior_hash in due_rows:
        try:
            pdf_bytes = await download_pdf(url)
        except Exception as exc:
            logger.warning("agenda pdf fetch failed for %s (%s): %s", mid, url, exc)
            continue
        content_hash = hashlib.sha256(pdf_bytes).hexdigest()
        # Unchanged bytes since the last fetch — skip re-extraction and the
        # committee_agendas DELETE+INSERT + snapshot churn. Bump fetched_at
        # so the daily-refresh clause doesn't keep re-selecting it; the 48h
        # clause still re-checks imminent meetings cheaply each poll.
        if prior_hash is not None and content_hash == prior_hash:
            await db.execute(
                text(
                    "UPDATE scheduled_meetings "
                    "SET agenda_pdf_fetched_at = now() WHERE id = :id"
                ),
                {"id": sm_id},
            )
            skipped_unchanged += 1
            continue
        # Single text-extraction pass: keep the text for storage AND feed it
        # to the bill-measure regex. Agendas with no bill numbers still yield
        # useful text (interim/study meetings, rules review).
        agenda_text = extract_text(pdf_bytes)
        extracted = extract_bills_from_text(agenda_text)

        # Skip measures FTP already attached for this meeting — FTP wins.
        # The PDF still owns the deferred list, so it sets the flags on
        # those FTP rows.
        ftp_rows = (
            await db.execute(
                select(
                    Bill.bill_id,
                    CommitteeAgenda.id,
                    CommitteeAgenda.is_deferred,
                    CommitteeAgenda.pulled_from_deferred,
                )
                .join(CommitteeAgenda, CommitteeAgenda.bill_id == Bill.id)
                .where(
                    CommitteeAgenda.committee_id == cid,
                    CommitteeAgenda.meeting_date == meeting_dt,
                    CommitteeAgenda.source == "ftp",
                )
            )
        ).all()
        ftp_measures = {r.bill_id for r in ftp_rows}
        pdf_deferred = {item.measure: item.is_deferred for item in extracted}
        for r in ftp_rows:
            if r.bill_id not in pdf_deferred:
                continue
            flags = _deferred_flags(
                pdf_deferred[r.bill_id], (r.is_deferred, r.pulled_from_deferred)
            )
            if flags != (r.is_deferred, r.pulled_from_deferred):
                await db.execute(
                    update(CommitteeAgenda.__table__)
                    .where(CommitteeAgenda.__table__.c.id == r.id)
                    .values(is_deferred=flags[0], pulled_from_deferred=flags[1])
                )

        # Flags of the html_pdf rows about to be replaced, by bill, so a
        # bill moving off the deferred list reads as pulled_from_deferred.
        previous = (await db.execute(
            select(CommitteeAgenda.__table__).where(
                CommitteeAgenda.committee_id == cid,
                CommitteeAgenda.meeting_date == meeting_dt,
                CommitteeAgenda.source == "html_pdf",
            ).order_by(CommitteeAgenda.item_order, CommitteeAgenda.id)
        )).mappings().all()
        prior_html_flags = {r["bill_id"]: (r["is_deferred"], r["pulled_from_deferred"])
                            for r in previous if r["bill_id"] is not None}

        # Replace prior html_pdf rows for this meeting — agenda PDFs get
        # republished, so a stale set could lie about the agenda.
        await db.execute(
            delete(CommitteeAgenda.__table__).where(
                CommitteeAgenda.__table__.c.committee_id == cid,
                CommitteeAgenda.__table__.c.meeting_date == meeting_dt,
                CommitteeAgenda.__table__.c.source == "html_pdf",
            )
        )

        new_rows: list[dict[str, Any]] = []
        for item in extracted:
            if item.measure in ftp_measures:
                continue
            # Resolve same way as FTP: pick the most-recently-introduced
            # bill with this measure number that existed at/before the
            # meeting date.
            candidates = by_measure.get(item.measure, [])
            bid = None
            meeting_d = meeting_dt.date()
            for intro_date, cand in candidates:
                if intro_date is None or intro_date <= meeting_d:
                    bid = cand
                    break
            if bid is None and candidates:
                bid = candidates[-1][1]
            if bid is None:
                bills_unresolved += 1
                # Still record the item so the UI can show the bill
                # number + context even when we can't link it.
            is_deferred, pulled = _deferred_flags(
                item.is_deferred, prior_html_flags.get(bid) if bid else None
            )
            new_rows.append(
                {
                    "committee_id": cid,
                    "meeting_date": meeting_dt,
                    "bill_id": bid,
                    "bill_subtitle": item.context or None,
                    "item_order": HTML_ITEM_ORDER_OFFSET + item.item_order,
                    "source": "html_pdf",
                    "is_deferred": is_deferred,
                    "pulled_from_deferred": pulled,
                }
            )
        if new_rows:
            _reuse_agenda_identity(new_rows, previous)
            await db.execute(
                pg_insert(CommitteeAgenda.__table__).values(new_rows)
            )
            bills_inserted += len(new_rows)
        bills_skipped_ftp_wins += sum(
            1 for item in extracted if item.measure in ftp_measures
        )

        # Capture a snapshot of the finalised agenda so that
        # emit_agenda_changed_events can diff successive scrapes.
        # bill_ids excludes None entries (unresolved measures) — the
        # emitter only tracks bills we can actually link — and deferred
        # bills, which the meeting will not take up.
        snapshot_bill_ids = [
            r["bill_id"]
            for r in new_rows
            if r["bill_id"] is not None and not r["is_deferred"]
        ]
        await arkleg_html_calendar.write_agenda_snapshot(db, sm_id, snapshot_bill_ids)

        # Archive the agenda PDF bytes (best-effort, like documents and bill
        # versions). Content-addressed key — every revision stays retrievable.
        agenda_object_key = await storage.put_bytes(
            f"hearing-agendas/{sm_id}/{content_hash[:12]}.pdf", pdf_bytes
        )
        await db.execute(
            text(
                "UPDATE scheduled_meetings "
                "SET agenda_pdf_fetched_at = now(), "
                "    agenda_pdf_content_hash = :hash, "
                "    agenda_pdf_object_key = COALESCE(:akey, agenda_pdf_object_key), "
                "    agenda_text = :agenda_text "
                "WHERE id = :id"
            ),
            {
                "id": sm_id,
                "hash": content_hash,
                "akey": agenda_object_key,
                "agenda_text": clean_agenda_text(agenda_text),
            },
        )
        fetched += 1

    logger.info(
        "html agendas: fetched %d PDFs, inserted %d rows "
        "(skipped %d ftp-wins, %d unresolved, %d unchanged)",
        fetched,
        bills_inserted,
        bills_skipped_ftp_wins,
        bills_unresolved,
        skipped_unchanged,
    )


def _valid_https_url(raw: str | None) -> str | None:
    if not raw:
        return None
    url = raw.strip()
    parsed = urlsplit(url)
    if parsed.scheme.lower() != "https" or not parsed.netloc:
        return None
    return url


def _normalize_file_type(raw: str | None) -> str | None:
    if not raw:
        return None
    cleaned = re.sub(r"[^A-Za-z0-9]", "", raw).upper()[:16]
    return cleaned or None


async def _upsert_meeting_documents(
    db: AsyncSession, docs_by_mid: dict[str, tuple[Any, ...]]
) -> None:
    """Upsert calendar-modal documents into meeting_documents.

    Upsert (not committee_agendas-style DELETE+INSERT): the natural key
    (meeting_id, url) is stable across polls and rows carry expensive
    derived state (extracted text, sha256, object_key) that must survive
    re-discovery. Conflict updates touch label/file_type/item_order only.

    Reconcile-deletes run per meeting only when ≥1 document was
    discovered — a transient modal-render hiccup must not wipe rows.
    Meetings whose modal disappears entirely keep stale rows (known v1
    limitation).
    """
    if not docs_by_mid:
        return
    rows = (
        await db.execute(
            select(
                ScheduledMeeting.id, ScheduledMeeting.arkleg_meeting_id
            ).where(
                ScheduledMeeting.jurisdiction == "AR",
                ScheduledMeeting.arkleg_meeting_id.in_(docs_by_mid.keys()),
            )
        )
    ).all()
    uuid_by_mid = {mid: sm_id for sm_id, mid in rows}
    unmatched = len(docs_by_mid) - len(uuid_by_mid)

    upserted = 0
    for mid, docs in docs_by_mid.items():
        sm_id = uuid_by_mid.get(mid)
        if sm_id is None:
            # Meeting row not ingested yet (calendar-only); self-heals
            # next poll — _ingest_scheduled_meetings runs before this.
            continue
        # Validate https:// URLs, normalize labels/file_type, and dedupe by
        # canonical URL key so ON CONFLICT DO UPDATE never collides and +/%20
        # variants do not produce duplicate rows.
        cleaned_docs: list[DocumentDiscovery] = []
        seen_keys: set[str] = set()
        for d in docs:
            url = _valid_https_url(getattr(d, "url", None))
            if url is None:
                logger.warning(
                    "meeting document skipped (non-https url) for meeting %s: %r",
                    mid,
                    getattr(d, "url", None),
                )
                continue
            key = _doc_url_key(url)
            if key in seen_keys:
                continue
            seen_keys.add(key)
            cleaned_docs.append(
                DocumentDiscovery(
                    label=normalize_document_label(getattr(d, "label", None), url),
                    url=url,
                    file_type=_normalize_file_type(getattr(d, "file_type", None)),
                    item_order=len(cleaned_docs) + 1,
                )
            )
        if not cleaned_docs:
            continue
        by_url = {d.url: d for d in cleaned_docs}
        values = [
            {
                "meeting_id": sm_id,
                "label": d.label,
                "url": d.url,
                "file_type": d.file_type,
                "item_order": d.item_order,
                "extract_status": (
                    "pending" if _is_pdf_document(d) else "skipped"
                ),
            }
            for d in cleaned_docs
        ]
        stmt = pg_insert(MeetingDocument.__table__).values(values)
        await db.execute(
            stmt.on_conflict_do_update(
                index_elements=["meeting_id", "url"],
                set_={
                    "label": stmt.excluded.label,
                    "file_type": stmt.excluded.file_type,
                    "item_order": stmt.excluded.item_order,
                    "updated_at": text("now()"),
                },
            )
        )
        upserted += len(values)
        await db.execute(
            delete(MeetingDocument.__table__).where(
                MeetingDocument.__table__.c.meeting_id == sm_id,
                MeetingDocument.__table__.c.url.not_in(by_url.keys()),
            )
        )
        # Snapshot the reconciled list so emit_document_change_events can
        # diff added/removed docs (idempotent — skipped when unchanged).
        await arkleg_html_calendar.write_document_snapshot(
            db, sm_id, cleaned_docs
        )
    logger.info(
        "meeting documents: upserted %d across %d meetings (%d unmatched)",
        upserted,
        len(uuid_by_mid),
        unmatched,
    )


def _is_pdf_document(d: Any) -> bool:
    if d.file_type and d.file_type.upper() == "PDF":
        return True
    path = _decoded_document_path(d.url).lower().rstrip("/")
    return path.endswith(".pdf") or d.url.lower().rstrip("/").endswith(".pdf")


# Bound the per-poll document downloads: the first in-session discovery
# lands ~75 pending docs at once; draining over 2-3 polls keeps a poll's
# wall-time (and its DB session) bounded.
_MAX_DOC_FETCH_PER_PASS = 40
# Agency slide-deck exhibits routinely exceed the 5MB agenda default.
_DOC_MAX_BYTES = 20_000_000


async def _ingest_meeting_document_texts(db: AsyncSession) -> None:
    """Download + extract text for pending/stale meeting documents.

    Mirrors the agenda Stage-2 pattern (hash short-circuit, daily
    re-fetch) but deliberately has NO imminent-every-poll tier —
    documents rarely change in place, so daily is enough. Re-fetch
    window: meetings from 7 days back (late-posted draft minutes)
    through the discovery horizon.
    """
    now_ar = datetime.now(_AR_TZ)
    midnight_ar = now_ar.replace(hour=0, minute=0, second=0, microsecond=0)
    due = (
        await db.execute(
            select(
                MeetingDocument.id,
                MeetingDocument.meeting_id,
                MeetingDocument.url,
                MeetingDocument.pdf_sha256,
            )
            .join(
                ScheduledMeeting,
                ScheduledMeeting.id == MeetingDocument.meeting_id,
            )
            .where(
                MeetingDocument.extract_status != "skipped",
                (MeetingDocument.fetched_at.is_(None))
                | (
                    (MeetingDocument.fetched_at < midnight_ar)
                    & (
                        ScheduledMeeting.meeting_date
                        >= now_ar - timedelta(days=7)
                    )
                ),
            )
            .order_by(
                MeetingDocument.fetched_at.is_(None).desc(),
                ScheduledMeeting.meeting_date.asc(),
            )
            .limit(_MAX_DOC_FETCH_PER_PASS)
        )
    ).all()

    fetched = ok = empty = errors = unchanged = revised = 0
    for doc_id, meeting_id, url, prior_sha in due:
        try:
            pdf_bytes = await download_pdf(url, max_bytes=_DOC_MAX_BYTES)
        except Exception as exc:
            logger.warning(
                "meeting document fetch failed for %s (%s): %s",
                doc_id,
                url,
                exc,
            )
            # A doc that fetched fine before keeps its text and status;
            # only a never-fetched doc becomes 'error'. fetched_at bumps
            # either way so the retry is daily, not every poll.
            await db.execute(
                text(
                    "UPDATE meeting_documents SET fetched_at = now(), "
                    "extract_status = CASE WHEN pdf_sha256 IS NULL "
                    "THEN 'error' ELSE extract_status END, "
                    "updated_at = now() WHERE id = :id"
                ),
                {"id": doc_id},
            )
            errors += 1
            continue
        content_sha = hashlib.sha256(pdf_bytes).hexdigest()
        if prior_sha is not None and content_sha == prior_sha:
            await db.execute(
                text(
                    "UPDATE meeting_documents SET fetched_at = now() "
                    "WHERE id = :id"
                ),
                {"id": doc_id},
            )
            unchanged += 1
            continue
        # Archive raw bytes (best-effort — extraction proceeds either
        # way; COALESCE keeps a prior good key if this upload fails).
        # Content-addressed key: a re-post under the same url lands at a NEW
        # key, so every revision's bytes stay in the bucket (reconciliation
        # policy — never silently discard the prior version).
        object_key = await storage.put_bytes(
            f"hearing-documents/{meeting_id}/{doc_id}/{content_sha[:12]}.pdf",
            pdf_bytes,
        )
        try:
            doc_text = extract_text(pdf_bytes).replace("\x00", "").strip()
        except Exception as exc:
            logger.warning(
                "meeting document extract failed for %s: %s", doc_id, exc
            )
            doc_text = ""
        status = "ok" if doc_text else "empty"
        await db.execute(
            text(
                "UPDATE meeting_documents SET "
                "text_content = :txt, char_count = :n, "
                "extract_status = :status, extractor = 'pypdf', "
                "pdf_sha256 = :sha, "
                "object_key = COALESCE(:key, object_key), "
                "fetched_at = now(), extracted_at = now(), "
                "updated_at = now() WHERE id = :id"
            ),
            {
                "id": doc_id,
                "txt": doc_text,
                "n": len(doc_text),
                "status": status,
                "sha": content_sha,
                "key": object_key,
            },
        )
        # An in-place edit (same url, new bytes) is a revision — alert the
        # meeting's followers instead of silently overwriting.
        if prior_sha is not None and content_sha != prior_sha:
            try:
                revised += await emit_document_revised_events(
                    db, doc_id, content_sha
                )
            except Exception:
                logger.exception(
                    "document_revised emit failed for %s; continuing", doc_id
                )
        fetched += 1
        if status == "ok":
            ok += 1
        else:
            empty += 1

    logger.info(
        "meeting documents: fetched %d (%d ok, %d empty), "
        "%d unchanged, %d errors, %d revised, %d due",
        fetched,
        ok,
        empty,
        unchanged,
        errors,
        revised,
        len(due),
    )


_MEETING_UPDATE_COLUMNS = (
    "committee_id",
    "meeting_date",
    "location",
    "description",
    "is_legislative",
    "is_cancelled",
)


async def _log_meeting_changes(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    columns: tuple[str, ...],
    *,
    source: str,
) -> int:
    """Write one scheduled_meeting_changes row per field the upsert is about
    to overwrite with a different value (reconciliation policy: show the
    diff, never overwrite silently). New meetings log nothing."""
    if not rows:
        return 0
    existing: dict[str, Any] = {}
    ids = [r["arkleg_meeting_id"] for r in rows]
    for i in range(0, len(ids), UPSERT_BATCH):
        # Plain columns, not ORM entities: the upsert below is Core, so
        # loaded entities would go stale in the session.
        result = await db.execute(
            select(
                ScheduledMeeting.id,
                ScheduledMeeting.arkleg_meeting_id,
                *(getattr(ScheduledMeeting, c) for c in columns),
            ).where(
                ScheduledMeeting.jurisdiction == JURISDICTION,
                ScheduledMeeting.arkleg_meeting_id.in_(ids[i : i + UPSERT_BATCH]),
            )
        )
        for m in result.all():
            existing[m.arkleg_meeting_id] = m
    changes: list[dict[str, Any]] = []
    for r in rows:
        m = existing.get(r["arkleg_meeting_id"])
        if m is None:
            continue
        for col in columns:
            old, new = getattr(m, col), r[col]
            if old == new:
                continue
            changes.append(
                {
                    "meeting_id": m.id,
                    "arkleg_meeting_id": r["arkleg_meeting_id"],
                    "field": col,
                    "old_value": _audit_str(old),
                    "new_value": _audit_str(new),
                    "source": source,
                }
            )
    for i in range(0, len(changes), UPSERT_BATCH):
        await db.execute(
            pg_insert(ScheduledMeetingChange.__table__).values(
                changes[i : i + UPSERT_BATCH]
            )
        )
    if changes:
        logger.info("scheduled_meetings: %d field changes logged", len(changes))
    return len(changes)


def _audit_str(v: Any) -> str | None:
    if v is None:
        return None
    if isinstance(v, datetime):
        return v.astimezone(UTC).isoformat()
    return str(v)


async def _ingest_scheduled_meetings(
    db: AsyncSession,
    text: str,
    link: CommitteeLinker,
    committee_name_by_id: dict[Any, str],
) -> None:
    rows: list[dict[str, Any]] = []
    seen_meeting_ids: set[str] = set()
    for r in _rows(text):
        if len(r) < 11:
            continue
        meeting_id, committee_code, meeting_dt_s, room = r[0], r[1], r[2], r[3]
        is_legislative_raw = r[4]
        description = r[5]
        # Col 9 = "Special Meeting Time" — ArkLeg crams cancellation
        # markers and "10 minutes upon adjournment"-style notes here.
        special_time = r[9] if len(r) > 9 else ""
        meeting_dt = _parse_dt(meeting_dt_s)
        if meeting_dt is None or not meeting_id:
            continue
        if meeting_id in seen_meeting_ids:
            continue
        seen_meeting_ids.add(meeting_id)
        committee_id = link(committee_code, meeting_dt) if committee_code else None
        canonical_name = (
            committee_name_by_id.get(committee_id) if committee_id else None
        )
        slug = (
            arkleg_hearing_slug(meeting_dt, canonical_name)
            if canonical_name
            else None
        )
        rows.append(
            {
                "jurisdiction": JURISDICTION,
                "arkleg_meeting_id": meeting_id,
                "committee_id": committee_id,
                "meeting_date": meeting_dt,
                "location": _opt(room),
                "description": _opt(description),
                "is_legislative": is_legislative_raw.strip() == "1",
                "is_cancelled": "cancel" in special_time.lower(),
                "arkleg_hearing_slug": slug,
            }
        )
    await _log_meeting_changes(db, rows, _MEETING_UPDATE_COLUMNS, source="ftp")
    await _upsert(
        db,
        ScheduledMeeting.__table__,
        rows,
        index_elements=["jurisdiction", "arkleg_meeting_id"],
        # `arkleg_hearing_slug` deliberately NOT updated on conflict —
        # the slug is INSERT-only for stability. Committee renames or
        # alias remappings must not retroactively change historical
        # join keys. See docs/media-platform-join-design.md "open
        # questions → slug stability across sessions".
        update_columns=list(_MEETING_UPDATE_COLUMNS),
    )
    logger.info("scheduled_meetings: %d rows", len(rows))


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _sync_committee_rosters(db: AsyncSession) -> None:
    """Committee rosters (membership) are scraped from ArkLeg web pages, not
    the FTP feed. Rosters change rarely, so throttle to ~6h; never let a
    scrape failure break the poll."""
    try:
        from datetime import datetime, timedelta

        from . import arkleg_committee_roster

        async with db.begin_nested():
            last_sync = (
                await db.execute(text("SELECT max(synced_at) FROM committee_members"))
            ).scalar()
            if last_sync is None or last_sync < datetime.now(UTC) - timedelta(hours=6):
                await arkleg_committee_roster.ingest_committee_rosters(db)
            else:
                logger.info("committee rosters fresh (last sync %s); skipping", last_sync)
    except Exception:
        logger.exception("committee roster ingest failed; continuing")


Listing = tuple[tuple[str, int | None, str | None], ...]

# The last download of each file with the listing entry it had, so a fast poll
# downloads only the files that changed. A full poll downloads everything.
_FILE_CACHE: dict[str, tuple[tuple[int | None, str | None], bytes]] = {}
# The listing as of the last poll, which the change check compares against.
_last_listing: Listing | None = None


def _ftp_ready() -> bool:
    settings = get_settings()
    return bool(settings.arkleg_ftp_password and settings.arkleg_ftp_tls_spki_pin)


def _connect():
    settings = get_settings()
    return arkleg_ftp.connect(
        host=settings.arkleg_ftp_host,
        port=settings.arkleg_ftp_port,
        user=settings.arkleg_ftp_user,
        password=settings.arkleg_ftp_password,
        spki_pin=settings.arkleg_ftp_tls_spki_pin,
    )


def _listing(ftp: Any) -> dict[str, tuple[int | None, str | None]]:
    try:
        return arkleg_ftp.listing(ftp, FILES_TO_SYNC)
    except Exception:
        logger.warning("arkleg ingester: directory listing failed", exc_info=True)
        return {}


def _signature(meta: dict[str, tuple[int | None, str | None]]) -> Listing | None:
    """The listing as a comparable value, or None when the server did not
    describe every file (then no change can be seen, and only the full poll
    runs)."""
    entries = tuple((n, *meta.get(n, (None, None))) for n in FILES_TO_SYNC)
    if any(size is None and modified is None for _n, size, modified in entries):
        return None
    return entries


def current_listing() -> Listing | None:
    """Read the directory listing alone: one login, no download."""
    with _connect() as ftp:
        ftp.cwd("/Session Information")
        return _signature(_listing(ftp))


def _fetch_files(
    *, full: bool
) -> tuple[dict[str, bytes], Listing | None, bool, dict[str, tuple[Any, bytes]]]:
    """The FTP files, their listing, whether any file's content differs from
    the last ingested download, and the cache entries to keep once this poll
    succeeds. ArkLeg rewrites every file on its own schedule whether or not
    anything changed, so a new modify time alone is not a change; the bytes
    decide."""
    files: dict[str, bytes] = {}
    fetched: dict[str, tuple[Any, bytes]] = {}
    changed = False
    with _connect() as ftp:
        ftp.cwd("/Session Information")
        meta = _listing(ftp)
        for name in FILES_TO_SYNC:
            entry = meta.get(name, (None, None))
            hit = _FILE_CACHE.get(name)
            if not full and hit and entry != (None, None) and hit[0] == entry:
                files[name] = hit[1]
                continue
            files[name] = arkleg_ftp.fetch(ftp, name)
            changed = changed or not hit or hit[1] != files[name]
            fetched[name] = (entry, files[name])
            logger.info("fetched %s (%d bytes)", name, len(files[name]))
    return files, _signature(meta), changed, fetched


async def poll_once(*, full: bool = True) -> None:
    """One poll. ``full=False`` is the fast poll a listing change triggers:
    the FTP files, the alerts they raise, and nothing that scrapes ArkLeg's
    web pages."""
    if not _ftp_ready():
        logger.warning(
            "arkleg ingester: ARKLEG_FTP_PASSWORD or ARKLEG_FTP_TLS_SPKI_PIN unset; skipping"
        )
        return

    logger.info("arkleg ingester: fetching files via FTPS (%s poll)", "full" if full else "fast")
    global _last_listing
    files, listing, changed, fetched = _fetch_files(full=full)
    if not full and not changed:
        _FILE_CACHE.update(fetched)
        _last_listing = listing
        logger.info("arkleg ingester: files rewritten with the same content; nothing to ingest")
        return

    logger.info("arkleg ingester: parsing + upserting")
    async with session_scope() as db:
        await _ingest_legislators(db, _decode(files["LegislativeMembers.txt"]))

        # Bills first — they drive session creation and provide the bill_index.
        bill_index = await _ingest_bills(
            db, _decode(files["LegislativeMeasures.txt"])
        )
        session_codes: dict[str, Any] = bill_index["_session_codes"]
        # Between sessions ArkLeg empties LegislativeMeasures.txt (and the
        # sponsor/action/amendment files with it) while committees, agendas
        # and meetings keep coming. Skip only the measure steps; everything
        # else runs on stored bills and sessions. (Until 2026-10-27 this
        # returned early, which stalled meetings and alerts from 10-20.)
        measures_empty = not session_codes
        if measures_empty:
            bill_index = await _bill_index_from_db(db)
            session_codes = bill_index["_session_codes"]
            if not session_codes:
                logger.warning("no sessions in LegislativeMeasures.txt or the DB; aborting")
                await _sync_committee_rosters(db)
                return
        # The lexicographically-latest session is 'current': Committees.txt
        # carries no session id, so its rows land there. Meetings and agendas
        # link by date instead (CommitteeLinker).
        current_code = max(session_codes.keys())
        current_session_id = session_codes[current_code]
        if measures_empty:
            logger.warning(
                "LegislativeMeasures.txt is empty; skipping measure steps, "
                "using stored session %s for new committee rows",
                current_code,
            )

        await _ingest_committees(
            db, _decode(files["Committees.txt"]), current_session_id
        )

        # Build sponsor_name → legislator_id index for BillSponsors.
        leg_result = await db.execute(
            select(Legislator.sponsor_name, Legislator.id).where(
                Legislator.sponsor_name.is_not(None)
            )
        )
        legislator_by_sponsor_name = {sn: lid for sn, lid in leg_result.all()}

        # Committee codes resolve per meeting date (CommitteeLinker); the
        # current session's rows are the fallback. Names of every AR row feed
        # hearing-slug derivation.
        link = await _committee_linker(db, current_session_id)
        name_result = await db.execute(
            select(Committee.id, Committee.name)
            .join(Session, Session.id == Committee.session_id)
            .where(Session.jurisdiction == JURISDICTION)
        )
        committee_name_by_id = {
            cid: COMMITTEES.get(committee_code(name), name) for cid, name in name_result
        }

        if not measures_empty:
            await _ingest_bill_sponsors(
                db,
                _decode(files["BillSponsors.txt"]),
                bill_index,
                legislator_by_sponsor_name,
                await _sponsor_alias_index(db),
            )
            await _ingest_bill_actions(
                db, _decode(files["ChamberActions.txt"]), bill_index
            )
            await _ingest_amendments(
                db, _decode(files["Amendments.txt"]), bill_index
            )
        await _ingest_committee_agendas(
            db,
            _decode(files["CommitteeAgendas.txt"]),
            link,
            bill_index,
            # Write FTP snapshots after _ingest_scheduled_meetings (and after
            # the PDF pass on full polls, which may mark FTP rows deferred).
            write_snapshots=False,
        )
        await _ingest_scheduled_meetings(
            db,
            _decode(files["ScheduledMeetings.txt"]),
            link,
            committee_name_by_id,
        )

        # The web scrapes and sweeps run on the full poll only; a fast poll
        # is the FTP files alone.
        if full:
            # Gap-fill: most committees don't appear in CommitteeAgendas.txt
            # with bill numbers — only Joint Budget, Revenue & Tax, House
            # Mgmt, House Rules do. Everyone else publishes an agenda PDF
            # off the public calendar; scrape and parse those.
            try:
                async with db.begin_nested():
                    await _ingest_html_agendas(db, bill_index)
            except Exception:
                logger.exception("html agenda ingest failed; continuing")
            await _write_agenda_snapshots_for_current_meetings(db)
        else:
            await _write_agenda_snapshots_for_current_meetings(db)

        if full:
            # Download + text-extract the meeting documents discovered above
            # (exhibits, letters, draft minutes). Fail-isolated like the rest.
            try:
                async with db.begin_nested():
                    await _ingest_meeting_document_texts(db)
            except Exception:
                logger.exception("meeting document text ingest failed; continuing")

            # Committee rosters (membership), scraped from ArkLeg web pages.
            await _sync_committee_rosters(db)

            # Deleted Clerk accounts lose their follows (D22). The webhook is the
            # fast path; this daily sweep catches what it missed. Fail-isolated.
            try:
                from ..account_purge import sweep_deleted_accounts

                async with db.begin_nested():
                    await sweep_deleted_accounts(db)
            except Exception:
                logger.exception("deleted-account sweep failed; continuing")

            # Audit events of organizations deleted over a year ago. Fail-isolated.
            try:
                from ..org_audit import sweep_retention

                async with db.begin_nested():
                    await sweep_retention(db)
            except Exception:
                logger.exception("audit retention sweep failed; continuing")

            # Product usage events older than 90 days. Fail-isolated.
            try:
                from ..usage_analytics import prune_old_usage_events

                async with db.begin_nested():
                    await prune_old_usage_events(db)
            except Exception:
                logger.exception("usage event retention sweep failed; continuing")

        await emit_alert_events(db)
        # The delivery boundary first, then the two senders. Each event has
        # exactly one of them as its owner: the legacy notifier selects only
        # what is outside every router window, the router only what is inside
        # one, so running both in a poll never mails an event twice.
        await _sync_alert_router_window(db)
        await dispatch_pending_alerts(db)
        await _run_notification_router()
        await run_anomaly_detectors(db)

    # Bill text from ArkLeg's own PDFs while LegiScan has no session yet
    # (prefiling). Outside the poll's transaction because it fetches PDFs, and
    # fail-isolated so a fetch problem never fails the poll. A no-op beyond one
    # small delete unless ARKLEG_PDF_FALLBACK_ENABLED.
    if full:
        try:
            await arkleg_bill_pdf.run_pass()
        except Exception:
            logger.exception("arkleg pdf fallback failed; continuing")

    if full and get_settings().arkleg_fiscal_impacts_enabled:
        sessions = dict.fromkeys([current_code, *get_settings().arkleg_fiscal_impacts_sessions])
        for code in sessions:
            try:
                await arkleg_fiscal_impacts.run_pass(code, _connect)
            except Exception:
                logger.exception("fiscal impact ingest failed for %s; continuing", code)

    # The official Acts register against stored bills, once a day. Outside the
    # poll's transaction (it reads ArkLeg web pages) and never raises. A no-op
    # unless SOS_ACTS_ENABLED.
    if full:
        await sos_acts_reconciler.run_if_due()

    # Only a poll that got this far marks the listing as seen and keeps the
    # downloads, so after a failed poll the next one sees the same files as
    # changed and ingests them again.
    _FILE_CACHE.update(fetched)
    _last_listing = listing
    logger.info("arkleg ingester: poll_once complete (%s)", "full" if full else "fast")


async def _dispatch_revocations() -> None:
    # Retry even on quiet days or when the FTP source is unavailable. Keep
    # network delivery out of the ingestion transaction and its write locks.
    try:
        from ..mcp_revocations import dispatch

        async with session_scope() as db:
            await dispatch(db)
    except Exception:
        logger.exception("MCP revocation dispatch failed")


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="ArkLeg FTP ingester")
    ap.add_argument("--once", action="store_true", help="run one poll pass and exit (for Railway cron)")
    ap.add_argument("--fast", action="store_true", help="with --once, run fast poll instead of full poll")
    args = ap.parse_args([] if argv is None else argv)
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    if args.once:
        await _dispatch_revocations()
        await poll_once(full=not args.fast)
        return
    logger.info(
        "arkleg ingester starting; full poll every %ss, listing every %ss by day and %ss at night",
        POLL_INTERVAL_SECONDS, LISTING_DAY_SECONDS, LISTING_NIGHT_SECONDS,
    )
    last_full = -float("inf")
    while True:
        ran = await step(last_full_at=last_full)
        if ran.startswith("full"):
            last_full = time.monotonic()
        await asyncio.sleep(cadence.interval(LISTING_DAY_SECONDS, LISTING_NIGHT_SECONDS))


async def step(*, last_full_at: float) -> str:
    """One turn of the loop: a full poll when one is due, otherwise a listing
    check and a fast poll if a file changed. Returns what ran: full,
    full-failed, fast, fast-failed, quiet or idle. A failed full poll still
    waits its interval, as before, so a broken source is not hammered."""
    await _dispatch_revocations()

    if time.monotonic() - last_full_at >= POLL_INTERVAL_SECONDS:
        try:
            await poll_once(full=True)
            return "full"
        except Exception:
            logger.exception("arkleg ingester poll failed")
            return "full-failed"
    if not _ftp_ready():
        return "idle"
    try:
        seen = await asyncio.to_thread(current_listing)
        if seen is None or seen == _last_listing:
            return "quiet"
        logger.info("arkleg ingester: the FTP listing changed; fast poll")
        await poll_once(full=False)
        return "fast"
    except Exception:
        logger.exception("arkleg ingester fast poll failed")
        return "fast-failed"


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
