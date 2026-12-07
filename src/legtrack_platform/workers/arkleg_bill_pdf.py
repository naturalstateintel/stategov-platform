"""ArkLeg PDF fallback for bill versions.

Bill text normally arrives through LegiScan (workers/legiscan_versions_ingester),
which adds `bill_versions` rows from each bill's LegiScan `texts[]`. LegiScan
opens an Arkansas session weeks after prefiling starts, so during that gap a
prefiled bill has no version, and every reader shows "No text for this bill
yet" even though ArkLeg already posts the filed PDF.

This pass fills that gap from ArkLeg directly:

1. Pick bills in the configured sessions (default 2027R) that have no
   `bill_versions` row at all.
2. Fetch `https://www.arkleg.state.ar.us/Home/FTPDocument?path=/Bills/<session>/Public/<bill>.pdf`.
   ArkLeg answers HTTP 200 with a 42 byte GIF when the PDF does not exist, so
   a 200 proves nothing. A response counts only when the body starts with the
   PDF magic bytes, is at least MIN_PDF_BYTES long, and the content type is not
   an image or HTML page.
3. Store one `bill_versions` row labelled "Filed", with the ArkLeg URL as its
   pdf_url and the bill's introduced date as filed_date. Its doc_id is a
   synthetic id at or above ARKLEG_DOC_ID_BASE, far above any LegiScan doc_id
   and still a safe JavaScript integer, so the /text and /diff routes (which
   key on doc_id) and the Floor reader (which requires a positive integer)
   work unchanged. The text ingester then extracts the text like any other
   version.
4. Once LegiScan supplies its own versions for a bill, the fallback row is
   deleted (its text row goes with it by cascade), so a reader never sees the
   same filing twice.

The row is metadata plus the official link, never invented content: a bill
whose PDF cannot be verified simply keeps no version (hide-not-fake).

`version_added` alert events fire for the fallback row like any new version.
That event type is history only and is never emailed (notifier
EMAILABLE_EVENT_TYPES), so the later LegiScan row cannot double-email anyone.

Off unless ARKLEG_PDF_FALLBACK_ENABLED. The retire step runs regardless of the
flag, so turning the flag off never leaves duplicate rows behind.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import time
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import quote

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import session_scope

logger = logging.getLogger(__name__)

JURISDICTION = "AR"
ARKLEG_BASE = "https://www.arkleg.state.ar.us"
FALLBACK_LABEL = "Filed"
# LegiScan doc_ids are in the low millions. Synthetic ids live in
# [BASE, BASE + SPAN), which stays below Number.MAX_SAFE_INTEGER (about 9.007e15)
# so the Floor's Number.isSafeInteger check accepts them.
ARKLEG_DOC_ID_BASE = 9_000_000_000_000
ARKLEG_DOC_ID_SPAN = 1_000_000_000_000
# ArkLeg's "missing" GIF is 42 bytes; the smallest real bill PDF is tens of KB.
MIN_PDF_BYTES = 1024
# Bills probed per pass. A prefile day brings a few hundred bills at most; the
# rest are picked up 15 minutes later on the next ingester poll.
MAX_PROBES_PER_PASS = 200
FETCH_CONCURRENCY = 4
# A bill whose PDF was not there is not asked about again for this long, so the
# test bill and any number ArkLeg has not posted yet are not fetched every poll.
MISS_RETRY_SECONDS = 6 * 60 * 60

_USER_AGENT = "StateLegBot/0.1 (+https://stategov.io; admin@example.org)"
_HTTP_TIMEOUT = 30.0

# bill uuid -> monotonic time of the last miss. Process-local on purpose: a
# restart only costs one extra small fetch per pending bill.
_recent_misses: dict[Any, float] = {}


@dataclass(frozen=True)
class Candidate:
    bill_uuid: Any
    session_code: str
    bill_id: str
    introduced_date: date | None


def bill_pdf_url(session_code: str, bill_id: str) -> str:
    """ArkLeg's public PDF link for a bill, in the form ArkLeg itself uses."""
    path = f"/Bills/{session_code}/Public/{bill_id}.pdf"
    return f"{ARKLEG_BASE}/Home/FTPDocument?path={quote(path, safe='')}"


def synthetic_doc_id(session_code: str, bill_id: str) -> int:
    """Stable doc_id for a fallback row: the same bill always gets the same id,
    so a repeated insert is a no-op on the doc_id unique key."""
    digest = hashlib.sha256(f"arkleg:{session_code}:{bill_id}".encode()).digest()
    return ARKLEG_DOC_ID_BASE + int.from_bytes(digest[:8], "big") % ARKLEG_DOC_ID_SPAN


def is_real_pdf(content_type: str | None, body: bytes) -> bool:
    """True only for a body that is actually a PDF document.

    ArkLeg returns HTTP 200 with a 42 byte GIF for a missing file, and error
    pages come back as HTML, so neither the status nor the size alone decides.
    """
    ct = (content_type or "").split(";")[0].strip().lower()
    if ct.startswith("image/") or ct in ("text/html", "application/xhtml+xml"):
        return False
    return len(body) >= MIN_PDF_BYTES and body.startswith(b"%PDF-")


