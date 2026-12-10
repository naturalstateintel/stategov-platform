"""GET/PATCH /api/me/preferences — the self-serve cadence + type controls.

The endpoint is the only way an app user narrows their mail, so what matters
here is that a PARTIAL patch can't clobber the fields it didn't mention, and
that bad input is rejected before it reaches the notifier (a persisted typo in
the allowlist would silently kill someone's email).

Cadence is stored and echoed but inert: delivery timing does not change until
Story 3.3 lands the digest drain.
"""

from typing import Annotated

import pytest
from fastapi import Depends
from fastapi.testclient import TestClient
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from legtrack_platform.alert_policy import POLICY_ROUTED_EVENT_TYPES
from legtrack_platform.auth import get_or_create_user
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from legtrack_platform.models import User
from legtrack_platform.workers.notifier import SUBSCRIBABLE_EVENT_TYPES

from .conftest import TEST_DB_URL

# What the legacy (cadence, event types) pair means by "every type": every
# subscribable type except the policy-routed ones (a bill added to a watch
# list, every new bill filed). Those are set on the alert-policy screen, and
# the old NULL must never switch on every bill filed.
LEGACY_PAIR_TYPES = tuple(
    t for t in SUBSCRIBABLE_EVENT_TYPES if t not in POLICY_ROUTED_EVENT_TYPES
)


@pytest.fixture
def client(test_user):
    """A TestClient whose CurrentUser is loaded from the SAME request-scoped
    session the endpoint commits on.

    The shared ``client`` fixture hands back a User bound to the pytest-asyncio
    loop's session; these endpoints WRITE to that object, which blows up
    cross-loop inside TestClient's portal. FastAPI caches a dependency per
    request, so declaring the user dep on the session dep gives both the one
    session.
    """

    async def _session_dep():
        engine = create_async_engine(TEST_DB_URL, future=True)
        session_factory = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with session_factory() as s:
                yield s
        finally:
            await engine.dispose()

    # Annotated[..., Depends(get_session)] — get_session, NOT _session_dep:
    # FastAPI's per-request dependency cache is keyed on the ORIGINAL callable,
    # so asking for get_session is what lands on the same overridden session
    # the endpoint itself got.
    async def _user_dep(s: Annotated[AsyncSession, Depends(get_session)]) -> User:
        return (
            await s.execute(
                select(User).where(User.clerk_user_id == test_user.clerk_user_id)
            )
        ).scalar_one()

    app.dependency_overrides[get_session] = _session_dep
    app.dependency_overrides[get_or_create_user] = _user_dep
    try:
        yield TestClient(app)
    finally:
        app.dependency_overrides.pop(get_session, None)
        app.dependency_overrides.pop(get_or_create_user, None)


@pytest.fixture(autouse=True)
def _reset_prefs(client):
    """The test user is shared across the suite, so reset to defaults on the
    way in AND the way out — every assertion below is about deltas."""
    # Assert the reset itself lands: this DB is shared, not per-test isolated,
    # so a silently-4xx-ing reset would leak state into every later test.
    assert client.patch(
        "/api/me/preferences",
        json={
            "email_enabled": False,
            "email_event_cadences": {
                **{t: "immediate" for t in LEGACY_PAIR_TYPES},
                **{t: "off" for t in POLICY_ROUTED_EVENT_TYPES},
            },
        },
    ).status_code == 200
    yield
    # Assert the reset itself lands: this DB is shared, not per-test isolated,
    # so a silently-4xx-ing reset would leak state into every later test.
    assert client.patch(
        "/api/me/preferences",
        json={
            "email_enabled": False,
            "email_event_cadences": {
                **{t: "immediate" for t in LEGACY_PAIR_TYPES},
                **{t: "off" for t in POLICY_ROUTED_EVENT_TYPES},
            },
        },
    ).status_code == 200


