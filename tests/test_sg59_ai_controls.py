"""SG-59 organization AI settings through the authenticated platform API."""

import asyncio
import csv
import io
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from threading import Barrier
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import asyncpg
import pytest
from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError, OperationalError

from legtrack_platform import account_purge, auth, org_ai_settings, org_audit, org_export, org_roles
from legtrack_platform.api import follows_service, org_ai_policy, org_workspace, tenant_changes
from tests.conftest import TEST_DB_DSN

URL = "/api/org/settings"
H = {"Authorization": "Bearer member"}
AI = {"ai_summaries_enabled": True, "ai_connectors_enabled": True}
DEFAULTS = {**AI, "reports_admin_only": False}
ACTION = "org.settings.ai_updated"


@pytest.fixture
def org():
    return f"org_{uuid4().hex}"


@pytest.fixture
def claims(monkeypatch, org):
    who = {"sub": "user_test_123", "org_id": org, "org_role": "org:admin"}
    monkeypatch.setattr(auth, "verify_claims", lambda token: who.copy())
    monkeypatch.setattr(org_workspace, "clerk_org_name", AsyncMock(return_value=None))
    monkeypatch.setattr(org_roles, "clerk_member_role", AsyncMock(return_value=None))
    return who


def check(response, status):
    assert response.status_code == status, response.text
    assert response.headers["cache-control"] == "private, no-store"
    return response.json()


def events(client):
    response = client.get("/api/org/audit", headers=H, params={"action": ACTION})
    assert response.status_code == 200
    return response.json()["events"]


async def test_settings_persist_and_audit_only_changes(endpoint_client, claims, org, db):
    c = endpoint_client
    assert check(c.get(URL, headers=H), 200) == DEFAULTS
    assert check(c.get("/api/me", headers=H), 200)["org"]["settings"] == DEFAULTS
    assert (
        await db.scalar(
            text("SELECT count(*) FROM org_ai_settings WHERE tenant_key = :tk"),
            {"tk": f"org:{org}"},
        )
        == 0
    )
    patch = {**DEFAULTS, "ai_summaries_enabled": False}
    assert check(c.patch(URL, headers={**H, "X-Request-ID": "sg59-test"}, json=patch), 200) == patch
    assert check(c.patch(URL, headers=H, json=patch), 200) == patch
    [event] = events(c)
    assert event["action"] == ACTION
    assert (event["actor_id"], event["actor_role"], event["object_id"]) == (
        claims["sub"],
        "admin",
        org,
    )
    assert datetime.fromisoformat(event["at"]).utcoffset() == timedelta(0)
    assert event["detail"] == {
        "request_id": "sg59-test",
        "before": {"ai_summaries_enabled": True},
        "after": {"ai_summaries_enabled": False},
    }
    audit_csv = c.get("/api/org/audit.csv", headers=H, params={"action": ACTION})
    [exported] = csv.DictReader(io.StringIO(audit_csv.text))
    assert json.loads(exported["detail"]) == event["detail"]
    claims.update(sub=f"user_{uuid4().hex}", org_role="org:viewer")
    assert check(c.get(URL, headers=H), 200) == patch
    assert check(c.get("/api/me", headers=H), 200)["org"]["settings"] == patch
    check(c.patch(URL, headers=H, json={"ai_summaries_enabled": True}), 403)
    claims["org_id"] = f"org_{uuid4().hex}"
    assert check(c.get(URL, headers=H), 200) == DEFAULTS


def test_clerk_membership_and_repeated_patches(endpoint_client, claims, monkeypatch):
    c = endpoint_client
    del claims["org_role"]
    lookup = AsyncMock(return_value="editor")
    monkeypatch.setattr(org_roles, "clerk_member_role", lookup)
    assert check(c.get(URL, headers=H), 200) == DEFAULTS
    lookup.assert_awaited_once_with(claims["org_id"], claims["sub"])
    check(c.patch(URL, headers=H, json=DEFAULTS), 403)

    claims["org_role"] = "org:owner"
    assert check(c.patch(URL, headers=H, json=DEFAULTS), 200) == DEFAULTS
    assert events(c) == []
    disabled = dict.fromkeys(DEFAULTS, False)
    for _ in range(2):
        assert check(c.patch(URL, headers=H, json=disabled), 200) == disabled
    [event] = events(c)
    assert event["detail"]["before"] == AI
    assert event["detail"]["after"] == dict.fromkeys(AI, False)


