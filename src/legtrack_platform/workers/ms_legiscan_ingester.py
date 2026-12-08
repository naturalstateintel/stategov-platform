"""Mississippi LegiScan ingester — the MS beachhead's whole ingest path.

Unlike the Arkansas pipeline — where bills arrive via the ArkLeg FTPS feed and
`legiscan_versions_ingester` only *adds versions* to bills that already exist —
Mississippi has no equivalent state feed wired up. So this worker is a FULL
LegiScan ingest writing into the EXISTING platform schema with
`jurisdiction='MS'` (migration 0025 scopes session codes per jurisdiction, so
AR's "2025R" and an MS "2025R" can coexist).

Two modes (settings.ms_ingest_mode):

  dataset (default) — weekly bulk refresh via getDatasetList/getDataset. One
    ZIP per session carries every getBill payload (history/sponsors/texts),
    every getRollCall, and every getPerson, so a full 3-session backfill costs
    ~5 LegiScan queries instead of ~7,700 getBills. Full fidelity: sessions,
    legislators, bills (status/disposition/dates), bill_actions, bill_sponsors,
    bill_versions (metadata + state_link only — full-text extraction stays
    AR-only this milestone), roll_call_votes + legislator_votes. The right
    mode for the MS interim (sine die until Jan 2027); steady state is ~2
    queries/week. Pure mapping lives in `ms_legiscan_dataset`.

  masterlist — the original getMasterListRaw+getBill per-bill path (bills +
    versions only, capped by MS_SESSION_LIMIT). Kept for in-session freshness
    (2027R) where weekly ZIPs are too slow.

KILL-SWITCH: both modes no-op unless `MS_INGEST_ENABLED=1`. The first dataset
poll IS the ~7.7k-bill backfill, and it must not run before the jurisdiction
scoping (migrations 0028/0029 + scoped AR wipes/rollups/detectors) is verified
live in prod — see docs/mississippi-phase2.md. Run it deliberately:

    MS_INGEST_ENABLED=1 uv run python -c "import asyncio; \
      from legtrack_platform.workers.ms_legiscan_ingester import poll_once; \
      asyncio.run(poll_once())"

Deliberately absent in BOTH modes: emit_alert_events, anomaly detectors, and
(dataset mode) extract_pending_versions — the AR pollers own those, scoped to
AR; MS data must not flood alerts or the anomaly feed (see docs).

It reuses the AR version ingester's LegiScan REST client and the change_hash
watermark in `legiscan_bill_sync` so the two stay in lockstep.
"""

from __future__ import annotations

import argparse
import asyncio
import io
import logging
import signal
import zipfile
from typing import Any

import httpx
from sqlalchemy import delete, select, tuple_, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.sql import func

from ..config import get_settings
from ..db import session_scope
from ..log_redaction import configure_secure_logging
from ..models import (
    Bill,
    BillAction,
    BillSponsor,
    BillVersion,
    LegiscanBillSync,
    LegiscanDatasetSync,
    Legislator,
    LegislatorVote,
    RollCallVote,
    Session,
)
from .legiscan_usage import drain_usage
from .legiscan_versions_ingester import (
    _HTTP_TIMEOUT,
    _USER_AGENT,
    FETCH_CONCURRENCY,
    MAX_QUERIES_PER_CYCLE,
    _get_dataset,
    _get_dataset_list,
    _get_master_list,
    _get_session_list,
    _legiscan_get,
    _load_stored_hashes,
    _upsert,
    parse_master_list,  # re-exported for symmetry / tests
    version_rows,
)
from .ms_committee_schedule import sync_ms_committee_schedule_safe
from .ms_legiscan_dataset import (
    action_rows,
    bill_core_row,
    bill_row,  # re-exported (moved to the pure module; tests import from here)
    measure_number,
    member_vote_rows,
    parse_dataset_zip,
    parse_measure_number,  # re-exported likewise
    roll_call_header_row,
    select_dataset_sessions,
    sponsor_rows,
)
from .ms_media_meetings import sync_ms_meetings_if_configured
from .version_text_ingester import extract_pending_versions

logger = logging.getLogger(__name__)

JURISDICTION = "MS"

# masterlist mode: 6h — mirrors the AR version ingester cadence; change_hash
# gating keeps steady-state queries near zero.
POLL_INTERVAL_SECONDS = 6 * 60 * 60

# dataset mode: LegiScan regenerates datasets weekly; daily polls cost 1
# getDatasetList query and almost always find unchanged hashes.
DATASET_POLL_INTERVAL_SECONDS = 24 * 60 * 60

