"""Bill-version text ingester.

Fills `bill_version_texts` from version-specific source documents. Mutable
ArkLeg links first require an exact official archive resolution. Download
the PDF, hash it, extract the text with pypdf, archive
the raw bytes to object storage, and store the text in Postgres. That text is
the substrate for embedding bill text in-app and for version-to-version redline
diffs (see `workers/text_diff`).

Cost: zero LegiScan budget — `state_link` is a direct arkleg.state.ar.us fetch,
not a LegiScan API call.

Deployment: see workers/version_followups.py. It runs as a post-pass inside
the LegiScan version ingester's poll (or on its own loop in that process when
it has no LegiScan key) and in the version_followups process. Every pass,
including `main` here, takes the shared text lease (workers/followup_lock), so
any number of these processes can run and only one extracts at a time.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import parse_qs, urlsplit

import httpx
from sqlalchemy import func, not_, or_, select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import storage
from ..citation_index import refresh_citations
from ..config import get_settings
from ..db import session_scope
from ..models import Bill, BillVersion, BillVersionText, BillVersionTextRevision, Session
from . import followup_lock
from .agenda_pdf_extractor import extract_text
from .version_identity import (
    listing_url,
    mutable_arkleg_url,
    no_previous_versions,
    original_archive_url,
    public_pdf_url,
    trusted_version_text_sql,
)

logger = logging.getLogger(__name__)

POLL_INTERVAL_SECONDS = 6 * 60 * 60

# Gentle against the ArkLeg origin — these are real document fetches.
FETCH_CONCURRENCY = 4
# Cap rows per pass so a first backfill doesn't hammer arkleg in one burst;
# remaining rows are picked up next pass (they stay un-texted until then).
MAX_PER_PASS = 500

_USER_AGENT = (
    "StateLegBot/0.1 (+https://stategov.io; admin@example.org)"
)
_HTTP_TIMEOUT = 30.0


def _object_key(doc_id: int | None, version_id: Any, sha256: str) -> str:
    """Immutable byte identity: a repaired version never overwrites old bytes."""
    return f"bill-versions/{doc_id or version_id}/{sha256}.pdf"


async def _select_pending(
    db: AsyncSession, limit: int
) -> list[tuple[Any, int | None, str, str, str, str]]:
    """Versions without text, failed fetches, or unresolved source identity.

    Gated to jurisdictions in settings.version_text_jurisdictions (default
    AR-only): MS pdf_urls are LegiScan state_links — ~10-12k mostly-HTML docs
    that pypdf can't parse — so extracting them would storm S3 for near-zero
    text yield. MS links out via bill_versions.pdf_url instead.
    """
    stmt = (
        select(BillVersion.id, BillVersion.doc_id, BillVersion.pdf_url,
               BillVersion.version_label, Bill.bill_id, Session.code)
        .join(Bill, Bill.id == BillVersion.bill_id)
        .join(Session, Session.id == Bill.session_id)
        .outerjoin(
            BillVersionText, BillVersionText.bill_version_id == BillVersion.id
        )
        .where(
            BillVersion.pdf_url.is_not(None),
            # A single-version text is re-checked so the Original archive
            # link replaces it once the bill is amended.
            or_(BillVersionText.id.is_(None), not_(trusted_version_text_sql()),
                BillVersionText.extract_status == "error",
                BillVersionText.source_resolution["status"].astext == "single_version"),
            # Failed legacy repair does not starve the remainder of the
            # bounded queue; revisit it at the next scheduled cycle.
            or_(BillVersionText.id.is_(None),
                BillVersionText.updated_at <= datetime.now(UTC) - timedelta(hours=6)),
            Session.jurisdiction.in_(get_settings().version_text_jurisdictions),
        )
        .order_by(BillVersionText.updated_at.asc().nullsfirst(), BillVersion.id)
        .limit(limit)
    )
    return [tuple(row) for row in (await db.execute(stmt)).all()]


async def _empty_listing(client: httpx.AsyncClient, bill_number: str, session_code: str) -> bool:
    try:
        page = await client.get(listing_url(bill_number, session_code))
        page.raise_for_status()
    except Exception as exc:
        logger.warning("version listing re-check failed for %s/%s: %s", session_code, bill_number, type(exc).__name__)
        return False
    return (
        page.url.host in {"www.arkleg.state.ar.us", "arkleg.state.ar.us"}
        and page.url.path == "/Bills/PreviousVersions"
        and no_previous_versions(page.text, bill_number, session_code)
    )


async def _fetch_and_extract(
    client: httpx.AsyncClient, version_id: Any, doc_id: int | None, pdf_url: str,
    version_label: str = "", bill_number: str = "", session_code: str = "",
) -> dict[str, Any]:
    """Download → hash → extract → archive. Returns a bill_version_texts row
    dict. Never raises — failures are recorded as extract_status='error' so a
    bad PDF doesn't gap the table or stall the pass (hide-not-fake).
    """
    base: dict[str, Any] = {
        "bill_version_id": version_id,
        "source_url": pdf_url,
        "object_key": None,
        "pdf_sha256": None,
        "text_content": "",
        "char_count": 0,
        "extract_status": "error",
        "extractor": "pypdf",
        # Stamped BEFORE the request so it records the attempt, not the
        # outcome: a failed download still gets an honest "when we last
        # tried" (see models.BillVersionText.retrieved_at).
        "retrieved_at": datetime.now(UTC),
        "source_resolution": None,
    }
    single = None
    if mutable_arkleg_url(pdf_url):
        base["source_resolution"] = {
            "status": "unresolved", "metadata_url": pdf_url,
            "metadata_label": version_label,
        }
        # The archive's Original label maps to Draft/Introduced. Other stage
        # names are not ordinals; never guess that Engrossed means V2.
        if version_label.strip().lower() not in {"draft", "introduced"}:
            return base
        try:
            page_url = listing_url(bill_number, session_code)
            page = await client.get(page_url)
            page.raise_for_status()
            if page.url.host not in {"www.arkleg.state.ar.us", "arkleg.state.ar.us"} or page.url.path != "/Bills/PreviousVersions":
                return base
            resolved = original_archive_url(page.text, bill_number, session_code)
            if not resolved:
                if not (
                    public_pdf_url(pdf_url, bill_number, session_code)
                    and no_previous_versions(page.text, bill_number, session_code)
                ):
                    return base
                # Never amended: the mutable link is the filed text, provided
                # the page is still empty after the download (below).
                single = {
                    "status": "single_version", "metadata_url": pdf_url,
                    "metadata_label": version_label, "resolved_url": pdf_url,
                    "listing_url": page_url, "listing_sha256": hashlib.sha256(page.content).hexdigest(),
                    "archive_label": None,
                    "observed_at": datetime.now(UTC).isoformat(),
                    "published_at": None,
                }
            else:
                base["source_resolution"] = {
                    "status": "verified", "metadata_url": pdf_url,
                    "metadata_label": version_label, "resolved_url": resolved,
                    "listing_url": page_url, "listing_sha256": hashlib.sha256(page.content).hexdigest(),
                    "archive_label": f"{bill_number} Original",
                    "observed_at": datetime.now(UTC).isoformat(),
                    "published_at": None,
                }
                pdf_url = resolved
                base["source_url"] = resolved
        except Exception as exc:
            logger.warning("version identity unresolved for %s/%s: %s", session_code, bill_number, type(exc).__name__)
            return base
    try:
        resp = await client.get(pdf_url)
        resp.raise_for_status()
        if base["source_resolution"]:
            final, expected = urlsplit(str(resp.url)), urlsplit(pdf_url)
            if final.hostname not in {"www.arkleg.state.ar.us", "arkleg.state.ar.us"} or final.path != expected.path or parse_qs(final.query) != parse_qs(expected.query):
                logger.warning("resolved version redirected to a different document")
                return base
        pdf_bytes = resp.content
    except Exception as exc:
        logger.warning("version pdf download failed (%s): %s", pdf_url, exc)
        return base

    # ArkLeg answers HTTP 200 with a 42 byte GIF when a PDF is missing. That
    # body is not a document: record the attempt as an error and archive
    # nothing, rather than storing a GIF as an "empty" version text.
    if not pdf_bytes.startswith(b"%PDF"):
        logger.warning(
            "version pdf download was not a PDF (%s): %d bytes", pdf_url, len(pdf_bytes)
        )
        return base
    # An amendment that landed during the download shows up in the listing.
    if single is not None:
        if not await _empty_listing(client, bill_number, session_code):
            return base
        base["source_resolution"] = single

    base["pdf_sha256"] = hashlib.sha256(pdf_bytes).hexdigest()
    base["object_key"] = await storage.put_bytes(
        _object_key(doc_id, version_id, base["pdf_sha256"]), pdf_bytes
    )

    # pypdf is synchronous and slow on big bills: keep it off the event loop
    # so lease renewals and the other downloads keep running.
    text = await asyncio.to_thread(extract_text, pdf_bytes)
    base["text_content"] = text
    base["char_count"] = len(text)
    base["extract_status"] = "ok" if text.strip() else "empty"
    return base


async def _upsert_texts(db: AsyncSession, rows: list[dict[str, Any]]) -> None:
    if not rows:
        return
    # Lock the always-present parent too: concurrent first extractions have
    # no text row to lock yet. Consistent ordering prevents batch deadlocks.
    await db.execute(
        select(BillVersion.id)
        .where(BillVersion.id.in_([r["bill_version_id"] for r in rows]))
        .order_by(BillVersion.id)
        .with_for_update()
    )
    previous = {
        old.bill_version_id: old
        for old in (await db.execute(
            select(BillVersionText)
            .where(BillVersionText.bill_version_id.in_([r["bill_version_id"] for r in rows]))
            .with_for_update()
        )).scalars()
    }
    accepted = []
    for row in rows:
        old = previous.get(row["bill_version_id"])
        if old is not None and row["extract_status"] != "ok":
            # Preserve old bytes and their provenance on a failed repair.
            # Legacy mutable bytes remain unavailable through the read gate.
            old.updated_at = datetime.now(UTC)
            continue
        if old is not None and any(
            getattr(old, key) != row.get(key)
            for key in ("source_url", "pdf_sha256", "text_content", "extract_status")
        ):
            fields = ("source_url", "pdf_sha256", "text_content", "char_count",
                      "extract_status", "extractor", "object_key", "source_resolution",
                      "retrieved_at", "extracted_at", "created_at", "updated_at")
            snapshot = {key: getattr(old, key) for key in fields}
            snapshot = {k: v.isoformat() if isinstance(v, datetime) else v for k, v in snapshot.items()}
            db.add(BillVersionTextRevision(bill_version_id=old.bill_version_id, previous=snapshot))
        accepted.append(row)
    if not accepted:
        return
    stmt = pg_insert(BillVersionText.__table__).values(accepted)
    # On a re-post (sha changes) refresh the content columns plus retrieved_at,
    # so the fetch time tracks the latest attempt. `extracted_at` stays
    # insert-only on purpose. updated_at is set explicitly because the model's
    # onupdate=func.now() does NOT fire inside an on_conflict_do_update.
    stmt = stmt.on_conflict_do_update(
        index_elements=["bill_version_id"],
        set_={
            c: stmt.excluded[c]
            for c in (
                "object_key",
                "source_url",
                "pdf_sha256",
                "text_content",
                "char_count",
                "extract_status",
                "extractor",
                "retrieved_at",
                "source_resolution",
            )
        }
        | {"updated_at": func.now()},
    )
    await db.execute(stmt)
    # Failed replacements retain the prior text above. A new error/empty
    # marker has never had usable text or citations.
    version_ids = [row["bill_version_id"] for row in accepted if row["extract_status"] == "ok"]
    if version_ids:
        await refresh_citations(db, version_ids)


async def extract_pending_versions(
    client: httpx.AsyncClient,
    *,
    limit: int = MAX_PER_PASS,
    lease: followup_lock.Lease | None = None,
) -> dict[str, int]:
    """Process up to `limit` missing or unverified versions; report attempts.

    Uses two SHORT transactions (select, then upsert) with the slow PDF
    downloads in between holding no DB connection. A connection held idle
    across the multi-minute download phase gets reaped by the Railway TCP
    proxy ("connection closed in the middle of operation").

    With a `lease`, each version renews it before starting. Once it is lost,
    no further version starts, the finished ones are still stored (the upsert
    is idempotent) if the lease is still ours when writing, and
    LeaseLostError ends the pass.
    """
    async with session_scope() as db:
        pending = await _select_pending(db, limit)
    if not pending:
        return {"processed": 0, "ok": 0, "empty": 0, "error": 0, "archived": 0}

    semaphore = asyncio.Semaphore(FETCH_CONCURRENCY)

    async def _one(item: tuple[Any, int | None, str, str, str, str]) -> dict[str, Any] | None:
        async with semaphore:
            if lease is not None and not await lease.renew():
                return None
            return await _fetch_and_extract(client, *item)

    done = await asyncio.gather(*(_one(it) for it in pending))
    rows = [r for r in done if r is not None]

    owned = True
    if rows:
        async with session_scope() as db:
            owned = lease is None or await lease.owns(db)
            if owned:
                await _upsert_texts(db, rows)
    if not owned or len(rows) < len(done):
        raise followup_lock.LeaseLostError(followup_lock.TEXT_LEASE)

    stats = {
        "processed": len(rows),
        "ok": sum(1 for r in rows if r["extract_status"] == "ok"),
        "empty": sum(1 for r in rows if r["extract_status"] == "empty"),
        "error": sum(1 for r in rows if r["extract_status"] == "error"),
        "archived": sum(1 for r in rows if r["object_key"]),
    }
    logger.info(
        "version text: processed=%(processed)d ok=%(ok)d empty=%(empty)d "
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
    """Extract every pending version, unless another process is already doing
    it (followup_lock). Returns False when it skipped."""
    async with followup_lock.exclusive(followup_lock.TEXT_LEASE) as lease:
        if lease is None:
            logger.info("version text: another process holds the text lease; skipping")
            return False
        # Drain in passes; extract_pending_versions manages its own short txns.
        try:
            while (await extract_pending_versions(client, lease=lease))["processed"]:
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
        "bill-version text ingester starting; poll interval=%ss",
        POLL_INTERVAL_SECONDS,
    )
    while True:
        try:
            await poll_once()
        except Exception:
            logger.exception("version text ingester poll failed")
        await asyncio.sleep(POLL_INTERVAL_SECONDS)


if __name__ == "__main__":
    asyncio.run(main())
