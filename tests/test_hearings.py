"""Hearing detail — committee action outcomes per agenda bill.

Seeding is done with a direct asyncpg connection (separate from the TestClient's
own event loop), then the read goes through the shared ``endpoint_client``
fixture — the same pattern as test_committee_agenda_changes.py.
"""

from __future__ import annotations

import uuid
from datetime import UTC, datetime

import asyncpg
import pytest
from tests.conftest import TEST_DB_DSN


@pytest.mark.asyncio
async def test_hearing_detail_exposes_committee_action_outcome(endpoint_client) -> None:
    """The committee's same-day action on an agenda bill (Do Pass / referred /
    etc.) is surfaced as `agenda[].committee_actions`; an off-date action is not.
    """
    run = uuid.uuid4().hex[:8]
    meeting_date = datetime(2026, 5, 21, 13, 30, tzinfo=UTC)
    other_date = datetime(2026, 5, 14, 9, 0, tzinfo=UTC)
    sess, comm, bill, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    arkleg_meeting_id = f"99{run}"
    measure = f"SB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2026, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,$5)",
            comm, sess, f"C{run}", "Public Health, Welfare and Labor", "S",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            bill, sess, measure, "S", "SB", 1, "An act concerning health",
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, is_legislative) "
            "VALUES ($1,$2,$3,$4,$5)",
            meet, arkleg_meeting_id, comm, meeting_date, True,
        )
        await conn.execute(
            "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order) "
            "VALUES ($1,$2,$3,$4,$5)",
            uuid.uuid4(), comm, meeting_date, bill, 1,
        )
        # The committee's action ON the meeting date — should appear.
        await conn.execute(
            "INSERT INTO bill_actions "
            "(id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            uuid.uuid4(), bill, meeting_date, "S",
            "Returned by the Committee with the recommendation that it Do Pass", 10,
        )
        # An action on a DIFFERENT date — should NOT appear.
        await conn.execute(
            "INSERT INTO bill_actions "
            "(id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            uuid.uuid4(), bill, other_date, "S", "Read the first time", 5,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/hearings/{arkleg_meeting_id}")
    assert resp.status_code == 200, resp.text
    agenda = resp.json()["agenda"]
    assert len(agenda) == 1
    item = agenda[0]
    assert item["bill"]["bill_id"] == measure

    actions = item["committee_actions"]
    assert len(actions) == 1, actions
    assert "Do Pass" in actions[0]["action_description"]
    assert actions[0]["chamber"] == "S"


@pytest.mark.asyncio
async def test_hearing_detail_committee_actions_empty_when_no_same_day_action(
    endpoint_client,
) -> None:
    """A hearing whose agenda bill has no action on the meeting date returns an
    empty committee_actions list — never a fabricated outcome (hide-not-fake)."""
    run = uuid.uuid4().hex[:8]
    meeting_date = datetime(2026, 5, 21, 13, 30, tzinfo=UTC)
    sess, comm, bill, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    arkleg_meeting_id = f"88{run}"
    measure = f"HB{run[:4]}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2026, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,$5)",
            comm, sess, f"C{run}", "Judiciary", "H",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            bill, sess, measure, "H", "HB", 2, "An act",
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, is_legislative) "
            "VALUES ($1,$2,$3,$4,$5)",
            meet, arkleg_meeting_id, comm, meeting_date, True,
        )
        await conn.execute(
            "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order) "
            "VALUES ($1,$2,$3,$4,$5)",
            uuid.uuid4(), comm, meeting_date, bill, 1,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/hearings/{arkleg_meeting_id}")
    assert resp.status_code == 200, resp.text
    agenda = resp.json()["agenda"]
    assert len(agenda) == 1
    assert agenda[0]["committee_actions"] == []


@pytest.mark.asyncio
async def test_hearing_billless_agenda_pdf_surfaces_text_and_has_agenda(
    endpoint_client,
) -> None:
    """An interim/ALC meeting: no bills on the agenda, but a PDF was fetched
    and its text stored. The hearing must report has_agenda=True and return
    agenda_text — so the UI says "agenda posted" instead of "not posted yet"
    and watchlists have content to match against."""
    run = uuid.uuid4().hex[:8]
    meeting_date = datetime(2026, 6, 15, 15, 0, tzinfo=UTC)
    sess, comm, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    arkleg_meeting_id = f"77{run}"
    agenda_text = (
        "AGENDA — Hospital, Medicaid, and Developmental Disabilities "
        "Study Subcommittee. B. Discussion of Workforce Implementation. "
        "D. Overview of SNAP and Medicaid."
    )

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2026, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,$5)",
            comm, sess, f"C{run}", "ALC - Hospital, Medicaid, & DD Study Subcommittee", "J",
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, is_legislative, "
            " agenda_pdf_url, agenda_text) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            meet, arkleg_meeting_id, comm, meeting_date, True,
            "https://www.arkleg.state.ar.us/.../27902.pdf", agenda_text,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/hearings/{arkleg_meeting_id}")
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["agenda"] == []  # no bills on this agenda
    assert body["has_agenda"] is True  # ...but an agenda exists
    assert "Workforce Implementation" in body["agenda_text"]