async def select_candidates(
    db: AsyncSession, sessions: list[str], limit: int
) -> list[Candidate]:
    """Bills in `sessions` with no stored version, oldest filing first."""
    if not sessions or limit <= 0:
        return []
    rows = (
        await db.execute(
            text(
                """
                SELECT b.id, s.code, b.bill_id, b.introduced_date
                FROM bills b
                JOIN sessions s ON s.id = b.session_id
                WHERE s.jurisdiction = :jurisdiction
                  AND s.code = ANY(:sessions)
                  AND NOT EXISTS (
                    SELECT 1 FROM bill_versions v WHERE v.bill_id = b.id
                  )
                ORDER BY b.introduced_date NULLS LAST, b.bill_id
                LIMIT :limit
                """
            ),
            {"jurisdiction": JURISDICTION, "sessions": list(sessions), "limit": limit},
        )
    ).all()
    return [Candidate(r[0], r[1], r[2], r[3]) for r in rows]


async def probe_pdf(client: httpx.AsyncClient, url: str) -> bool:
    """Whether ArkLeg serves a real PDF at `url`. Never raises."""
    try:
        resp = await client.get(url)
    except Exception as exc:
        logger.warning("arkleg pdf fallback: fetch failed (%s): %s", url, exc)
        return False
    if resp.status_code != 200:
        return False
    return is_real_pdf(resp.headers.get("content-type"), resp.content)


def fallback_row(c: Candidate) -> dict[str, Any]:
    return {
        "bill_id": c.bill_uuid,
        "doc_id": synthetic_doc_id(c.session_code, c.bill_id),
        "version_label": FALLBACK_LABEL,
        "pdf_url": bill_pdf_url(c.session_code, c.bill_id),
        "filed_date": c.introduced_date,
    }


async def insert_fallback_versions(db: AsyncSession, rows: list[dict[str, Any]]) -> int:
    """Insert fallback rows; one already stored (same doc_id) is left alone.
    Re-checks that the bill still has no version, so a LegiScan row that landed
    during the fetches wins."""
    written = 0
    for row in rows:
        result = await db.execute(
            text(
                """
                INSERT INTO bill_versions
                    (id, bill_id, doc_id, version_label, pdf_url, filed_date, source, created_at)
                SELECT gen_random_uuid(), :bill_id, :doc_id, :version_label,
                       :pdf_url, :filed_date, 'arkleg_pdf_fallback', now()
                WHERE NOT EXISTS (
                    SELECT 1 FROM bill_versions v WHERE v.bill_id = :bill_id
                )
                ON CONFLICT (doc_id) DO NOTHING
                RETURNING id
                """
            ),
            row,
        )
        written += len(result.all())
    return written


async def retire_superseded(db: AsyncSession) -> int:
    """Delete fallback rows for bills that now have a LegiScan version."""
    result = await db.execute(
        text(
            """
            DELETE FROM bill_versions fb
            WHERE fb.doc_id >= :base AND fb.doc_id < :top
              AND EXISTS (
                SELECT 1 FROM bill_versions v
                WHERE v.bill_id = fb.bill_id
                  AND v.doc_id IS NOT NULL
                  AND v.doc_id < :base
              )
            RETURNING fb.id
            """
        ),
        {"base": ARKLEG_DOC_ID_BASE, "top": ARKLEG_DOC_ID_BASE + ARKLEG_DOC_ID_SPAN},
    )
    return len(result.all())


async def fetch_verified(
    client: httpx.AsyncClient,
    candidates: list[Candidate],
    *,
    now: float | None = None,
) -> list[Candidate]:
    """The candidates whose PDF is really there. Recently missed bills are
    skipped; new misses are remembered."""
    clock = time.monotonic() if now is None else now
    due = [
        c for c in candidates
        if clock - _recent_misses.get(c.bill_uuid, float("-inf")) >= MISS_RETRY_SECONDS
    ]
    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def _one(c: Candidate) -> tuple[Candidate, bool]:
        async with semaphore:
            return c, await probe_pdf(client, bill_pdf_url(c.session_code, c.bill_id))

    found: list[Candidate] = []
    for c, ok in await asyncio.gather(*(_one(c) for c in due)):
        if ok:
            _recent_misses.pop(c.bill_uuid, None)
            found.append(c)
        else:
            _recent_misses[c.bill_uuid] = clock
    return found


async def run_pass(client: httpx.AsyncClient | None = None) -> dict[str, int]:
    """One fallback pass. Short transactions only: the PDF fetches hold no
    database connection (a connection idle across slow downloads gets reaped
    by the Railway TCP proxy)."""
    settings = get_settings()
    stats = {"retired": 0, "candidates": 0, "verified": 0, "written": 0}
    async with session_scope() as db:
        stats["retired"] = await retire_superseded(db)
    if not settings.arkleg_pdf_fallback_enabled:
        return stats

    async with session_scope() as db:
        candidates = await select_candidates(
            db, settings.arkleg_pdf_fallback_sessions, MAX_PROBES_PER_PASS
        )
    stats["candidates"] = len(candidates)
    if not candidates:
        return stats

    own_client = client is None
    if client is None:
        client = httpx.AsyncClient(
            timeout=_HTTP_TIMEOUT,
            headers={"User-Agent": _USER_AGENT},
            follow_redirects=True,
        )
    try:
        verified = await fetch_verified(client, candidates)
        stats["verified"] = len(verified)
        if verified:
            async with session_scope() as db:
                stats["written"] = await insert_fallback_versions(
                    db, [fallback_row(c) for c in verified]
                )
            if stats["written"]:
                # Extract the new rows' text now rather than at LegiScan's next
                # 6-hour poll. The text ingester fetches the PDF again and
                # manages its own transactions.
                from .version_text_ingester import extract_pending_versions

                await extract_pending_versions(client, limit=stats["written"] + 50)
    finally:
        if own_client:
            await client.aclose()
    logger.info(
        "arkleg pdf fallback: retired=%(retired)d candidates=%(candidates)d "
        "verified=%(verified)d written=%(written)d",
        stats,
    )
    return stats
