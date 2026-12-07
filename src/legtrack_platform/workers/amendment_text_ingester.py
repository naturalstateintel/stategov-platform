"""Amendment text ingester.

Fills `amendment_texts` from official ArkLeg amendment PDFs (or an explicit
`amendments.pdf_url` when already stored). Downloads the PDF politely, hashes
the raw bytes (SHA-256), archives them to object storage under an immutable key
(`amendments/{amendment_id}/{sha256}.pdf`), extracts plain text via pypdf, and
idempotently upserts `amendment_texts` (`ok` | `empty` | `error`).

Cost: zero LegiScan budget — ArkLeg amendment PDFs are direct public fetches.
"""

from __future__ import annotations

import asyncio
import hashlib
import io
import logging
from collections.abc import Callable, Collection, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
from pypdf import PdfReader
from sqlalchemy import and_, case, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import storage
from ..arkleg_links import amendment_pdf_url
from ..config import get_settings
from ..db import session_scope
from ..models import Amendment, AmendmentText, Bill, Session
from . import followup_lock

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 6 * 60 * 60

# Gentle against the ArkLeg origin — these are real document fetches.
FETCH_CONCURRENCY = 4
# Cap rows per pass so a first backfill does not hammer ArkLeg in one burst;
# remaining rows are picked up on the next pass.
MAX_PER_PASS = 250

AMENDMENT_TEXT_LEASE = "amendment-text"

_USER_AGENT = "StateLegBot/0.1 (+https://stategov.io; admin@example.org)"
_HTTP_TIMEOUT = 30.0
_ERROR_RETRY_DELAY = timedelta(hours=6)


def normalize_chamber(chamber: str | None) -> str | None:
    """Normalize chamber input (H, house, S, senate) to H or S."""
    val = (chamber or "").strip().upper()
    if val in ("H", "HOUSE"):
        return "H"
    if val in ("S", "SENATE"):
        return "S"
    return None


def arkleg_amendment_pdf_url(
    session_code: str,
    bill_id: str,
    chamber: str | None,
    amendment_number: str,
) -> str | None:
    """Build the verified official ArkLeg PDF URL for an amendment.

    Path convention: `/AMEND/{session_code}/Public/{bill_id}-{H|S}{number}.pdf`
    served via `/Home/FTPDocument?path=...`. Returns None when any required
    component (including chamber) is missing or unrecognized rather than
    guessing a path that ArkLeg answers with a 42-byte GIF.
    """
    norm_session = (session_code or "").strip()
    norm_bill = (bill_id or "").strip().upper()
    norm_chamber = normalize_chamber(chamber)
    norm_number = (amendment_number or "").strip()
    if not norm_session or not norm_bill or norm_chamber is None or not norm_number:
        return None
    return amendment_pdf_url(norm_bill, norm_session, norm_chamber, norm_number)


def resolve_amendment_pdf_url(
    explicit_pdf_url: str | None,
    *,
    session_code: str,
    bill_id: str,
    chamber: str | None,
    amendment_number: str,
    jurisdiction: str = "AR",
) -> str | None:
    """Preserve explicit `Amendment.pdf_url` when present; fall back to
    deterministic ArkLeg URL for Arkansas amendments."""
    if explicit_pdf_url and explicit_pdf_url.strip():
        return explicit_pdf_url.strip()
    if (jurisdiction or "").strip().upper() == "AR":
        return arkleg_amendment_pdf_url(
            session_code, bill_id, chamber, amendment_number
        )
    return None


def _object_key(amendment_id: Any, sha256: str) -> str:
    """Immutable byte identity: a re-extracted amendment never overwrites old bytes."""
    return f"amendments/{amendment_id}/{sha256}.pdf"


def _parse_pdf(pdf_bytes: bytes) -> tuple[str, int]:
    """Parse PDF bytes once and return `(extracted_text, page_count)`.

    Raises pypdf/IO exceptions on corrupt or unreadable PDFs so callers mark
    parse failures as retryable `error` rather than terminal `empty`.
    """
    reader = PdfReader(io.BytesIO(pdf_bytes))
    parts = [(page.extract_text() or "") for page in reader.pages]
    return "\n".join(parts), len(reader.pages)


