"""Tests for alert_events worker emitters — action_added.

Worker tests call emitters directly against the test DB (no HTTP in scope).
Seeding uses raw asyncpg; the emitter call uses the SQLAlchemy AsyncSession
provided by the `db` fixture from conftest.

Column-name deviation from plan template:
  - bill_actions uses `chamber` not `chamber_acting`
"""

import datetime
import json
import uuid
import zoneinfo

import asyncpg
import pytest

from legtrack_platform.workers.alert_events import (
    emit_action_added_events,
    emit_agenda_amendment_events,
    emit_agenda_changed_events,
    emit_amendment_filed_events,
    emit_amendment_status_changed_events,
    emit_committee_referred_events,
    emit_sponsor_changed_events,
    emit_version_added_events,
)
from tests.conftest import TEST_DB_DSN


# ---------------------------------------------------------------------------
# Seed helpers (raw asyncpg)
# ---------------------------------------------------------------------------


async def _create_user(conn, clerk_id: str) -> uuid.UUID:
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1, $2, $3) "
        "ON CONFLICT (clerk_user_id) DO UPDATE SET email = EXCLUDED.email",
        uid,
        clerk_id,
        f"{clerk_id}@example.com",
    )
    row = await conn.fetchrow(
        "SELECT id FROM users WHERE clerk_user_id = $1", clerk_id
    )
    return row["id"]


async def _seed_session_and_bill(conn, bill_number: str = "HB1001") -> uuid.UUID:
    """Insert a session (if missing) + a bill, return the bill UUID.

    `bills` requires NOT NULL: bill_type, bill_number (int).
    We derive both from the bill_number string, e.g. "HB6001" → type="HB", num=6001.
    """
    sid_row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
    if sid_row is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
            sid,
        )
        sid_v = sid
    else:
        sid_v = sid_row["id"]

    # Parse only real bill codes. Synthetic IDs like HBRKabcde1 contain a
    # hex suffix that must not become part of the eight-character bill_type.
    import re as _re
    m = _re.fullmatch(r"([A-Z]{1,8})(\d+)", bill_number)
    bill_type = m.group(1) if m else "HB"
    bill_num_int = int(m.group(2)) if m else 0

    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills "
        "  (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1, $2, $3, 'H', $4, $5, 'Test', 'pending') "
        "ON CONFLICT (session_id, bill_id) DO NOTHING",
        bid, sid_v, bill_number, bill_type, bill_num_int,
    )
    # Re-fetch in case ON CONFLICT skipped insert (bill_number already exists)
    row = await conn.fetchrow(
        "SELECT b.id FROM bills b JOIN sessions s ON s.id = b.session_id "
        "WHERE b.bill_id = $1 AND s.code = '2025R'",
        bill_number,
    )
    return row["id"]


@pytest.mark.asyncio
async def test_hex_fixture_suffix_is_not_a_bill_type():
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        tx = conn.transaction()
        await tx.start()
        try:
            bid = await _seed_session_and_bill(conn, "HBRKabcde1")
            row = await conn.fetchrow("SELECT bill_id, bill_type FROM bills WHERE id=$1", bid)
            assert tuple(row) == ("HBRKabcde1", "HB")
        finally:
            await tx.rollback()
    finally:
        await conn.close()


async def _add_action(
    conn,
    bill_id: uuid.UUID,
    description: str = "Read first time.",
) -> uuid.UUID:
    """Insert a bill_actions row, return its UUID.

    Note: column is `chamber`, not `chamber_acting` (model/schema verified).
    """
    aid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bill_actions "
        "  (id, bill_id, action_date, action_description, chamber, sequence) "
        "VALUES ($1, $2, '2026-05-23', $3, 'H', 0)",
        aid,
        bill_id,
        description,
    )
    return aid