# masterlist-mode guardrail: only ingest the N most-recent sessions. The
# dataset path ignores this (its scope is settings.ms_dataset_year_floor).
MS_SESSION_LIMIT = 1

# Bills written per transaction in dataset mode — bounds memory + txn size on
# the ~4k-bill MS sessions.
DATASET_BILL_BATCH = 500

# Masterlist-mode watermarks are namespaced ("ml:<hash>") in the SHARED
# legiscan_bill_sync.change_hash column. Masterlist writes only bills+versions;
# if it stored the bare LegiScan hash, dataset mode would treat those bills as
# fully synced and skip their actions/sponsors/status/votes-adjacent fields
# FOREVER after an in-session masterlist run (the hash never moves again once
# a session ends). The prefix makes each mode distrust the other's watermark,
# so a mode switch re-processes those bills once and full fidelity self-heals.
MASTERLIST_HASH_PREFIX = "ml:"

# `__all__` exists only so re-exported names aren't flagged as unused imports —
# they're intentional reuse seams for tests.
__all__ = [
    "bill_row",
    "main",
    "parse_master_list",
    "parse_measure_number",
    "poll_once",
    "poll_once_dataset",
    "poll_once_masterlist",
]


# ---------------------------------------------------------------------------
# Pure parsing / planning helpers (unit-tested without the network).
# parse_measure_number + bill_row moved to ms_legiscan_dataset (pure layer) —
# re-exported above.
# ---------------------------------------------------------------------------


def select_target_sessions(
    legiscan_sessions: list[dict[str, Any]], limit: int = MS_SESSION_LIMIT
) -> list[dict[str, Any]]:
    """Pick the `limit` most-recent sessions, regular before special in a year.

    Sort by (year_start desc, special asc) so the current regular session wins
    ties against a same-year special. Conservative on purpose — see
    MS_SESSION_LIMIT.
    """
    # year desc, then regular(0) before special(1) within a year.
    ordered = sorted(
        legiscan_sessions,
        key=lambda s: (-int(s.get("year_start") or 0), int(bool(s.get("special")))),
    )
    return ordered[: max(0, limit)]


def derive_session_row(
    legiscan_session: dict[str, Any], jurisdiction: str = JURISDICTION
) -> dict[str, Any]:
    """Map one LegiScan session dict to a `sessions` upsert row.

    Code is derived deterministically so re-runs upsert the same row:
      regular -> "{year}R"            (e.g. "2026R")
      special -> "{year}S{id}"        (session_id keeps multiple same-year
                                       specials from colliding on the
                                       (jurisdiction, code) unique key)
    """
    year = int(legiscan_session.get("year_start") or 0)
    special = bool(legiscan_session.get("special"))
    sid = int(legiscan_session.get("session_id") or 0)
    if special:
        code = f"{year}S{sid}"
        session_type = "extraordinary"
        label = "Extraordinary"
    else:
        code = f"{year}R"
        session_type = "regular"
        label = "Regular"
    name = (
        str(legiscan_session.get("session_name") or "").strip()
        or f"{year} {label} Session"
    )
    return {
        "jurisdiction": jurisdiction,
        "code": code,
        "year": year,
        "session_type": session_type,
        "name": name[:128],
    }


def plan_ms_work(
    master_entries: list[dict[str, Any]], stored_hashes: dict[int, str]
) -> tuple[list[dict[str, Any]], int]:
    """Decide which bills to getBill this cycle.

    Inverts the AR planner: AR *skips* measures it hasn't ArkLeg-ingested
    (hide-not-fake, because ArkLeg is the source of bills there). MS has no other
    source, so EVERY new-or-changed masterlist measure is work — we create the
    bill from LegiScan itself. A measure whose change_hash already matches our
    watermark is skipped.

    Returns (work, unchanged).
    """
    work: list[dict[str, Any]] = []
    unchanged = 0
    for entry in master_entries:
        lid = entry["legiscan_bill_id"]
        chash = entry["change_hash"]
        if stored_hashes.get(lid) == chash and chash:
            unchanged += 1
            continue
        work.append(entry)
    return work, unchanged


def _chamber_from_role(role: str) -> str | None:
    """LegiScan `role` ('Sen'/'Rep'/'Senator'/'Representative') -> our 'S'/'H',
    matching the AR convention (arkleg_ingester._chamber_from_member_type)."""
    r = (role or "").strip().lower()
    if r.startswith("sen"):
        return "S"
    if r.startswith("rep"):
        return "H"
    return None


