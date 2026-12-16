"""Personal-scope StateGov Study progress API tests (Free/Pro/Enterprise)."""

from __future__ import annotations

import uuid

import asyncpg
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from legtrack_platform.auth import get_or_create_user
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from legtrack_platform.models import User
from tests.conftest import TEST_DB_DSN, TEST_DB_URL


async def _make_user(label: str) -> User:
    uid = uuid.uuid4()
    clerk_id = f"user_study_{label}_{uid.hex[:8]}"
    email = f"{label}-{uid.hex[:8]}@example.test"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO users (id, clerk_user_id, email, email_enabled, email_event_cadences) "
            "VALUES ($1, $2, $3, true, '{}'::jsonb)",
            uid,
            clerk_id,
            email,
        )
    finally:
        await conn.close()
    return User(id=uid, clerk_user_id=clerk_id, email=email)


async def _drop_user(uid: uuid.UUID) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM users WHERE id = $1", uid)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_study_state_roundtrip_and_isolation():
    engine = create_async_engine(TEST_DB_URL)
    session_factory = async_sessionmaker(engine, expire_on_commit=False, class_=AsyncSession)

    async def _test_session():
        async with session_factory() as s:
            yield s

    u1 = await _make_user("alice")
    u2 = await _make_user("bob")
    try:
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            app.dependency_overrides.clear()
            app.dependency_overrides[get_session] = _test_session

            # Unauthenticated request refused
            r0 = await client.get("/api/me/study-state")
            assert r0.status_code in (401, 403)

            # Empty initial state for u1
            app.dependency_overrides[get_or_create_user] = lambda: u1
            r1 = await client.get("/api/me/study-state")
            assert r1.status_code == 200
            assert r1.headers.get("cache-control") == "private, no-store"
            assert r1.json()["state"] is None

            # Upsert state for u1
            payload = {
                "version": 2,
                "xp": 130,
                "pinnedCommittees": ["senate-agriculture", "house-judiciary"],
                "members": {"house-32": {"box": 2, "hits": 2, "misses": 0, "reps": 2}},
            }
            r2 = await client.put("/api/me/study-state", json={"state": payload})
            assert r2.status_code == 200
            assert r2.json()["state"]["xp"] == 130
            assert r2.json()["updated_at"] is not None

            # u2 cannot see u1's study state
            app.dependency_overrides[get_or_create_user] = lambda: u2
            r3 = await client.get("/api/me/study-state")
            assert r3.status_code == 200
            assert r3.json()["state"] is None

            # u1 reads back saved state
            app.dependency_overrides[get_or_create_user] = lambda: u1
            r4 = await client.get("/api/me/study-state")
            assert r4.status_code == 200
            assert r4.json()["state"]["pinnedCommittees"] == ["senate-agriculture", "house-judiciary"]

            # Oversized payload rejected with 413
            huge = {"blob": "x" * 300_000}
            r5 = await client.put("/api/me/study-state", json={"state": huge})
            assert r5.status_code == 413

            # Delete clears state cleanly
            r6 = await client.delete("/api/me/study-state")
            assert r6.status_code == 200
            assert r6.json()["cleared"] is True
            r7 = await client.get("/api/me/study-state")
            assert r7.json()["state"] is None
    finally:
        app.dependency_overrides.clear()
        await _drop_user(u1.id)
        await _drop_user(u2.id)
        await engine.dispose()