async def _track_bill(conn, user_id: uuid.UUID, bill_id: uuid.UUID) -> None:
    await conn.execute(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1, $2, 'monitor') "
        "ON CONFLICT DO NOTHING",
        user_id,
        bill_id,
    )


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emits_one_event_per_new_action_for_each_watcher(db):
    """Two users tracking the same bill, one new action → two events.

    Uses per-run unique clerk IDs and bill numbers (via short uuid suffix) so
    tests are fully isolated across repeated full-suite runs against the
    shared test DB.
    """
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u1 = await _create_user(conn, f"user_a6_one_{run_id}")
        u2 = await _create_user(conn, f"user_a6_two_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB6{run_id[:4]}")
        await _track_bill(conn, u1, bill_uuid)
        await _track_bill(conn, u2, bill_uuid)
        action_uuid = await _add_action(conn, bill_uuid, "Read second time and referred.")

        pre = await conn.fetchval(
            "SELECT count(*) FROM alert_events "
            "WHERE event_type='action_added' AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    await emit_action_added_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        post = await conn.fetchval(
            "SELECT count(*) FROM alert_events "
            "WHERE event_type='action_added' AND bill_id=$1",
            bill_uuid,
        )
        rows = await conn.fetch(
            "SELECT user_id, payload->>'action_id' AS aid FROM alert_events "
            "WHERE event_type='action_added' AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert post - pre == 2  # one event per watcher
    assert all(r["aid"] == str(action_uuid) for r in rows)
    assert {r["user_id"] for r in rows} == {u1, u2}


@pytest.mark.asyncio
async def test_idempotent_doesnt_double_emit(db):
    """Running the emitter twice for the same data emits 0 rows the second time."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a6_idem_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB7{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_action(conn, bill_uuid, "Read first time.")
    finally:
        await conn.close()

    count1 = await emit_action_added_events(db)
    await db.commit()
    count2 = await emit_action_added_events(db)
    await db.commit()

    assert count1 == 1
    assert count2 == 0  # idempotent on second call


@pytest.mark.asyncio
async def test_action_on_untracked_bill_no_event(db):
    """A bill nobody tracks should produce zero alert_events rows."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bill_uuid = await _seed_session_and_bill(conn, f"HB8{run_id[:4]}")
        await _add_action(conn, bill_uuid, "Read first time.")

        pre = await conn.fetchval(
            "SELECT count(*) FROM alert_events "
            "WHERE event_type='action_added' AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    count = await emit_action_added_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        post = await conn.fetchval(
            "SELECT count(*) FROM alert_events "
            "WHERE event_type='action_added' AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert post == pre  # untracked bill → no events


# ---------------------------------------------------------------------------
# A7 seed helper
# ---------------------------------------------------------------------------


async def _add_amendment(
    conn,
    bill_id,
    amendment_number="1",
    status="filed",
    filed_date="2026-05-23",
):
    """Insert an amendments row, return its UUID.

    Note: amendments table has no sponsor_name column (verified against model
    and live schema — plan template was incorrect on this point).
    asyncpg requires a datetime.date object for DATE columns, not a string.
    """
    import datetime as _dt
    if isinstance(filed_date, str):
        filed_date = _dt.date.fromisoformat(filed_date)
    aid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO amendments (id, bill_id, amendment_number, filed_date, status) "
        "VALUES ($1, $2, $3, $4, $5)",
        aid, bill_id, amendment_number, filed_date, status,
    )
    return aid


# ---------------------------------------------------------------------------
# amendment_filed tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_amendment_filed(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a7_filed_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB7F{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_amendment(conn, bill_uuid, "1", "filed", "2026-05-23")
    finally:
        await conn.close()

    count = await emit_amendment_filed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT user_id, payload FROM alert_events "
            "WHERE event_type='amendment_filed' AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert len(rows) == 1
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    assert payload["amendment_number"] == "1"
    assert payload["amendment_status"] == "filed"


@pytest.mark.asyncio
async def test_emit_amendment_filed_idempotent(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a7_filed_idem_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB7I{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_amendment(conn, bill_uuid, "1")
    finally:
        await conn.close()

    count1 = await emit_amendment_filed_events(db)
    await db.commit()
    count2 = await emit_amendment_filed_events(db)
    await db.commit()

    assert count1 == 1
    assert count2 == 0


# ---------------------------------------------------------------------------
# amendment_status_changed tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_amendment_status_changed_on_flip(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a7_status_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB7S{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_amendment(conn, bill_uuid, "1", status="filed")
    finally:
        await conn.close()

    # First emit: amendment is 'filed' — the implicit baseline. No flip event.
    await emit_amendment_status_changed_events(db)
    await db.commit()

    # Flip the status
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "UPDATE amendments SET status='adopted' WHERE bill_id=$1 AND amendment_number='1'",
            bill_uuid,
        )
    finally:
        await conn.close()

    count = await emit_amendment_status_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events WHERE event_type='amendment_status_changed' "
            "AND bill_id=$1 ORDER BY seq DESC",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert len(rows) == 1
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    assert payload["old_status"] == "filed"
    assert payload["new_status"] == "adopted"


@pytest.mark.asyncio
async def test_amendment_status_changed_idempotent(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a7_status_idem_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB7X{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_amendment(conn, bill_uuid, "1", status="filed")
        await conn.execute(
            "UPDATE amendments SET status='adopted' WHERE bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    count1 = await emit_amendment_status_changed_events(db)
    await db.commit()
    count2 = await emit_amendment_status_changed_events(db)
    await db.commit()

    assert count1 == 1
    assert count2 == 0


# ---------------------------------------------------------------------------
# A8 seed helpers
# ---------------------------------------------------------------------------


async def _seed_legislator(conn, full_name: str = "Pilkington") -> uuid.UUID:
    """Insert a legislator row and return its UUID.

    Verified against Legislator model:
    - id: uuid PK
    - arkleg_member_id: str NOT NULL UNIQUE
    - full_name: str NOT NULL
    - chamber, party: nullable (omitted here)
    """
    lid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO legislators (id, full_name, arkleg_member_id) "
        "VALUES ($1, $2, $3) ON CONFLICT DO NOTHING",
        lid,
        full_name,
        f"M{lid.hex[:6]}",
    )
    row = await conn.fetchrow(
        "SELECT id FROM legislators WHERE arkleg_member_id = $1",
        f"M{lid.hex[:6]}",
    )
    return row["id"]


async def _add_sponsor(
    conn, bill_id: uuid.UUID, legislator_id: uuid.UUID, sponsor_type: str = "co"
) -> None:
    """Insert a bill_sponsors row.

    Verified against BillSponsor model:
    - bill_id, legislator_id: FK UUIDs
    - sponsor_type: str NOT NULL (plan template called it 'role' — mismatch)
    Unique constraint is (bill_id, legislator_id).
    """
    await conn.execute(
        "INSERT INTO bill_sponsors (id, bill_id, legislator_id, sponsor_type) "
        "VALUES (gen_random_uuid(), $1, $2, $3) ON CONFLICT DO NOTHING",
        bill_id,
        legislator_id,
        sponsor_type,
    )


# ---------------------------------------------------------------------------
# sponsor_changed tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_sponsor_added(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a8_added_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB8A{run_id[:4]}")
        leg = await _seed_legislator(conn, f"Smith{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_sponsor(conn, bill_uuid, leg, "co")
    finally:
        await conn.close()

    count = await emit_sponsor_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events "
            "WHERE event_type='sponsor_changed' AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert len(rows) == 1
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    assert payload["change"] == "added"
    assert payload["sponsor_name"].startswith("Smith")
    assert payload["sponsor_type"] == "co"


@pytest.mark.asyncio
async def test_emit_sponsor_removed(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a8_removed_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB8R{run_id[:4]}")
        leg = await _seed_legislator(conn, f"Jones{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_sponsor(conn, bill_uuid, leg, "co")
    finally:
        await conn.close()

    # First emit: records the 'added' event so history exists.
    await emit_sponsor_changed_events(db)
    await db.commit()

    # Now remove the sponsor.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "DELETE FROM bill_sponsors WHERE bill_id=$1 AND legislator_id=$2",
            bill_uuid,
            leg,
        )
    finally:
        await conn.close()

    count = await emit_sponsor_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events WHERE event_type='sponsor_changed' "
            "AND bill_id=$1 ORDER BY seq DESC LIMIT 1",
            bill_uuid,
        )
    finally:
        await conn.close()

    payload = rows[0]["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    assert payload["change"] == "removed"
    assert payload["sponsor_name"].startswith("Jones")


@pytest.mark.asyncio
async def test_emit_sponsor_idempotent(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a8_idem_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB8I{run_id[:4]}")
        leg = await _seed_legislator(conn, f"Brown{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_sponsor(conn, bill_uuid, leg, "primary")
    finally:
        await conn.close()

    c1 = await emit_sponsor_changed_events(db)
    await db.commit()
    c2 = await emit_sponsor_changed_events(db)
    await db.commit()

    assert c1 == 1  # one 'added' event
    assert c2 == 0  # no re-emission


# ---------------------------------------------------------------------------
# A9 seed helper
# ---------------------------------------------------------------------------


async def _add_version(
    conn,
    bill_id: uuid.UUID,
    version_label: str = "Engrossed",
    pdf_url: str = "https://example.com/HB1.pdf",
    filed_date: str = "2026-05-23",
    doc_id: int | None = None,
) -> uuid.UUID:
    """Insert a bill_versions row and return its UUID.

    Verified against BillVersion model:
    - id: uuid PK
    - bill_id: FK → bills.id
    - doc_id: bigint nullable — the LegiScan per-document id + natural key
    - version_label: str(64) NOT NULL (NOT unique per bill)
    - pdf_url: text nullable
    - filed_date: date nullable
    Unique constraint: (doc_id). When doc_id is omitted a distinct one is
    generated so each version row is independent (mirrors real LegiScan data).
    """
    vid = uuid.uuid4()
    if doc_id is None:
        doc_id = uuid.uuid4().int % 9_000_000_000
    parsed_date = (
        datetime.date.fromisoformat(filed_date)
        if isinstance(filed_date, str)
        else filed_date
    )
    await conn.execute(
        "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, pdf_url, filed_date) "
        "VALUES ($1, $2, $3, $4, $5, $6)",
        vid, bill_id, doc_id, version_label, pdf_url, parsed_date,
    )
    return vid


@pytest.mark.asyncio
async def test_sponsors_on_file_before_tracking_are_baseline(db):
    """Tracking a bill never replays its existing roster as news."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a8_base_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB8B{run_id[:4]}")
        old = await _seed_legislator(conn, f"Old{run_id[:4]}")
        await _add_sponsor(conn, bill_uuid, old, "primary")
        await conn.execute(
            "UPDATE bill_sponsors SET created_at = now() - interval '30 days' "
            "WHERE bill_id = $1",
            bill_uuid,
        )
        await _track_bill(conn, u, bill_uuid)
    finally:
        await conn.close()

    assert await emit_sponsor_changed_events(db) == 0
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        new = await _seed_legislator(conn, f"New{run_id[:4]}")
        await _add_sponsor(conn, bill_uuid, new, "co")
    finally:
        await conn.close()

    assert await emit_sponsor_changed_events(db) == 1
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "DELETE FROM bill_sponsors WHERE bill_id = $1 AND legislator_id = $2",
            bill_uuid, old,
        )
    finally:
        await conn.close()

    # The baseline row is history: the old sponsor leaving is real news.
    assert await emit_sponsor_changed_events(db) == 1
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload->>'sponsor_name' AS name, payload->>'change' AS change, "
            "payload->>'baseline' AS baseline, dispatched_at IS NOT NULL AS dispatched "
            "FROM alert_events WHERE event_type='sponsor_changed' AND bill_id=$1 ORDER BY seq",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert [(r["name"], r["change"], r["baseline"], r["dispatched"]) for r in rows] == [
        (f"Old{run_id[:4]}", "added", "true", True),
        (f"New{run_id[:4]}", "added", None, False),
        (f"Old{run_id[:4]}", "removed", None, False),
    ]


# ---------------------------------------------------------------------------
# version_added tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_version_added(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a9_v_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB9V{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_version(conn, bill_uuid, "Engrossed", "https://x/HB1.pdf", "2026-05-23")
    finally:
        await conn.close()

    count = await emit_version_added_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events WHERE event_type='version_added' "
            "AND bill_id=$1",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert len(rows) == 1
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    assert payload["version_label"] == "Engrossed"
    assert payload["pdf_url"].endswith(".pdf")


@pytest.mark.asyncio
async def test_versions_on_file_before_tracking_are_baseline(db):
    """Tracking a bill never replays its existing texts as news."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a9_base_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB9B{run_id[:4]}")
        await _add_version(conn, bill_uuid, "Introduced", "https://x/HB1.pdf", "2025-02-17")
        await conn.execute(
            "UPDATE bill_versions SET created_at = now() - interval '30 days' "
            "WHERE bill_id = $1",
            bill_uuid,
        )
        await _track_bill(conn, u, bill_uuid)
    finally:
        await conn.close()

    assert await emit_version_added_events(db) == 0
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _add_version(conn, bill_uuid, "Engrossed", "https://x/HB1e.pdf", "2026-05-23")
    finally:
        await conn.close()

    assert await emit_version_added_events(db) == 1
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload->>'version_label' AS label, payload->>'baseline' AS baseline, "
            "dispatched_at IS NOT NULL AS dispatched "
            "FROM alert_events WHERE event_type='version_added' AND bill_id=$1 ORDER BY seq",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert [(r["label"], r["baseline"], r["dispatched"]) for r in rows] == [
        ("Introduced", "true", True),
        ("Engrossed", None, False),
    ]


@pytest.mark.asyncio
async def test_emit_version_added_idempotent(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a9_idem_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB9I{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_version(conn, bill_uuid, "Engrossed")
    finally:
        await conn.close()

    c1 = await emit_version_added_events(db)
    await db.commit()
    c2 = await emit_version_added_events(db)
    await db.commit()

    assert c1 == 1
    assert c2 == 0


@pytest.mark.asyncio
async def test_emit_version_added_same_label_distinct_docs(db):
    """Two versions sharing a version_label but with distinct doc_ids (e.g. a
    measure engrossed in both chambers) must each emit their own alert — the
    idempotency key is doc_id, not the now-non-unique version_label.

    Assertions are scoped to this bill (not the global emit count) so the test
    is isolation-safe within the full suite.
    """
    run_id = uuid.uuid4().hex[:8]
    # Run-scoped doc_ids — the test DB persists across runs (migrations don't
    # wipe), so hardcoded ids would collide on uq_bill_versions_doc_id.
    doc_a = int(run_id, 16)
    doc_b = doc_a + 1
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a9_dup_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HB9D{run_id[:4]}")
        await _track_bill(conn, u, bill_uuid)
        # First "Engrossed" (House), distinct doc_id.
        await _add_version(conn, bill_uuid, "Engrossed", "https://x/HB1-H.pdf", doc_id=doc_a)
    finally:
        await conn.close()

    async def _emitted_doc_ids() -> list[int]:
        c = await asyncpg.connect(TEST_DB_DSN)
        try:
            rows = await c.fetch(
                "SELECT (payload->>'doc_id')::bigint AS doc_id FROM alert_events "
                "WHERE event_type='version_added' AND bill_id=$1 "
                "ORDER BY (payload->>'doc_id')::bigint",
                bill_uuid,
            )
        finally:
            await c.close()
        return [r["doc_id"] for r in rows]

    await emit_version_added_events(db)
    await db.commit()
    assert await _emitted_doc_ids() == [doc_a]

    # A second "Engrossed" (Senate) lands later — same label, new doc_id.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _add_version(conn, bill_uuid, "Engrossed", "https://x/HB1-S.pdf", doc_id=doc_b)
    finally:
        await conn.close()

    await emit_version_added_events(db)
    await db.commit()
    # The second document emits its own alert (pre-fix it was silently skipped)…
    assert await _emitted_doc_ids() == [doc_a, doc_b]

    # …and re-running stays idempotent.
    await emit_version_added_events(db)
    await db.commit()
    assert await _emitted_doc_ids() == [doc_a, doc_b]


# ---------------------------------------------------------------------------
# A10 seed helper
# ---------------------------------------------------------------------------


async def _add_committee(conn, name: str, chamber: str = "H") -> uuid.UUID:
    """Insert a committees row and return its UUID.

    committees.session_id is NOT NULL — fetch (or create) the 2025R session first.

    Verified against Committee model:
    - id: uuid PK
    - session_id: FK → sessions.id NOT NULL
    - name: str(256) NOT NULL
    - chamber: str(8) nullable
    - arkleg_committee_id: str(32) nullable (omitted — unique constraint uses
      (session_id, arkleg_committee_id) so NULL is safe for test rows)
    """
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
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1, $2, $3, $4)",
        cid, sid, name, chamber,
    )
    return cid


# ---------------------------------------------------------------------------
# committee_referred tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_committee_referred_baseline_and_flip(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a10_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBC{run_id[:4]}")
        c1 = await _add_committee(conn, f"House Rev & Tax {run_id[:4]}")
        c2 = await _add_committee(conn, f"Senate Rev & Tax {run_id[:4]}", "S")
        await conn.execute(
            "UPDATE bills SET current_committee_id=$1 WHERE id=$2",
            c1, bill_uuid,
        )
        await _track_bill(conn, u, bill_uuid)
    finally:
        await conn.close()

    # First emit: baseline event (hidden by default in /me/diff-events)
    c_first = await emit_committee_referred_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Now flip to c2
        await conn.execute(
            "UPDATE bills SET current_committee_id=$1 WHERE id=$2",
            c2, bill_uuid,
        )
    finally:
        await conn.close()

    # Second emit: real transition
    c_second = await emit_committee_referred_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events WHERE event_type='committee_referred' "
            "AND bill_id=$1 ORDER BY seq ASC",
            bill_uuid,
        )
    finally:
        await conn.close()

    assert len(rows) == 2

    import json as _json

    def _p(r):
        return _json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]

    baseline = _p(rows[0])
    transition = _p(rows[1])
    assert baseline.get("baseline") is True
    assert baseline["to_committee_name"].startswith("House Rev & Tax")
    assert transition.get("baseline", False) is False or "baseline" not in transition
    assert transition["from_committee_name"].startswith("House Rev & Tax")
    assert transition["to_committee_name"].startswith("Senate Rev & Tax")


@pytest.mark.asyncio
async def test_committee_referred_idempotent(db):
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a10_idem_{run_id}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBI{run_id[:4]}")
        c1 = await _add_committee(conn, f"House Education {run_id[:4]}")
        await conn.execute(
            "UPDATE bills SET current_committee_id=$1 WHERE id=$2",
            c1, bill_uuid,
        )
        await _track_bill(conn, u, bill_uuid)
    finally:
        await conn.close()

    c1n = await emit_committee_referred_events(db)
    await db.commit()
    c2n = await emit_committee_referred_events(db)
    await db.commit()

    assert c1n == 1  # baseline
    assert c2n == 0  # no change, no new event


# ---------------------------------------------------------------------------
# A11 seed helpers
# ---------------------------------------------------------------------------


async def _seed_meeting(conn, committee_id: uuid.UUID | None = None) -> uuid.UUID:
    """Seed a scheduled_meeting and return its UUID.

    ScheduledMeeting required columns (verified against model 2026-05-24):
    - id: uuid PK
    - arkleg_meeting_id: str(32) NOT NULL UNIQUE
    - committee_id: FK nullable
    - meeting_date: datetime NOT NULL
    - is_legislative: bool NOT NULL (server_default='false')
    - is_cancelled: bool NOT NULL (server_default='false')
    """
    if committee_id is None:
        # Create a throwaway committee for the meeting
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
            "VALUES ($1, $2, 'A11 Test Committee', 'H')",
            cid, sid,
        )
        committee_id = cid

    mid = uuid.uuid4()
    # arkleg_meeting_id must be unique — use the mid hex as a stable surrogate
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1, $2, $3, $4)",
        mid,
        f"A11-{mid.hex[:10]}",
        committee_id,
        datetime.datetime(2026, 6, 15, 10, 0),
    )
    return mid


async def _add_agenda_snapshot(
    conn,
    meeting_id: uuid.UUID,
    bill_uuids: list,
    captured_at: datetime.datetime | None = None,
) -> None:
    import json as _json
    captured = captured_at or datetime.datetime.utcnow()
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1, $2, $3, $4::jsonb, 'test')",
        uuid.uuid4(),
        meeting_id,
        captured,
        _json.dumps([str(b) for b in bill_uuids]),
    )


