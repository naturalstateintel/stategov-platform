"""Unit tests for the bill-version text ingester's pure helpers + extraction
fallback. No DB; the network/storage/pypdf calls are stubbed.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import httpx
import pytest
from sqlalchemy.dialects import postgresql

from legtrack_platform.workers import version_text_ingester as vti


def test_object_key_prefers_doc_id() -> None:
    vid = uuid.uuid4()
    assert vti._object_key(12345, vid, "abc") == "bill-versions/12345/abc.pdf"


def test_object_key_falls_back_to_version_id() -> None:
    vid = uuid.uuid4()
    assert vti._object_key(None, vid, "abc") == f"bill-versions/{vid}/abc.pdf"


@pytest.mark.asyncio
async def test_fetch_and_extract_records_error_on_download_failure(monkeypatch) -> None:
    async def _boom(self, url):
        raise httpx.ConnectError("nope")

    monkeypatch.setattr(httpx.AsyncClient, "get", _boom)
    vid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await vti._fetch_and_extract(client, vid, 999, "http://x/y.pdf")
    assert row["extract_status"] == "error"
    assert row["bill_version_id"] == vid
    assert row["text_content"] == ""
    assert row["object_key"] is None


@pytest.mark.asyncio
async def test_fetch_and_extract_marks_empty_when_no_text(monkeypatch) -> None:
    class _Resp:
        content = b"%PDF-1.4 fake"

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    # pypdf yields nothing for the fake bytes → 'empty'; storage disabled → no key.
    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(vti, "extract_text", lambda _b: "")

    async def _no_store(*a, **k):
        return None

    monkeypatch.setattr(vti.storage, "put_bytes", _no_store)

    vid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await vti._fetch_and_extract(client, vid, 7, "http://x/y.pdf")
    assert row["extract_status"] == "empty"
    assert row["pdf_sha256"] is not None
    assert row["char_count"] == 0


@pytest.mark.asyncio
async def test_fetch_and_extract_ok_path(monkeypatch) -> None:
    class _Resp:
        content = b"%PDF-1.4 real"

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(vti, "extract_text", lambda _b: "SECTION 1. The agency shall act.")

    async def _store(key, data, **k):
        return key

    monkeypatch.setattr(vti.storage, "put_bytes", _store)

    vid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await vti._fetch_and_extract(client, vid, 42, "http://x/y.pdf")
    assert row["extract_status"] == "ok"
    assert row["char_count"] > 0
    assert row["object_key"] == f"bill-versions/42/{row["pdf_sha256"]}.pdf"


@pytest.mark.asyncio
async def test_fetch_stamps_retrieved_at_on_success(monkeypatch) -> None:
    """A successful fetch records when the document was pulled off arkleg."""

    class _Resp:
        content = b"%PDF-1.4 real"

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(vti, "extract_text", lambda _b: "SECTION 1.")

    async def _store(key, data, **k):
        return key

    monkeypatch.setattr(vti.storage, "put_bytes", _store)

    before = datetime.now(UTC)
    async with httpx.AsyncClient() as client:
        row = await vti._fetch_and_extract(client, uuid.uuid4(), 42, "http://x/y.pdf")
    after = datetime.now(UTC)

    assert row["extract_status"] == "ok"
    assert row["retrieved_at"].tzinfo is not None
    assert before <= row["retrieved_at"] <= after


@pytest.mark.asyncio
async def test_fetch_stamps_retrieved_at_on_failure(monkeypatch) -> None:
    """A FAILED download still records the attempt time, so an 'error' row can
    say when we last tried — never left null or invented later."""

    async def _boom(self, url):
        raise httpx.ConnectError("nope")

    monkeypatch.setattr(httpx.AsyncClient, "get", _boom)

    before = datetime.now(UTC)
    async with httpx.AsyncClient() as client:
        row = await vti._fetch_and_extract(client, uuid.uuid4(), 999, "http://x/y.pdf")
    after = datetime.now(UTC)

    assert row["extract_status"] == "error"
    assert row["retrieved_at"] is not None
    assert before <= row["retrieved_at"] <= after


@pytest.mark.asyncio
async def test_upsert_refreshes_retrieved_at_and_updated_at() -> None:
    """The re-post path must refresh retrieved_at and updated_at explicitly —
    SQLAlchemy's onupdate default does not fire inside on_conflict_do_update.
    """
    captured: list[str] = []

    class _FakeDb:
        async def execute(self, stmt):
            captured.append(str(stmt.compile(dialect=postgresql.dialect())))
            class Empty:
                def scalars(self):
                    return []
            return Empty()

    await vti._upsert_texts(
        _FakeDb(),
        [
            {
                "bill_version_id": uuid.uuid4(),
                "source_url": "http://x/y.pdf",
                "object_key": None,
                "pdf_sha256": None,
                "text_content": "",
                "char_count": 0,
                "extract_status": "error",
                "extractor": "pypdf",
                "retrieved_at": datetime.now(UTC),
            }
        ],
    )
    sql = captured[-1]
    assert "ON CONFLICT" in sql
    assert "retrieved_at = excluded.retrieved_at" in sql
    assert "updated_at = now()" in sql
    # extracted_at stays insert-only.
    assert "extracted_at = excluded.extracted_at" not in sql