def legislator_row(person: dict[str, Any], jurisdiction: str = JURISDICTION) -> dict[str, Any]:
    """Map a LegiScan getSessionPeople person into a `legislators` upsert row.

    Reuses `arkleg_member_id` (AR-historical name, but a generic String(32)
    member-id under the (jurisdiction, arkleg_member_id) composite unique key
    from migration 0025) to hold the LegiScan `people_id`. sponsor_name is left
    null — it's an ArkLeg sponsor-string join key MS doesn't need.
    """
    first = (person.get("first_name") or "").strip()
    last = (person.get("last_name") or "").strip()
    full = (person.get("name") or f"{first} {last}").strip()
    party = (person.get("party") or "").strip() or None
    district = (person.get("district") or "").strip() or None
    return {
        "jurisdiction": jurisdiction,
        "arkleg_member_id": str(person.get("people_id") or "").strip(),
        "first_name": first or None,
        "last_name": last or None,
        "full_name": full or str(person.get("people_id") or ""),
        "chamber": _chamber_from_role(person.get("role") or ""),
        "party": party,
        "district": district,
        "sponsor_name": None,
    }


def people_rows(
    people: list[dict[str, Any]], jurisdiction: str = JURISDICTION
) -> list[dict[str, Any]]:
    """legislator_row over a getSessionPeople list, skipping entries with no
    people_id (the upsert key)."""
    rows: list[dict[str, Any]] = []
    seen: set[str] = set()
    for p in people:
        pid = str(p.get("people_id") or "").strip()
        if not pid or pid in seen:
            continue
        seen.add(pid)
        rows.append(legislator_row(p, jurisdiction))
    return rows


# ---------------------------------------------------------------------------
# LegiScan REST — the one call AR's versions-only ingester didn't need: the FULL
# getBill payload (title + body, not just texts[]), because MS has no other
# source for a bill's metadata.
# ---------------------------------------------------------------------------


async def _get_bill(
    client: httpx.AsyncClient, key: str, legiscan_bill_id: int
) -> dict[str, Any]:
    data = await _legiscan_get(client, key, "getBill", id=legiscan_bill_id)
    return data.get("bill") or {}


async def _get_session_people(
    client: httpx.AsyncClient, key: str, legiscan_session_id: int
) -> list[dict[str, Any]]:
    """getSessionPeople — one query/session — returns the session's members."""
    data = await _legiscan_get(
        client, key, "getSessionPeople", id=legiscan_session_id
    )
    return (data.get("sessionpeople") or {}).get("people") or []


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


