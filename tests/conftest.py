"""Async DB + FastAPI TestClient fixtures.

Uses TEST_DATABASE_URL (defaults to the docker-compose.test.yml Postgres on
port 5433) and runs `alembic upgrade head` once per session. Each test gets a
session that's rolled back after the test so state doesn't bleed between tests.

The Clerk JWT dep is overridden with a stub that resolves to a deterministic
test user so endpoint tests don't need real JWT minting.
"""

from __future__ import annotations

import datetime
import os
from collections.abc import AsyncIterator
from pathlib import Path

import asyncpg
import pytest
import pytest_asyncio
from alembic.config import Config
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from alembic import command
from legtrack_platform.auth import get_or_create_user
from legtrack_platform import rate_limits
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from legtrack_platform.models import User

TEST_DB_URL = os.environ.get(
    "TEST_DATABASE_URL",
    "postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_test",
)
# The same database as a plain libpq DSN, for tests that seed it with raw
# asyncpg. Derived from TEST_DB_URL so pointing TEST_DATABASE_URL at another
# Postgres moves the whole suite, not just the SQLAlchemy half of it.
TEST_DB_DSN = os.environ.get(
    "TEST_DATABASE_DSN", TEST_DB_URL.replace("postgresql+asyncpg://", "postgresql://", 1)
)

# The notifier refuses to send at all without a link-signing key, because an
# email whose unsubscribe link cannot be verified is a CAN-SPAM violation. Set
# a fixed one for the suite so tests exercise the real signing path rather than
# a stub, and so a token minted in one test verifies in another.
#
# Set at import time, before any fixture runs, so the settings cache the
# `_migrations` fixture clears below is rebuilt with it present. Not a real
# secret and never used outside the test database.
os.environ.setdefault("EMAIL_LINK_SECRET", "test-email-link-secret-do-not-ship")
# SMS_SEND_TO fails closed. The suite texts through fake senders, so it allows
# every number; test_sms_launch_gate.py covers the real settings.
os.environ.setdefault("SMS_SEND_TO", "*")


@pytest.fixture(autouse=True)
def _reset_in_process_rate_limits():
    rate_limits.reset()
    yield
    rate_limits.reset()


@pytest.fixture(autouse=True)
def _personal_plan(monkeypatch: pytest.MonkeyPatch):
    """Personal accounts in the suite are on the top plan unless a test says otherwise.

    With no entitlements provider configured, a personal account resolves to
    the Free plan, which has no email or text alerts. Most tests predate plan
    tiers and exercise alert delivery for an account that pays, so the suite
    defaults personal accounts to all_access. Tests of the Free tier set
    `entitlements.SOLO_PLAN` back to "free" (see tests/test_tier_entitlements.py).
    The lookup cache is cleared on both sides so no answer leaks between tests.
    """
    from legtrack_platform import entitlements

    monkeypatch.setattr(entitlements, "SOLO_PLAN", "all_access")
    entitlements.clear_entitlements_cache()
    yield
    entitlements.clear_entitlements_cache()


@pytest.fixture(autouse=True)
def _no_sms_org_hold(monkeypatch: pytest.MonkeyPatch):
    """Organizations are held from texts by default (sms_org_hold.py). The suite's
    texting tests predate the hold, so it is lifted here; tests/test_sms_org_hold.py
    puts the default back."""
    from legtrack_platform.config import get_settings as _get_settings

    monkeypatch.setattr(_get_settings(), "sms_org_hold_lifted", "*")


