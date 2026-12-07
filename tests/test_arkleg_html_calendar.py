"""Tests for the arkleg.state.ar.us calendar HTML parser.

The HTML structure shifted since v1 — committee links sometimes use
`/Committees/Detail?code=NNN`, sometimes `/Calendars/MeetingRoster?id=NNNNNCCC`,
and meeting-only rows expose the id only via a `videoURL...` hidden
input. The fixture `calendar_2026-05-04_to_05-06.html` covers all three
shapes (6 agendas across 7 meetings).
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

import asyncpg
import pytest

from legtrack_platform.workers.arkleg_html_calendar import (
    _normalize_meeting_id,
    _parse_calendar_html,
    write_agenda_snapshot,
)
from legtrack_platform.workers.arkleg_ingester import (
    _write_agenda_snapshots_for_current_meetings,
)
from tests.conftest import TEST_DB_DSN

FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "calendar_2026-05-04_to_05-06.html"
)


def test_parse_calendar_finds_all_six_agendas() -> None:
    out = _parse_calendar_html(FIXTURE.read_text())
    meeting_ids = {d.arkleg_meeting_id for d in out}
    # These are the FTP-format 5-digit IDs (verified against scheduled_meetings
    # rows in production for 2026-05-04 through 2026-05-06).
    assert meeting_ids == {"57438", "57444", "57456", "57450", "57451", "57454"}
    for d in out:
        assert d.agenda_pdf_url.startswith(
            "https://www.arkleg.state.ar.us/Home/FTPDocument"
        )


def test_normalize_meeting_id_strips_committee_suffix() -> None:
    # `57451005` (joint budget on 5/6) = meeting 57451 + committee 005.
    assert _normalize_meeting_id("57451005", "005") == "57451"
    # `57438450` (rev & tax senate) = meeting 57438 + committee 450.
    assert _normalize_meeting_id("57438450", "450") == "57438"
    # Floor sessions: bare meeting_id, no suffix to strip.
    assert _normalize_meeting_id("57442", None) == "57442"
    # Defensive: if the id doesn't end with the suffix, leave it alone.
    assert _normalize_meeting_id("57442", "999") == "57442"
    # Defensive: don't strip if it'd leave nothing.
    assert _normalize_meeting_id("450", "450") == "450"


# ---------------------------------------------------------------------------
# attachments-modal document discovery
# ---------------------------------------------------------------------------

def test_parse_calendar_extracts_meeting_documents() -> None:
    """The fixture carries two real attachments modals: Joint Budget
    (57451, 1 doc) and the meeting 57454 (2 exhibits). Rows without a
    modal yield an empty documents tuple; page-level FTPDocument links
    outside modals (Governor's Veto List) are never picked up."""
    out = {d.arkleg_meeting_id: d for d in _parse_calendar_html(FIXTURE.read_text())}

    docs_57451 = out["57451"].documents
    assert [d.label for d in docs_57451] == [
        "B.  Contracts Submitted for Review May 6 2026"
    ]
    assert docs_57451[0].file_type == "PDF"
    assert docs_57451[0].item_order == 1
    assert docs_57451[0].url.startswith(
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
    )

    docs_57454 = out["57454"].documents
    assert [d.label for d in docs_57454] == [
        "Exhibit C - Draft Minutes 10-8-2025",
        "Exhibit D - DHS Overview of Human Development Centers",
    ]
    assert [d.item_order for d in docs_57454] == [1, 2]

    for mid in ("57438", "57444", "57456", "57450"):
        assert out[mid].documents == ()


_MODAL_ONLY_ROW = """
<div role="row" class="row tableRow">
  <div role="gridcell"><a href="/Committees/Detail?code=430&ddBienniumSession=2026%2F2026S1">PUBLIC HEALTH</a></div>
  <div role="gridcell">
    <a href="/Calendars/Attachments?id=56874430" class="btn"><div>Docs</div></a>
    <div id="attachments56874430" class="attachmentsModal fadeIn">
      <div class="attachmentsModalData"><div class="attachmentsModalDataCell">
        <div class="attachmentsModalList"><ul>
          <li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting&#x2B;Attachments%2F430%2F27922%2FExhibit&#x2B;B.pdf" target="_blank">Exhibit B Draft Minutes</a> <img src="/Images/pdf_icon.gif" alt="pdf" /> PDF</li>
        </ul></div>
      </div></div>
    </div>
  </div>
</div>
"""


def test_parse_modal_only_row_discovers_documents_without_agenda() -> None:
    """Exhibits get posted on rows whose agenda comes later (or never):
    a row with an attachments modal but no aria-label="Agenda" link must
    still emit a discovery — agenda_pdf_url None, documents present."""
    out = _parse_calendar_html(_MODAL_ONLY_ROW)
    assert len(out) == 1
    d = out[0]
    assert d.arkleg_meeting_id == "56874"
    assert d.agenda_pdf_url is None
    assert len(d.documents) == 1
    assert d.documents[0].label == "Exhibit B Draft Minutes"
    assert d.documents[0].file_type == "PDF"
    assert d.documents[0].url == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        "?path=%2FAssembly%2FMeeting+Attachments%2F430%2F27922%2FExhibit+B.pdf"
    )