# ---------------------------------------------------------------------------
# agenda_changed tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_emit_agenda_changed_on_addition(db):
    """Bill added to agenda between snapshots → one alert_event per watcher."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a11_add_{run_id}")
        bill_a = await _seed_session_and_bill(conn, f"HBA{run_id[:4]}")
        bill_b = await _seed_session_and_bill(conn, f"HBB{run_id[:4]}")
        meeting = await _seed_meeting(conn)
        await _track_bill(conn, u, bill_b)
        now = datetime.datetime.now(datetime.timezone.utc)
        # Snapshot 1: only bill_a
        await _add_agenda_snapshot(
            conn, meeting, [bill_a],
            captured_at=now - datetime.timedelta(minutes=45),
        )
        # Snapshot 2: bill_a and bill_b (bill_b was added)
        await _add_agenda_snapshot(
            conn, meeting, [bill_a, bill_b],
            captured_at=now,
        )
    finally:
        await conn.close()

    count = await emit_agenda_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload, bill_id FROM alert_events "
            "WHERE event_type='agenda_changed' AND user_id=$1",
            u,
        )
    finally:
        await conn.close()

    import json as _json

    assert len(rows) == 1
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        payload = _json.loads(payload)
    assert payload["change"] == "added"
    assert str(rows[0]["bill_id"]) == str(bill_b)
    # position_on_agenda: bill_b is at index 2 in the newer snapshot
    assert payload["position_on_agenda"] == 2


@pytest.mark.asyncio
async def test_emit_agenda_changed_no_op_on_single_snapshot(db):
    """Only one snapshot for a meeting already past → no events emitted. A
    first snapshot announces only an upcoming meeting (see the new-agenda
    tests below)."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a11_single_{run_id}")
        bill_a = await _seed_session_and_bill(conn, f"HBSI{run_id[:4]}")
        meeting = await _seed_meeting(conn)
        await _track_bill(conn, u, bill_a)
        # Only one snapshot — should NOT emit anything
        await _add_agenda_snapshot(conn, meeting, [bill_a])
    finally:
        await conn.close()

    count = await emit_agenda_changed_events(db)
    await db.commit()

    assert count == 0


