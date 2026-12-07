import datetime
import uuid
import asyncpg
import pytest

from legtrack_platform.workers.alert_events import emit_amendment_filed_events
from tests.conftest import TEST_DB_DSN


async def _seed_bill(bill_id: str, session_code: str = "2025R", disposition: str = "pending"):
    """Insert a bill row directly via asyncpg (loop-safe). Returns its UUID."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        # Ensure session exists
        session_row = await conn.fetchrow(
            "SELECT id FROM sessions WHERE code = $1", session_code
        )
        if session_row is None:
            sid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO sessions (id, code, year, session_type, name) "
                "VALUES ($1, $2, $3, $4, $5)",
                sid, session_code, int(session_code[:4]), "regular",
                f"Regular Session {session_code[:4]}",
            )
            session_id = sid
        else:
            session_id = session_row["id"]
        await conn.execute(
            "INSERT INTO bills (id, bill_id, chamber, bill_type, bill_number, "
            "title, session_id, status, disposition) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9) ON CONFLICT DO NOTHING",
            uuid.uuid4(), bill_id, "H", "HB",
            int(bill_id[2:]),  # strip "HB" prefix to get number
            f"Test {bill_id}", session_id, "Filed", disposition,
        )
        row = await conn.fetchrow(
            "SELECT b.id FROM bills b JOIN sessions s ON s.id = b.session_id "
            "WHERE b.bill_id = $1 AND s.code = $2",
            bill_id, session_code,
        )
        return row["id"]
    finally:
        await conn.close()


async def _get_tracked_tag(user_id, bill_number: str) -> str | None:
    """Look up tag for a tracked bill."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT tb.tag FROM tracked_bills tb "
            "JOIN bills b ON b.id = tb.bill_id "
            "WHERE tb.user_id = $1 AND b.bill_id = $2",
            user_id, bill_number,
        )
        return row["tag"] if row else None
    finally:
        await conn.close()