# ---------------------------------------------------------------------------
# write_agenda_snapshot integration tests
# ---------------------------------------------------------------------------

async def _seed_scheduled_meeting(conn, meeting_uuid: uuid.UUID) -> None:
    """Seed the bare minimum to satisfy scheduled_meetings FK constraints."""
    sid_row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
    if sid_row is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
            sid,
        )
    else:
        sid = sid_row["id"]

    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, name, chamber) "
        "VALUES ($1, $2, 'HTML Cal Test Committee', 'H')",
        cid, sid,
    )

    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1, $2, $3, '2026-06-20 10:00')",
        meeting_uuid,
        f"SNAP-{meeting_uuid.hex[:10]}",
        cid,
    )


@pytest.mark.asyncio
async def test_write_agenda_snapshot_writes_row(db):
    """write_agenda_snapshot inserts a row in agenda_snapshots with the
    correct meeting_id and bill_ids JSON array."""
    run_id = uuid.uuid4().hex[:8]
    meeting_id = uuid.uuid4()
    bill_a = uuid.uuid4()
    bill_b = uuid.uuid4()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_scheduled_meeting(conn, meeting_id)
    finally:
        await conn.close()

    await write_agenda_snapshot(db, meeting_id, [bill_a, bill_b])
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT bill_ids, source FROM agenda_snapshots "
            "WHERE meeting_id = $1 ORDER BY captured_at DESC LIMIT 1",
            meeting_id,
        )
    finally:
        await conn.close()

    assert row is not None, "No agenda_snapshot row was written"
    stored = row["bill_ids"] if isinstance(row["bill_ids"], list) else json.loads(row["bill_ids"])
    assert stored == [str(bill_a), str(bill_b)]
    assert row["source"] == "html_calendar"


@pytest.mark.asyncio
async def test_write_agenda_snapshot_idempotent_on_same_bills(db):
    """Calling write_agenda_snapshot twice with the same bill list writes only
    one row — the second call is a no-op."""
    meeting_id = uuid.uuid4()
    bill_a = uuid.uuid4()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_scheduled_meeting(conn, meeting_id)
    finally:
        await conn.close()

    await write_agenda_snapshot(db, meeting_id, [bill_a])
    await db.commit()
    await write_agenda_snapshot(db, meeting_id, [bill_a])
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        count = await conn.fetchval(
            "SELECT count(*) FROM agenda_snapshots WHERE meeting_id = $1",
            meeting_id,
        )
    finally:
        await conn.close()

    assert count == 1, f"Expected 1 snapshot row (idempotent), got {count}"


@pytest.mark.asyncio
async def test_write_agenda_snapshot_different_bills_writes_new_row(db):
    """When the bill list changes, a second snapshot row IS written (the diff
    signal that emit_agenda_changed_events will pick up)."""
    meeting_id = uuid.uuid4()
    bill_a = uuid.uuid4()
    bill_b = uuid.uuid4()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_scheduled_meeting(conn, meeting_id)
    finally:
        await conn.close()

    await write_agenda_snapshot(db, meeting_id, [bill_a])
    await db.commit()
    await write_agenda_snapshot(db, meeting_id, [bill_a, bill_b])
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        count = await conn.fetchval(
            "SELECT count(*) FROM agenda_snapshots WHERE meeting_id = $1",
            meeting_id,
        )
    finally:
        await conn.close()

    assert count == 2, f"Expected 2 snapshot rows (change detected), got {count}"


@pytest.mark.asyncio
async def test_write_agenda_snapshot_empty_bill_list(db):
    """An empty agenda still writes a snapshot row. Transition [] → [bill]
    or [bill] → [] are both meaningful diffs."""
    meeting_id = uuid.uuid4()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_scheduled_meeting(conn, meeting_id)
    finally:
        await conn.close()

    await write_agenda_snapshot(db, meeting_id, [])
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT bill_ids FROM agenda_snapshots WHERE meeting_id = $1",
            meeting_id,
        )
    finally:
        await conn.close()

    assert row is not None, "No snapshot row written for empty agenda"
    stored = row["bill_ids"] if isinstance(row["bill_ids"], list) else json.loads(row["bill_ids"])
    assert stored == []


