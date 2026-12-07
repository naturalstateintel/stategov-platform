"""Tests for GET /me/diff-events.

Seeding is done with a direct asyncpg connection (separate from the TestClient's
own loop) so we don't cross event-loop boundaries when the TestClient calls the
endpoint.  The TestClient gets its own fresh DB connection per request via the
shared ``endpoint_client`` fixture in conftest.py.

Tests clean up alert_events for the test user before running so DB state from
prior runs doesn't interfere.
"""
from __future__ import annotations

import os
import uuid

import asyncpg
import pytest

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
)

# DSN for raw asyncpg (no SQLAlchemy driver prefix)
_PG_DSN = TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://")


# ---------------------------------------------------------------------------
# Seed helpers — raw asyncpg, loop-agnostic
# ---------------------------------------------------------------------------


async def _pg() -> asyncpg.Connection:
    return await asyncpg.connect(_PG_DSN)


@pytest.fixture
async def diff_session():
    """Use a private non-ArkLeg session to exercise events without an official link."""
    sid = uuid.uuid4()
    conn = await _pg()
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES ($1, $2, 2025, 'regular', 'Diff events test')",
            sid, f"TEST{sid.hex[:12]}",
        )
        yield sid
    finally:
        try:
            await conn.execute("DELETE FROM sessions WHERE id = $1", sid)
        finally:
            await conn.close()


async def _clear_user_events(user_id: uuid.UUID) -> None:
    """Delete all alert_events for user so tests start from a clean slate."""
    conn = await _pg()
    try:
        await conn.execute(
            "DELETE FROM alert_events WHERE user_id = $1", user_id
        )
    finally:
        await conn.close()


async def _seed(
    session_id: uuid.UUID,
    user_id: uuid.UUID,
    event_type: str = "action_added",
    seq_hint: int | None = None,
    payload: str = "{}",
    dispatched_at_now: bool = False,
) -> uuid.UUID:
    conn = await _pg()
    try:
        bill_number_str = f"HB{seq_hint or 9999}"
        bill_number_int = seq_hint or 9999
        # Upsert bill — re-fetch id on conflict
        await conn.execute(
            """
            INSERT INTO bills
                (id, session_id, bill_id, chamber, bill_type, bill_number,
                 title, disposition)
            VALUES
                ($1, $2, $3, 'H', 'HB', $4, 'Test bill', 'pending')
            ON CONFLICT (session_id, bill_id) DO NOTHING
            """,
            uuid.uuid4(),
            session_id,
            bill_number_str,
            bill_number_int,
        )
        row = await conn.fetchrow(
            "SELECT id FROM bills WHERE session_id = $1 AND bill_id = $2",
            session_id,
            bill_number_str,
        )
        bill_id: uuid.UUID = row["id"]

        if dispatched_at_now:
            await conn.execute(
                """
                INSERT INTO alert_events
                    (id, user_id, bill_id, event_type, payload, dispatched_at)
                VALUES ($1, $2, $3, $4, $5::jsonb, now())
                """,
                uuid.uuid4(),
                user_id,
                bill_id,
                event_type,
                payload,
            )
        else:
            await conn.execute(
                """
                INSERT INTO alert_events
                    (id, user_id, bill_id, event_type, payload)
                VALUES ($1, $2, $3, $4, $5::jsonb)
                """,
                uuid.uuid4(),
                user_id,
                bill_id,
                event_type,
                payload,
            )
        return bill_id
    finally:
        await conn.close()


async def _seed_other_user_event(session_id: uuid.UUID, event_type: str) -> None:
    conn = await _pg()
    try:
        other_id = uuid.uuid4()
        await conn.execute(
            """
            INSERT INTO users (id, clerk_user_id)
            VALUES ($1, 'other_test_user_diff_events')
            ON CONFLICT (clerk_user_id) DO NOTHING
            """,
            other_id,
        )
        row = await conn.fetchrow(
            "SELECT id FROM users WHERE clerk_user_id = 'other_test_user_diff_events'"
        )
        actual_id: uuid.UUID = row["id"]
        await conn.execute(
            """
            INSERT INTO bills
                (id, session_id, bill_id, chamber, bill_type, bill_number,
                 title, disposition)
            VALUES
                ($1, $2, 'HB7777', 'H', 'HB', 7777, 'Other user bill', 'pending')
            ON CONFLICT (session_id, bill_id) DO NOTHING
            """,
            uuid.uuid4(),
            session_id,
        )
        row2 = await conn.fetchrow(
            "SELECT id FROM bills WHERE session_id = $1 AND bill_id = 'HB7777'",
            session_id,
        )
        real_bill_id: uuid.UUID = row2["id"]
        # Delete prior events for other user to keep test idempotent
        await conn.execute(
            "DELETE FROM alert_events WHERE user_id = $1", actual_id
        )
        await conn.execute(
            """
            INSERT INTO alert_events (id, user_id, bill_id, event_type, payload)
            VALUES ($1, $2, $3, $4, '{}'::jsonb)
            """,
            uuid.uuid4(),
            actual_id,
            real_bill_id,
            event_type,
        )
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_empty_returns_empty_events(endpoint_client, test_user):
    await _clear_user_events(test_user.id)
    r = endpoint_client.get("/api/me/diff-events")
    assert r.status_code == 200
    body = r.json()
    assert body["events"] == []
    assert body["has_more"] is False