@pytest.mark.asyncio
async def test_emit_agenda_changed_on_removal(db):
    """Bill removed from agenda between snapshots → one alert_event per watcher."""
    run_id = uuid.uuid4().hex[:8]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_a11_rem_{run_id}")
        bill_a = await _seed_session_and_bill(conn, f"HBR{run_id[:4]}")
        meeting = await _seed_meeting(conn)
        await _track_bill(conn, u, bill_a)
        now = datetime.datetime.now(datetime.timezone.utc)
        # Snapshot 1: bill_a present
        await _add_agenda_snapshot(
            conn, meeting, [bill_a],
            captured_at=now - datetime.timedelta(minutes=30),
        )
        # Snapshot 2: empty (bill_a was removed)
        await _add_agenda_snapshot(
            conn, meeting, [],
            captured_at=now,
        )
    finally:
        await conn.close()

    count = await emit_agenda_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events "
            "WHERE event_type='agenda_changed' AND user_id=$1",
            u,
        )
    finally:
        await conn.close()

    import json as _json

    assert len(rows) == 1
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        payload = _json.loads(payload)
    assert payload["change"] == "removed"


# ---------------------------------------------------------------------------
# agenda_amendment seed helpers + tests (amendment on an upcoming agenda)
# ---------------------------------------------------------------------------