@pytest.mark.parametrize("method", ["GET", "PATCH"])
def test_owner_and_membership_checks(endpoint_client, claims, method):
    def request(headers):
        body = {"json": {"ai_connectors_enabled": False}} if method == "PATCH" else {}
        return endpoint_client.request(method, URL, headers=headers, **body)

    check(request({}), 401)
    for mismatch in ({"X-SG-Org": "org_other"}, {"X-SG-User": "user_other"}):
        assert check(request({**H, **mismatch}), 409)["detail"] == "owner_changed"
    del claims["org_role"]
    check(request(H), 403)
    assert "settings" not in endpoint_client.get("/api/me", headers=H).json()["org"]
    del claims["org_id"]
    check(request(H), 403)
    assert endpoint_client.get("/api/me", headers=H).json()["org"] is None


@pytest.mark.parametrize(
    "body",
    [
        {},
        [],
        None,
        {"unknown": True},
        {"ai_connectors_enabled": False, "revision": 1},
        {"ai_connectors_enabled": None},
        {"ai_summaries_enabled": 1},
        {"ai_summaries_enabled": 0},
        {"ai_connectors_enabled": "false"},
        {"ai_summaries_enabled": []},
    ],
)
def test_invalid_patch(endpoint_client, claims, body):
    check(endpoint_client.patch(URL, headers=H, json=body), 422)
    assert check(endpoint_client.get(URL, headers=H), 200) == DEFAULTS
    assert events(endpoint_client) == []


def test_concurrent_first_patches_preserve_both_fields(endpoint_client, claims):
    claims["org_role"] = "org:owner"
    barrier = Barrier(2)

    def patch(field):
        barrier.wait(timeout=10)
        return check(endpoint_client.patch(URL, headers=H, json={field: False}), 200)

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(patch, AI))
    disabled = dict.fromkeys(DEFAULTS, False)
    assert disabled in results
    assert check(endpoint_client.get(URL, headers=H), 200) == disabled
    entries = [e["detail"] for e in events(endpoint_client)]
    assert len(entries) == 2
    assert len({UUID(e["request_id"]) for e in entries}) == 2
    assert {tuple(e["before"].items()) for e in entries} == {((k, True),) for k in AI}
    assert {tuple(e["after"].items()) for e in entries} == {((k, False),) for k in AI}


async def test_audit_insert_failure_rolls_back_first_edit(
    endpoint_client, claims, org, monkeypatch, db
):
    record = org_audit.record

    async def reject(db, tenant_key, actor_id, action, **kwargs):
        await record(db, tenant_key, None, action, **kwargs)  # violates actor_id NOT NULL

    monkeypatch.setattr(org_audit, "record", reject)
    with pytest.raises(IntegrityError):
        endpoint_client.patch(URL, headers=H, json={"ai_summaries_enabled": False})
    assert check(endpoint_client.get(URL, headers=H), 200) == DEFAULTS
    assert (
        await db.scalar(
            text("SELECT count(*) FROM org_ai_settings WHERE tenant_key = :tk"),
            {"tk": f"org:{org}"},
        )
        == 0
    )
    assert events(endpoint_client) == []


