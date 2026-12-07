"""GET /api/bills/{bill_id}/versions — stored versions with fetch provenance.

Seeding is done with a direct asyncpg connection (separate from the TestClient's
own event loop), then the read goes through the shared ``endpoint_client``
fixture — same pattern as test_bills.py.

The guarantee under test is no-synthesis: the endpoint returns exactly the rows
stored, and reports "we have no text row" separately from "we tried and failed".
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest
import pytest_asyncio

from tests.conftest import TEST_DB_DSN


@pytest_asyncio.fixture
async def seeded_sessions():
    """Collects the session ids a test seeds and deletes them afterwards.

    The seeds here are committed on their own connection, so nothing rolls them
    back. Deleting the session cascades to bills -> bill_versions ->
    bill_version_texts. Without this the shared test DB grows a little every
    run, which is how the /api/hearings pagination flake was born.
    """
    ids: list[uuid.UUID] = []
    yield ids
    if not ids:
        return
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM sessions WHERE id = ANY($1::uuid[])", ids)
    finally:
        await conn.close()


async def _seed_bill(conn, *, sess, bill, run, measure) -> None:
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1,$2,$3,$4,$5)",
        sess, f"T{run}", 2025, "regular", "Version Test Session",
    )
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        bill, sess, measure, "H", "HB", 1717, "An act concerning versions",
    )


async def _seed_version(
    conn, *, bill, doc_id, label, pdf_url=None, filed_date=None
) -> uuid.UUID:
    vid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bill_versions "
        "(id, bill_id, doc_id, version_label, pdf_url, filed_date) "
        "VALUES ($1,$2,$3,$4,$5,$6)",
        vid, bill, doc_id, label, pdf_url, filed_date,
    )
    return vid


async def _seed_version_text(
    conn, *, version_id, source_url, retrieved_at, status="ok", text="SECTION 1."
) -> None:
    await conn.execute(
        "INSERT INTO bill_version_texts (id, bill_version_id, source_url, "
        "text_content, char_count, extract_status, extractor, retrieved_at) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        uuid.uuid4(), version_id, source_url, text, len(text), status,
        "pypdf", retrieved_at,
    )


@pytest.mark.asyncio
async def test_versions_multiple_ordered_with_provenance(endpoint_client, seeded_sessions) -> None:
    """Two versions come back in filing order; the one with extracted text
    carries has_text plus the stored source_url and retrieval time."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = int(run[:6], 16) * 10
    pdf = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1717/HB1717_031020251200.pdf"
    fetched = datetime(2026, 6, 5, 14, 2, 11, tzinfo=UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"HB{run[:4]}")
        # Inserted out of chronological order to prove sorting.
        await _seed_version(
            conn, bill=bill, doc_id=doc_base + 2, label="Chaptered",
            pdf_url="https://www.arkleg.state.ar.us/Acts/FTPDocument?file=952.pdf",
            filed_date=date(2025, 4, 21),
        )
        intro = await _seed_version(
            conn, bill=bill, doc_id=doc_base + 1, label="Introduced",
            pdf_url=pdf, filed_date=date(2025, 3, 10),
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=pdf, retrieved_at=fetched
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}/versions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 2
    assert len(body["versions"]) == 2
    assert [v["version_label"] for v in body["versions"]] == [
        "Introduced",
        "Chaptered",
    ]

    first = body["versions"][0]
    assert first["doc_id"] == doc_base + 1
    assert first["filed_date"] == "2025-03-10"
    # Locators are served verbatim from the stored columns.
    assert first["pdf_url"] == pdf
    assert first["source_url"] == pdf
    assert first["has_text"] is True
    assert first["text_status"] == "ok"
    assert first["char_count"] == len("SECTION 1.")
    assert first["retrieved_at"].startswith("2026-06-05T14:02:11")

    # The un-texted version reports absence, not a fabricated locator.
    second = body["versions"][1]
    assert second["has_text"] is False
    assert second["text_status"] is None
    assert second["source_url"] is None
    assert second["retrieved_at"] is None