async def _select_pending(
    db: AsyncSession,
    limit: int,
    *,
    sessions: Sequence[str] | None = None,
    retry_errors: bool = False,
    exclude_ids: Collection[Any] | None = None,
) -> list[tuple[Any, str | None, str | None, str, str, str, str]]:
    """Amendments without extracted text, pending, or due for error retry."""
    if retry_errors:
        status_filter = or_(
            AmendmentText.id.is_(None),
            AmendmentText.extract_status.in_(("pending", "error")),
        )
    else:
        status_filter = or_(
            AmendmentText.id.is_(None),
            AmendmentText.extract_status == "pending",
            and_(
                AmendmentText.extract_status == "error",
                AmendmentText.updated_at <= datetime.now(UTC) - _ERROR_RETRY_DELAY,
            ),
        )

    stmt = (
        select(
            Amendment.id,
            Amendment.pdf_url,
            Amendment.chamber,
            Amendment.amendment_number,
            Bill.bill_id,
            Session.code,
            Session.jurisdiction,
        )
        .join(Bill, Bill.id == Amendment.bill_id)
        .join(Session, Session.id == Bill.session_id)
        .outerjoin(AmendmentText, AmendmentText.amendment_id == Amendment.id)
        .where(
            or_(
                Amendment.pdf_url.is_not(None),
                Session.jurisdiction.in_(get_settings().version_text_jurisdictions),
            ),
            status_filter,
        )
        .order_by(
            AmendmentText.updated_at.asc().nullsfirst(),
            Amendment.created_at.asc(),
            Amendment.id,
        )
    )
    if sessions:
        stmt = stmt.where(Session.code.in_(list(sessions)))
    if exclude_ids:
        stmt = stmt.where(Amendment.id.not_in(list(exclude_ids)))
    if limit > 0:
        stmt = stmt.limit(limit)
    return [tuple(row) for row in (await db.execute(stmt)).all()]


async def _fetch_and_extract(
    client: httpx.AsyncClient,
    amendment_id: Any,
    pdf_url: str | None,
) -> dict[str, Any]:
    """Download -> hash -> archive -> extract.

    Returns an `amendment_texts` row dict. Never raises — failures are recorded
    as `extract_status=error` with `error_message` so one bad PDF never stalls
    a pass (hide-not-fake).
    """
    base: dict[str, Any] = {
        "amendment_id": amendment_id,
        "pdf_url": pdf_url,
        "source_sha256": None,
        "object_key": None,
        "text_content": "",
        "page_count": None,
        "extract_status": "error",
        "error_message": None,
        "extracted_at": None,
    }
    if not pdf_url:
        base["error_message"] = "Unable to resolve amendment PDF URL"
        return base

    try:
        resp = await client.get(pdf_url)
        resp.raise_for_status()
        pdf_bytes = resp.content
    except Exception as exc:
        logger.warning(
            "amendment pdf download failed (%s): %s", pdf_url, type(exc).__name__
        )
        base["error_message"] = f"{type(exc).__name__}: {exc}"[:1000]
        return base

    # ArkLeg serves a 42-byte GIF with HTTP 200 when a document path does not exist.
    if not pdf_bytes.startswith(b"%PDF"):
        logger.warning(
            "amendment pdf download was not a PDF (%s): %d bytes",
            pdf_url,
            len(pdf_bytes),
        )
        base["error_message"] = f"Response was not a PDF ({len(pdf_bytes)} bytes)"
        return base

    sha256 = hashlib.sha256(pdf_bytes).hexdigest()
    base["source_sha256"] = sha256
    base["object_key"] = await storage.put_bytes(
        _object_key(amendment_id, sha256), pdf_bytes
    )

    # pypdf is synchronous: keep it off the event loop so lease renewals and
    # peer downloads keep making progress. Parse once so corrupt PDFs become
    # retryable `error` rows instead of terminal `empty` rows.
    try:
        raw_text, page_count = await asyncio.to_thread(_parse_pdf, pdf_bytes)
    except Exception as exc:
        logger.warning(
            "amendment pdf parse failed (%s): %s", pdf_url, type(exc).__name__
        )
        base["extract_status"] = "error"
        base["error_message"] = f"PDF parse failed: {type(exc).__name__}: {exc}"[:1000]
        return base

    text = raw_text.replace("\x00", "")
    base["text_content"] = text
    base["page_count"] = page_count
    base["extracted_at"] = datetime.now(UTC)
    if text.strip():
        base["extract_status"] = "ok"
        base["error_message"] = None
    else:
        base["extract_status"] = "empty"
        base["error_message"] = None
    return base