async def _ensure_session_id(db: Any, row: dict[str, Any]) -> Any:
    """Select-or-insert a session by (jurisdiction, code); return its id."""
    existing = (
        await db.execute(
            select(Session.id).where(
                Session.jurisdiction == row["jurisdiction"],
                Session.code == row["code"],
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        # Keep mutable fields fresh (name can be backfilled by LegiScan later).
        await db.execute(
            update(Session)
            .where(Session.id == existing)
            .values(year=row["year"], session_type=row["session_type"], name=row["name"])
        )
        return existing
    sess = Session(**row)
    db.add(sess)
    await db.flush()
    return sess.id


async def _bill_id_map(db: Any, our_session_id: Any) -> dict[str, Any]:
    rows = (
        await db.execute(
            select(Bill.bill_id, Bill.id).where(Bill.session_id == our_session_id)
        )
    ).all()
    return {measure: bid for measure, bid in rows}


# ---------------------------------------------------------------------------
# Orchestration
# ---------------------------------------------------------------------------


async def _process_session(
    client: httpx.AsyncClient,
    key: str,
    *,
    our_session_id: Any,
    session_code: str,
    legiscan_session_id: int,
    query_budget: int,
) -> int:
    """Create/update bills + versions for one MS session. Returns queries spent."""
    async with session_scope() as db:
        stored_hashes = await _load_stored_hashes(db, legiscan_session_id)

    master_entries = await _get_master_list(client, key, legiscan_session_id)
    queries = 1

    # Namespace this mode's watermarks — see MASTERLIST_HASH_PREFIX. Applied
    # before planning so both the unchanged-comparison and the sync upsert use
    # the prefixed value consistently.
    for entry in master_entries:
        if entry["change_hash"]:
            entry["change_hash"] = MASTERLIST_HASH_PREFIX + entry["change_hash"]

    work, unchanged = plan_ms_work(master_entries, stored_hashes)

    remaining = max(0, query_budget - queries)
    if len(work) > remaining:
        logger.warning(
            "ms ingester: %s — capping getBill to %d of %d new/changed bills "
            "(query budget); remainder deferred to next cycle",
            session_code,
            remaining,
            len(work),
        )
        work = work[:remaining]

    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def _fetch(
        item: dict[str, Any],
    ) -> tuple[dict[str, Any], dict[str, Any] | None]:
        async with semaphore:
            try:
                return item, await _get_bill(client, key, item["legiscan_bill_id"])
            except Exception:
                logger.exception(
                    "ms getBill failed for %s (legiscan_bill_id=%s)",
                    item["number"],
                    item["legiscan_bill_id"],
                )
                return item, None

    results = await asyncio.gather(*(_fetch(item) for item in work))
    queries += len(work)

    fetched = [(item, bill) for item, bill in results if bill is not None]

    bills_written = 0
    versions_written = 0
    async with session_scope() as db:
        # Pass 1: upsert the bills so we can resolve our UUIDs for versions/sync.
        bill_rows = [
            bill_row(
                our_session_id,
                measure_number(bill) or item["number"],
                bill.get("title"),
            )
            for item, bill in fetched
        ]
        await _upsert(
            db,
            Bill.__table__,
            bill_rows,
            index_elements=["session_id", "bill_id"],
            update_columns=["chamber", "bill_type", "bill_number", "title"],
        )
        bills_written = len(bill_rows)

        id_map = await _bill_id_map(db, our_session_id)

        # Pass 2: versions + advance the change_hash watermark per bill.
        for item, bill in fetched:
            number = measure_number(bill) or item["number"]
            our_bid = id_map.get(number)
            if our_bid is None:
                continue  # upsert race / parse mismatch — skip, never fake
            rows = version_rows(our_bid, bill.get("texts") or [])
            if rows:
                await _upsert(
                    db,
                    BillVersion.__table__,
                    rows,
                    index_elements=["doc_id"],
                    update_columns=[
                        "bill_id",
                        "version_label",
                        "pdf_url",
                        "filed_date",
                    ],
                )
                versions_written += len(rows)
            await _upsert(
                db,
                LegiscanBillSync.__table__,
                [
                    {
                        "legiscan_bill_id": item["legiscan_bill_id"],
                        "legiscan_session_id": legiscan_session_id,
                        "bill_id": our_bid,
                        "change_hash": item["change_hash"],
                        "last_seen_at": func.now(),
                        "last_synced_at": func.now(),
                    }
                ],
                index_elements=["legiscan_bill_id"],
                update_columns=[
                    "legiscan_session_id",
                    "bill_id",
                    "change_hash",
                    "last_seen_at",
                    "last_synced_at",
                ],
            )

    logger.info(
        "ms ingester: %s — %d masterlist bills (%d unchanged), %d bills upserted, "
        "%d version rows upserted",
        session_code,
        len(master_entries),
        unchanged,
        bills_written,
        versions_written,
    )
    return queries


async def _process_people(
    client: httpx.AsyncClient,
    key: str,
    *,
    legiscan_session_id: int,
    jurisdiction: str,
) -> int:
    """Ingest a session's members into `legislators` (jurisdiction-scoped).
    One getSessionPeople query/session. Returns the query count (1)."""
    people = await _get_session_people(client, key, legiscan_session_id)
    rows = people_rows(people, jurisdiction)
    if rows:
        async with session_scope() as db:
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
                ],
            )
    logger.info(
        "ms ingester: session %s — %d legislators upserted",
        legiscan_session_id,
        len(rows),
    )
    return 1


def _ingest_blocked(settings: Any) -> bool:
    """The kill-switch + key guard shared by BOTH poll paths.

    Checked inside each path (not just the dispatcher) so the documented
    manual one-liners and any direct caller hit the same gate — see the
    module docstring for why the default is OFF.
    """
    if not settings.ms_ingest_enabled:
        logger.warning(
            "ms ingester: MS_INGEST_ENABLED is off (kill-switch) — skipping. "
            "Do not enable before the jurisdiction-scoping deploys are "
            "verified live in prod (docs/mississippi-phase2.md)."
        )
        return True
    if not settings.legiscan_api_key:
        logger.warning("ms ingester: LEGISCAN_API_KEY unset; skipping")
        return True
    return False


async def poll_once(jurisdiction: str = JURISDICTION) -> None:
    """Mode dispatcher — see the module docstring."""
    if get_settings().ms_ingest_mode == "masterlist":
        await poll_once_masterlist(jurisdiction)
    else:
        await poll_once_dataset(jurisdiction)


async def poll_once_masterlist(jurisdiction: str = JURISDICTION) -> None:
    settings = get_settings()
    if _ingest_blocked(settings):
        return
    key = settings.legiscan_api_key

    try:
        await _poll_body(key, jurisdiction)
    finally:
        # Flush the shared-budget counter even on a mid-poll crash — this
        # poller is the heaviest spender on the shared 30k/month key once
        # the MS backfill runs.
        await drain_usage()


async def _poll_body(key: str, jurisdiction: str) -> None:
    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT,
        headers={"User-Agent": _USER_AGENT},
        follow_redirects=True,
    ) as client:
        legiscan_sessions = await _get_session_list(client, key, state=jurisdiction)
        queries_used = 1

        targets_meta = select_target_sessions(legiscan_sessions)
        if not targets_meta:
            logger.info(
                "ms ingester: no LegiScan sessions for state=%s", jurisdiction
            )
            return

        # Ensure our session rows exist; map each to its LegiScan session_id.
        targets: list[tuple[Any, str, int]] = []
        async with session_scope() as db:
            for ls in targets_meta:
                row = derive_session_row(ls, jurisdiction)
                our_session_id = await _ensure_session_id(db, row)
                targets.append(
                    (our_session_id, row["code"], int(ls["session_id"]))
                )

        for our_session_id, code, legiscan_session_id in targets:
            if queries_used >= MAX_QUERIES_PER_CYCLE:
                logger.warning(
                    "ms ingester: hit per-cycle query budget (%d); "
                    "remaining sessions deferred",
                    MAX_QUERIES_PER_CYCLE,
                )
                break
            queries_used += await _process_session(
                client,
                key,
                our_session_id=our_session_id,
                session_code=code,
                legiscan_session_id=legiscan_session_id,
                query_budget=MAX_QUERIES_PER_CYCLE - queries_used,
            )
            # Members of this session -> legislators (jurisdiction-scoped). One
            # query; the speaker-ID candidate search attributes MS voices to these.
            queries_used += await _process_people(
                client,
                key,
                legiscan_session_id=legiscan_session_id,
                jurisdiction=jurisdiction,
            )
            # Incremental flush: bounds the in-memory counter (lost on
            # SIGKILL/OOM) to roughly one session's spend.
            await drain_usage()

        # Post-pass: extract full text for any MS versions still lacking it.
        # These are direct PDF fetches (no LegiScan queries), failure-isolated.
        try:
            while (await extract_pending_versions(client))["processed"]:
                pass
        except Exception:
            logger.exception("ms ingester: version-text pass failed")

    logger.info("ms ingester: poll_once complete (queries=%d)", queries_used)