async def _add_committee_agenda(
    conn,
    committee_id,
    bill_id,
    meeting_date,
    item_order=0,
    source="ftp",
):
    await conn.execute(
        "INSERT INTO committee_agendas "
        "  (id, committee_id, meeting_date, bill_id, item_order, source) "
        "VALUES ($1,$2,$3,$4,$5,$6) ON CONFLICT DO NOTHING",
        uuid.uuid4(), committee_id, meeting_date, bill_id, item_order, source,
    )


async def _track_committee(conn, user_id, committee_id):
    await conn.execute(
        "INSERT INTO tracked_committees (user_id, committee_id) VALUES ($1,$2) "
        "ON CONFLICT DO NOTHING",
        user_id, committee_id,
    )


def _utc(dt: datetime.datetime) -> datetime.datetime:
    return dt.replace(tzinfo=datetime.timezone.utc)


@pytest.mark.asyncio
async def test_agenda_amendment_fires_for_bill_watcher(db):
    """Bill on an upcoming agenda gets an amendment → one event per bill-watcher,
    keyed to both bill and committee, carrying the meeting context."""
    run = uuid.uuid4().hex[:8]
    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_aa_bill_{run}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBAA{run[:4]}")
        cid = await _add_committee(conn, f"House Public Health {run[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_committee_agenda(conn, cid, bill_uuid, soon)
        await _add_amendment(conn, bill_uuid, "1", "filed", "2026-06-07")
    finally:
        await conn.close()

    count = await emit_agenda_amendment_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT bill_id, committee_id, payload FROM alert_events "
            "WHERE event_type='agenda_amendment' AND user_id=$1",
            u,
        )
    finally:
        await conn.close()

    assert count == 1
    assert len(rows) == 1
    assert str(rows[0]["bill_id"]) == str(bill_uuid)
    assert str(rows[0]["committee_id"]) == str(cid)
    payload = rows[0]["payload"]
    if isinstance(payload, str):
        import json as _json
        payload = _json.loads(payload)
    assert payload["amendment_number"] == "1"
    assert payload["amendment_status"] == "filed"
    assert payload["committee_name"].startswith("House Public Health")