def test_defaults_are_todays_behavior(client):
    r = client.get("/api/me/preferences")
    assert r.status_code == 200
    body = r.json()
    # Every type, immediately — the same mail the old
    # (email_cadence='immediate', email_event_types=NULL) pair produced. It is
    # now spelled out rather than implied by a NULL.
    assert body["email_event_cadences"] == {
        t: "immediate" for t in LEGACY_PAIR_TYPES
    }
    # The derived legacy projection of that same state.
    assert body["email_cadence"] == "immediate"
    assert body["email_event_types"] == sorted(LEGACY_PAIR_TYPES)


def test_partial_patch_leaves_other_fields_alone(client):
    client.patch(
        "/api/me/preferences",
        json={"email_cadence": "weekly", "email_event_types": ["status_changed"]},
    )
    r = client.patch("/api/me/preferences", json={"email_enabled": True})
    assert r.status_code == 200
    body = r.json()
    assert body["email_enabled"] is True
    assert body["email_cadence"] == "weekly"
    # important_action rides along with status_changed on the legacy path.
    assert body["email_event_types"] == ["important_action", "status_changed"]


def test_cadence_round_trips(client):
    for cadence in ("daily", "weekly", "immediate"):
        assert (
            client.patch(
                "/api/me/preferences", json={"email_cadence": cadence}
            ).json()["email_cadence"]
            == cadence
        )
        assert client.get("/api/me/preferences").json()["email_cadence"] == cadence


def test_invalid_cadence_is_422_and_persists_nothing(client):
    r = client.patch("/api/me/preferences", json={"email_cadence": "hourly"})
    assert r.status_code == 422
    assert client.get("/api/me/preferences").json()["email_cadence"] == "immediate"


def test_unknown_event_type_is_400_naming_the_value(client):
    r = client.patch(
        "/api/me/preferences",
        json={"email_event_types": ["status_changed", "not_a_type"]},
    )
    assert r.status_code == 400
    assert "not_a_type" in r.json()["detail"]
    # Nothing partially applied — still the all-on default.
    assert client.get("/api/me/preferences").json()["email_event_types"] == sorted(LEGACY_PAIR_TYPES)


def test_firehose_types_are_not_subscribable(client):
    """action_added / version_added are clerk noise — permanently off-menu, so
    the API must refuse them like any other unknown value."""
    for noisy in ("action_added", "version_added"):
        assert noisy not in SUBSCRIBABLE_EVENT_TYPES
        r = client.patch("/api/me/preferences", json={"email_event_types": [noisy]})
        assert r.status_code == 400


def test_event_types_round_trip_and_empty_list_is_all_off(client):
    r = client.patch(
        "/api/me/preferences",
        json={"email_event_types": ["hearing_scheduled", "status_changed"]},
    )
    assert r.json()["email_event_types"] == [
        "hearing_scheduled",
        "important_action",
        "status_changed",
    ]

    # [] is a real value (nothing emails), NOT the same as null.
    assert client.patch(
        "/api/me/preferences", json={"email_event_types": []}
    ).json()["email_event_types"] == []

    # Explicit null resets to all-on. The map has no NULL state, so this comes
    # back as the full list rather than as a null.
    assert client.patch(
        "/api/me/preferences", json={"email_event_types": None}
    ).json()["email_event_types"] == sorted(LEGACY_PAIR_TYPES)


def test_explicit_null_rejected_on_non_resettable_fields(client):
    """Explicit null is meaningful ONLY for email_event_types (it resets to
    all-on). On the other two a null would be a silent no-op the caller reads
    as success, so it's a 422 instead."""
    client.patch("/api/me/preferences", json={"email_enabled": True})

    for field in ("email_enabled", "email_cadence"):
        r = client.patch("/api/me/preferences", json={field: None})
        assert r.status_code == 422, field
        assert field in r.json()["detail"]

    # Nothing was touched by the rejected calls.
    body = client.get("/api/me/preferences").json()
    assert body["email_enabled"] is True
    assert body["email_cadence"] == "immediate"


