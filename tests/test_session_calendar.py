"""/api/sessions/calendar: which sessions are meeting today.

Each test seeds its own jurisdiction code, so rows from other tests in the
shared test DB never count.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from tests.conftest import TEST_DB_DSN


async def _session(conn, juris: str, code: str, start: date | None = None, end: date | None = None):
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name, start_date, end_date) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        sid, juris, code, 2027, "regular", f"{code} test", start, end,
    )
    return sid


async def _actions(conn, session_id, n: int, description: str, days_ago: int) -> None:
    bill = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        bill, session_id, f"HB{uuid.uuid4().hex[:5]}", "H", "HB", 1, "calendar test bill",
    )
    when = datetime.now(UTC) - timedelta(days=days_ago)
    for i in range(n):
        await conn.execute(
            "INSERT INTO bill_actions (id, bill_id, action_date, action_description, sequence) "
            "VALUES ($1,$2,$3,$4,$5)",
            uuid.uuid4(), bill, when, description, i,
        )


def _juris() -> str:
    return "Q" + uuid.uuid4().hex[:3].upper()


@pytest.mark.asyncio
async def test_recent_floor_actions_mean_meeting(endpoint_client) -> None:
    juris = _juris()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn, juris, "2027R")
        await _actions(conn, sid, 6, "Read the first time, rules suspended", days_ago=1)
    finally:
        await conn.close()
    body = endpoint_client.get(f"/api/sessions/calendar?jurisdiction={juris}").json()
    assert body["in_session"] is True
    assert body["meeting"] == ["2027R"]


@pytest.mark.asyncio
async def test_prefiling_and_old_actions_do_not_count(endpoint_client) -> None:
    juris = _juris()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn, juris, "2027R")
        await _actions(conn, sid, 10, "Filed", days_ago=1)
        await _actions(conn, sid, 10, "Referred To Education", days_ago=1)
        await _actions(conn, sid, 10, "DELIVERED TO GOVERNOR.", days_ago=30)
    finally:
        await conn.close()
    body = endpoint_client.get(f"/api/sessions/calendar?jurisdiction={juris}").json()
    assert body["in_session"] is False
    assert body["meeting"] == []


@pytest.mark.asyncio
async def test_dates_win_when_set(endpoint_client) -> None:
    juris = _juris()
    today = datetime.now(UTC).date()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _session(conn, juris, "2027R", start=today - timedelta(days=3))
        await _session(conn, juris, "2026F", start=today - timedelta(days=200))
        await _session(conn, juris, "2025R", start=today - timedelta(days=60), end=today - timedelta(days=1))
    finally:
        await conn.close()
    body = endpoint_client.get(f"/api/sessions/calendar?jurisdiction={juris}").json()
    assert body["meeting"] == ["2027R"]