# ---------------------------------------------------------------------------
# Dataset mode — weekly bulk refresh (the backfill is just the first poll)
# ---------------------------------------------------------------------------


async def poll_once_dataset(jurisdiction: str = JURISDICTION) -> None:
    settings = get_settings()
    if _ingest_blocked(settings):
        return
    key = settings.legiscan_api_key

    try:
        await _dataset_poll_body(key, jurisdiction, settings.ms_dataset_year_floor)
    finally:
        # Flush the shared-budget counter even on a mid-poll crash.
        await drain_usage()

    # Post-pass: derive MS scheduled_meetings from the media module's hearing
    # catalog (during the interim, the recordings ARE the schedule) and close
    # the media<->platform join. Failure-isolated; zero LegiScan queries.
    await sync_ms_meetings_if_configured(settings)

    # Post-pass: scrape the MS committee meeting schedule (committee + time +
    # room) into scheduled_meetings — the forward-looking schedule the media
    # catalog can't provide. Failure-isolated; zero LegiScan queries.
    await sync_ms_committee_schedule_safe()


async def _dataset_poll_body(key: str, jurisdiction: str, year_floor: int) -> None:
    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT,
        headers={"User-Agent": _USER_AGENT},
        follow_redirects=True,
    ) as client:
        datasetlist = await _get_dataset_list(client, key, state=jurisdiction)
        targets = select_dataset_sessions(datasetlist, year_floor)
        if not targets:
            logger.info(
                "ms dataset ingester: no datasets for state=%s year>=%d",
                jurisdiction,
                year_floor,
            )
            return

        pulled = 0
        for entry in targets:
            legiscan_session_id = int(entry["session_id"])
            dataset_hash = str(entry.get("dataset_hash") or "")
            row = derive_session_row(entry, jurisdiction)

            async with session_scope() as db:
                our_session_id = await _ensure_session_id(db, row)
                stored_hash = (
                    await db.execute(
                        select(LegiscanDatasetSync.dataset_hash).where(
                            LegiscanDatasetSync.session_id == our_session_id
                        )
                    )
                ).scalar_one_or_none()

            if dataset_hash and stored_hash == dataset_hash:
                logger.info(
                    "ms dataset ingester: %s unchanged (hash match); skipping",
                    row["code"],
                )
                continue

            zip_bytes = await _get_dataset(
                client, key, legiscan_session_id, str(entry.get("access_key") or "")
            )
            logger.info(
                "ms dataset ingester: %s — dataset pulled (%.1f MB)",
                row["code"],
                len(zip_bytes) / 1e6,
            )
            with zipfile.ZipFile(io.BytesIO(zip_bytes)) as zf:
                await _ingest_dataset_zip(
                    zf,
                    our_session_id=our_session_id,
                    session_code=row["code"],
                    legiscan_session_id=legiscan_session_id,
                    jurisdiction=jurisdiction,
                )

            # Advance the dataset watermark only after the whole session
            # ingested cleanly — a partial failure re-pulls next cycle.
            async with session_scope() as db:
                await _upsert(
                    db,
                    LegiscanDatasetSync.__table__,
                    [
                        {
                            "session_id": our_session_id,
                            "dataset_hash": dataset_hash,
                            "dataset_date": _parse_dataset_date(
                                entry.get("dataset_date")
                            ),
                            "last_pulled_at": func.now(),
                        }
                    ],
                    index_elements=["session_id"],
                    update_columns=["dataset_hash", "dataset_date", "last_pulled_at"],
                )
            pulled += 1
            # Incremental flush: bounds the in-memory counter (lost on
            # SIGKILL/OOM) to roughly one session's spend.
            await drain_usage()

    logger.info(
        "ms dataset ingester: poll complete — %d/%d datasets pulled",
        pulled,
        len(targets),
    )


