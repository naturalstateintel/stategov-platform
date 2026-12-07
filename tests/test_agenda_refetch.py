"""GAP 1 — agenda PDF re-fetch cadence + content-hash short-circuit.

Drives `_ingest_html_agendas` directly with the network functions
(discover_agendas / download_pdf / extract_bills) monkeypatched, so the
test exercises the Stage-2 "due" filter and the sha256 short-circuit
without touching arkleg.

Seeds via raw asyncpg (auto-commits) then runs the ingester against the
conftest `db` session (READ COMMITTED sees the committed seed rows).
"""

import datetime
import hashlib
import json as _json
import re
import uuid

import asyncpg
import pytest

from legtrack_platform.workers import arkleg_html_calendar, arkleg_ingester
from legtrack_platform.workers.agenda_pdf_extractor import ExtractedBill
from tests.conftest import TEST_DB_DSN


async def _ensure_session(conn) -> uuid.UUID:
    row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
        sid,
    )
    return sid


async def _seed_bill(conn, sid: uuid.UUID, bill_number: str) -> uuid.UUID:
    m = re.match(r"([A-Za-z]+)(\d+)", bill_number)
    btype, bnum = (m.group(1), int(m.group(2))) if m else ("HB", 0)
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills "
        "  (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1,$2,$3,'H',$4,$5,$6,'pending') "
        "ON CONFLICT (session_id, bill_id) DO NOTHING",
        bid, sid, bill_number, btype, bnum, f"Title {bill_number}",
    )
    row = await conn.fetchrow(
        "SELECT id FROM bills WHERE session_id=$1 AND bill_id=$2", sid, bill_number
    )
    return row["id"]


async def _seed_meeting(
    conn,
    cid: uuid.UUID,
    *,
    meeting_date: datetime.datetime,
    agenda_pdf_url: str,
    fetched_at: datetime.datetime | None,
    content_hash: str | None,
) -> uuid.UUID:
    mid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date, "
        "   agenda_pdf_url, agenda_pdf_fetched_at, agenda_pdf_content_hash) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        mid, f"RF-{mid.hex[:10]}", cid, meeting_date,
        agenda_pdf_url, fetched_at, content_hash,
    )
    return mid


def _patch_network(monkeypatch, state: dict):
    """Patch the three network/parse hooks `_ingest_html_agendas` reaches.

    `state["bytes"]` controls what download_pdf returns; `state["measure"]`
    controls the single bill extract_bills_from_text yields.

    NOTE: `_ingest_html_agendas` processes EVERY due meeting table-wide, so a
    global "was extract called" counter is unreliable across the shared test
    DB. Tests assert on per-meeting / per-committee effects instead (stored
    hash, html_pdf rows scoped to the committee, snapshots scoped to the
    meeting) — those isolate cleanly to the rows a test seeded.
    """
    async def _fake_discover(*a, **k):
        return []

    async def _fake_download(url, **k):
        return state["bytes"]

    def _fake_extract(_text):
        return [ExtractedBill(measure=state["measure"], item_order=1, context="ctx")]

    monkeypatch.setattr(arkleg_html_calendar, "discover_agendas", _fake_discover)
    monkeypatch.setattr(arkleg_ingester, "download_pdf", _fake_download)
    # The ingester extracts text from the PDF bytes, then bills from the text
    # (acalink refactor) — the fake bytes aren't a real PDF, so stub both steps.
    monkeypatch.setattr(
        arkleg_ingester, "extract_text", lambda _b: f"AGENDA {state['measure']}"
    )
    monkeypatch.setattr(arkleg_ingester, "extract_bills_from_text", _fake_extract)


@pytest.mark.asyncio
async def test_refetch_within_48h_but_not_far_out(db, monkeypatch):
    """A meeting within 48h re-fetches even though it was fetched today; a
    meeting >48h out (also fetched today) is NOT re-fetched — proving the
    48h window bounds arkleg load."""
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.timezone.utc)
    pdf = b"AGENDA-PDF-v1"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _ensure_session(conn)
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
            cid, sid, f"House Public Health {run}",
        )
        bill = await _seed_bill(conn, sid, f"HB1{run[:4]}")
        near = await _seed_meeting(
            conn, cid,
            meeting_date=now + datetime.timedelta(hours=12),
            agenda_pdf_url="http://x/near.pdf",
            fetched_at=now,            # already fetched today
            content_hash=None,
        )
        far = await _seed_meeting(
            conn, cid,
            meeting_date=now + datetime.timedelta(days=5),
            agenda_pdf_url="http://x/far.pdf",
            fetched_at=now,            # already fetched today, >48h out
            content_hash=None,
        )
    finally:
        await conn.close()

    state = {"bytes": pdf, "measure": f"HB1{run[:4]}"}
    _patch_network(monkeypatch, state)

    bill_index = {"_by_measure": {f"HB1{run[:4]}": [(None, bill)]}}
    await arkleg_ingester._ingest_html_agendas(db, bill_index)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        near_hash = await conn.fetchval(
            "SELECT agenda_pdf_content_hash FROM scheduled_meetings WHERE id=$1", near
        )
        far_hash = await conn.fetchval(
            "SELECT agenda_pdf_content_hash FROM scheduled_meetings WHERE id=$1", far
        )
        html_rows = await conn.fetchval(
            "SELECT count(*) FROM committee_agendas "
            "WHERE committee_id=$1 AND source='html_pdf'", cid
        )
        snap_rows = await conn.fetchval(
            "SELECT count(*) FROM agenda_snapshots WHERE meeting_id=$1", near
        )
    finally:
        await conn.close()

    # near re-fetched despite fetched_at=today (48h clause) → hash stored, row
    # + snapshot written. far (>48h, fetched today) skipped → hash stays NULL,
    # no html row for this committee. (html_rows scoped to cid isolates both.)
    assert near_hash == hashlib.sha256(pdf).hexdigest()
    assert far_hash is None
    assert html_rows == 1
    assert snap_rows == 1