@pytest.mark.asyncio
async def test_list_hearings_on_date_filters_by_ar_local_day(endpoint_client) -> None:
    """`on_date` returns exactly the meetings whose AR-local (America/Chicago)
    calendar date matches, overriding `upcoming`. A late-evening Chicago meeting
    stored as next-day UTC must still count as the local day — this is the
    same-date page the media module's link resolver matches against.
    """
    run = uuid.uuid4().hex[:8]
    sess, comm = uuid.uuid4(), uuid.uuid4()
    # The test DB persists across runs and the assertions below are exact-set
    # over the date's full result — so each run gets its own calendar date.
    rnd = uuid.uuid4().int
    y, m, d = 2100 + rnd % 800, 1 + (rnd // 800) % 12, 1 + (rnd // 9600) % 27
    # 19:00 UTC == 13:00/14:00 Chicago — plainly on day `d`.
    afternoon = datetime(y, m, d, 19, 0, tzinfo=UTC)
    # 03:00 UTC on d+1 == 21:00/22:00 Chicago on day `d` — UTC says the next
    # day, AR-local says `d`.
    late_evening = datetime(y, m, d + 1, 3, 0, tzinfo=UTC)
    next_day = datetime(y, m, d + 1, 19, 0, tzinfo=UTC)
    ids = {
        "afternoon": f"A{run[:7]}",
        "late": f"L{run[:7]}",
        "nextday": f"N{run[:7]}",
    }

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", y, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,$5)",
            comm, sess, f"C{run}", "Public Health, Welfare and Labor", "S",
        )
        for key, when in (
            ("afternoon", afternoon), ("late", late_evening), ("nextday", next_day)
        ):
            await conn.execute(
                "INSERT INTO scheduled_meetings "
                "(id, arkleg_meeting_id, committee_id, meeting_date, is_legislative, "
                " description) "
                "VALUES ($1,$2,$3,$4,$5,$6)",
                uuid.uuid4(), ids[key], comm, when, True,
                "PUBLIC HEALTH WELFARE AND LABOR COMMITTEE-SENATE",
            )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        "/api/hearings", params={"on_date": f"{y:04d}-{m:02d}-{d:02d}"}
    )
    assert resp.status_code == 200, resp.text
    got = {h["arkleg_meeting_id"] for h in resp.json()["hearings"]}
    assert got == {ids["afternoon"], ids["late"]}
    # The matcher's inputs ride along on the same response shape.
    sample = resp.json()["hearings"][0]
    assert sample["description"].startswith("PUBLIC HEALTH")
    assert sample["committee"]["name"] == "Public Health, Welfare and Labor"

    resp = endpoint_client.get(
        "/api/hearings", params={"on_date": f"{y:04d}-{m:02d}-{d + 1:02d}"}
    )
    assert resp.status_code == 200
    got = {h["arkleg_meeting_id"] for h in resp.json()["hearings"]}
    assert got == {ids["nextday"]}

@pytest.mark.asyncio
async def test_hearing_detail_exposes_documents_and_text_endpoint(
    endpoint_client,
) -> None:
    """Meeting documents (exhibits etc.) ride the detail response as a
    light list ordered by item_order, with has_text only for extracted
    docs; the full text lives behind the per-document endpoint, which
    also 200s for non-ok statuses (tried-and-failed is a fact) and 404s
    for a doc that isn't the hearing's."""
    run = uuid.uuid4().hex[:8]
    meeting_date = datetime(2026, 7, 1, 13, 0, tzinfo=UTC)
    sess, comm, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    doc_ok, doc_skip = uuid.uuid4(), uuid.uuid4()
    other_meet, doc_foreign = uuid.uuid4(), uuid.uuid4()
    arkleg_meeting_id = f"88{run}"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2026, "regular", "Test Session",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,$5)",
            comm, sess, f"C{run}", "Public Health, Welfare and Labor", "S",
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, is_legislative) "
            "VALUES ($1,$2,$3,$4,$5)",
            meet, arkleg_meeting_id, comm, meeting_date, True,
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, meeting_date) "
            "VALUES ($1,$2,$3)",
            other_meet, f"89{run}", meeting_date,
        )
        await conn.execute(
            "INSERT INTO meeting_documents "
            "(id, meeting_id, label, url, file_type, item_order, "
            " text_content, char_count, extract_status) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)",
            doc_ok, meet, "Exhibit C Emergency Rule",
            f"https://x/{run}/c.pdf", "PDF", 1,
            "Emergency rule full text", 24, "ok",
        )
        await conn.execute(
            "INSERT INTO meeting_documents "
            "(id, meeting_id, label, url, file_type, item_order, extract_status) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            doc_skip, meet, "Audio recording",
            f"https://x/{run}/a.mp3", "MP3", 2, "skipped",
        )
        await conn.execute(
            "INSERT INTO meeting_documents "
            "(id, meeting_id, label, url, item_order, extract_status) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            doc_foreign, other_meet, "Foreign doc",
            f"https://x/{run}/f.pdf", 1, "pending",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/hearings/{arkleg_meeting_id}")
    assert resp.status_code == 200, resp.text
    docs = resp.json()["documents"]
    assert [(d["label"], d["has_text"]) for d in docs] == [
        ("Exhibit C Emergency Rule", True),
        ("Audio recording", False),
    ]
    assert "text_content" not in docs[0]  # detail stays light

    # Full text via the per-document endpoint — by arkleg id AND by UUID.
    for hid in (arkleg_meeting_id, str(meet)):
        t = endpoint_client.get(f"/api/hearings/{hid}/documents/{doc_ok}")
        assert t.status_code == 200, t.text
        assert t.json()["text_content"] == "Emergency rule full text"

    # Non-ok status still 200s, with empty text and the status visible.
    t = endpoint_client.get(
        f"/api/hearings/{arkleg_meeting_id}/documents/{doc_skip}"
    )
    assert t.status_code == 200
    assert t.json()["extract_status"] == "skipped"
    assert t.json()["text_content"] == ""

    # A document belonging to a different hearing is a 404.
    t = endpoint_client.get(
        f"/api/hearings/{arkleg_meeting_id}/documents/{doc_foreign}"
    )
    assert t.status_code == 404