async def _upsert_texts(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    """Idempotently upsert `amendment_texts` rows and backfill missing
    `amendments.pdf_url` values for verified PDFs."""
    if not rows:
        return
    stmt = pg_insert(AmendmentText.__table__).values(rows)
    stmt = stmt.on_conflict_do_update(
        index_elements=["amendment_id"],
        set_={
            c: stmt.excluded[c]
            for c in (
                "pdf_url",
                "source_sha256",
                "object_key",
                "text_content",
                "page_count",
                "extract_status",
                "error_message",
                "extracted_at",
            )
        }
        | {"updated_at": func.now()},
        where=or_(
            AmendmentText.extract_status != "ok",
            stmt.excluded.extract_status == "ok",
        ),
    )
    await db.execute(stmt)

    # Backfill amendments.pdf_url when NULL and we fetched a real PDF.
    verified_urls = {
        r["amendment_id"]: r["pdf_url"]
        for r in rows
        if r["extract_status"] in ("ok", "empty") and r.get("pdf_url")
    }
    if verified_urls:
        await db.execute(
            update(Amendment)
            .where(
                Amendment.id.in_(list(verified_urls)),
                Amendment.pdf_url.is_(None),
            )
            .values(
                pdf_url=case(
                    verified_urls,
                    value=Amendment.id,
                    else_=Amendment.pdf_url,
                )
            )
        )


async def extract_pending_amendments(
    client: httpx.AsyncClient,
    *,
    limit: int = MAX_PER_PASS,
    sessions: Sequence[str] | None = None,
    retry_errors: bool = False,
    exclude_ids: Collection[Any] | None = None,
    attempted_ids: set[Any] | None = None,
    lease: followup_lock.Lease | None = None,
    scope: Callable[[], Any] | None = None,
) -> dict[str, int]:
    """Process up to `limit` pending amendments using two short transactions."""
    db_scope = scope or session_scope
    async with db_scope() as db:
        pending = await _select_pending(
            db,
            limit,
            sessions=sessions,
            retry_errors=retry_errors,
            exclude_ids=exclude_ids,
        )
    if not pending:
        return {"processed": 0, "ok": 0, "empty": 0, "error": 0, "archived": 0}
    if attempted_ids is not None:
        attempted_ids.update(item[0] for item in pending)

    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def _one(
        item: tuple[Any, str | None, str | None, str, str, str, str],
    ) -> dict[str, Any] | None:
        amendment_id, explicit_url, chamber, number, bill_id, sess_code, juris = item
        url = resolve_amendment_pdf_url(
            explicit_url,
            session_code=sess_code,
            bill_id=bill_id,
            chamber=chamber,
            amendment_number=number,
            jurisdiction=juris,
        )
        async with semaphore:
            if lease is not None and not await lease.renew():
                return None
            return await _fetch_and_extract(client, amendment_id, url)

    done = await asyncio.gather(*(_one(it) for it in pending))
    rows = [r for r in done if r is not None]

    owned = True
    if rows:
        async with db_scope() as db:
            owned = lease is None or await lease.owns(db)
            if owned:
                await _upsert_texts(db, rows)
    if not owned or len(rows) < len(done):
        raise followup_lock.LeaseLostError(AMENDMENT_TEXT_LEASE)

    stats = {
        "processed": len(rows),
        "ok": sum(1 for r in rows if r["extract_status"] == "ok"),
        "empty": sum(1 for r in rows if r["extract_status"] == "empty"),
        "error": sum(1 for r in rows if r["extract_status"] == "error"),
        "archived": sum(1 for r in rows if r["object_key"]),
    }
    logger.info(
        "amendment text: processed=%(processed)d ok=%(ok)d empty=%(empty)d "
        "error=%(error)d archived=%(archived)d",
        stats,
    )
    return stats


async def poll_once() -> None:
    async with httpx.AsyncClient(
        timeout=_HTTP_TIMEOUT,
        headers={"User-Agent": _USER_AGENT},
        follow_redirects=True,
    ) as client:
        await drain_exclusive(client)


async def drain_exclusive(client: httpx.AsyncClient) -> bool:
    """Extract every pending amendment, unless another process holds the lease."""
    async with followup_lock.exclusive(AMENDMENT_TEXT_LEASE) as lease:
        if lease is None:
            logger.info(
                "amendment text: another process holds the lease; skipping"
            )
            return False
        try:
            while (
                await extract_pending_amendments(client, lease=lease)
            )["processed"]:
                pass
        except followup_lock.LeaseLostError:
            return False
    return True


async def main() -> None:
    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    logging.getLogger("httpcore").setLevel(logging.WARNING)
    logger.info(
        "amendment text ingester starting; poll interval=%ss",
        POLL_INTERVAL_SECONDS,
    )
    while True:
        try:
            await poll_once()
        except Exception:
            logger.exception("amendment text ingester poll failed")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