@pytest.fixture(scope="session", autouse=True)
def _migrations() -> None:
    """Run alembic upgrade head once per test session.

    The alembic env.py in this project calls get_settings().database_url
    (which has an lru_cache) and then overrides the alembic config URL from
    it. We have to bust the cache and patch the env var so env.py picks up
    the test DB URL, then restore afterwards.

    The env.py uses async_engine_from_config (asyncpg) natively, so we pass
    the asyncpg URL directly — no sync-driver swap needed.
    """
    from legtrack_platform.config import get_settings as _get_settings

    # Bust settings cache + set env var so env.py's get_settings() call
    # resolves to the test DB.
    _get_settings.cache_clear()
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DB_URL
    try:
        _api_root = Path(__file__).resolve().parent.parent
        cfg = Config(str(_api_root / "alembic.ini"))
        cfg.set_main_option("script_location", str(_api_root / "alembic"))
        cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
        command.upgrade(cfg, "head")
        # Legacy cadence tests deliberately create events several days ago.
        # Production migration fences delivery at deployment time instead.
        import asyncio

        import asyncpg

        async def allow_test_history():
            conn = await asyncpg.connect(TEST_DB_DSN)
            try:
                await conn.execute(
                    "UPDATE alert_email_policy SET started_at = '2000-01-01' WHERE id = 1"
                )
            finally:
                await conn.close()

        asyncio.run(allow_test_history())
    finally:
        # Restore original env + clear cache so later code sees real settings.
        _get_settings.cache_clear()
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


def purge_embedding_model(model: str) -> None:
    """Delete every embedding written under ``model``, then rebuild the indexes.

    Semantic-search tests embed under a throwaway per-test model name, and the
    pending/push tests write one vector per pending bill, often the same
    vector for hundreds of rows. Left in place, those rows piled up in the
    shared suite DB run after run. Deleting them is not enough on its own:
    dead HNSW entries still sit in the graph until vacuum, often at distance 0
    from the next test's query, and a filtered scan stops after
    hnsw.max_scan_tuples (20,000) entries with an empty page. Rebuilding from
    the few rows that remain is cheap and leaves the next test a clean index.
    Fixtures that mint a model name call this on teardown.
    """
    import asyncio

    import asyncpg

    async def purge() -> None:
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute("DELETE FROM bill_embeddings WHERE model = $1", model)
            await conn.execute("DELETE FROM search_embeddings WHERE model = $1", model)
            await conn.execute("REINDEX TABLE bill_embeddings")
            await conn.execute("REINDEX TABLE search_embeddings")
        finally:
            await conn.close()

    asyncio.run(purge())


@pytest.fixture(autouse=True)
def _app_roles_on_test_db(monkeypatch: pytest.MonkeyPatch):
    """org_roles reads org_member_roles on its own session; point it at the
    suite database, on a fresh engine per read so any event loop can call it.
    The short role cache is cleared on both sides so no answer leaks."""
    from legtrack_platform import org_roles

    async def lookup(org_id: str, user_id: str) -> str | None:
        engine = create_async_engine(TEST_DB_URL, future=True)
        try:
            async with async_sessionmaker(engine)() as s:
                return await org_roles.read_app_role(s, org_id, user_id)
        finally:
            await engine.dispose()

    monkeypatch.setattr(org_roles, "app_role_lookup", lookup)
    org_roles._APP_ROLE_CACHE.clear()
    org_roles._MARKER_CACHE.clear()
    yield
    org_roles._APP_ROLE_CACHE.clear()
    org_roles._MARKER_CACHE.clear()


# The real marker check, for tests of its fail-closed answers (the fixture
# below wraps it for the rest of the suite).
from legtrack_platform import org_roles as _org_roles  # noqa: E402

REAL_CLERK_VIEWER_MARKER = _org_roles.clerk_viewer_marker


@pytest.fixture(autouse=True)
def _no_clerk_reads_editors_as_editors(monkeypatch: pytest.MonkeyPatch):
    """Production reads a member with no org_member_roles row as viewer when
    Clerk cannot be asked (org_roles.clerk_viewer_marker fails closed). Most of
    the suite runs with no Clerk key and signs editors in with an org:member
    token, so with no key configured the marker answers "not a viewer" here.
    With a key set (the fake Clerk in test_org_members_admin), the real check
    runs, fail-closed answers included."""
    from legtrack_platform.config import get_settings as _get_settings

    async def marker(org_id: str, user_id: str) -> bool | None:
        if not _get_settings().clerk_secret_key:
            return False
        return await REAL_CLERK_VIEWER_MARKER(org_id, user_id)

    monkeypatch.setattr(_org_roles, "clerk_viewer_marker", marker)
    yield