# ---------------------------------------------------------------------------
# FTP post-pass: _write_agenda_snapshots_for_current_meetings
# ---------------------------------------------------------------------------

async def _seed_meeting_with_bills(
    conn,
    committee_id: uuid.UUID,
    session_id: uuid.UUID,
    meeting_uuid: uuid.UUID,
    future_dt: str,
    arkleg_id: str,
    bill_ids: list[uuid.UUID],
) -> None:
    """Seed a scheduled_meeting and its committee_agendas rows."""
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1, $2, $3, $4)",
        meeting_uuid, arkleg_id, committee_id, future_dt,
    )
    for i, bid in enumerate(bill_ids):
        await conn.execute(
            "INSERT INTO committee_agendas "
            "  (id, committee_id, meeting_date, bill_id, item_order, source) "
            "VALUES (gen_random_uuid(), $1, $2, $3, $4, 'ftp')",
            committee_id, future_dt, bid, i + 1,
        )


@pytest.mark.asyncio
async def test_ftp_path_writes_agenda_snapshots_post_bulk_insert(db):
    """_write_agenda_snapshots_for_current_meetings should produce one
    agenda_snapshots row per meeting that has FTP agenda items.

    This is the post-pass that makes emit_agenda_changed_events work for
    the FTP feed — analogous to the per-meeting write_agenda_snapshot call
    in _ingest_html_agendas."""
    run_id = uuid.uuid4().hex[:8]

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Shared session
        sid_row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
        if sid_row is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
                sid,
            )
        else:
            sid = sid_row["id"]

        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, name, chamber) "
            "VALUES ($1, $2, $3, 'H')",
            cid, sid, f"FTP Snap Test Committee {run_id}",
        )

        # Two future meetings; one with bills, one without
        meeting_with_bills = uuid.uuid4()
        meeting_no_bills = uuid.uuid4()
        bill_a = uuid.uuid4()
        bill_b = uuid.uuid4()

        # Insert bills so FK is satisfied (bill_type + bill_number are NOT NULL)
        for i, bid in enumerate((bill_a, bill_b)):
            await conn.execute(
                "INSERT INTO bills "
                "  (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
                "VALUES ($1, $2, $3, 'H', 'HB', $4, 'Test Bill')",
                bid, sid, f"HB{run_id}{bid.hex[:4]}", i + 1,
            )

        base_dt = datetime.now(timezone.utc).replace(hour=15, minute=0, second=0, microsecond=0)
        future_dt_bills = base_dt + timedelta(days=7)
        future_dt_nobills = base_dt + timedelta(days=8)

        await _seed_meeting_with_bills(
            conn, cid, sid,
            meeting_with_bills, future_dt_bills, f"FTP-SNAP-A-{run_id}",
            [bill_a, bill_b],
        )
        await _seed_meeting_with_bills(
            conn, cid, sid,
            meeting_no_bills, future_dt_nobills, f"FTP-SNAP-B-{run_id}",
            [],
        )
    finally:
        await conn.close()

    # Call the post-pass helper directly
    await _write_agenda_snapshots_for_current_meetings(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        snap_bills = await conn.fetchrow(
            "SELECT bill_ids, source FROM agenda_snapshots "
            "WHERE meeting_id = $1 ORDER BY captured_at DESC LIMIT 1",
            meeting_with_bills,
        )
        snap_no_bills = await conn.fetchrow(
            "SELECT bill_ids, source FROM agenda_snapshots "
            "WHERE meeting_id = $1 ORDER BY captured_at DESC LIMIT 1",
            meeting_no_bills,
        )
    finally:
        await conn.close()

    assert snap_bills is not None, "Expected agenda_snapshots row for meeting-with-bills"
    stored = snap_bills["bill_ids"] if isinstance(snap_bills["bill_ids"], list) else json.loads(snap_bills["bill_ids"])
    assert set(stored) == {str(bill_a), str(bill_b)}, f"bill_ids mismatch: {stored}"
    assert snap_bills["source"] == "ftp"

    # The no-bills meeting: no committee_agendas rows, so array_agg returns NULL
    # → coerced to [] — the snapshot is still written.
    assert snap_no_bills is not None, "Expected agenda_snapshots row for meeting-without-bills"
    stored_empty = snap_no_bills["bill_ids"] if isinstance(snap_no_bills["bill_ids"], list) else json.loads(snap_no_bills["bill_ids"])
    assert stored_empty == [], f"Expected [], got {stored_empty}"


# ---------------------------------------------------------------------------
# November 2026 markup: descriptive aria-label + calendarAgenda<id> anchor id
# ---------------------------------------------------------------------------

NOV_FIXTURE = (
    Path(__file__).parent
    / "fixtures"
    / "calendar_2026-11-16_to_11-17.html"
)


def test_parse_calendar_new_agenda_markup() -> None:
    """ArkLeg changed the agenda button from aria-label="Agenda" to
    aria-label="Agenda PDF for the <committee> meeting on <date>" with an
    id of calendarAgenda<id>. Live capture of 11/16-11/17/2026: four
    committee rows with agendas, plus a floor row with neither agenda nor
    modal."""
    out = {d.arkleg_meeting_id: d for d in _parse_calendar_html(NOV_FIXTURE.read_text())}
    assert set(out) == {"56300", "57909", "56069", "56068"}
    assert out["56068"].agenda_pdf_url == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        "?path=%2FAssembly%2FMeeting+Attachments%2F020%2F28057%2F28057.pdf"
    )
    for d in out.values():
        assert d.agenda_pdf_url is not None
        assert d.agenda_pdf_url.endswith(".pdf")
        # The agenda is never repeated as a document.
        assert d.agenda_pdf_url not in {doc.url for doc in d.documents}

    # ALC - Review's "Supplemental Agenda" is a modal attachment, so it
    # stays a document and does not replace the main agenda.
    review = out["56069"]
    assert review.agenda_pdf_url.endswith("%2F28063%2F28063.pdf")
    assert "Supplemental Agenda" in [doc.label for doc in review.documents]