@pytest.mark.asyncio
async def test_stored_map_is_a_jsonb_object_the_notifier_can_read(client):
    """The map must land as a JSONB OBJECT, never a null or an array.

    The notifier reads it with `email_event_cadences->>e.event_type`. On a JSON
    null or an array that expression is NULL for every type, the coalesce turns
    that into `off`, and the user goes silently and totally dark. The column's
    CHECK constraint is the real guard; this asserts the writer honours it.
    """
    import asyncpg

    assert client.patch(
        "/api/me/preferences",
        json={"email_event_cadences": {"status_changed": "weekly"}},
    ).status_code == 200

    # Same database the rest of the suite uses — TEST_DB_URL honors
    # TEST_DATABASE_URL; asyncpg wants the bare driver-less DSN.
    conn = await asyncpg.connect(TEST_DB_URL.replace("+asyncpg", ""))
    try:
        row = await conn.fetchrow(
            "SELECT jsonb_typeof(email_event_cadences) AS jtype, "
            "       email_event_cadences->>'status_changed' AS status_cadence "
            "FROM users WHERE clerk_user_id = 'user_test_123'"
        )
    finally:
        await conn.close()
    assert row["jtype"] == "object"
    assert row["status_cadence"] == "weekly"


def test_map_and_legacy_fields_cannot_be_sent_together(client):
    """They can contradict each other, and silently picking a winner is how a
    subscriber's alerts get quietly rewritten. Reject, change nothing."""
    for legacy in ({"email_cadence": "weekly"}, {"email_event_types": []}):
        r = client.patch(
            "/api/me/preferences",
            json={"email_event_cadences": {"status_changed": "daily"}, **legacy},
        )
        assert r.status_code == 422, legacy
        assert "email_event_cadences" in r.json()["detail"]
    # Nothing was applied by either rejected call.
    assert client.get("/api/me/preferences").json()["email_event_cadences"] == {
        t: "immediate" for t in LEGACY_PAIR_TYPES
    }


def test_per_type_cadence_round_trips_and_off_is_dropped(client):
    """The point of the story: two types, two different cadences, one field.

    `off` is stored by ABSENCE — a missing key already reads as off, so keeping
    an explicit one would be two encodings of a single state.
    """
    r = client.patch(
        "/api/me/preferences",
        json={
            "email_event_cadences": {
                "hearing_scheduled": "immediate",
                "status_changed": "daily",
                "amendment_filed": "weekly",
                "document_added": "off",
            }
        },
    )
    assert r.status_code == 200
    assert r.json()["email_event_cadences"] == {
        "hearing_scheduled": "immediate",
        "status_changed": "daily",
        "amendment_filed": "weekly",
    }
    assert client.get("/api/me/preferences").json()["email_event_cadences"] == {
        "hearing_scheduled": "immediate",
        "status_changed": "daily",
        "amendment_filed": "weekly",
    }


def test_unknown_cadence_value_is_400_and_persists_nothing(client):
    """An unrecognised cadence is read by the notifier's SQL CASE branches as
    zero hours, i.e. "always due", which silently converts a weekly subscriber
    to per-poll mail. It must never reach the column."""
    r = client.patch(
        "/api/me/preferences",
        json={"email_event_cadences": {"status_changed": "hourly"}},
    )
    assert r.status_code == 400
    assert client.get("/api/me/preferences").json()["email_event_cadences"] == {
        t: "immediate" for t in LEGACY_PAIR_TYPES
    }


def test_legacy_cadence_retimes_only_the_types_already_on(client):
    """The compatibility path, which the app and mobile clients still use.

    `email_cadence` alone must re-time the types that are ON and leave WHICH
    types are on alone, because that is exactly what it did when it was a
    scalar next to an allowlist.
    """
    client.patch(
        "/api/me/preferences",
        json={"email_event_types": ["status_changed", "vote_recorded"]},
    )
    r = client.patch("/api/me/preferences", json={"email_cadence": "weekly"})
    assert r.status_code == 200
    assert r.json()["email_event_cadences"] == {
        "important_action": "weekly",
        "status_changed": "weekly",
        "vote_recorded": "weekly",
    }
