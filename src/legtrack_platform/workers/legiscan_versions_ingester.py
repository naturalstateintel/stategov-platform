"""LegiScan bill-text / version ingester.

Populates `bill_versions` with each published text version of an Arkansas bill
(Draft / Introduced / Engrossed / Enrolled / Chaptered …) from the LegiScan
Pull API. We store version METADATA + the official ArkLeg PDF link, not the
document body — matching the bill_versions schema
(doc_id / version_label / pdf_url / filed_date).

Source: LegiScan Pull API v1.91 — every call is `GET https://api.legiscan.com/`
with `key=` + `op=` query params. Credentials belong to the stateleg-v2
environment secrets project; monitoring follows the configured account quota.

Flow (bounded per cycle, with separate account-quota monitoring):
  getSessionList&state=AR        → resolve AR session_ids               (1 call)
  getMasterListRaw&id=SESSION    → {bill_id, number, change_hash} per   (1 call)
                                   bill. Diff change_hash vs
                                   legiscan_bill_sync; only getBill the
                                   bills that actually changed.
  getBill&id=BILL_ID             → texts[] (doc_id/type/date/state_link).
                                   No getBillText is needed — texts[] already
                                   carries the ArkLeg PDF link + filing date,
                                   which is all the metadata table stores.

Idempotency: upsert bill_versions on `doc_id` (LegiScan's stable per-doc key).
Bills LegiScan knows but we haven't ArkLeg-ingested yet are skipped, never
faked (hide-not-fake) — they get picked up once they land in `bills`.

Runs as its own Railway process (Procfile `legiscan_ingester`). 6h cadence:
texts are "Static" once issued, and the change_hash diff keeps steady-state
queries near zero.
"""

from __future__ import annotations

import argparse
import asyncio
import base64
import logging
import signal
from datetime import date
from typing import Any

import httpx
from sqlalchemy import select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql import func

from ..config import get_settings
from ..db import session_scope
from ..log_redaction import configure_secure_logging
from ..models import BillVersion, LegiscanBillSync, Session
from . import version_followups
from .legiscan_usage import count_call, drain_usage
from .version_text_ingester import drain_exclusive

logger = logging.getLogger(__name__)

# LegiScan carries the API key as a `?key=` query param, and httpx logs every
# request URL at INFO — which would print the secret. Silence httpx/httpcore at
# import time (not only inside main()) so the key stays out of logs even when
# poll_once() is invoked directly, e.g. the documented manual MS dataset
# backfill that bypasses main(). The long-running workers additionally install
# RedactingFormatter via configure_secure_logging() for defense in depth.
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("httpcore").setLevel(logging.WARNING)

LEGISCAN_BASE = "https://api.legiscan.com/"

# 6h — texts are Static once issued; change_hash gating keeps queries low.
POLL_INTERVAL_SECONDS = 6 * 60 * 60

# getBill fetch concurrency. LegiScan is a shared origin — keep this gentle.
FETCH_CONCURRENCY = 4

# Hard guardrail against a pathological all-changed cycle exhausting the
# monthly quota. A full first-backfill of AR-2025 (~1900 bills) fits in one
# cycle; anything beyond this gets deferred to the next cycle (its sync row
# keeps a stale change_hash, so it is re-selected).
MAX_QUERIES_PER_CYCLE = 2500

UPSERT_BATCH = 1000

_USER_AGENT = (
    "StateLegBot/0.1 (+https://stategov.io; admin@example.org)"
)

_HTTP_TIMEOUT = 30.0
_HTTP_ATTEMPTS = 3


# ---------------------------------------------------------------------------
# Pure parsing / planning helpers (unit-tested without the network)
# ---------------------------------------------------------------------------


def _parse_legiscan_date(s: str | None) -> date | None:
    """LegiScan dates are 'YYYY-MM-DD', '' or '0000-00-00' (= unknown)."""
    if not s:
        return None
    s = s.strip()
    if not s or s.startswith("0000"):
        return None
    try:
        return date.fromisoformat(s)
    except ValueError:
        return None


