"""meeting_documents — discovery upsert + text-extraction pass.

Drives `_upsert_meeting_documents` and `_ingest_meeting_document_texts`
directly (download_pdf / extract_text monkeypatched), the same pattern
as test_agenda_refetch.py: seed via raw asyncpg (auto-commits), run the
worker against the conftest `db` session, assert with a fresh conn.
Assertions scope to the meetings each test seeds — the passes operate
table-wide on the shared test DB.
"""

import datetime
import hashlib
import uuid

import asyncpg
import pytest

from legtrack_platform.workers import arkleg_ingester
from legtrack_platform.workers.arkleg_html_calendar import DocumentDiscovery
from legtrack_platform.workers.arkleg_ingester import (
    _ingest_meeting_document_texts,
    _upsert_meeting_documents,
)
from tests.conftest import TEST_DB_DSN


_AR_TZ = arkleg_ingester._AR_TZ


def _doc(label: str, url: str, *, file_type: str | None = "PDF", order: int = 1):
    return DocumentDiscovery(
        label=label, url=url, file_type=file_type, item_order=order
    )


async def _seed_meeting(
    conn, *, meeting_date: datetime.datetime | None = None
) -> tuple[uuid.UUID, str]:
    mid = uuid.uuid4()
    arkleg_id = f"MD{mid.hex[:8]}"
    await conn.execute(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, meeting_date) "
        "VALUES ($1,$2,$3)",
        mid,
        arkleg_id,
        meeting_date
        or datetime.datetime.now(_AR_TZ) + datetime.timedelta(days=2),
    )
    return mid, arkleg_id


async def _fetch_docs(conn, meeting_uuid: uuid.UUID) -> list:
    return await conn.fetch(
        "SELECT * FROM meeting_documents WHERE meeting_id=$1 ORDER BY item_order",
        meeting_uuid,
    )


