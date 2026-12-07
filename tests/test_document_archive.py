"""Archived-file serving + document revision events.

- /documents/{id}/file serves OUR object-storage copy, redirects to arkleg
  when no archive exists, 404s for unknown/foreign docs.
- /agenda-file same trio for the meeting's agenda PDF.
- emit_document_revised_events fires (idempotently) for a re-posted doc.
"""

import datetime
import json
import uuid

import asyncpg
import pytest

from legtrack_platform import storage
from legtrack_platform.workers.alert_events import emit_document_revised_events
from tests.conftest import TEST_DB_DSN

UTC = datetime.UTC


async def _seed_meeting_with_doc(
    conn,
    *,
    object_key: str | None,
    agenda_object_key: str | None = None,
    agenda_pdf_url: str | None = None,
) -> tuple[str, uuid.UUID, uuid.UUID, uuid.UUID]:
    run = uuid.uuid4().hex[:8]
    sess, comm, meet, doc = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
        sess, f"DA{run}", 2026, "regular", "Test Session",
    )
    await conn.execute(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,$4,$5)",
        comm, sess, f"DA{run}", "Archive Test Committee", "S",
    )
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "(id, arkleg_meeting_id, committee_id, meeting_date, agenda_pdf_url, agenda_pdf_object_key) "
        "VALUES ($1,$2,$3,$4,$5,$6)",
        meet, f"DA{run}", comm,
        datetime.datetime.now(UTC) + datetime.timedelta(days=2),
        agenda_pdf_url, agenda_object_key,
    )
    await conn.execute(
        "INSERT INTO meeting_documents "
        "(id, meeting_id, label, url, file_type, item_order, pdf_sha256, "
        " object_key, extract_status) "
        "VALUES ($1,$2,'Exhibit B: Rules & Regs',$3,'PDF',1,'aaa111',$4,'ok')",
        doc, meet, f"https://arkleg.example/{run}/b.pdf", object_key,
    )
    return f"DA{run}", meet, doc, comm


@pytest.mark.asyncio
async def test_document_file_serves_archive_else_redirects(
    endpoint_client, monkeypatch
) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        arkleg_id, meet, doc_archived, _comm = await _seed_meeting_with_doc(
            conn, object_key="hearing-documents/x/y/aaa111.pdf"
        )
        arkleg_id2, _meet2, doc_bare, _c2 = await _seed_meeting_with_doc(
            conn, object_key=None
        )
    finally:
        await conn.close()

    async def _fake_get_bytes(key: str):
        return b"%PDF-archived" if key == "hearing-documents/x/y/aaa111.pdf" else None

    monkeypatch.setattr(storage, "get_bytes", _fake_get_bytes)

    # Archived → our bytes, inline PDF, sanitized filename.
    r = endpoint_client.get(f"/api/hearings/{arkleg_id}/documents/{doc_archived}/file")
    assert r.status_code == 200
    assert r.content == b"%PDF-archived"
    assert r.headers["content-type"] == "application/pdf"
    assert 'filename="Exhibit-B-Rules--Regs.pdf"' in r.headers["content-disposition"]

    # No archive → redirect to the arkleg source (never a dead link).
    r = endpoint_client.get(
        f"/api/hearings/{arkleg_id2}/documents/{doc_bare}/file",
        follow_redirects=False,
    )
    assert r.status_code == 307
    assert r.headers["location"].startswith("https://arkleg.example/")

    # Foreign doc id on another hearing → 404.
    r = endpoint_client.get(f"/api/hearings/{arkleg_id}/documents/{doc_bare}/file")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_agenda_file_archive_redirect_and_404(
    endpoint_client, monkeypatch
) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        with_archive, *_ = await _seed_meeting_with_doc(
            conn,
            object_key=None,
            agenda_object_key="hearing-agendas/m/abc.pdf",
            agenda_pdf_url="https://arkleg.example/agenda.pdf",
        )
        url_only, *_ = await _seed_meeting_with_doc(
            conn, object_key=None, agenda_pdf_url="https://arkleg.example/agenda2.pdf"
        )
        bare, *_ = await _seed_meeting_with_doc(conn, object_key=None)
    finally:
        await conn.close()

    async def _fake_get_bytes(key: str):
        return b"%PDF-agenda" if key == "hearing-agendas/m/abc.pdf" else None

    monkeypatch.setattr(storage, "get_bytes", _fake_get_bytes)

    r = endpoint_client.get(f"/api/hearings/{with_archive}/agenda-file")
    assert r.status_code == 200 and r.content == b"%PDF-agenda"

    r = endpoint_client.get(
        f"/api/hearings/{url_only}/agenda-file", follow_redirects=False
    )
    assert r.status_code == 307
    assert r.headers["location"] == "https://arkleg.example/agenda2.pdf"

    r = endpoint_client.get(f"/api/hearings/{bare}/agenda-file")
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_document_revised_event_fans_to_followers(db) -> None:
    tenant = f"da_{uuid.uuid4().hex[:8]}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _arkleg_id, meet, doc, comm = await _seed_meeting_with_doc(
            conn, object_key=None
        )
        sub = uuid.uuid4()
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "(id, tenant_key, watchlist_id, item_type, jurisdiction, scheduled_meeting_id, created_at) "
            "VALUES ($1,$2,'wl','hearing','AR',$3,$4)",
            sub, tenant, meet,
            datetime.datetime.now(UTC) - datetime.timedelta(hours=1),
        )

        emitted = await emit_document_revised_events(db, doc, "bbb222")
        await db.commit()
        assert emitted == 1

        rows = await conn.fetch(
            "SELECT * FROM alert_events WHERE subscription_item_id=$1 "
            "AND event_type='document_revised'", sub,
        )
        assert len(rows) == 1
        payload = json.loads(rows[0]["payload"])
        assert payload["new_sha"] == "bbb222"
        assert payload["document_label"] == "Exhibit B: Rules & Regs"
        assert rows[0]["committee_id"] == comm

        # Same sha again → idempotent; a NEWER revision fires once more.
        assert await emit_document_revised_events(db, doc, "bbb222") == 0
        assert await emit_document_revised_events(db, doc, "ccc333") == 1
        await db.commit()
    finally:
        await conn.close()