async def test_export_and_purge_are_scoped(endpoint_client, claims, org, db):
    disabled = {"ai_connectors_enabled": False}
    c = endpoint_client
    assert check(c.patch(URL, headers=H, json=disabled), 200) == {**DEFAULTS, **disabled}
    other = f"org_{uuid4().hex}"
    claims["org_id"] = other
    check(c.patch(URL, headers=H, json=disabled), 200)
    workspace = await org_export.export_workspace(db, f"org:{org}")
    [settings] = workspace["org_ai_settings"]
    assert settings["tenant_key"] == f"org:{org}"
    assert settings["updated_by"] == claims["sub"] and settings["revision"] == 2
    assert settings["ai_connectors_enabled"] is False
    assert workspace["audit_log"][0]["action"] == ACTION
    assert (await account_purge.purge_clerk_org(db, org))["org_ai_settings"] == 1
    await db.commit()
    assert check(c.get(URL, headers=H), 200) == {**DEFAULTS, **disabled}
    claims["org_id"] = org
    assert check(c.get(URL, headers=H), 200) == DEFAULTS


async def test_existing_connector_reads_follow_policy(
    endpoint_client, claims, org, db, monkeypatch
):
    c = endpoint_client
    monkeypatch.setattr(tenant_changes.get_settings(), "tenant_feed_token", "test-feed")
    legacy = str(uuid4())
    await db.execute(
        text("""
        INSERT INTO tenant_watch_settings (tenant_key, superseded_by, superseded_at)
        VALUES (:legacy, :tk, now())
    """),
        {"legacy": legacy, "tk": f"org:{org}"},
    )
    await db.commit()
    monkeypatch.setattr(tenant_changes.org_roles, "clerk_member_role", AsyncMock(return_value="viewer"))
    monkeypatch.setattr(tenant_changes, "recheck_restricted_org", AsyncMock(return_value={"org_id": org}))
    feed_headers = {"x-stateleg-feed-token": "test-feed", "x-stategov-acting-org": org,
                    "x-stategov-acting-user": "user_testmember123"}
    for enabled in (True, False, True):
        check(c.patch(URL, headers=H, json={"ai_connectors_enabled": enabled}), 200)
        for tenant in (f"org:{org}", legacy):
            for url in (
                f"/api/tenants/{tenant}/changes",
                f"/api/follows/labels?tenant={tenant}&ids=g1",
            ):
                response = c.get(url, headers=feed_headers)
                if enabled:
                    if tenant == legacy and url.endswith("/changes"):
                        assert response.status_code == 403
                    else:
                        assert response.status_code == 200
                else:
                    assert check(response, 403) == {"code": "ai_connectors_blocked"}
    monkeypatch.setattr(
        org_ai_settings,
        "read_settings",
        AsyncMock(side_effect=OperationalError(None, None, RuntimeError())),
    )
    assert c.get(f"/api/tenants/org:{org}/changes", headers=feed_headers).status_code == 503


POLICY = "/api/service/org-ai-policy/"
TOKEN_HEADER = "x-stategov-service-token"


@pytest.fixture
def service_tokens(monkeypatch):
    tokens = (uuid4().hex, uuid4().hex, uuid4().hex)
    settings = org_ai_policy.get_settings()
    monkeypatch.setattr(settings, "follows_service_token", tokens[0])
    monkeypatch.setattr(settings, "entitlements_service_token", tokens[1])
    monkeypatch.setattr(settings, "org_ai_policy_service_token", tokens[2])
    return tokens


def test_policy_credentials(endpoint_client, org, service_tokens, monkeypatch):
    url = POLICY + f"org:{org}"
    settings = org_ai_policy.get_settings()
    for token in service_tokens:
        assert check(endpoint_client.get(url, headers={TOKEN_HEADER: token}), 200) == {
            "tenant_key": f"org:{org}", **AI
        }
    for headers in ({}, {TOKEN_HEADER: uuid4().hex}, {TOKEN_HEADER: "short"}):
        check(endpoint_client.get(url, headers=headers), 401)
    denied = endpoint_client.get(
        "/api/service/follows",
        headers={TOKEN_HEADER: service_tokens[2], "x-stategov-acting-user": "user_" + uuid4().hex},
    )
    assert denied.status_code == 401
    assert denied.json()["detail"] == "invalid service token"
    for field in (
        "follows_service_token", "entitlements_service_token", "org_ai_policy_service_token"
    ):
        monkeypatch.setattr(settings, field, "x" * 31)
        check(endpoint_client.get(url, headers={TOKEN_HEADER: "x" * 31}), 401)
        monkeypatch.setattr(settings, field, "")
    for token in service_tokens:
        check(endpoint_client.get(url, headers={TOKEN_HEADER: token}), 401)