@pytest.mark.asyncio
async def test_returns_event_with_embedded_bill_summary(endpoint_client, test_user, diff_session):
    await _clear_user_events(test_user.id)
    await _seed(diff_session, test_user.id, event_type="action_added")
    r = endpoint_client.get("/api/me/diff-events")
    assert r.status_code == 200
    body = r.json()
    assert len(body["events"]) == 1
    ev = body["events"][0]
    assert ev["event_type"] == "action_added"
    assert ev["bill"]["bill_id"].startswith("HB")
    assert "title" in ev["bill"]
    assert "tag" in ev["bill"]
    assert ev["source_links"] == {
        "arkleg_bill_url": None,
        "platform_bill_api": f"/api/bills/{ev['bill']['bill_id']}",
    }


@pytest.mark.asyncio
async def test_cursor_advances(endpoint_client, test_user, diff_session):
    await _clear_user_events(test_user.id)
    await _seed(diff_session, test_user.id, seq_hint=1)
    r1 = endpoint_client.get("/api/me/diff-events?limit=1")
    assert r1.status_code == 200
    body1 = r1.json()
    cursor1 = body1["next_cursor"]
    await _seed(diff_session, test_user.id, seq_hint=2)
    r2 = endpoint_client.get(f"/api/me/diff-events?cursor={cursor1}")
    body2 = r2.json()
    assert len(body2["events"]) == 1
    assert body2["events"][0]["bill"]["bill_id"] == "HB2"


@pytest.mark.asyncio
async def test_baseline_hidden_by_default(endpoint_client, test_user, diff_session):
    await _clear_user_events(test_user.id)
    await _seed(
        diff_session, test_user.id,
        event_type="status_changed",
        seq_hint=8888,
        payload='{"baseline":true}',
        dispatched_at_now=True,
    )
    r = endpoint_client.get("/api/me/diff-events")
    assert r.json()["events"] == []
    r2 = endpoint_client.get("/api/me/diff-events?include_baseline=true")
    assert len(r2.json()["events"]) == 1


@pytest.mark.asyncio
async def test_types_filter(endpoint_client, test_user, diff_session):
    await _clear_user_events(test_user.id)
    await _seed(diff_session, test_user.id, "action_added", seq_hint=10)
    await _seed(diff_session, test_user.id, "status_changed", seq_hint=11)
    r = endpoint_client.get("/api/me/diff-events?types=status_changed")
    body = r.json()
    assert len(body["events"]) == 1
    assert body["events"][0]["event_type"] == "status_changed"


@pytest.mark.asyncio
async def test_other_user_events_not_returned(endpoint_client, test_user, diff_session):
    await _clear_user_events(test_user.id)
    await _seed_other_user_event(diff_session, "action_added")
    r = endpoint_client.get("/api/me/diff-events")
    body = r.json()
    assert body["events"] == []


def test_invalid_cursor_returns_400(endpoint_client):
    r = endpoint_client.get("/api/me/diff-events?cursor=garbage")
    assert r.status_code == 400


def test_limit_clamped(endpoint_client):
    # FastAPI + Pydantic v2 with Query(le=500) returns 422 for out-of-range values
    r = endpoint_client.get("/api/me/diff-events?limit=9999")
    assert r.status_code == 422


@pytest.mark.asyncio
async def test_bill_id_filter(endpoint_client, test_user, diff_session):
    """?bill_id= returns only events for that bill; case-insensitive."""
    await _clear_user_events(test_user.id)
    # Seed two different bills (seq_hint drives the bill number)
    await _seed(diff_session, test_user.id, event_type="action_added", seq_hint=101)
    await _seed(diff_session, test_user.id, event_type="status_changed", seq_hint=202)

    # Filter to HB101 — expect exactly one event
    r = endpoint_client.get("/api/me/diff-events?bill_id=HB101")
    assert r.status_code == 200
    body = r.json()
    assert len(body["events"]) == 1
    assert body["events"][0]["bill"]["bill_id"] == "HB101"
    assert body["events"][0]["event_type"] == "action_added"

    # Case-insensitive: lowercase should match the same bill
    r2 = endpoint_client.get("/api/me/diff-events?bill_id=hb101")
    assert r2.status_code == 200
    body2 = r2.json()
    assert len(body2["events"]) == 1
    assert body2["events"][0]["bill"]["bill_id"] == "HB101"

    # Filter to the other bill — expect the other event
    r3 = endpoint_client.get("/api/me/diff-events?bill_id=HB202")
    assert r3.status_code == 200
    body3 = r3.json()
    assert len(body3["events"]) == 1
    assert body3["events"][0]["bill"]["bill_id"] == "HB202"
    assert body3["events"][0]["event_type"] == "status_changed"