def _session_is_special(code: str) -> bool:
    """Whether a session is special/extraordinary, for matching LegiScan's
    `special` flag.

    LegiScan flags only true special/extraordinary sessions special=1; regular
    AND fiscal sessions are special=0. Our `session_type` is unreliable here —
    the arkleg ingester buckets BOTH fiscal and special sessions under
    'extraordinary', so a fiscal session (e.g. 2026F) would wrongly match
    LegiScan's special session. The session CODE suffix is the reliable
    discriminator: regular ends 'R', fiscal ends 'F', special carries an 'S'
    (e.g. 2026S1). So special iff the post-year suffix contains 'S'.
    """
    suffix = code[4:] if len(code) > 4 else code
    return "S" in suffix.upper()


def match_legiscan_session(
    year: int, is_special: bool, legiscan_sessions: list[dict[str, Any]]
) -> int | None:
    """Resolve one of our sessions to a LegiScan session_id by (year, special).

    Returns None when the match is ambiguous (e.g. multiple special sessions in
    a year) or absent — we skip rather than guess (hide-not-fake).
    """
    matches = [
        s
        for s in legiscan_sessions
        if s.get("year_start") == year and bool(s.get("special")) == is_special
    ]
    if len(matches) == 1:
        return int(matches[0]["session_id"])
    return None


def parse_master_list(payload: dict[str, Any]) -> list[dict[str, Any]]:
    """Flatten a getMasterListRaw response into [{legiscan_bill_id, number,
    change_hash}]. The masterlist dict is index-keyed with a 'session' sub-key
    that we skip.
    """
    masterlist = payload.get("masterlist") or {}
    out: list[dict[str, Any]] = []
    for key, value in masterlist.items():
        if key == "session" or not isinstance(value, dict):
            continue
        bid = value.get("bill_id")
        number = value.get("number")
        change_hash = value.get("change_hash")
        if bid is None or not number:
            continue
        out.append(
            {
                "legiscan_bill_id": int(bid),
                "number": str(number).strip(),
                "change_hash": (change_hash or "").strip(),
            }
        )
    return out