@pytest.mark.asyncio
async def test_agenda_amendment_fires_for_committee_watcher(db):
    """A user who tracks the COMMITTEE (not the bill) still learns an agenda
    bill was amended — the marquee 'amendment to a hearing' reach."""
    run = uuid.uuid4().hex[:8]
    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=2)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_aa_cmte_{run}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBAC{run[:4]}")
        cid = await _add_committee(conn, f"Senate Judiciary {run[:4]}", "S")
        await _track_committee(conn, u, cid)            # tracks committee, not bill
        await _add_committee_agenda(conn, cid, bill_uuid, soon)
        await _add_amendment(conn, bill_uuid, "2", "filed", "2026-06-07")
    finally:
        await conn.close()

    count = await emit_agenda_amendment_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events "
            "WHERE event_type='agenda_amendment' AND user_id=$1",
            u,
        )
    finally:
        await conn.close()

    assert count == 1
    assert len(rows) == 1


@pytest.mark.asyncio
async def test_agenda_amendment_idempotent(db):
    """Re-running emits 0 the second time for the same (user, bill, amendment,
    meeting)."""
    run = uuid.uuid4().hex[:8]
    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_aa_idem_{run}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBAI{run[:4]}")
        cid = await _add_committee(conn, f"House Rules {run[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_committee_agenda(conn, cid, bill_uuid, soon)
        await _add_amendment(conn, bill_uuid, "1")
    finally:
        await conn.close()

    c1 = await emit_agenda_amendment_events(db)
    await db.commit()
    c2 = await emit_agenda_amendment_events(db)
    await db.commit()

    assert c1 == 1
    assert c2 == 0


@pytest.mark.asyncio
async def test_agenda_amendment_no_event_for_past_meeting(db):
    """Amendment on a bill whose meeting already happened → no event (the
    window is upcoming meetings only)."""
    run = uuid.uuid4().hex[:8]
    past = datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(days=3)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_aa_past_{run}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBAP{run[:4]}")
        cid = await _add_committee(conn, f"House Aging {run[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_committee_agenda(conn, cid, bill_uuid, past)
        await _add_amendment(conn, bill_uuid, "1")
    finally:
        await conn.close()

    count = await emit_agenda_amendment_events(db)
    await db.commit()

    assert count == 0


@pytest.mark.asyncio
async def test_agenda_amendment_no_event_without_amendment(db):
    """Bill on an upcoming agenda but no amendment → no event (this is what
    distinguishes it from agenda_posted)."""
    run = uuid.uuid4().hex[:8]
    soon = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(days=1)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_aa_noamd_{run}")
        bill_uuid = await _seed_session_and_bill(conn, f"HBAN{run[:4]}")
        cid = await _add_committee(conn, f"House Ins {run[:4]}")
        await _track_bill(conn, u, bill_uuid)
        await _add_committee_agenda(conn, cid, bill_uuid, soon)
        # no amendment seeded
    finally:
        await conn.close()

    count = await emit_agenda_amendment_events(db)
    await db.commit()

    assert count == 0


# ---------------------------------------------------------------------------
# A12 orchestrator smoke test
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_orchestrator_calls_all_emitters_without_crashing(db):
    """Smoke: the orchestrator runs through every emitter even when there's
    nothing to emit. No exceptions, returns None, db.commit succeeds."""
    from legtrack_platform.workers.alert_events import emit_alert_events

    # Just call the orchestrator — no setup needed. It iterates through all
    # emitters; with no tracked bills nothing fires.
    result = await emit_alert_events(db)
    assert result is None  # orchestrator returns None


# ---------------------------------------------------------------------------
# Newly posted agendas: a meeting's first snapshot
#
# The first snapshot of a meeting used to be a silent baseline, so a watched
# bill on a brand-new agenda never alerted. These pin the fix: a first
# snapshot of an upcoming meeting announces its bills once, and nothing else
# (a cold ingester, an old backlog, a past meeting, source churn) does.
# ---------------------------------------------------------------------------


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.timezone.utc)


async def _future_meeting(conn, days: float, run: str):
    """A committee and a meeting `days` from now: (committee, meeting, when)."""
    cid = await _add_committee(conn, f"Senate Judiciary {run}", "S")
    mid = uuid.uuid4()
    when = (_now() + datetime.timedelta(days=days)).replace(microsecond=0)
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date, location, agenda_pdf_url) "
        "VALUES ($1, $2, $3, $4, $5, $6)",
        mid, f"NA-{mid.hex[:10]}", cid, when, "Room 171",
        f"https://example.test/agendas/{mid.hex[:8]}.pdf",
    )
    return cid, mid, when