async def _untrack_bill(user_id, bill_number: str):
    """Delete any existing tracked_bills row so each test starts clean."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "DELETE FROM tracked_bills tb "
            "USING bills b "
            "WHERE tb.bill_id = b.id AND tb.user_id = $1 AND b.bill_id = $2",
            user_id, bill_number,
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_track_bill_default_tag_is_monitor(endpoint_client, test_user):
    await _seed_bill("HB1001")
    await _untrack_bill(test_user.id, "HB1001")
    r = endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB1001"})
    assert r.status_code == 201
    body = r.json()
    assert body["tag"] == "monitor"
    assert await _get_tracked_tag(test_user.id, "HB1001") == "monitor"


@pytest.mark.asyncio
async def test_track_bill_explicit_tag(endpoint_client, test_user):
    await _seed_bill("HB1002")
    await _untrack_bill(test_user.id, "HB1002")
    r = endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB1002", "tag": "for"})
    assert r.status_code == 201
    body = r.json()
    assert body["tag"] == "for"
    assert await _get_tracked_tag(test_user.id, "HB1002") == "for"


@pytest.mark.asyncio
async def test_track_bill_invalid_tag_422(endpoint_client, test_user):
    await _seed_bill("HB1003")
    r = endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB1003", "tag": "bogus"})
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_list_tracked_bills_includes_tag(endpoint_client, test_user):
    await _seed_bill("HB1004")
    await _untrack_bill(test_user.id, "HB1004")
    endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB1004", "tag": "against"})
    r = endpoint_client.get("/api/me/tracked-bills")
    assert r.status_code == 200
    items = r.json()
    found = next((i for i in items if i["bill_id"] == "HB1004"), None)
    assert found is not None
    assert found["tag"] == "against"


@pytest.mark.asyncio
async def test_patch_retag(endpoint_client, test_user):
    await _seed_bill("HB2001")
    await _untrack_bill(test_user.id, "HB2001")
    endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB2001", "tag": "monitor"})
    r = endpoint_client.patch("/api/me/tracked-bills/HB2001", json={"tag": "against"})
    assert r.status_code == 200
    body = r.json()
    assert body["tag"] == "against"
    assert await _get_tracked_tag(test_user.id, "HB2001") == "against"


@pytest.mark.asyncio
async def test_patch_unknown_bill_404(endpoint_client, test_user):
    # Don't seed; bill doesn't exist
    r = endpoint_client.patch("/api/me/tracked-bills/HB9999", json={"tag": "for"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_patch_untracked_bill_404(endpoint_client, test_user):
    # Bill exists but not tracked by this user
    await _seed_bill("HB2002")
    await _untrack_bill(test_user.id, "HB2002")
    r = endpoint_client.patch("/api/me/tracked-bills/HB2002", json={"tag": "for"})
    assert r.status_code == 404


@pytest.mark.asyncio
async def test_patch_invalid_tag_422(endpoint_client, test_user):
    await _seed_bill("HB2003")
    await _untrack_bill(test_user.id, "HB2003")
    endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB2003"})
    r = endpoint_client.patch("/api/me/tracked-bills/HB2003", json={"tag": "bogus"})
    assert r.status_code == 422


# Closes A4 coverage gap — re-POST with different tag is a no-op (on_conflict_do_nothing)
@pytest.mark.asyncio
async def test_repost_with_different_tag_preserves_stored_tag(endpoint_client, test_user):
    await _seed_bill("HB2004")
    await _untrack_bill(test_user.id, "HB2004")
    endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB2004", "tag": "monitor"})
    r = endpoint_client.post("/api/me/tracked-bills", json={"bill_id": "HB2004", "tag": "for"})
    assert r.status_code == 201
    # The on_conflict_do_nothing means the existing tag (monitor) is preserved.
    assert r.json()["tag"] == "monitor"
    assert await _get_tracked_tag(test_user.id, "HB2004") == "monitor"


# Regression (2026-06-12): tracking a long-dead bill emailed a year-old
# amendment as if it were news ("amendment_filed" on a Sine-Die'd HB1030).
# First-track must baseline-suppress the bill's *existing* amendments so the
# emitter replays nothing — only forward changes alert.
async def _add_amendment(bill_uuid, amendment_number="1", filed_date="2025-03-01"):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, amendment_number, filed_date, status) "
            "VALUES ($1, $2, $3, $4, 'filed') ON CONFLICT DO NOTHING",
            uuid.uuid4(), bill_uuid, amendment_number,
            datetime.date.fromisoformat(filed_date),
        )
    finally:
        await conn.close()


async def _amendment_alerts(user_id, bill_uuid):
    """All amendment_filed alert rows for this user/bill, with dispatch + baseline flags."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(
            "SELECT dispatched_at, payload->>'baseline' AS baseline "
            "FROM alert_events "
            "WHERE user_id=$1 AND bill_id=$2 AND event_type='amendment_filed'",
            user_id, bill_uuid,
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_track_baselines_existing_amendments_no_replay(endpoint_client, test_user, db):
    # Run-unique measure — the persistent test DB would otherwise collide on
    # uq_amendments_natural when the suite re-runs.
    run = uuid.uuid4().hex[:8]
    measure = f"HB{3300 + int(run, 16) % 600}"
    bill_uuid = await _seed_bill(measure, disposition="died_at_sine_die")
    await _untrack_bill(test_user.id, measure)
    await _add_amendment(bill_uuid, "1", "2025-03-01")

    r = endpoint_client.post("/api/me/tracked-bills", json={"bill_id": measure})
    assert r.status_code == 201

    # The existing amendment is baselined: one row, pre-dispatched, baseline=true.
    rows = await _amendment_alerts(test_user.id, bill_uuid)
    assert len(rows) == 1
    assert rows[0]["dispatched_at"] is not None
    assert rows[0]["baseline"] == "true"

    # The emitter now finds that baseline and stays quiet — no fresh,
    # email-eligible amendment_filed row replays the year-old amendment.
    # (Assert scoped to THIS user/bill: the emitter is global and may emit
    # legitimate strays seeded by other tests in the shared DB.)
    await emit_amendment_filed_events(db)
    await db.commit()
    rows = await _amendment_alerts(test_user.id, bill_uuid)
    assert len(rows) == 1  # still just the suppressed baseline
    assert all(row["dispatched_at"] is not None for row in rows)