def test_policy_token_opens_only_the_policy_read(service_tokens):
    """The dedicated token must not reach the follows surface."""
    user = "user_2abcdefghijklmnop"
    assert follows_service.require_acting_user(service_tokens[0], user) == {"sub": user}
    with pytest.raises(HTTPException) as exc:
        follows_service.require_acting_user(service_tokens[2], user)
    assert (exc.value.status_code, exc.value.detail) == (401, "invalid service token")


@pytest.mark.parametrize(
    "key", ["", "a" * 129, "bad%20key", "bad%2Fkey", "org:", "org:bad", "org:org_", "org:bad!", "caf%C3%A9"]
)
def test_policy_rejects_invalid_tenant_key(endpoint_client, service_tokens, key):
    check(endpoint_client.get(POLICY + key, headers={TOKEN_HEADER: service_tokens[0]}), 422)


def test_service_reads_current_org_policy(endpoint_client, claims, org, service_tokens):
    key = f"org:{org}"
    for enabled in (False, True):
        patch = {"ai_connectors_enabled": enabled, "ai_summaries_enabled": False}
        check(endpoint_client.patch(URL, headers=H, json=patch), 200)
        policy = endpoint_client.get(POLICY + key, headers={TOKEN_HEADER: service_tokens[0]})
        assert check(policy, 200) == {"tenant_key": key, **patch}


async def test_service_legacy_policy_denies_if_either_link_blocks(
    endpoint_client, db, service_tokens
):
    legacy = str(uuid4())
    clerk_org, successor = f"org_{uuid4().hex}", f"org:{uuid4().hex}"
    headers = {TOKEN_HEADER: service_tokens[1]}

    def expect(enabled):
        assert check(endpoint_client.get(POLICY + legacy, headers=headers), 200) == {
            "tenant_key": legacy, **AI, "ai_connectors_enabled": enabled
        }

    expect(True)
    await db.execute(
        text("INSERT INTO tenants (id, clerk_org_id, name) VALUES (:id, :org, 'Legacy')"),
        {"id": legacy, "org": clerk_org},
    )
    await db.execute(
        text("""INSERT INTO tenant_watch_settings (tenant_key, superseded_by, superseded_at)
                VALUES (:id, :successor, now())"""),
        {"id": legacy, "successor": successor},
    )
    for key in (f"org:{clerk_org}", successor):
        await db.execute(
            text("INSERT INTO org_ai_settings (tenant_key, ai_connectors_enabled) VALUES (:tk, false)"),
            {"tk": key},
        )
        await db.commit()
        expect(False)
        await db.execute(
            text(
                "UPDATE org_ai_settings SET ai_connectors_enabled = true, ai_summaries_enabled = false "
                "WHERE tenant_key = :tk"
            ),
            {"tk": key},
        )
        await db.commit()
        assert check(endpoint_client.get(POLICY + legacy, headers=headers), 200) == {
            "tenant_key": legacy,
            "ai_connectors_enabled": True,
            "ai_summaries_enabled": False,
        }
        await db.execute(
            text("UPDATE org_ai_settings SET ai_summaries_enabled = true WHERE tenant_key = :tk"),
            {"tk": key},
        )
        await db.commit()
        expect(True)


@pytest.mark.parametrize("key", ["org:org_abc", "legacy"])
def test_service_policy_fails_closed(endpoint_client, monkeypatch, service_tokens, key):
    monkeypatch.setattr(
        org_ai_settings,
        "read_effective_settings",
        AsyncMock(side_effect=OperationalError(None, None, RuntimeError())),
    )
    check(endpoint_client.get(POLICY + key, headers={TOKEN_HEADER: service_tokens[0]}), 503)