async def _snap(conn, meeting, bills, source: str, at: datetime.datetime) -> None:
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1, $2, $3, $4::jsonb, $5)",
        uuid.uuid4(), meeting, at, json.dumps([str(b) for b in bills]), source,
    )


async def _warm(conn, source: str, run: str) -> None:
    """The ingester was already snapshotting `source` two hours ago."""
    _cid, other, _when = await _future_meeting(conn, 9, run + "w")
    await _snap(conn, other, [], source, _now() - datetime.timedelta(hours=2))


async def _subscribe(conn, tenant_key: str, bill) -> uuid.UUID:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions "
        "  (id, tenant_key, watchlist_id, item_type, bill_id, jurisdiction) "
        "VALUES ($1, $2, 'my-list', 'bill', $3, 'AR')",
        sid, tenant_key, bill,
    )
    return sid


async def _agenda_events(bill) -> list[dict]:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT user_id, tenant_key, payload FROM alert_events "
            "WHERE event_type = 'agenda_changed' AND bill_id = $1 ORDER BY seq",
            bill,
        )
    finally:
        await conn.close()
    out = []
    for r in rows:
        p = r["payload"]
        p = json.loads(p) if isinstance(p, str) else p
        out.append({"user_id": r["user_id"], "tenant_key": r["tenant_key"], **p})
    return out


async def _emit(db) -> None:
    await emit_agenda_changed_events(db)
    await db.commit()


@pytest.mark.asyncio
async def test_new_agenda_first_snapshot_alerts_once(db):
    """A brand-new meeting whose first snapshot already lists a watched bill
    alerts every watcher once, with what an agenda email needs."""
    run = uuid.uuid4().hex[:8]
    src = f"na{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_na_{run}")
        bill_a = await _seed_session_and_bill(conn, f"HBNA{run[:6]}")
        bill_b = await _seed_session_and_bill(conn, f"HBNB{run[:6]}")
        await _track_bill(conn, u, bill_a)
        await _track_bill(conn, u, bill_b)
        await _subscribe(conn, f"org:org_na_{run}", bill_a)
        await _warm(conn, src, run)
        _cid, meeting, when = await _future_meeting(conn, 5, run)
        await _snap(conn, meeting, [bill_a], src, _now())
    finally:
        await conn.close()

    await _emit(db)
    events = await _agenda_events(bill_a)
    assert len(events) == 2  # the user and the org list
    assert {e["tenant_key"] for e in events} == {None, f"org:org_na_{run}"}
    e = events[0]
    assert e["change"] == "added"
    assert e["new_agenda"] is True
    assert e["position_on_agenda"] == 1
    assert e["meeting_id"] == str(meeting)
    assert e["committee_name"] == f"Senate Judiciary {run}"
    assert datetime.datetime.fromisoformat(e["meeting_date"]) == when
    central = when.astimezone(zoneinfo.ZoneInfo("America/Chicago"))
    assert e["meeting_local"] == central.strftime("%Y-%m-%dT%H:%M")
    assert e["location"] == "Room 171"
    assert e["agenda_url"].startswith("https://example.test/agendas/")
    assert e["bill_number"] == f"HBNA{run[:6]}"
    assert e["session_code"] == "2025R"
    assert e["bill_key"] == f"2025R:HBNA{run[:6]}"

    # Re-running, and a later identical snapshot, add nothing.
    await _emit(db)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _snap(conn, meeting, [bill_a], src, _now() + datetime.timedelta(seconds=1))
    finally:
        await conn.close()
    await _emit(db)
    assert len(await _agenda_events(bill_a)) == 2

    # A bill added later is a normal diff, and only that bill alerts.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _snap(conn, meeting, [bill_a, bill_b], src, _now() + datetime.timedelta(seconds=2))
    finally:
        await conn.close()
    await _emit(db)
    assert len(await _agenda_events(bill_a)) == 2
    added_b = await _agenda_events(bill_b)
    assert len(added_b) == 1
    assert added_b[0]["new_agenda"] is False
    assert added_b[0]["position_on_agenda"] == 2


@pytest.mark.asyncio
async def test_new_agenda_cold_ingester_does_not_flood(db):
    """The first poll of a source snapshots the whole calendar at once: none
    of it alerts. A meeting that appears after that does."""
    run = uuid.uuid4().hex[:8]
    src = f"cold{run}"
    now = _now()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_cold_{run}")
        bill = await _seed_session_and_bill(conn, f"HBCO{run[:6]}")
        await _track_bill(conn, u, bill)
        _c1, backlog, _w1 = await _future_meeting(conn, 4, run)
        await _snap(conn, backlog, [bill], src, now)
    finally:
        await conn.close()

    await _emit(db)
    assert await _agenda_events(bill) == []

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        _c2, fresh, _w2 = await _future_meeting(conn, 6, run + "f")
        await _snap(conn, fresh, [bill], src, now + datetime.timedelta(minutes=20))
    finally:
        await conn.close()

    await _emit(db)
    events = await _agenda_events(bill)
    assert [e["meeting_id"] for e in events] == [str(fresh)]


@pytest.mark.asyncio
async def test_new_agenda_old_backlog_not_replayed(db):
    """A first snapshot older than the window (an agenda posted days before
    this shipped) does not alert on deploy."""
    run = uuid.uuid4().hex[:8]
    src = f"old{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_old_{run}")
        bill = await _seed_session_and_bill(conn, f"HBOL{run[:6]}")
        await _track_bill(conn, u, bill)
        _c0, other, _w0 = await _future_meeting(conn, 9, run + "w")
        await _snap(conn, other, [], src, _now() - datetime.timedelta(days=10))
        _cid, meeting, _when = await _future_meeting(conn, 5, run)
        await _snap(conn, meeting, [bill], src, _now() - datetime.timedelta(days=3))
    finally:
        await conn.close()

    await _emit(db)
    assert await _agenda_events(bill) == []