@pytest.mark.asyncio
async def test_upsert_inserts_updates_and_reconciles(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        meet, arkleg_id = await _seed_meeting(conn)

        # Round 1: two PDFs + one non-PDF.
        await _upsert_meeting_documents(
            db,
            {
                arkleg_id: (
                    _doc("Exhibit B", f"https://x/{arkleg_id}/b.pdf", order=1),
                    _doc("Exhibit C", f"https://x/{arkleg_id}/c.pdf", order=2),
                    _doc(
                        "Audio clip",
                        f"https://x/{arkleg_id}/clip.mp3",
                        file_type="MP3",
                        order=3,
                    ),
                )
            },
        )
        await db.commit()
        rows = await _fetch_docs(conn, meet)
        assert [r["label"] for r in rows] == ["Exhibit B", "Exhibit C", "Audio clip"]
        assert [r["extract_status"] for r in rows] == [
            "pending",
            "pending",
            "skipped",  # non-PDF is never fetched
        ]

        # Round 2: relabel B (same url → update, not duplicate), drop C
        # (reconcile-delete), keep the mp3.
        await _upsert_meeting_documents(
            db,
            {
                arkleg_id: (
                    _doc("Exhibit B (rev)", f"https://x/{arkleg_id}/b.pdf", order=1),
                    _doc(
                        "Audio clip",
                        f"https://x/{arkleg_id}/clip.mp3",
                        file_type="MP3",
                        order=2,
                    ),
                )
            },
        )
        await db.commit()
        rows = await _fetch_docs(conn, meet)
        assert [r["label"] for r in rows] == ["Exhibit B (rev)", "Audio clip"]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_upsert_survives_duplicate_urls_and_unmatched_meetings(db) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        meet, arkleg_id = await _seed_meeting(conn)
        # Duplicate url within one modal + a meeting id we never ingested.
        await _upsert_meeting_documents(
            db,
            {
                arkleg_id: (
                    _doc("Dup A", f"https://x/{arkleg_id}/dup.pdf", order=1),
                    _doc("Dup B", f"https://x/{arkleg_id}/dup.pdf", order=2),
                ),
                "MDnope0000": (_doc("Orphan", "https://x/orphan.pdf"),),
            },
        )
        await db.commit()
        rows = await _fetch_docs(conn, meet)
        assert len(rows) == 1  # deduped before insert
    finally:
        await conn.close()


def _patch_fetch(monkeypatch, *, payload: bytes | Exception, text: str = "extracted"):
    async def _fake_download(url, **kw):
        if isinstance(payload, Exception):
            raise payload
        return payload

    monkeypatch.setattr(arkleg_ingester, "download_pdf", _fake_download)
    monkeypatch.setattr(arkleg_ingester, "extract_text", lambda b: text)


@pytest.mark.asyncio
async def test_text_pass_pending_to_ok_and_sha_short_circuit(db, monkeypatch) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        meet, arkleg_id = await _seed_meeting(conn)
        url = f"https://x/{arkleg_id}/ex.pdf"
        await _upsert_meeting_documents(db, {arkleg_id: (_doc("Ex", url),)})
        await db.commit()

        payload = b"%PDF fake bytes"
        _patch_fetch(monkeypatch, payload=payload, text="Exhibit text \x00body")
        await _ingest_meeting_document_texts(db)
        await db.commit()

        (row,) = await _fetch_docs(conn, meet)
        assert row["extract_status"] == "ok"
        assert row["text_content"] == "Exhibit text body"  # NUL-stripped
        assert row["char_count"] == len("Exhibit text body")
        assert row["pdf_sha256"] == hashlib.sha256(payload).hexdigest()
        assert row["fetched_at"] is not None
        assert row["extracted_at"] is not None
        first_extracted_at = row["extracted_at"]

        # Age fetched_at past midnight so the daily clause re-selects it;
        # unchanged bytes must bump fetched_at WITHOUT re-extracting.
        await conn.execute(
            "UPDATE meeting_documents SET fetched_at = fetched_at - interval '2 days' "
            "WHERE id=$1",
            row["id"],
        )
        monkeypatch.setattr(
            arkleg_ingester,
            "extract_text",
            lambda b: (_ for _ in ()).throw(AssertionError("re-extracted")),
        )
        await _ingest_meeting_document_texts(db)
        await db.commit()
        (row2,) = await _fetch_docs(conn, meet)
        assert row2["extracted_at"] == first_extracted_at
        assert row2["fetched_at"] > row["fetched_at"]
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_text_pass_failure_marks_error_only_when_never_fetched(
    db, monkeypatch
) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        meet, arkleg_id = await _seed_meeting(conn)
        url = f"https://x/{arkleg_id}/err.pdf"
        await _upsert_meeting_documents(db, {arkleg_id: (_doc("Err", url),)})
        await db.commit()

        _patch_fetch(monkeypatch, payload=ValueError("boom"))
        await _ingest_meeting_document_texts(db)
        await db.commit()
        (row,) = await _fetch_docs(conn, meet)
        assert row["extract_status"] == "error"
        assert row["fetched_at"] is not None  # daily retry, not every poll

        # A doc that fetched fine before keeps its text/status on a later
        # failed re-download.
        await conn.execute(
            "UPDATE meeting_documents SET extract_status='ok', pdf_sha256='abc', "
            "text_content='kept', fetched_at = fetched_at - interval '2 days' "
            "WHERE id=$1",
            row["id"],
        )
        await _ingest_meeting_document_texts(db)
        await db.commit()
        (row2,) = await _fetch_docs(conn, meet)
        assert row2["extract_status"] == "ok"
        assert row2["text_content"] == "kept"
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_text_pass_respects_window_and_skipped(db, monkeypatch) -> None:
    """Docs on meetings older than 7 days are not re-fetched (their state
    is frozen), and non-PDF 'skipped' rows are never selected at all —
    but a never-fetched doc IS picked up regardless of meeting age."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        old_meet, old_id = await _seed_meeting(
            conn,
            meeting_date=datetime.datetime.now(_AR_TZ)
            - datetime.timedelta(days=30),
        )
        await _upsert_meeting_documents(
            db,
            {
                old_id: (
                    _doc("Old fetched", f"https://x/{old_id}/old.pdf", order=1),
                    _doc(
                        "Old skipped",
                        f"https://x/{old_id}/old.mp3",
                        file_type="MP3",
                        order=2,
                    ),
                )
            },
        )
        await db.commit()
        # Mark the PDF as fetched long ago — outside the 7-day window.
        await conn.execute(
            "UPDATE meeting_documents SET extract_status='ok', pdf_sha256='old', "
            "text_content='frozen', fetched_at = now() - interval '20 days' "
            "WHERE meeting_id=$1 AND url LIKE '%.pdf'",
            old_meet,
        )

        calls: list[str] = []

        async def _fake_download(url, **kw):
            calls.append(url)
            return b"%PDF new"

        monkeypatch.setattr(arkleg_ingester, "download_pdf", _fake_download)
        monkeypatch.setattr(arkleg_ingester, "extract_text", lambda b: "new text")
        await _ingest_meeting_document_texts(db)
        await db.commit()

        assert not any(old_id in u for u in calls)  # frozen + skipped untouched
        rows = await _fetch_docs(conn, old_meet)
        assert {r["extract_status"] for r in rows} == {"ok", "skipped"}
        assert next(r for r in rows if r["extract_status"] == "ok")[
            "text_content"
        ] == "frozen"
    finally:
        await conn.close()