@pytest.mark.parametrize("key", ["org:org_abc", "legacy"])
def test_service_policy_refused_db_connection_returns_503(endpoint_client, service_tokens, key):
    import socket

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from legtrack_platform.db import get_session
    from legtrack_platform.main import app

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    dead_port = sock.getsockname()[1]
    sock.close()

    dead_engine = create_async_engine(f"postgresql+asyncpg://x:x@127.0.0.1:{dead_port}/x")
    dead_maker = async_sessionmaker(dead_engine, expire_on_commit=False)

    async def dead_session():
        async with dead_maker() as session:
            yield session

    prev = app.dependency_overrides.get(get_session)
    app.dependency_overrides[get_session] = dead_session
    try:
        resp = endpoint_client.get(POLICY + key, headers={TOKEN_HEADER: service_tokens[0]})
        check(resp, 503)
    finally:
        if prev is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = prev


@pytest.mark.parametrize("by", ["user id", "email", "unknown email"])
def test_policy_blocks_connectors_for_a_restricted_member(
    endpoint_client, org, service_tokens, monkeypatch, by
):
    walled, member = f"user_{uuid4().hex}", f"user_{uuid4().hex}"
    emails = {member: "member@example.com", walled: "Walled@Example.com"}
    if by == "unknown email":
        del emails[walled]

    async def _email(user_id):
        return emails.get(user_id)

    async def _restrict():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id, email) VALUES ($1, $2, $3)",
                org, *((walled, None) if by == "user id" else (None, "walled@example.com")),
            )
        finally:
            await conn.close()

    monkeypatch.setattr(auth, "_fetch_clerk_email", _email)
    asyncio.run(_restrict())

    def connectors(user=None, status=200):
        headers = {TOKEN_HEADER: service_tokens[1]}
        if user:
            headers["x-stategov-acting-user"] = user
        body = check(endpoint_client.get(f"{POLICY}org:{org}", headers=headers), status)
        return body.get("ai_connectors_enabled")

    assert connectors() is True
    assert connectors(member) is True
    assert connectors(walled) is False
    connectors("bad", status=422)


@pytest.mark.parametrize("by", ["user id", "email", "unknown email"])
def test_restriction_read_for_other_services(endpoint_client, org, service_tokens, monkeypatch, by):
    """the-clip-api asks this before it serves an organization session."""
    walled, member = f"user_{uuid4().hex}", f"user_{uuid4().hex}"
    emails = {member: "member@example.com", walled: "Walled@Example.com"}
    if by == "unknown email":
        del emails[walled]

    async def _email(user_id):
        return emails.get(user_id)

    async def _restrict():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id, email) VALUES ($1, $2, $3)",
                org, *((walled, None) if by == "user id" else (None, "walled@example.com")),
            )
        finally:
            await conn.close()

    monkeypatch.setattr(auth, "_fetch_clerk_email", _email)
    asyncio.run(_restrict())

    def read(user, org_id=org, token=service_tokens[2]):
        url = f"/api/service/orgs/{org_id}/members/{user}/restriction"
        return endpoint_client.get(url, headers={TOKEN_HEADER: token})

    assert check(read(member), 200) == {"restricted": False}
    assert check(read(walled), 200) == {"restricted": True}
    # The wall is around one organization only.
    assert check(read(walled, "org_" + uuid4().hex), 200) == {"restricted": False}
    assert read(walled, token=uuid4().hex).status_code == 401
    assert read("someone").status_code == 422


def test_restriction_read_is_503_when_the_database_is_down(
    endpoint_client, org, service_tokens, monkeypatch
):
    monkeypatch.setattr(
        org_ai_policy,
        "recheck_restricted_org",
        AsyncMock(side_effect=OperationalError(None, None, RuntimeError())),
    )
    url = f"/api/service/orgs/{org}/members/user_{uuid4().hex}/restriction"
    r = endpoint_client.get(url, headers={TOKEN_HEADER: service_tokens[2]})
    check(r, 503)