@pytest.mark.asyncio
async def test_old_pairs_announce_no_addition_and_no_unannounced_removal(db):
    """Past the window an upcoming meeting's newest pair is still read, but a
    bill added days ago is not announced now (on deploy, or to a watcher who
    starts watching later; the notifier would email it), and a removal is
    announced only for a bill this watcher was told was added."""
    run = uuid.uuid4().hex[:8]
    src = f"rp{run}"
    old = _now() - datetime.timedelta(days=4)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_rp_{run}")
        kept = await _seed_session_and_bill(conn, f"HBRK{run[:6]}")
        gone = await _seed_session_and_bill(conn, f"HBRG{run[:6]}")
        await _track_bill(conn, u, kept)
        await _track_bill(conn, u, gone)
        _cid, meeting, _when = await _future_meeting(conn, 5, run)
        await _snap(conn, meeting, [gone], src, old - datetime.timedelta(hours=1))
        await _snap(conn, meeting, [kept], src, old)
    finally:
        await conn.close()

    await _emit(db)
    assert await _agenda_events(kept) == []
    assert await _agenda_events(gone) == []


@pytest.mark.asyncio
async def test_new_agenda_past_meeting_no_alert(db):
    """A first snapshot of a meeting already held is history, not news."""
    run = uuid.uuid4().hex[:8]
    src = f"past{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_past_{run}")
        bill = await _seed_session_and_bill(conn, f"HBPA{run[:6]}")
        await _track_bill(conn, u, bill)
        await _warm(conn, src, run)
        _cid, meeting, _when = await _future_meeting(conn, -0.5, run)
        await _snap(conn, meeting, [bill], src, _now())
    finally:
        await conn.close()

    await _emit(db)
    assert await _agenda_events(bill) == []


@pytest.mark.asyncio
async def test_agenda_sources_disagreeing_do_not_duplicate(db):
    """The FTP pass and the agenda PDF pass snapshot the same meeting with
    different lists (the PDF list leaves out what FTP has). That disagreement
    is not a change: one `added` while any source lists the bill, `removed`
    once none does, and `added` again if it comes back."""
    run = uuid.uuid4().hex[:8]
    ftp, pdf = f"f{run}", f"h{run}"
    t = _now()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_src_{run}")
        bill = await _seed_session_and_bill(conn, f"HBSR{run[:6]}")
        await _track_bill(conn, u, bill)
        await _warm(conn, ftp, run + "a")
        await _warm(conn, pdf, run + "b")
        _cid, meeting, _when = await _future_meeting(conn, 5, run)
        await _snap(conn, meeting, [bill], ftp, t - datetime.timedelta(minutes=30))
    finally:
        await conn.close()
    await _emit(db)

    steps = [
        (pdf, [], t - datetime.timedelta(minutes=20)),  # PDF first seen, FTP wins
        (pdf, [bill], t - datetime.timedelta(minutes=10)),  # PDF lists it too
        (pdf, [], t),  # PDF drops it, FTP still lists it
    ]
    for source, bills, at in steps:
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await _snap(conn, meeting, bills, source, at)
        finally:
            await conn.close()
        await _emit(db)
    assert [e["change"] for e in await _agenda_events(bill)] == ["added"]

    for bills, sec in (([], 1), ([bill], 2)):
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await _snap(conn, meeting, bills, ftp, t + datetime.timedelta(seconds=sec))
        finally:
            await conn.close()
        await _emit(db)
    assert [e["change"] for e in await _agenda_events(bill)] == ["added", "removed", "added"]


@pytest.mark.asyncio
async def test_new_agenda_hearing_scheduled_only_inside_72h(db):
    """hearing_scheduled is unchanged: it fires for a new meeting only inside
    72 hours, now carrying the meeting id. agenda_changed is the "newly
    posted" signal either way."""
    from legtrack_platform.workers.alert_events import emit_alert_events

    run = uuid.uuid4().hex[:8]
    src = f"hs{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u = await _create_user(conn, f"user_hs_{run}")
        near_bill = await _seed_session_and_bill(conn, f"HBHN{run[:6]}")
        far_bill = await _seed_session_and_bill(conn, f"HBHF{run[:6]}")
        await _track_bill(conn, u, near_bill)
        await _track_bill(conn, u, far_bill)
        await _warm(conn, src, run)
        near_c, near, near_when = await _future_meeting(conn, 2, run + "n")
        far_c, far, far_when = await _future_meeting(conn, 5, run + "f")
        await _add_committee_agenda(conn, near_c, near_bill, near_when, item_order=1)
        await _add_committee_agenda(conn, far_c, far_bill, far_when, item_order=1)
        await _snap(conn, near, [near_bill], src, _now())
        await _snap(conn, far, [far_bill], src, _now())
    finally:
        await conn.close()

    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT bill_id, event_type, payload FROM alert_events "
            "WHERE user_id = $1 "
            "  AND event_type IN ('hearing_scheduled', 'agenda_changed') "
            "ORDER BY seq",
            u,
        )
    finally:
        await conn.close()
    got = {(r["bill_id"], r["event_type"]) for r in rows}
    assert got == {
        (near_bill, "hearing_scheduled"),
        (near_bill, "agenda_changed"),
        (far_bill, "agenda_changed"),
    }
    hearing = next(r for r in rows if r["event_type"] == "hearing_scheduled")
    hp = json.loads(hearing["payload"]) if isinstance(hearing["payload"], str) else hearing["payload"]
    assert hp["meeting_id"] == str(near)
    assert hp["bill_key"] == f"2025R:HBHN{run[:6]}"
    assert hp["committee_name"] == f"Senate Judiciary {run}n"