@pytest.mark.asyncio
async def test_versions_single_version_is_not_padded(endpoint_client, seeded_sessions) -> None:
    """A bill with exactly one stored version returns exactly one — no prior
    version is ever synthesized to make a diff possible."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"HB{run[:4]}")
        await _seed_version(
            conn, bill=bill, doc_id=int(run[:6], 16) * 10 + 3, label="Introduced",
            filed_date=date(2025, 3, 10),
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}/versions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 1
    assert len(body["versions"]) == 1
    assert body["versions"][0]["version_label"] == "Introduced"


@pytest.mark.asyncio
async def test_versions_empty_when_none_stored(endpoint_client, seeded_sessions) -> None:
    """A bill with no ingested versions returns an empty list, never a
    placeholder row (hide-not-fake)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"SB{run[:4]}")
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}/versions")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["total"] == 0
    assert body["versions"] == []


@pytest.mark.asyncio
async def test_versions_without_text_row_report_nulls(endpoint_client, seeded_sessions) -> None:
    """No bill_version_texts row at all: text_status/source_url/retrieved_at
    are null — "never fetched" is a different fact from "fetch failed"."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    pdf = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB4242.pdf"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"HB{run[:4]}")
        await _seed_version(
            conn, bill=bill, doc_id=int(run[:6], 16) * 10 + 4, label="Engrossed",
            pdf_url=pdf, filed_date=date(2025, 3, 20),
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}/versions")
    assert resp.status_code == 200, resp.text
    version = resp.json()["versions"][0]
    assert version["has_text"] is False
    assert version["text_status"] is None
    assert version["char_count"] is None
    assert version["source_url"] is None
    assert version["retrieved_at"] is None
    # The mutable vendor locator remains provenance, not a trusted version link.
    assert version["pdf_url"] is None
    assert version["metadata_pdf_url"] == pdf
    assert version["version_identity"] == "unverified"


@pytest.mark.asyncio
async def test_versions_failed_extract_still_carries_retrieved_at(
    endpoint_client, seeded_sessions
) -> None:
    """An extract_status='error' row says when we last TRIED: has_text is
    false but retrieved_at is populated."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    pdf = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB9999.pdf"
    attempted = datetime(2026, 6, 7, 9, 30, 0, tzinfo=UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"HB{run[:4]}")
        vid = await _seed_version(
            conn, bill=bill, doc_id=int(run[:6], 16) * 10 + 5, label="Introduced",
            pdf_url=pdf, filed_date=date(2025, 3, 10),
        )
        await _seed_version_text(
            conn, version_id=vid, source_url=pdf, retrieved_at=attempted,
            status="error", text="",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}/versions")
    assert resp.status_code == 200, resp.text
    version = resp.json()["versions"][0]
    assert version["has_text"] is False
    assert version["text_status"] == "error"
    assert version["retrieved_at"].startswith("2026-06-07T09:30:00")


@pytest.mark.asyncio
async def test_version_text_without_text_row_still_404s(
    endpoint_client, seeded_sessions
) -> None:
    """Regression guard for the diff refactor: GET /versions/{doc_id}/text keeps
    its exact 404 + detail string when the text isn't extracted. The diff's
    availability envelope must not leak into this endpoint."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_id = int(run[:6], 16) * 10 + 7

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"HB{run[:4]}")
        await _seed_version(
            conn, bill=bill, doc_id=doc_id, label="Introduced",
            pdf_url="https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1717/HB1717_031020251200.pdf",
            filed_date=date(2025, 3, 10),
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}/versions/{doc_id}/text")
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == f"No extracted text for version doc_id={doc_id}"
    assert "available" not in resp.json()


@pytest.mark.asyncio
async def test_versions_unknown_bill_is_404(endpoint_client) -> None:
    """An unknown bill 404s with the shared _resolve_bill message."""
    missing = uuid.uuid4()
    resp = endpoint_client.get(f"/api/bills/{missing}/versions")
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == f"Bill {missing} not found"


@pytest.mark.asyncio
async def test_bill_detail_version_shape_unchanged(endpoint_client, seeded_sessions) -> None:
    """The new endpoint does not leak into BillDetail.versions — that shape is
    still exactly BillVersionInfo."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_bill(conn, sess=sess, bill=bill, run=run, measure=f"HB{run[:4]}")
        await _seed_version(
            conn, bill=bill, doc_id=int(run[:6], 16) * 10 + 6, label="Introduced",
            filed_date=date(2025, 3, 10),
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill}")
    assert resp.status_code == 200, resp.text
    assert set(resp.json()["versions"][0]) == {
        "version_label",
        "pdf_url",
        "filed_date",
        "doc_id",
        "has_text",
    }