def version_rows(our_bill_id: Any, texts: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Map a bill's LegiScan texts[] into bill_versions row dicts.

    pdf_url prefers `state_link` (the official ArkLeg PDF — no legiscan.com infra
    leak) and falls back to `url`. Dedups on doc_id within the batch.
    """
    rows: list[dict[str, Any]] = []
    seen: set[int] = set()
    for t in texts:
        doc_id = t.get("doc_id")
        if doc_id is None:
            continue
        doc_id = int(doc_id)
        if doc_id in seen:
            continue
        seen.add(doc_id)
        label = (t.get("type") or "").strip() or "Version"
        pdf_url = t.get("state_link") or t.get("url") or None
        rows.append(
            {
                "bill_id": our_bill_id,
                "doc_id": doc_id,
                "version_label": label[:64],
                "pdf_url": pdf_url,
                "filed_date": _parse_legiscan_date(t.get("date")),
            }
        )
    return rows


def plan_work(
    master_entries: list[dict[str, Any]],
    measure_map: dict[str, Any],
    stored_hashes: dict[int, str],
    legiscan_session_id: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, int]:
    """Decide which bills to getBill this cycle.

    Returns (work, sighting_rows, skipped_no_bill, unchanged):
      - work:    bills that are mapped to one of our bills AND changed since the
                 last successful sync → fetch + ingest versions.
      - sighting_rows: a legiscan_bill_sync upsert row for EVERY masterlist
                 entry (refreshes last_seen_at + the our-bill link; never
                 advances change_hash, which only Pass B sets on success).
      - skipped_no_bill: LegiScan bills we haven't ingested yet (hidden).
      - unchanged: mapped bills whose change_hash matches the stored value.
    """
    work: list[dict[str, Any]] = []
    sighting_rows: list[dict[str, Any]] = []
    skipped_no_bill = 0
    unchanged = 0
    for entry in master_entries:
        lid = entry["legiscan_bill_id"]
        number = entry["number"]
        chash = entry["change_hash"]
        our_bid = measure_map.get(number)
        sighting_rows.append(
            {
                "legiscan_bill_id": lid,
                "legiscan_session_id": legiscan_session_id,
                "bill_id": our_bid,
                # change_hash NULL on insert; preserved on conflict (Pass A does
                # not list it in update_columns). Pass B advances it on success.
                "change_hash": None,
                "last_seen_at": func.now(),
            }
        )
        if our_bid is None:
            skipped_no_bill += 1
            continue
        if stored_hashes.get(lid) == chash and chash:
            unchanged += 1
            continue
        work.append(
            {
                "legiscan_bill_id": lid,
                "number": number,
                "change_hash": chash,
                "bill_id": our_bid,
            }
        )
    return work, sighting_rows, skipped_no_bill, unchanged


# ---------------------------------------------------------------------------
# LegiScan REST client
# ---------------------------------------------------------------------------


async def _legiscan_get(
    client: httpx.AsyncClient,
    key: str,
    op: str,
    *,
    request_timeout: float | None = None,
    **params: Any,
) -> dict[str, Any]:
    """One LegiScan Pull API call. Retries on timeout/network only (never 4xx),
    and raises on a non-OK API status.

    `request_timeout` overrides the client default for ops with oversized
    payloads (getDataset ZIPs are tens of MB inside a JSON envelope).
    """
    query = {"key": key, "op": op, **params}
    timeout = (
        request_timeout if request_timeout is not None else httpx.USE_CLIENT_DEFAULT
    )
    last_exc: Exception | None = None
    for attempt in range(_HTTP_ATTEMPTS):
        try:
            # Shared-budget spend is counted per HTTP attempt (conservative:
            # a timed-out request may still have been served + billed).
            count_call()
            resp = await client.get(LEGISCAN_BASE, params=query, timeout=timeout)
            try:
                resp.raise_for_status()
            except httpx.HTTPStatusError as exc:
                # httpx's HTTPStatusError embeds the full request URL — which
                # carries the LegiScan API key as a `?key=` query param — in its
                # message. Re-raise without the URL (and suppress the chained
                # context via `from None`) so the secret can't reach the deploy
                # logs through any downstream logger.exception().
                raise RuntimeError(
                    f"legiscan {op}: HTTP {exc.response.status_code}"
                ) from None
            data = resp.json()
            status = data.get("status")
            if status != "OK":
                alert = data.get("alert") or {}
                raise RuntimeError(
                    f"legiscan {op}: status={status} {alert.get('message', '')}".strip()
                )
            return data
        except (httpx.TimeoutException, httpx.NetworkError) as exc:
            last_exc = exc
            backoff = 1.5 * (attempt + 1)
            logger.info(
                "legiscan %s: %s; retry %d/%d in %.1fs",
                op,
                type(exc).__name__,
                attempt + 1,
                _HTTP_ATTEMPTS,
                backoff,
            )
            await asyncio.sleep(backoff)
    assert last_exc is not None
    raise last_exc


async def _get_session_list(
    client: httpx.AsyncClient, key: str, state: str = "AR"
) -> list[dict[str, Any]]:
    data = await _legiscan_get(client, key, "getSessionList", state=state)
    return data.get("sessions") or []


async def _get_master_list(
    client: httpx.AsyncClient, key: str, legiscan_session_id: int
) -> list[dict[str, Any]]:
    data = await _legiscan_get(
        client, key, "getMasterListRaw", id=legiscan_session_id
    )
    return parse_master_list(data)


async def _get_bill_texts(
    client: httpx.AsyncClient, key: str, legiscan_bill_id: int
) -> list[dict[str, Any]]:
    data = await _legiscan_get(client, key, "getBill", id=legiscan_bill_id)
    bill = data.get("bill") or {}
    return bill.get("texts") or []


async def _get_dataset_list(
    client: httpx.AsyncClient, key: str, state: str
) -> list[dict[str, Any]]:
    """getDatasetList — one query — weekly per-session dataset inventory.

    Each entry carries `session_id`, `dataset_hash`, `dataset_date`,
    `dataset_size`, and the `access_key` needed by getDataset.
    """
    data = await _legiscan_get(client, key, "getDatasetList", state=state)
    return data.get("datasetlist") or []


# getDataset envelopes a base64 ZIP that can run tens of MB — give the JSON
# download far more headroom than the 30s default for small ops.
_DATASET_HTTP_TIMEOUT = 180.0


async def _get_dataset(
    client: httpx.AsyncClient, key: str, legiscan_session_id: int, access_key: str
) -> bytes:
    """getDataset — one query — the full session archive as raw ZIP bytes.

    The ZIP contains every getBill payload (history/sponsors/texts/...), every
    getRollCall (per-member votes), and every getPerson for the session —
    which makes a 3-session MS backfill ~5 queries instead of ~7,700 getBills.
    Per the v1.91 manual the ZIP arrives MIME64-encoded inside the JSON
    envelope, so peak memory during decode is a small multiple of the dataset
    size — fine for a worker process, but don't call this from a request path.
    """
    data = await _legiscan_get(
        client,
        key,
        "getDataset",
        request_timeout=_DATASET_HTTP_TIMEOUT,
        id=legiscan_session_id,
        access_key=access_key,
    )
    dataset = data.get("dataset") or {}
    blob = dataset.get("zip") or ""
    return base64.b64decode(blob)


# ---------------------------------------------------------------------------
# DB helpers
# ---------------------------------------------------------------------------


async def _upsert(
    db: AsyncSession,
    model: Any,
    rows: list[dict[str, Any]],
    *,
    index_elements: list[str],
    update_columns: list[str],
) -> None:
    if not rows:
        return
    for i in range(0, len(rows), UPSERT_BATCH):
        batch = rows[i : i + UPSERT_BATCH]
        stmt = pg_insert(model).values(batch)
        stmt = stmt.on_conflict_do_update(
            index_elements=index_elements,
            set_={c: stmt.excluded[c] for c in update_columns},
        )
        await db.execute(stmt)


async def _load_measure_map(
    db: AsyncSession, our_session_id: Any
) -> dict[str, Any]:
    from ..models import Bill

    rows = (
        await db.execute(
            select(Bill.bill_id, Bill.id).where(Bill.session_id == our_session_id)
        )
    ).all()
    return {measure: bid for measure, bid in rows}


async def _load_stored_hashes(
    db: AsyncSession, legiscan_session_id: int
) -> dict[int, str]:
    rows = (
        await db.execute(
            select(
                LegiscanBillSync.legiscan_bill_id, LegiscanBillSync.change_hash
            ).where(
                LegiscanBillSync.legiscan_session_id == legiscan_session_id,
                LegiscanBillSync.change_hash.is_not(None),
            )
        )
    ).all()
    return {lid: chash for lid, chash in rows}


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
    """Ingest versions for one session. Returns the number of queries spent."""
    # Read txn: our measures + the change_hash watermark.
    async with session_scope() as db:
        measure_map = await _load_measure_map(db, our_session_id)
        stored_hashes = await _load_stored_hashes(db, legiscan_session_id)

    if not measure_map:
        logger.info(
            "legiscan ingester: %s has no ingested bills yet; skipping",
            session_code,
        )
        return 0

    master_entries = await _get_master_list(client, key, legiscan_session_id)
    queries = 1

    work, sighting_rows, skipped_no_bill, unchanged = plan_work(
        master_entries, measure_map, stored_hashes, legiscan_session_id
    )

    # Refresh sightings (last_seen_at + our-bill link) for every masterlist bill.
    async with session_scope() as db:
        await _upsert(
            db,
            LegiscanBillSync.__table__,
            sighting_rows,
            index_elements=["legiscan_bill_id"],
            update_columns=["legiscan_session_id", "bill_id", "last_seen_at"],
        )

    # Cap getBill work to the remaining query budget; the rest re-selects next
    # cycle (its sync row keeps a stale change_hash). Never silently drop.
    remaining = max(0, query_budget - queries)
    if len(work) > remaining:
        logger.warning(
            "legiscan ingester: %s — capping getBill to %d of %d changed bills "
            "(query budget); remainder deferred to next cycle",
            session_code,
            remaining,
            len(work),
        )
        work = work[:remaining]

    # Fetch changed bills concurrently.
    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def _fetch(item: dict[str, Any]) -> tuple[dict[str, Any], list[dict[str, Any]] | None]:
        async with semaphore:
            try:
                texts = await _get_bill_texts(client, key, item["legiscan_bill_id"])
                return item, texts
            except Exception:
                logger.exception(
                    "legiscan getBill failed for %s (legiscan_bill_id=%s)",
                    item["number"],
                    item["legiscan_bill_id"],
                )
                return item, None

    results = await asyncio.gather(*(_fetch(item) for item in work))
    queries += len(work)

    # Write versions + advance the watermark for successfully-fetched bills.
    versions_written = 0
    bills_synced = 0
    async with session_scope() as db:
        for item, texts in results:
            if texts is None:
                continue  # leave change_hash stale → retried next cycle
            rows = version_rows(item["bill_id"], texts)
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
            await db.execute(
                update(LegiscanBillSync)
                .where(
                    LegiscanBillSync.legiscan_bill_id == item["legiscan_bill_id"]
                )
                .values(change_hash=item["change_hash"], last_synced_at=func.now())
            )
            bills_synced += 1

    logger.info(
        "legiscan ingester: %s — %d masterlist bills (%d unchanged, %d not-yet-ingested), "
        "%d bills synced, %d version rows upserted",
        session_code,
        len(master_entries),
        unchanged,
        skipped_no_bill,
        bills_synced,
        versions_written,
    )
    return queries


async def poll_once(jurisdiction: str = "AR") -> None:
    """Sync bill_versions for one jurisdiction's already-ingested bills.

    `jurisdiction` (default 'AR') scopes BOTH the LegiScan session list
    (`getSessionList&state=<jurisdiction>`) and which of our sessions we try to
    match. This ingester only ADDS versions to bills that already exist — for AR
    those come from the ArkLeg FTPS feed. A jurisdiction that has no separate
    bill feed (e.g. MS) should use the full LegiScan ingester
    (`ms_legiscan_ingester`), which creates the sessions + bills first.

    Scoping the session query by jurisdiction also keeps the AR run from trying
    to match a second state's sessions against the AR LegiScan session list once
    non-AR rows land in `sessions`.
    """
    settings = get_settings()
    if not settings.legiscan_api_key:
        logger.warning("legiscan ingester: LEGISCAN_API_KEY unset; skipping")
        return
    key = settings.legiscan_api_key

    try:
        await _poll_body(key, jurisdiction)
    finally:
        # Flush the shared-budget counter even on a mid-poll crash — losing
        # counts on a shared 30k/month key means flying blind on spend.
        await drain_usage()


async def _poll_body(key: str, jurisdiction: str) -> None:
    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT,
        headers={"User-Agent": _USER_AGENT},
        follow_redirects=True,
    ) as client:
        legiscan_sessions = await _get_session_list(client, key, state=jurisdiction)
        queries_used = 1

        # Our sessions for this jurisdiction → matched LegiScan session_ids.
        async with session_scope() as db:
            our_sessions = (
                await db.execute(
                    select(
                        Session.id, Session.code, Session.year, Session.session_type
                    ).where(Session.jurisdiction == jurisdiction)
                )
            ).all()

        targets: list[tuple[Any, str, int]] = []
        for sid, code, year, session_type in our_sessions:
            legiscan_session_id = match_legiscan_session(
                year, _session_is_special(code), legiscan_sessions
            )
            if legiscan_session_id is None:
                logger.info(
                    "legiscan ingester: no unambiguous LegiScan match for %s "
                    "(%d, %s); skipping",
                    code,
                    year,
                    session_type,
                )
                continue
            targets.append((sid, code, legiscan_session_id))

        if not targets:
            logger.info("legiscan ingester: no matched sessions this cycle")
            return

        for our_session_id, code, legiscan_session_id in targets:
            if queries_used >= MAX_QUERIES_PER_CYCLE:
                logger.warning(
                    "legiscan ingester: hit per-cycle query budget (%d); "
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
            # Incremental flush: bounds the in-memory counter (lost on
            # SIGKILL/OOM) to roughly one session's spend.
            await drain_usage()

        # Post-pass: extract full text for any versions still lacking it
        # (newly upserted this cycle, or older ones). These are direct ArkLeg
        # PDF fetches — no LegiScan queries — so they run regardless of budget,
        # and are failure-isolated so a PDF hiccup can't fail the version sync.
        # Skipped when VERSION_FOLLOWUPS_ENABLED=0 here, and when another
        # process holds the text lock (workers/followup_lock).
        if get_settings().version_followups_enabled:
            try:
                await drain_exclusive(client)
            except Exception:
                logger.exception("legiscan ingester: version-text pass failed")

    logger.info("legiscan ingester: poll_once complete (queries=%d)", queries_used)


async def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="LegiScan bill versions ingester")
    ap.add_argument("--once", action="store_true", help="run one poll pass and exit (for Railway cron)")
    args = ap.parse_args([] if argv is None else argv)
    # LegiScan carries the API key as a `?key=` query param, so it rides inside
    # every request URL — and httpx embeds that URL in HTTPStatusError messages.
    # Redact secrets at the log boundary (covers exception tracebacks, which the
    # httpx INFO-silencing folded into configure_secure_logging cannot reach).
    settings = get_settings()
    configure_secure_logging(
        literals=[settings.legiscan_api_key, settings.openrouter_bill_summaries_api_key]
    )
    logger.info(
        "legiscan version ingester starting; poll interval=%ss", POLL_INTERVAL_SECONDS
    )
    # Railway sends SIGTERM on every redeploy; Python's default disposition
    # kills the interpreter WITHOUT unwinding finally blocks, which would
    # strand the in-memory usage counter. Convert it to task cancellation so
    # poll_once's try/finally drains within the shutdown grace period.
    task = asyncio.current_task()
    assert task is not None
    asyncio.get_running_loop().add_signal_handler(signal.SIGTERM, task.cancel)
    # Version text and cited bill summaries (specs/core-ai-content.md) run
    # beside the version sync on their own cadence; a failure there never stops
    # it. VERSION_FOLLOWUPS_ENABLED=0 turns them off here; the shared locks
    # (workers/followup_lock) keep them from running twice when the
    # version_followups process runs them too. Text normally runs as the
    # poll's post-pass; without a LegiScan key there is no poll, so it gets its
    # own loop here instead.
    if args.once:
        try:
            await poll_once()
        except asyncio.CancelledError:
            logger.info("legiscan ingester: SIGTERM — shut down cleanly")
        return
    followups = (
        version_followups.start(text=not settings.legiscan_api_key)
        if settings.version_followups_enabled
        else []
    )
    try:
        while True:
            try:
                await poll_once()
            except Exception:
                logger.exception("legiscan ingester poll failed")
            await asyncio.sleep(POLL_INTERVAL_SECONDS)
    except asyncio.CancelledError:
        logger.info("legiscan ingester: SIGTERM — shut down cleanly")
    finally:
        for t in followups:
            t.cancel()


if __name__ == "__main__":
    import sys

    asyncio.run(main(sys.argv[1:]))
