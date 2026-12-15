"""ArkLeg bill versions from the FTPS archive, in shadow mode.

Step 1 of replacing LegiScan as the source of Arkansas bill versions. This
worker reads every version of every bill straight from ArkLeg's own archive
(see `arkleg_versions` for the folder layout) and writes `bill_versions_shadow`.
It never writes `bill_versions`, so what the API serves does not change; the
`report` command compares the two. Cutover and LegiScan's removal are later
steps.

One pass, per target session:

1. List /BILLS/<session>/Public once. Each bill folder's modify time moves
   when a file is added to it.
2. Open the folders that need it: on a "changed" pass, folders whose modify
   time moved since the last pass, folders never listed, and bills with an
   action in the last ARKLEG_VERSIONS_HOT_HOURS; on a "full" pass, every
   folder (a re-posted file keeps its folder's modify time, and the full pass
   is what catches it).
3. Fingerprint each folder listing; an unchanged folder is not parsed again.
   A changed one is parsed into versions and upserted on (bill_id, source_key).
   Rows are never deleted; a row whose file is gone keeps an old last_seen_at.
4. Chaptered: bills whose actions say "is now Act N" get /ACTS/<s>/Public/ACTN.pdf,
   once the file is on the archive.
5. Cross-check up to ARKLEG_VERSIONS_CROSSCHECK_MAX amended bills against the
   PreviousVersions web page; disagreements are recorded and reported, never
   fatal.
6. On scheduled runs, write a heartbeat row (local_heartbeats: "arkleg-versions", and
   "arkleg-versions-full" after a full pass).

Bare `once` runs one scheduled tick for Railway cron. Any override runs a
manual pass (default "changed") without touching scheduled heartbeats.

Cadence: a full pass when the last one is ARKLEG_VERSIONS_FULL_INTERVAL_S old
(weekly), otherwise a changed pass over open sessions, every
ARKLEG_VERSIONS_SESSION_INTERVAL_S (hourly) while any bill had an action in
the hot window and every ARKLEG_VERSIONS_INTERIM_INTERVAL_S (daily) otherwise.
The ArkLeg ingester already turns the Session Information feed into bill
actions every few minutes, so "recent action" is the feed's change signal
here without downloading those files a second time.

Politeness: one FTPS login per pass, one listing at a time,
ARKLEG_VERSIONS_FTP_PAUSE_S between listings, at most
ARKLEG_VERSIONS_MAX_FOLDERS folders per pass; web pages go through
docket/polite.py (one at a time per host, robots.txt, breaker, daily cap).

Off unless ARKLEG_VERSIONS_ENABLED=1.

    python -m legtrack_platform.workers.arkleg_versions_ingester            # loop
    python -m legtrack_platform.workers.arkleg_versions_ingester once [--mode full|changed]
        [--session 2025R ...] [--bill HB1001 ...] [--no-crosscheck]
    python -m legtrack_platform.workers.arkleg_versions_ingester report
        [--session 2025R ...] [--samples 5] [--json] [--all-bills]
"""

from __future__ import annotations

import argparse
import asyncio
import ftplib
import json
import logging
import signal
import time
import uuid
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import session_scope
from ..docket import heartbeat, polite
from ..log_redaction import configure_secure_logging
from ..models import ArklegVersionFolder, BillVersionShadow
from . import arkleg_ftp
from . import arkleg_versions as av
from .version_identity import listing_url, previous_versions

logger = logging.getLogger(__name__)

JURISDICTION = "AR"
JOB = "arkleg-versions"
JOB_FULL = "arkleg-versions-full"
FULL = "full"
CHANGED = "changed"

_USER_AGENT = "StateLegBot/0.1 (+https://stategov.io; admin@example.org)"
_WEB_HOSTS = {"www.arkleg.state.ar.us", "arkleg.state.ar.us"}


# ---------------------------------------------------------------------------
# FTP
# ---------------------------------------------------------------------------


class ListingFailedError(RuntimeError):
    """One listing failed twice; the folder waits for the next pass."""


class FtpUnavailableError(RuntimeError):
    """The archive kept failing; the pass stops and keeps what it has."""