@pytest.mark.asyncio
async def test_unchanged_pdf_short_circuits(db, monkeypatch):
    """Same bytes as last fetch → no re-extraction, no committee_agendas /
    snapshot churn. fetched_at still bumps."""
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.timezone.utc)
    pdf = b"AGENDA-PDF-stable"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _ensure_session(conn)
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
            cid, sid, f"Senate Ed {run}",
        )
        await _seed_bill(conn, sid, f"HB2{run[:4]}")
        mid = await _seed_meeting(
            conn, cid,
            meeting_date=now + datetime.timedelta(hours=6),
            agenda_pdf_url="http://x/stable.pdf",
            fetched_at=now,
            content_hash=hashlib.sha256(pdf).hexdigest(),  # already seen
        )
    finally:
        await conn.close()

    state = {"bytes": pdf, "measure": f"HB2{run[:4]}"}
    _patch_network(monkeypatch, state)

    await arkleg_ingester._ingest_html_agendas(db, {"_by_measure": {}})
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        html_rows = await conn.fetchval(
            "SELECT count(*) FROM committee_agendas "
            "WHERE committee_id=$1 AND source='html_pdf'", cid
        )
        snap_rows = await conn.fetchval(
            "SELECT count(*) FROM agenda_snapshots WHERE meeting_id=$1", mid
        )
    finally:
        await conn.close()

    # Hash matched on download → short-circuit: extract never ran, so NO
    # committee_agenda row and NO snapshot for this meeting. (If the short-
    # circuit had failed, extract would have inserted one html_pdf row here.)
    assert html_rows == 0
    assert snap_rows == 0


@pytest.mark.asyncio
async def test_inplace_edit_resnapshots(db, monkeypatch):
    """Same URL, changed bytes (in-place PDF edit) → re-extraction, new hash,
    and a fresh snapshot capturing the changed bill set."""
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(datetime.timezone.utc)
    new_pdf = b"AGENDA-PDF-edited"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _ensure_session(conn)
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
            cid, sid, f"Joint Budget {run}",
        )
        bill_a = await _seed_bill(conn, sid, f"HB3A{run[:3]}")
        bill_b = await _seed_bill(conn, sid, f"HB3B{run[:3]}")
        mid = await _seed_meeting(
            conn, cid,
            meeting_date=now + datetime.timedelta(hours=10),
            agenda_pdf_url="http://x/edit.pdf",
            fetched_at=now,
            content_hash=hashlib.sha256(b"AGENDA-PDF-original").hexdigest(),
        )
        # Prior snapshot held bill_a; the edit swaps in bill_b.
        await conn.execute(
            "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
            "VALUES ($1,$2,$3,$4::jsonb,'html_calendar')",
            uuid.uuid4(), mid, now - datetime.timedelta(hours=1),
            _json.dumps([str(bill_a)]),
        )
    finally:
        await conn.close()

    state = {"bytes": new_pdf, "measure": f"HB3B{run[:3]}"}
    _patch_network(monkeypatch, state)

    bill_index = {"_by_measure": {f"HB3B{run[:3]}": [(None, bill_b)]}}
    await arkleg_ingester._ingest_html_agendas(db, bill_index)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        new_hash = await conn.fetchval(
            "SELECT agenda_pdf_content_hash FROM scheduled_meetings WHERE id=$1", mid
        )
        latest = await conn.fetchrow(
            "SELECT bill_ids FROM agenda_snapshots WHERE meeting_id=$1 "
            "ORDER BY captured_at DESC LIMIT 1", mid
        )
        snap_count = await conn.fetchval(
            "SELECT count(*) FROM agenda_snapshots WHERE meeting_id=$1", mid
        )
    finally:
        await conn.close()

    # Changed bytes under the same url → hash differs from stored → re-extract
    # ran (hash now = new bytes) and a fresh snapshot captured the new bill set.
    assert new_hash == hashlib.sha256(new_pdf).hexdigest()
    assert snap_count == 2  # the edit produced a new snapshot
    latest_ids = latest["bill_ids"]
    if isinstance(latest_ids, str):
        latest_ids = _json.loads(latest_ids)
    assert latest_ids == [str(bill_b)]