def _parse_dataset_date(s: Any) -> Any:
    from .legiscan_versions_ingester import _parse_legiscan_date

    return _parse_legiscan_date(s if isinstance(s, str) else None)


async def _ms_people_index(db: Any, jurisdiction: str) -> dict[str, Any]:
    """str(LegiScan people_id) -> legislator UUID, across ALL of the
    jurisdiction's legislators (datasets people + previously-loaded rows —
    `arkleg_member_id` holds the people_id for MS, per migration 0025)."""
    rows = (
        await db.execute(
            select(Legislator.arkleg_member_id, Legislator.id).where(
                Legislator.jurisdiction == jurisdiction
            )
        )
    ).all()
    return {mid: lid for mid, lid in rows}


async def _ingest_dataset_zip(
    zf: zipfile.ZipFile,
    *,
    our_session_id: Any,
    session_code: str,
    legiscan_session_id: int,
    jurisdiction: str,
) -> dict[str, int]:
    """Ingest one session's dataset ZIP. Three passes over the (seekable)
    archive so memory stays bounded by one bill batch, not the session:

      1. people  -> legislators upsert (so sponsor/vote resolution is total)
      2. bills   -> bills/bill_actions/bill_sponsors/bill_versions +
                    legiscan_bill_sync watermark, in DATASET_BILL_BATCH chunks,
                    change_hash-gated so steady-state weeks touch only movers
      3. votes   -> roll_call_votes + legislator_votes, insert-only on the
                    (bill_id, chamber, arkleg_rcs) natural key (port of the AR
                    vote ingester's _persist_vote semantics)

    bill_actions are UPSERTed on their natural key + stale rows pruned — NEVER
    the AR wipe-and-reinsert pattern: stable row UUIDs are what keep the
    action_added alert dedupe from re-emitting a tracked bill's whole history
    on every weekly refresh.

    Returns counters (for logs/tests).
    """
    # --- Pass 1: people -------------------------------------------------
    people = [p for _, p in parse_dataset_zip(zf, kinds=("people",))]
    rows = people_rows(people, jurisdiction)
    async with session_scope() as db:
        if rows:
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
                ],
            )
        people_index = await _ms_people_index(db, jurisdiction)
        stored_hashes = await _load_stored_hashes(db, legiscan_session_id)

    # --- Pass 2: bills (batched) ----------------------------------------
    counters = {
        "people": len(rows),
        "bills_seen": 0,
        "bills_unchanged": 0,
        "bills_written": 0,
        "actions_written": 0,
        "sponsors_written": 0,
        "versions_written": 0,
        "votes_inserted": 0,
        "member_votes": 0,
        "sponsors_unresolved": 0,
    }
    # legiscan bill_id -> our measure number; needed by the votes pass (vote
    # files reference bills by LegiScan id). Covers ALL bills incl. unchanged.
    lid_to_number: dict[int, str] = {}

    batch: list[dict[str, Any]] = []

    async def _flush_bills(batch: list[dict[str, Any]]) -> None:
        if not batch:
            return
        # In-batch dedup on the upsert's conflict key: two members normalizing
        # to one measure number (e.g. 'HB1' + a stray 'HB01' file) would make
        # the multi-row ON CONFLICT DO UPDATE "affect row a second time" and
        # crash-loop every poll until LegiScan fixes the dataset. Last wins,
        # and the per-bill writes below iterate the same deduped list.
        batch = list({measure_number(b): b for b in batch}.values())
        async with session_scope() as db:
            await _upsert(
                db,
                Bill.__table__,
                [bill_core_row(our_session_id, b) for b in batch],
                index_elements=["session_id", "bill_id"],
                update_columns=[
                    "chamber",
                    "bill_type",
                    "bill_number",
                    "title",
                    "status",
                    "disposition",
                    "introduced_date",
                    "last_action_date",
                ],
            )
            id_map = await _bill_id_map(db, our_session_id)
            for bill in batch:
                number = measure_number(bill)
                our_bid = id_map.get(number)
                if our_bid is None:
                    continue  # parse mismatch — skip, never fake

                acts = action_rows(our_bid, bill)
                if acts:
                    await _upsert(
                        db,
                        BillAction.__table__,
                        acts,
                        index_elements=["bill_id", "action_date", "sequence"],
                        update_columns=["chamber", "action_description"],
                    )
                    # Prune actions LegiScan no longer reports (history is
                    # effectively append-only; this only fires on corrections).
                    # Deliberately SKIPPED when acts is empty: a changed bill
                    # whose history parses to zero rows is indistinguishable
                    # from a LegiScan date hiccup, and wiping-then-recreating
                    # churns the row UUIDs the action_added dedupe keys on
                    # (hide-not-fake: keep what we had).
                    await db.execute(
                        delete(BillAction)
                        .where(BillAction.bill_id == our_bid)
                        .where(
                            tuple_(
                                BillAction.action_date, BillAction.sequence
                            ).not_in(
                                [(a["action_date"], a["sequence"]) for a in acts]
                            )
                        )
                    )
                counters["actions_written"] += len(acts)

                sp_rows, unresolved = sponsor_rows(
                    our_bid, bill.get("sponsors") or [], people_index
                )
                counters["sponsors_unresolved"] += len(unresolved)
                if sp_rows:
                    await _upsert(
                        db,
                        BillSponsor.__table__,
                        sp_rows,
                        index_elements=["bill_id", "legislator_id"],
                        update_columns=["sponsor_type"],
                    )
                    # Prune sponsors LegiScan no longer lists (a withdrawn
                    # sponsorship is politically meaningful, and detectors key
                    # on sponsor_type='primary'). Guarded like the action
                    # prune: an all-unresolved or empty sponsors[] keeps what
                    # we had rather than wiping real rows on a data hiccup.
                    await db.execute(
                        delete(BillSponsor)
                        .where(BillSponsor.bill_id == our_bid)
                        .where(
                            BillSponsor.legislator_id.not_in(
                                [r["legislator_id"] for r in sp_rows]
                            )
                        )
                    )
                    counters["sponsors_written"] += len(sp_rows)

                v_rows = version_rows(our_bid, bill.get("texts") or [])
                if v_rows:
                    await _upsert(
                        db,
                        BillVersion.__table__,
                        v_rows,
                        index_elements=["doc_id"],
                        update_columns=[
                            "bill_id",
                            "version_label",
                            "pdf_url",
                            "filed_date",
                        ],
                    )
                    counters["versions_written"] += len(v_rows)

                await _upsert(
                    db,
                    LegiscanBillSync.__table__,
                    [
                        {
                            "legiscan_bill_id": int(bill["bill_id"]),
                            "legiscan_session_id": legiscan_session_id,
                            "bill_id": our_bid,
                            "change_hash": (bill.get("change_hash") or "").strip(),
                            "last_seen_at": func.now(),
                            "last_synced_at": func.now(),
                        }
                    ],
                    index_elements=["legiscan_bill_id"],
                    update_columns=[
                        "legiscan_session_id",
                        "bill_id",
                        "change_hash",
                        "last_seen_at",
                        "last_synced_at",
                    ],
                )
                counters["bills_written"] += 1

    for _, bill in parse_dataset_zip(zf, kinds=("bill",)):
        lid = bill.get("bill_id")
        number = measure_number(bill)
        if lid is None or not number:
            continue
        lid = int(lid)
        lid_to_number[lid] = number
        counters["bills_seen"] += 1
        chash = (bill.get("change_hash") or "").strip()
        if chash and stored_hashes.get(lid) == chash:
            counters["bills_unchanged"] += 1
            continue
        batch.append(bill)
        if len(batch) >= DATASET_BILL_BATCH:
            await _flush_bills(batch)
            batch = []
    await _flush_bills(batch)

    # --- Pass 3: roll calls ----------------------------------------------
    async with session_scope() as db:
        id_map = await _bill_id_map(db, our_session_id)
        unresolved_votes = 0
        for _, vote in parse_dataset_zip(zf, kinds=("vote",)):
            v_lid = vote.get("bill_id")
            number = lid_to_number.get(int(v_lid)) if v_lid is not None else None
            our_bid = id_map.get(number) if number else None
            if our_bid is None:
                unresolved_votes += 1
                continue
            header = roll_call_header_row(our_bid, number, vote)
            if header is None:
                unresolved_votes += 1
                continue
            stmt = (
                pg_insert(RollCallVote.__table__)
                .values(**header)
                .on_conflict_do_nothing(
                    index_elements=["bill_id", "chamber", "arkleg_rcs"]
                )
                .returning(RollCallVote.__table__.c.id)
            )
            vote_uuid = (await db.execute(stmt)).scalar_one_or_none()
            if vote_uuid is None:
                continue  # already ingested — insert-only, like AR
            m_rows, skipped = member_vote_rows(vote.get("votes") or [], people_index)
            if m_rows:
                await db.execute(
                    pg_insert(LegislatorVote.__table__).values(
                        [{"vote_id": vote_uuid, **m} for m in m_rows]
                    )
                )
                counters["member_votes"] += len(m_rows)
            if skipped:
                logger.warning(
                    "ms dataset ingester: %s rcs %s — %d member votes unresolved",
                    session_code,
                    header["arkleg_rcs"],
                    len(skipped),
                )
            counters["votes_inserted"] += 1

    logger.info(
        "ms dataset ingester: %s — %d people; %d bills seen (%d unchanged, "
        "%d written), %d actions, %d sponsors (%d unresolved), %d versions; "
        "%d roll calls inserted (%d unresolved), %d member votes",
        session_code,
        counters["people"],
        counters["bills_seen"],
        counters["bills_unchanged"],
        counters["bills_written"],
        counters["actions_written"],
        counters["sponsors_written"],
        counters["sponsors_unresolved"],
        counters["versions_written"],
        counters["votes_inserted"],
        unresolved_votes,
        counters["member_votes"],
    )
    return counters


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Mississippi LegiScan ingester")
    ap.add_argument("--once", action="store_true", help="run one poll pass and exit (for Railway cron)")
    args = ap.parse_args([] if argv is None else argv)
    # LegiScan carries the API key as a `?key=` query param, so it rides inside
    # every request URL — and httpx embeds that URL in HTTPStatusError messages.
    # Redact secrets at the log boundary (covers exception tracebacks, which the
    # httpx INFO-silencing folded into configure_secure_logging cannot reach).
    configure_secure_logging(literals=[get_settings().legiscan_api_key])
    mode = get_settings().ms_ingest_mode
    interval = (
        POLL_INTERVAL_SECONDS
        if mode == "masterlist"
        else DATASET_POLL_INTERVAL_SECONDS
    )
    logger.info(
        "ms legiscan ingester starting; mode=%s poll interval=%ss", mode, interval
    )
    # Railway sends SIGTERM on every redeploy; Python's default disposition
    # kills the interpreter WITHOUT unwinding finally blocks, which would
    # strand the in-memory usage counter. Convert it to task cancellation so
    # poll_once's try/finally drains within the shutdown grace period.
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        if args.once:
            await poll_once()
            return
        while True:
            try:
                await poll_once()
            except Exception:
                logger.exception("ms ingester poll failed")
            await asyncio.sleep(interval)
    except asyncio.CancelledError:
        logger.info("ms ingester: SIGTERM — shut down cleanly")


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