def _row(agenda_anchor: str, modal_items: str = "") -> str:
    modal = ""
    if modal_items:
        modal = (
            '<div id="attachments56068020" class="attachmentsModal fadeIn">'
            '<div class="attachmentsModalList"><ul>' + modal_items + "</ul></div></div>"
        )
    return (
        '<div role="row" class="row tableRow">'
        '<div role="gridcell"><a href="/Committees/Detail?code=020">ALC - PEER</a></div>'
        '<div role="gridcell">'
        '<a href="/Calendars/AddToCalendar?id=56068020">Cal</a>'
        + agenda_anchor
        + modal
        + "</div></div>"
    )


_AGENDA_HREF = "/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F020%2F28057%2F28057.pdf"
_AGENDA_URL = f"https://www.arkleg.state.ar.us{_AGENDA_HREF}"


@pytest.mark.parametrize(
    "anchor",
    [
        # Old exact label.
        f'<a aria-label="Agenda" href="{_AGENDA_HREF}">Agenda</a>',
        # New label, any case.
        f'<a aria-label="Agenda PDF for the ALC - PEER meeting on 11/17/2026" href="{_AGENDA_HREF}">Agenda</a>',
        f'<a aria-label="agenda pdf for the ALC - PEER meeting" href="{_AGENDA_HREF}">Agenda</a>',
        # Id alone, label dropped.
        f'<a id="calendarAgenda56068020" href="{_AGENDA_HREF}">Agenda</a>',
    ],
)
def test_agenda_link_variants(anchor: str) -> None:
    out = _parse_calendar_html(_row(anchor))
    assert len(out) == 1
    assert out[0].arkleg_meeting_id == "56068"
    assert out[0].agenda_pdf_url == _AGENDA_URL


def test_supplemental_agenda_is_not_the_agenda() -> None:
    """A row with no agenda button but a "Supplemental Agenda" attachment
    (or a label that merely contains the word) has no agenda_pdf_url."""
    supp_href = "/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F020%2F28057%2FSupplemental+Agenda.pdf"
    out = _parse_calendar_html(
        _row(
            '<a aria-label="Supplemental Agenda for ALC - PEER" href="/x.pdf">Supp</a>',
            modal_items=f'<li><a href="{supp_href}">Supplemental Agenda</a> PDF</li>',
        )
    )
    assert len(out) == 1
    assert out[0].agenda_pdf_url is None
    assert [d.label for d in out[0].documents] == ["Supplemental Agenda"]


def test_modal_copy_of_new_agenda_is_deduped() -> None:
    """When the modal lists the agenda PDF itself, it is dropped from
    documents (same URL as the calendarAgenda button)."""
    out = _parse_calendar_html(
        _row(
            f'<a id="calendarAgenda56068020" aria-label="Agenda PDF for the ALC - PEER meeting on 11/17/2026" href="{_AGENDA_HREF}">Agenda</a>',
            modal_items=(
                f'<li><a href="{_AGENDA_HREF}">Agenda</a> PDF</li>'
                '<li><a href="/Home/FTPDocument?path=%2FAssembly%2FMeeting+Attachments%2F020%2F28057%2FB.+cash.pdf">B. cash</a> PDF</li>'
            ),
        )
    )
    assert out[0].agenda_pdf_url == _AGENDA_URL
    assert [d.label for d in out[0].documents] == ["B. cash"]