class FtpLister:
    """Paced directory listings over one FTPS login.

    A failed listing reconnects and tries once more. After `max_failures`
    failed attempts in a row the archive counts as down for this pass. A 550
    (no such folder) is an answer, not a failure.
    """

    def __init__(
        self,
        connect: Callable[[], Any],
        *,
        pause_s: float,
        max_failures: int = 4,
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self._connect = connect
        self._pause_s = pause_s
        self._max_failures = max_failures
        self._clock = clock
        self._sleep = sleep
        self._cm: Any = None
        self._ftp: Any = None
        self._last: float | None = None
        self._failures = 0
        self.listings = 0

    def close(self) -> None:
        if self._cm is not None:
            try:
                self._cm.__exit__(None, None, None)
            except Exception:
                logger.debug("arkleg versions: FTP close failed", exc_info=True)
        self._cm = self._ftp = None

    def __enter__(self) -> FtpLister:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()

    def _pace(self) -> None:
        if self._last is not None:
            wait = self._pause_s - (self._clock() - self._last)
            if wait > 0:
                self._sleep(wait)

    def _fail(self, what: str, exc: BaseException) -> None:
        self._last = self._clock()
        self._failures += 1
        logger.warning("arkleg versions: %s failed (%s)", what, type(exc).__name__)
        self.close()

    def list(self, path: str) -> av.Entries | None:
        """The listing of `path`; None if it does not exist (550).

        Connect and login failures, whatever the reply code, count toward
        the archive being down. A listing that fails in transit is retried
        once on a new connection; any other permanent reply to the listing
        fails just this path. Raises only ListingFailedError or
        FtpUnavailableError, so a pass keeps what it already listed.
        """
        for _attempt in range(2):
            if self._failures >= self._max_failures:
                raise FtpUnavailableError(f"{self._failures} FTP failures in a row")
            self._pace()
            if self._ftp is None:
                try:
                    self._cm = self._connect()
                    self._ftp = self._cm.__enter__()
                except arkleg_ftp.TlsPinMismatchError as exc:
                    self._cm = self._ftp = None
                    raise FtpUnavailableError("FTPS key pin mismatch") from exc
                except ftplib.all_errors as exc:
                    self._cm = self._ftp = None
                    self._fail("connect", exc)
                    continue
            try:
                self.listings += 1
                entries = arkleg_ftp.mlsd(self._ftp, path)
            except arkleg_ftp.TlsPinMismatchError as exc:
                self.close()
                raise FtpUnavailableError("FTPS key pin mismatch") from exc
            except ftplib.error_perm as exc:
                self._last = self._clock()
                if str(exc).startswith("550"):
                    self._failures = 0
                    return None
                logger.warning("arkleg versions: listing %s refused (%s)", path, str(exc)[:3])
                raise ListingFailedError(path) from exc
            except ftplib.all_errors as exc:
                self._fail(f"listing {path}", exc)
                continue
            self._last = self._clock()
            self._failures = 0
            return entries
        raise ListingFailedError(path)


def _connect():
    s = get_settings()
    return arkleg_ftp.connect(
        host=s.arkleg_ftp_host,
        port=s.arkleg_ftp_port,
        user=s.arkleg_ftp_user,
        password=s.arkleg_ftp_password,
        spki_pin=s.arkleg_ftp_tls_spki_pin,
    )


def _ftp_ready() -> bool:
    s = get_settings()
    return bool(s.arkleg_ftp_password and s.arkleg_ftp_tls_spki_pin)


# ---------------------------------------------------------------------------
# Planning (DB -> what to list)
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class FolderState:
    folder_modified_at: datetime | None
    listing_sha256: str | None
    checked_at: datetime | None = None
    attempted_at: datetime | None = None


@dataclass
class SessionPlan:
    session_code: str
    bills: dict[str, uuid.UUID]
    folders: dict[str, FolderState] = field(default_factory=dict)
    hot: set[str] = field(default_factory=set)
    # bill number -> (act number, when the act action was recorded)
    acts: dict[str, tuple[int, datetime | None]] = field(default_factory=dict)
    full: bool = False
    # Full pass: folders last listed before this are due. A full pass that
    # hits the folder cap lists the least recently attempted first, and the
    # next pass carries on from there, so every folder is reached and one
    # that keeps failing rotates to the back.
    full_before: datetime | None = None
    only: set[str] | None = None


@dataclass
class FolderScan:
    bill_number: str
    bill_id: uuid.UUID
    folder_modified_at: datetime | None
    listing_sha256: str | None = None
    # None when the listing matched the stored fingerprint (nothing to parse).
    parse: av.FolderParse | None = None
    missing: bool = False


@dataclass
class SessionScan:
    session_code: str
    folders: list[FolderScan] = field(default_factory=list)
    act_entries: dict[int, dict[str, str]] | None = None
    # Set only when the session's folder list was read: bills with no folder.
    gone: list[str] = field(default_factory=list)
    # Bill folders whose listing failed this pass.
    failed: list[str] = field(default_factory=list)
    stats: Counter = field(default_factory=Counter)


def select_folders(
    plan: SessionPlan, parent: dict[str, datetime | None], stats: Counter
) -> list[str]:
    """Bill folders to open this pass, least recently attempted first."""
    out: list[str] = []
    stats["folder_not_in_db"] += len(set(parent) - set(plan.bills))
    for bill in sorted(plan.bills):
        if plan.only is not None and bill not in plan.only:
            continue
        if bill not in parent:
            stats["no_folder"] += 1
            continue
        state = plan.folders.get(bill)
        due = (
            state is None
            or state.checked_at is None
            or plan.full_before is None
            or state.checked_at < plan.full_before
        )
        if (
            (plan.full and due)
            or plan.only is not None
            or bill in plan.hot
            or state is None
            or state.listing_sha256 is None
            or state.folder_modified_at != parent[bill]
        ):
            out.append(bill)
        elif plan.full:
            stats["folder_recently_listed"] += 1
        else:
            stats["folder_not_moved"] += 1
    return sorted(out, key=lambda b: (last_attempt(plan, b), b))


_NEVER = datetime.min.replace(tzinfo=UTC)


def last_attempt(plan: SessionPlan, bill: str) -> datetime:
    """When this folder was last tried, listed or not (never = first)."""
    state = plan.folders.get(bill)
    if state is None:
        return _NEVER
    return state.attempted_at or state.checked_at or _NEVER


def scan_sessions(
    lister: FtpLister, plans: list[SessionPlan], *, max_folders: int
) -> list[SessionScan]:
    """The FTP half of a pass: blocking, no database. Run it in a thread.

    If the archive goes down mid-pass, what was listed so far is returned
    (and written); the rest waits for the next pass.
    """
    scans: list[SessionScan] = []
    try:
        _scan_into(scans, lister, plans, max_folders)
    except Exception as exc:
        # FtpUnavailableError, or anything unexpected from the archive.
        logger.error("arkleg versions: FTP stopped (%r); keeping what was listed", exc)
        if not scans:
            scans.append(SessionScan(plans[0].session_code))
        scans[-1].stats["ftp_unavailable"] += 1
    return scans


def _scan_into(
    scans: list[SessionScan], lister: FtpLister, plans: list[SessionPlan], max_folders: int
) -> None:
    # Session folder lists and acts first, then the bill folders of all
    # sessions together, least recently attempted first, so the folder cap
    # never lets one session's failing folders starve another session.
    queue: list[tuple[datetime, str, SessionPlan, SessionScan, dict[str, Any]]] = []
    for plan in plans:
        scan = SessionScan(plan.session_code)
        scans.append(scan)
        try:
            parent_entries = lister.list(av.ftp_session_dir(plan.session_code))
        except ListingFailedError:
            scan.stats["listing_failed"] += 1
            continue
        if parent_entries is None:
            scan.stats["session_dir_missing"] += 1
            continue
        parent = av.bill_folders(parent_entries)
        scan.gone = sorted(
            bill
            for bill in plan.bills
            if bill not in parent and (plan.only is None or bill in plan.only)
        )
        for bill in select_folders(plan, parent, scan.stats):
            queue.append((last_attempt(plan, bill), bill, plan, scan, parent))
        if plan.acts:
            try:
                acts = lister.list(av.ftp_acts_dir(plan.session_code))
            except ListingFailedError:
                scan.stats["listing_failed"] += 1
                continue
            scan.act_entries = av.act_files(acts or [])
    queue.sort(key=lambda q: (q[0], q[2].session_code, q[1]))
    for *_, scan, _parent in queue[max_folders:]:
        scan.stats["deferred"] += 1
    for _, bill, plan, scan, parent in queue[:max_folders]:
        try:
            entries = lister.list(av.ftp_bill_dir(plan.session_code, bill))
        except ListingFailedError:
            scan.stats["listing_failed"] += 1
            scan.failed.append(bill)
            continue
        fs = FolderScan(bill, plan.bills[bill], parent[bill])
        scan.folders.append(fs)
        scan.stats["folders_listed"] += 1
        if entries is None:
            fs.missing = True
            continue
        fs.listing_sha256 = av.listing_fingerprint(entries)
        state = plan.folders.get(bill)
        if state is not None and state.listing_sha256 == fs.listing_sha256 and plan.only is None:
            scan.stats["folder_unchanged"] += 1
            continue
        fs.parse = av.parse_folder(plan.session_code, bill, entries)


# ---------------------------------------------------------------------------
# DB
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class SessionInfo:
    id: uuid.UUID
    code: str
    year: int
    last_activity: datetime | None


async def load_sessions(db: AsyncSession, only: list[str] | None) -> list[SessionInfo]:
    rows = (
        await db.execute(
            text(
                """
                SELECT s.id, s.code, s.year, max(b.last_action_date)
                FROM sessions s LEFT JOIN bills b ON b.session_id = s.id
                WHERE s.jurisdiction = :j
                GROUP BY s.id, s.code, s.year
                ORDER BY s.code
                """
            ),
            {"j": JURISDICTION},
        )
    ).all()
    out = [SessionInfo(*r) for r in rows if av.is_session_code(r[1])]
    if only:
        out = [s for s in out if s.code in set(only)]
    return out


def open_sessions(sessions: list[SessionInfo], now: datetime, open_days: int) -> list[SessionInfo]:
    """Sessions still taking filings: this year's or later, or recently active."""
    year = av.central_date(now).year
    since = now - timedelta(days=open_days)
    return [s for s in sessions if s.year >= year or (s.last_activity and s.last_activity >= since)]


async def load_plan(
    db: AsyncSession,
    session: SessionInfo,
    *,
    full: bool,
    now: datetime,
    hot_hours: int,
    only: set[str] | None = None,
    full_before: datetime | None = None,
) -> SessionPlan:
    bills = (
        await db.execute(
            text("SELECT upper(bill_id), id, last_action_date FROM bills WHERE session_id = :sid"),
            {"sid": session.id},
        )
    ).all()
    since = now - timedelta(hours=hot_hours)
    plan = SessionPlan(
        session.code,
        bills={b: bid for b, bid, _ in bills if av.is_bill_number(b)},
        hot={b for b, _bid, last in bills if last is not None and last >= since},
        full=full,
        full_before=full_before,
        only=only,
    )
    for bill, modified, sha, checked, attempted in (
        await db.execute(
            text(
                "SELECT bill_number, folder_modified_at, listing_sha256, checked_at, "
                "attempted_at FROM arkleg_version_folders WHERE session_code = :code"
            ),
            {"code": session.code},
        )
    ).all():
        plan.folders[bill] = FolderState(modified, sha, checked, attempted)
    actions: dict[str, list[tuple[str, datetime | None]]] = {}
    for bill, desc, at in (
        await db.execute(
            text(
                """
                SELECT upper(b.bill_id), a.action_description, a.action_date
                FROM bill_actions a JOIN bills b ON b.id = a.bill_id
                WHERE b.session_id = :sid AND a.action_description ~* 'is now act [0-9]+'
                ORDER BY a.action_date NULLS LAST
                """
            ),
            {"sid": session.id},
        )
    ).all():
        actions.setdefault(bill, []).append((desc, at))
    for bill, items in actions.items():
        n = av.act_number(d for d, _ in items)
        if n is not None and bill in plan.bills:
            plan.acts[bill] = (n, next((at for _d, at in items if at is not None), None))
    return plan


_SHADOW_UPDATE = (
    "kind",
    "sequence",
    "version_label",
    "filed_date",
    "filed_at",
    "pdf_url",
    "file_size",
    "file_modified_at",
    "last_seen_at",
    "listed",
)
_COMPARED = ("sequence", "version_label", "filed_at", "file_size", "file_modified_at", "listed")


async def upsert_shadow(db: AsyncSession, rows: list[dict[str, Any]], stats: Counter) -> None:
    """Insert or refresh shadow rows on (bill_id, source_key). A row whose
    label or sequence changes is logged with old and new (reconciliation
    policy: show the change, never overwrite silently)."""
    if not rows:
        return
    t = BillVersionShadow.__table__
    existing = {
        (r.bill_id, r.source_key): r
        for r in (
            await db.execute(t.select().where(t.c.bill_id.in_(list({r["bill_id"] for r in rows}))))
        ).all()
    }
    for row in rows:
        old = existing.get((row["bill_id"], row["source_key"]))
        if old is None:
            stats["versions_inserted"] += 1
            continue
        changed = [c for c in _COMPARED if getattr(old, c) != row[c]]
        if not changed:
            stats["versions_unchanged"] += 1
            continue
        stats["versions_changed"] += 1
        if {"sequence", "version_label"} & set(changed):
            logger.warning(
                "arkleg versions: %s relabelled %s/%s -> %s/%s",
                row["source_key"],
                old.version_label,
                old.sequence,
                row["version_label"],
                row["sequence"],
            )
    for i in range(0, len(rows), 500):
        stmt = pg_insert(t).values(rows[i : i + 500])
        stmt = stmt.on_conflict_do_update(
            index_elements=["bill_id", "source_key"],
            set_={c: stmt.excluded[c] for c in _SHADOW_UPDATE},
        )
        await db.execute(stmt)


def _bill_rows(fs: FolderScan, now: datetime) -> list[dict[str, Any]]:
    assert fs.parse is not None
    return [
        {
            "bill_id": fs.bill_id,
            "source_key": v.source_key,
            "kind": "bill",
            "sequence": v.sequence,
            "version_label": v.label,
            "filed_date": v.filed_date,
            "filed_at": v.filed_at,
            "pdf_url": v.pdf_url,
            "file_size": v.file_size,
            "file_modified_at": v.file_modified_at,
            "first_seen_at": now,  # insert only; not in _SHADOW_UPDATE
            "last_seen_at": now,
            "listed": True,
        }
        for v in fs.parse.versions
    ]


def _act_rows(plan: SessionPlan, scan: SessionScan, now: datetime) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    if scan.act_entries is None:  # not listed this pass: nothing to say
        return rows
    for bill, (n, acted_at) in sorted(plan.acts.items()):
        if plan.only is not None and bill not in plan.only:
            continue
        facts = scan.act_entries.get(n)
        if facts is None:
            scan.stats["act_file_missing"] += 1
            continue
        key = av.act_source_key(plan.session_code, n)
        rows.append(
            {
                "bill_id": plan.bills[bill],
                "source_key": key,
                "kind": "act",
                "sequence": None,
                "version_label": av.CHAPTERED_LABEL,
                "filed_date": av.central_date(acted_at) if acted_at else None,
                "filed_at": acted_at,
                "pdf_url": av.archive_url(key),
                "file_size": av.mlsd_size(facts.get("size")),
                "file_modified_at": av.mlsd_time(facts.get("modify")),
                "first_seen_at": now,  # insert only; not in _SHADOW_UPDATE
                "last_seen_at": now,
                "listed": True,
            }
        )
    return rows


async def write_session(
    db: AsyncSession, plan: SessionPlan, scan: SessionScan, now: datetime
) -> None:
    """The database half of a pass for one session (one short transaction)."""
    stats = scan.stats
    rows: list[dict[str, Any]] = []
    folder_rows: list[dict[str, Any]] = []
    unchanged_bills: list[uuid.UUID] = []
    # bill_id -> the folder's current version keys ([] = folder gone).
    present: dict[uuid.UUID, list[str]] = {}
    for fs in scan.folders:
        state = plan.folders.get(fs.bill_number)
        row = {
            "session_code": plan.session_code,
            "bill_number": fs.bill_number,
            "bill_id": fs.bill_id,
            "folder_modified_at": fs.folder_modified_at,
            "listing_sha256": fs.listing_sha256,
            "checked_at": now,
            "attempted_at": now,
        }
        if fs.missing:
            stats["folder_missing"] += 1
            folder_rows.append(row | {"status": "missing", "note": None, "version_count": 0})
            present[fs.bill_id] = []
            continue
        if fs.parse is None:
            unchanged_bills.append(fs.bill_id)
            folder_rows.append(row)
            continue
        if state is None or state.listing_sha256 != fs.listing_sha256:
            row["changed_at"] = now
        if fs.parse.anomaly:
            stats["folder_anomaly"] += 1
            logger.warning(
                "arkleg versions: %s/%s not read: %s",
                plan.session_code,
                fs.bill_number,
                fs.parse.anomaly,
            )
            folder_rows.append(
                row
                | {
                    "status": "anomaly",
                    "note": fs.parse.anomaly,
                    "version_count": 0,
                }
            )
            continue
        stats["folder_parsed"] += 1
        rows.extend(_bill_rows(fs, now))
        present[fs.bill_id] = [v.source_key for v in fs.parse.versions]
        folder_rows.append(
            row
            | {
                "status": "ok",
                "note": None,
                "version_count": len(fs.parse.versions),
            }
        )
    # A folder the session listing no longer shows: its files are gone too.
    for bill in scan.gone:
        present[plan.bills[bill]] = []
    # Attempts that failed still move the folder to the back of the queue.
    for bill in scan.failed:
        folder_rows.append(
            {
                "session_code": plan.session_code,
                "bill_number": bill,
                "bill_id": plan.bills[bill],
                "attempted_at": now,
            }
        )
    act_rows = _act_rows(plan, scan, now)
    rows.extend(act_rows)
    await upsert_shadow(db, rows, stats)
    # Files gone from a folder keep their rows (never delete) but stop being
    # "listed": no last_seen_at refresh, no cross-check, not in the report.
    for bill_id, keys in present.items():
        gone = await db.execute(
            text(
                "UPDATE bill_versions_shadow SET listed = false "
                "WHERE kind = 'bill' AND bill_id = :b AND listed "
                "AND NOT (source_key = ANY(:keys))"
            ),
            {"b": bill_id, "keys": keys},
        )
        stats["versions_unlisted"] += gone.rowcount or 0
    if scan.gone:
        await db.execute(
            text(
                "UPDATE arkleg_version_folders SET status = 'missing', note = NULL, "
                "version_count = 0, listing_sha256 = NULL, checked_at = :now "
                "WHERE session_code = :s AND bill_number = ANY(:bills) "
                "AND status IS DISTINCT FROM 'missing'"
            ),
            {"now": now, "s": plan.session_code, "bills": scan.gone},
        )
    if scan.act_entries is not None:
        # The acts directory was read: acts of this session's bills not in it
        # (or no longer this bill's act) stop being listed.
        ids = [bid for bill, bid in plan.bills.items() if plan.only is None or bill in plan.only]
        gone = await db.execute(
            text(
                "UPDATE bill_versions_shadow SET listed = false "
                "WHERE kind = 'act' AND listed AND bill_id = ANY(:ids) "
                "AND NOT (source_key = ANY(:keys))"
            ),
            {"ids": ids, "keys": [r["source_key"] for r in act_rows]},
        )
        stats["acts_unlisted"] += gone.rowcount or 0
    if unchanged_bills:
        await db.execute(
            text(
                "UPDATE bill_versions_shadow SET last_seen_at = :now "
                "WHERE kind = 'bill' AND listed AND bill_id = ANY(:ids)"
            ),
            {"now": now, "ids": unchanged_bills},
        )
    # Upsert folder rows. Columns a row does not name keep their stored value.
    t = ArklegVersionFolder.__table__
    for keys in {tuple(sorted(r)) for r in folder_rows}:
        batch = [r for r in folder_rows if tuple(sorted(r)) == keys]
        stmt = pg_insert(t).values(batch)
        stmt = stmt.on_conflict_do_update(
            index_elements=["session_code", "bill_number"],
            set_={c: stmt.excluded[c] for c in keys if c not in ("session_code", "bill_number")},
        )
        await db.execute(stmt)


# ---------------------------------------------------------------------------
# PreviousVersions cross-check
# ---------------------------------------------------------------------------


def crosscheck_client(transport: httpx.AsyncBaseTransport | None = None) -> httpx.AsyncClient:
    s = get_settings()
    config = polite.PoliteConfig(
        enforce=True,
        interval=s.arkleg_versions_web_interval_s,
        daily_cap=s.arkleg_versions_web_daily_cap,
        rules={},
        user_agent=_USER_AGENT,
    )
    return httpx.AsyncClient(
        transport=polite.PoliteTransport(
            transport or httpx.AsyncHTTPTransport(), config=config, hosts=polite.MemoryHostStore()
        ),
        timeout=httpx.Timeout(30.0, connect=15.0),
        follow_redirects=True,
        trust_env=False,
    )


# An answer (agree / disagree) is final until the folder changes again.
_CROSSCHECK_DONE = text(
    "UPDATE arkleg_version_folders SET crosscheck_status = :st, crosscheck_note = :note, "
    "crosscheck_at = :at, crosscheck_failures = 0, crosscheck_retry_at = NULL "
    "WHERE session_code = :s AND bill_number = :b"
)
# A failed fetch or an unreadable page is not an answer: crosscheck_at stays,
# and the folder is tried again after 1 h, 2 h, 4 h ... capped at 7 days.
_CROSSCHECK_ERROR = text(
    "UPDATE arkleg_version_folders SET crosscheck_status = :st, crosscheck_note = :note, "
    "crosscheck_failures = crosscheck_failures + 1, "
    "crosscheck_retry_at = CAST(:at AS timestamptz) + least(interval '1 hour' * power(2, least(crosscheck_failures, 8)), "
    "interval '7 days') "
    "WHERE session_code = :s AND bill_number = :b"
)


async def crosscheck_pass(
    client: httpx.AsyncClient, sessions: list[str], limit: int, now: datetime, stats: Counter
) -> None:
    """Compare amended folders with the PreviousVersions page, newest change
    first, `limit` pages at most. Never raises for one bad page."""
    if limit <= 0 or not sessions:
        return
    async with session_scope() as db:
        todo = (
            await db.execute(
                text(
                    """
                    SELECT session_code, bill_number, bill_id FROM arkleg_version_folders
                    WHERE status = 'ok' AND version_count >= 2 AND bill_id IS NOT NULL
                      AND session_code = ANY(:sessions)
                      AND (crosscheck_at IS NULL OR crosscheck_at < changed_at)
                      AND (crosscheck_retry_at IS NULL OR crosscheck_retry_at <= :now)
                    ORDER BY changed_at DESC NULLS LAST, session_code, bill_number
                    LIMIT :limit
                    """
                ),
                {"sessions": sessions, "limit": limit, "now": now},
            )
        ).all()
        ours: dict[uuid.UUID, list[tuple[int, str]]] = {}
        if todo:
            for bid, seq, key in (
                await db.execute(
                    text(
                        "SELECT bill_id, sequence, source_key FROM bill_versions_shadow "
                        "WHERE kind = 'bill' AND listed AND bill_id = ANY(:ids)"
                    ),
                    {"ids": [r[2] for r in todo]},
                )
            ).all():
                ours.setdefault(bid, []).append((seq, key))
    results = []
    for session_code, bill, bid in todo:
        try:
            resp = await client.get(listing_url(bill, session_code))
            resp.raise_for_status()
            if resp.url.host not in _WEB_HOSTS or resp.url.path != "/Bills/PreviousVersions":
                listed = None
            else:
                listed = previous_versions(resp.text, bill, session_code)
            status, note = av.crosscheck(ours.get(bid, []), listed)
        except polite.PoliteRefusal as exc:
            logger.warning("arkleg versions: cross-check stopped: %s", exc)
            stats["crosscheck_refused"] += 1
            break
        except Exception as exc:
            status, note = "error", type(exc).__name__
        stats[f"crosscheck_{status}"] += 1
        if status == "disagree":
            logger.warning(
                "arkleg versions: %s/%s disagrees with PreviousVersions: %s",
                session_code,
                bill,
                note,
            )
        results.append({"s": session_code, "b": bill, "st": status, "note": note, "at": now})
    if results:
        async with session_scope() as db:
            for r in results:
                await db.execute(_CROSSCHECK_ERROR if r["st"] == "error" else _CROSSCHECK_DONE, r)


# ---------------------------------------------------------------------------
# A pass
# ---------------------------------------------------------------------------


async def run_pass(
    *,
    mode: str = CHANGED,
    sessions: list[str] | None = None,
    bills: set[str] | None = None,
    crosscheck: bool = True,
    lister_factory: Callable[[], FtpLister] | None = None,
    http: httpx.AsyncClient | None = None,
    now: datetime | None = None,
) -> dict[str, Any]:
    """One pass. Returns counts plus "in_session" (whether any target bill is hot)."""
    s = get_settings()
    now = now or datetime.now(UTC)
    if not s.arkleg_versions_shadow:
        logger.warning("arkleg versions: cutover is not built yet; writing the shadow table only")
    async with session_scope() as db:
        known = await load_sessions(db, sessions or s.arkleg_versions_sessions or None)
        targets = (
            known
            if mode == FULL or sessions
            else open_sessions(known, now, s.arkleg_versions_open_days)
        )
        plans = [
            await load_plan(
                db,
                si,
                full=mode == FULL,
                now=now,
                hot_hours=s.arkleg_versions_hot_hours,
                only={b.upper() for b in bills} if bills else None,
                full_before=now - timedelta(seconds=s.arkleg_versions_full_interval_s),
            )
            for si in targets
        ]
    stats: Counter = Counter(sessions=len(plans))
    open_codes = {si.code for si in open_sessions(known, now, s.arkleg_versions_open_days)}
    in_session = any(p.hot for p in plans if p.session_code in open_codes)
    if not plans:
        return dict(stats) | {"mode": mode, "in_session": False}

    factory = lister_factory or (lambda: FtpLister(_connect, pause_s=s.arkleg_versions_ftp_pause_s))

    def _scan() -> tuple[list[SessionScan], int]:
        with factory() as lister:
            return scan_sessions(
                lister, plans, max_folders=s.arkleg_versions_max_folders
            ), lister.listings

    scans, listings = await asyncio.to_thread(_scan)
    stats["ftp_listings"] = listings
    # A pass cut short by an FTP outage has fewer scans than plans.
    for plan, scan in zip(plans, scans, strict=False):
        async with session_scope() as db:
            await write_session(db, plan, scan, now)
        stats.update(scan.stats)
    if stats["deferred"]:
        logger.warning(
            "arkleg versions: %d folders deferred to the next pass (folder cap)", stats["deferred"]
        )

    if crosscheck and s.arkleg_versions_crosscheck_max:
        client = http or crosscheck_client()
        try:
            await crosscheck_pass(
                client,
                [p.session_code for p in plans],
                s.arkleg_versions_crosscheck_max,
                now,
                stats,
            )
        finally:
            if http is None:
                await client.aclose()
    logger.info("arkleg versions: %s pass %s", mode, dict(stats))
    return dict(stats) | {"mode": mode, "in_session": in_session}


# ---------------------------------------------------------------------------
# Loop
# ---------------------------------------------------------------------------


async def _last_success(job: str) -> datetime | None:
    async with session_scope() as db:
        return (
            await db.execute(
                text("SELECT last_success_at FROM local_heartbeats WHERE job = :job"), {"job": job}
            )
        ).scalar()


async def tick(now: datetime | None = None) -> tuple[str, dict[str, Any], int]:
    """Run whichever pass is due and record it. Returns (mode, stats, seconds
    until the next tick)."""
    s = get_settings()
    started = now or datetime.now(UTC)
    last_full = await _last_success(JOB_FULL)
    mode = (
        FULL
        if last_full is None
        or started - last_full >= timedelta(seconds=s.arkleg_versions_full_interval_s)
        else CHANGED
    )
    stats: dict[str, Any] = {}
    status, note = "ok", mode
    try:
        stats = await run_pass(mode=mode)
        if any(stats.get(k) for k in ("ftp_unavailable", "listing_failed", "deferred")):
            status = "partial"
        if any(stats.get(k) for k in ("folder_anomaly", "crosscheck_disagree", "act_file_missing")):
            note = f"{mode}; see report"
    except Exception as exc:
        status, note = "failed", f"{mode}: {type(exc).__name__}"
        # The loop retries, but cron must see a nonzero exit after the heartbeat.
        stats = {"mode": mode, "status": status}
        logger.exception("arkleg versions: pass failed")
    wait = (
        s.arkleg_versions_session_interval_s
        if stats.get("in_session")
        else s.arkleg_versions_interim_interval_s
    )
    # The weekly full pass counts as done only once it reached every folder
    # (one folder refusing its listing does not hold it up). Until then the
    # next tick, an hour on, is another full pass that carries on from the
    # least recently listed folder.
    full_done = (
        mode == FULL
        and status != "failed"
        and not stats.get("deferred")
        and not stats.get("ftp_unavailable")
    )
    if mode == FULL and not full_done:
        wait = min(wait, s.arkleg_versions_session_interval_s)
    finished = datetime.now(UTC)
    counts = {k: v for k, v in stats.items() if isinstance(v, int) and not isinstance(v, bool)}
    beat = {
        "started_at": started,
        "finished_at": finished,
        "status": status,
        "note": note,
        "stats": counts,
    }
    await heartbeat.record(JOB, next_due_at=finished + timedelta(seconds=wait), **beat)
    if full_done:
        await heartbeat.record(
            JOB_FULL,
            next_due_at=finished + timedelta(seconds=s.arkleg_versions_full_interval_s),
            **beat,
        )
    return mode, stats, wait


async def loop() -> None:
    s = get_settings()
    if not s.arkleg_versions_enabled:
        logger.info("arkleg versions: ARKLEG_VERSIONS_ENABLED is off; not running")
        return
    if not _ftp_ready():
        logger.warning(
            "arkleg versions: ARKLEG_FTP_PASSWORD or ARKLEG_FTP_TLS_SPKI_PIN unset; not running"
        )
        return
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        while True:
            _mode, _stats, wait = await tick()
            await asyncio.sleep(wait)
    except asyncio.CancelledError:
        logger.info("arkleg versions: SIGTERM, stopped")


# ---------------------------------------------------------------------------
# The diff report
# ---------------------------------------------------------------------------


async def load_comparison(
    db: AsyncSession, sessions: list[str] | None = None, *, scanned_only: bool = True
) -> tuple[list[av.LegiscanRow], list[av.ShadowRow], dict[str, Any]]:
    """Both sides for AR, optionally limited to some sessions. With
    `scanned_only`, LegiScan rows count only for bills whose ArkLeg folder has
    been listed, so a partial first pass does not read as missing versions."""
    params: dict[str, Any] = {"j": JURISDICTION, "sessions": sessions or []}
    session_filter = "AND (cardinality(CAST(:sessions AS text[])) = 0 OR s.code = ANY(:sessions))"
    scanned = (
        "AND EXISTS (SELECT 1 FROM arkleg_version_folders f WHERE f.bill_id = b.id "
        "AND f.checked_at IS NOT NULL)"
        if scanned_only
        else ""
    )
    legiscan = [
        av.LegiscanRow(*r)
        for r in (
            await db.execute(
                text(
                    f"""
                    SELECT s.code, upper(b.bill_id), v.doc_id, v.version_label, v.pdf_url, v.filed_date,
                           t.source_resolution->>'status', t.source_resolution->>'resolved_url'
                    FROM bill_versions v
                    JOIN bills b ON b.id = v.bill_id
                    JOIN sessions s ON s.id = b.session_id
                    LEFT JOIN bill_version_texts t ON t.bill_version_id = v.id
                    WHERE s.jurisdiction = :j AND v.source = 'legiscan' {session_filter} {scanned}
                    """
                ),
                params,
            )
        ).all()
    ]
    shadow = [
        av.ShadowRow(*r)
        for r in (
            await db.execute(
                text(
                    f"""
                    SELECT s.code, upper(b.bill_id), sh.source_key, sh.kind, sh.sequence,
                           sh.version_label, sh.filed_date
                    FROM bill_versions_shadow sh
                    JOIN bills b ON b.id = sh.bill_id
                    JOIN sessions s ON s.id = b.session_id
                    WHERE s.jurisdiction = :j AND sh.listed {session_filter}
                    """
                ),
                params,
            )
        ).all()
    ]
    archive = (
        await db.execute(
            text(
                f"""
                    SELECT
                      count(*) FILTER (WHERE f.checked_at IS NOT NULL),
                      count(*) FILTER (WHERE f.status = 'anomaly'),
                      count(*) FILTER (WHERE f.status = 'missing'),
                      count(*) FILTER (WHERE f.crosscheck_status = 'agree'),
                      count(*) FILTER (WHERE f.crosscheck_status = 'disagree'),
                      count(*) FILTER (WHERE f.crosscheck_status = 'error'),
                      (SELECT count(*) FROM bills b JOIN sessions s ON s.id = b.session_id
                       WHERE s.jurisdiction = :j {session_filter}
                         AND NOT EXISTS (SELECT 1 FROM arkleg_version_folders f2
                                         WHERE f2.bill_id = b.id AND f2.checked_at IS NOT NULL)),
                      (SELECT count(*) FROM bill_versions_shadow sh JOIN bills b ON b.id = sh.bill_id
                       JOIN sessions s ON s.id = b.session_id
                       WHERE s.jurisdiction = :j {session_filter} AND sh.kind = 'bill'
                         AND abs(extract(epoch FROM sh.file_modified_at - sh.filed_at)) > 86400)
                    FROM arkleg_version_folders f
                    JOIN sessions s ON s.code = f.session_code AND s.jurisdiction = :j
                    WHERE true {session_filter}
                    """
            ),
            params,
        )
    ).one()
    names = [
        "folders_listed",
        "folders_anomaly",
        "folders_missing",
        "crosscheck_agree",
        "crosscheck_disagree",
        "crosscheck_error",
        "bills_not_listed",
        "reposted_files",
    ]
    return legiscan, shadow, dict(zip(names, archive, strict=True))


async def report(
    sessions: list[str] | None = None, *, samples: int = 5, scanned_only: bool = True
) -> dict[str, Any]:
    async with session_scope() as db:
        legiscan, shadow, archive = await load_comparison(db, sessions, scanned_only=scanned_only)
    out = av.compare(legiscan, shadow, samples=samples).as_dict()
    out["archive"] = archive
    return out


def _print_report(data: dict[str, Any]) -> None:
    rep = av.DiffReport(
        bills=data["bills"],
        legiscan_rows=data["legiscan_rows"],
        shadow_rows=data["shadow_rows"],
        matched=Counter(data["matched"]),
        legiscan_only=Counter(data["legiscan_only"]),
        arkleg_only=Counter(data["arkleg_only"]),
        date_mismatch=data["date_mismatch"],
    )
    rep.by_session.update({k: Counter(v) for k, v in data["by_session"].items()})
    rep.samples.update(data["samples"])
    print(f"archive: {data['archive']}")
    for line in av.report_lines(rep):
        print(line)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    sub = parser.add_subparsers(dest="cmd")
    once = sub.add_parser("once", help="one pass, then exit")
    once.add_argument("--mode", choices=[FULL, CHANGED])
    once.add_argument("--session", action="append", default=None)
    once.add_argument("--bill", action="append", default=None)
    once.add_argument("--no-crosscheck", action="store_true")
    rep = sub.add_parser("report", help="compare LegiScan's AR rows with the shadow table")
    rep.add_argument("--session", action="append", default=None)
    rep.add_argument("--samples", type=int, default=5)
    rep.add_argument("--json", action="store_true")
    rep.add_argument(
        "--all-bills", action="store_true", help="include bills not yet listed on the archive"
    )
    args = parser.parse_args(argv)

    s = get_settings()
    configure_secure_logging(literals=[s.arkleg_ftp_password])
    if args.cmd == "report":
        data = asyncio.run(
            report(args.session, samples=args.samples, scanned_only=not args.all_bills)
        )
        if args.json:
            print(json.dumps(data, indent=2, default=str))
        else:
            _print_report(data)
        return
    if args.cmd == "once":
        if not s.arkleg_versions_enabled:
            raise SystemExit("ARKLEG_VERSIONS_ENABLED is off")
        if not _ftp_ready():
            raise SystemExit("ARKLEG_FTP_PASSWORD or ARKLEG_FTP_TLS_SPKI_PIN unset")
        if args.mode or args.session or args.bill or args.no_crosscheck:
            stats = asyncio.run(
                run_pass(
                    mode=args.mode or CHANGED,
                    sessions=args.session,
                    bills=set(args.bill) if args.bill else None,
                    crosscheck=not args.no_crosscheck,
                )
            )
        else:
            try:
                _mode, stats, _wait = asyncio.run(tick())
            except Exception:
                # A schedule lookup can fail before tick has a pass to record.
                logger.exception("arkleg versions: scheduled tick failed")
                stats = {"status": "failed"}
        print(json.dumps(stats, indent=2, default=str))
        if stats.get("status") == "failed":
            raise SystemExit(1)
        return
    asyncio.run(loop())


if __name__ == "__main__":
    main()