@pytest.fixture(autouse=True)
def _meeting_alert_floor_off(monkeypatch) -> None:
    """Seeded meetings use fixed past dates, which the ingest-resume floor in
    alert_events would hide. Tests of the floor set it back themselves."""
    from legtrack_platform.workers import alert_events

    monkeypatch.setattr(alert_events, "_MEETING_ALERT_FLOOR", datetime.date(2000, 1, 1))


@pytest_asyncio.fixture
async def router_window() -> AsyncIterator[None]:
    """An open alert router window that covers every event, removed afterwards.

    The notification router routes an event (other than the policy-routed
    types) only inside a window, and the legacy notifier only outside one
    (workers/alert_router_cutover.py). Tests of the full router ask for this;
    tests of the legacy notifier must not, and the windows are cleared after
    each use so they never see one.
    """

    async def _run(sql: str) -> None:
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(sql)
        finally:
            await conn.close()

    await _run("DELETE FROM alert_router_windows")
    await _run("INSERT INTO alert_router_windows (started_at) VALUES ('2000-01-01+00')")
    try:
        yield
    finally:
        await _run("DELETE FROM alert_router_windows")


@pytest_asyncio.fixture
async def db() -> AsyncIterator[AsyncSession]:
    """Per-test async session.

    Cleanup is delegated to the SQLAlchemy session context manager — no
    explicit rollback is issued here. Note: the ``test_user`` fixture commits
    its upsert, so tests using that fixture should not assume per-test
    transactional isolation; the test DB is wiped by running migrations fresh
    instead.
    """
    engine = create_async_engine(TEST_DB_URL, future=True)
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    async with session_factory() as session:
        yield session
    await engine.dispose()


@pytest_asyncio.fixture
async def test_user(db: AsyncSession) -> User:
    """A deterministic test user — upserted so the fixture is idempotent across runs."""
    from sqlalchemy import select
    from sqlalchemy.dialects.postgresql import insert as pg_insert

    stmt = (
        pg_insert(User)
        .values(clerk_user_id="user_test_123", email="test@example.com")
        .on_conflict_do_nothing(index_elements=["clerk_user_id"])
    )
    await db.execute(stmt)
    await db.commit()

    result = await db.execute(select(User).where(User.clerk_user_id == "user_test_123"))
    return result.scalar_one()


@pytest.fixture
def client(test_user: User, db: AsyncSession):
    """FastAPI TestClient with Clerk auth + DB session deps overridden."""

    async def _override_user() -> User:
        return test_user

    async def _override_session() -> AsyncIterator[AsyncSession]:
        yield db

    app.dependency_overrides[get_or_create_user] = _override_user
    app.dependency_overrides[get_session] = _override_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_or_create_user, None)
        app.dependency_overrides.pop(get_session, None)


@pytest.fixture
def endpoint_client(test_user: User):
    """TestClient whose ``get_session`` dep creates a fresh engine + session
    per request.

    Use this for endpoint integration tests instead of ``client`` when the
    test also seeds rows via async SQL outside the request (e.g. raw asyncpg
    helpers).  The shared ``db`` session (and any async fixture engine) causes
    cross-event-loop conflicts because TestClient runs inside its own anyio
    portal; by creating a new engine inside the request-scoped async generator
    we stay loop-agnostic.
    """

    async def _override_session():
        engine = create_async_engine(TEST_DB_URL, future=True)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session_factory() as s:
                yield s
        finally:
            await engine.dispose()

    async def _override_user() -> User:
        return test_user

    app.dependency_overrides[get_or_create_user] = _override_user
    app.dependency_overrides[get_session] = _override_session
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_or_create_user, None)
        app.dependency_overrides.pop(get_session, None)
