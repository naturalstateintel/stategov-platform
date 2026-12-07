"""The StateGov MCP acting for one person on their own follows
(api/follows_service.py): the service token gate, the acting user, and that a
group written this way is the same group the person's apps read."""

import types
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from legtrack_platform import org_ai_settings
from legtrack_platform.api import follows, follows_service
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from tests.test_follows import _rows, _seed

TOKEN = "t" * 40


def _run() -> str:
    return uuid.uuid4().hex[:12]


@pytest.fixture
def service(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        follows_service,
        "get_settings",
        lambda: types.SimpleNamespace(follows_service_token=TOKEN),
    )

    async def _no_members(_org):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _no_members)
    return endpoint_client


def _as(user: str, token: str = TOKEN) -> dict:
    return {"x-stategov-service-token": token, "x-stategov-acting-user": user}


def test_off_without_a_configured_token(endpoint_client, monkeypatch):
    for value in ("", "short-token"):
        monkeypatch.setattr(
            follows_service,
            "get_settings",
            lambda v=value: types.SimpleNamespace(follows_service_token=v),
        )
        r = endpoint_client.get("/api/service/follows", headers=_as(f"user_{_run()}", value or "x"))
        assert r.status_code == 401


def test_refuses_a_wrong_token_or_acting_user(service):
    user = f"user_{_run()}"
    assert service.get("/api/service/follows").status_code == 401
    assert service.get("/api/service/follows", headers=_as(user, "w" * 40)).status_code == 401
    for bad in ("", "org_abcdefghijkl", "user_x", "user_abc def ghijk", "user:abcdefghijkl"):
        assert service.get("/api/service/follows", headers=_as(bad)).status_code == 401


def test_a_session_does_not_open_the_service_path(service):
    """A Clerk session is the app's way in, not this one."""

    async def _claims() -> dict:
        return {"sub": f"user_{_run()}"}

    app.dependency_overrides[get_clerk_claims] = _claims
    try:
        r = service.get("/api/service/follows", headers={"authorization": "Bearer anything"})
        assert r.status_code == 401
    finally:
        app.dependency_overrides.pop(get_clerk_claims, None)


@pytest.mark.asyncio
async def test_writes_the_persons_own_group(service):
    run = _run()
    seed = await _seed(run[:8])
    user = f"user_{run}"
    items = [
        {"type": "bill", "bill": seed["measure"], "label": seed["measure"]},
        {"type": "committee", "committee_id": str(seed["committee"]), "label": "Cmte"},
        {"type": "bill", "bill": "HB999999999"},
    ]
    r = service.put(
        "/api/service/follows/groups/my-roads",
        headers=_as(user),
        json={"label": "Roads", "items": items},
    )
    assert r.status_code == 200, r.text
    assert r.json()["accepted"] == 2
    assert r.json()["unresolved"] == ["bill/HB999999999"]

    rows = await _rows(f"user:{user}")
    assert len(rows) == 2
    assert {row["watchlist_label"] for row in rows} == {"Roads"}

    got = service.get("/api/service/follows", headers=_as(user)).json()
    assert got["owner"] == f"user:{user}"
    assert [g["id"] for g in got["groups"]] == ["my-roads"]

    # Another person sees nothing of it.
    other = service.get("/api/service/follows", headers=_as(f"user_{_run()}")).json()
    assert other["groups"] == []

    r = service.delete("/api/service/follows/groups/my-roads", headers=_as(user))
    assert r.json()["removed"] == 2
    assert await _rows(f"user:{user}") == []


def test_reaches_no_firm_follows_or_settings(service):
    user = f"user_{_run()}"
    # The org scope is not on this path at all; a query string cannot add it.
    r = service.get("/api/service/follows?scope=org", headers=_as(user))
    assert r.status_code == 200
    assert r.json()["owner"] == f"user:{user}"
    # Alert and delivery settings keep the Clerk session only.
    assert service.put(
        "/api/follows/groups/g/alerts?scope=user", headers=_as(user), json={"mode": "off"}
    ).status_code == 401
    assert service.patch(
        "/api/follows/settings?scope=user", headers=_as(user), json={"cadence": "daily"}
    ).status_code == 401
    assert service.put(
        "/api/service/follows/groups/bad%20id", headers=_as(user), json={"items": []}
    ).status_code == 400


@pytest.mark.asyncio
async def test_acting_org_gates_personal_reads_writes_and_deletes(service, db):
    user, org = f"user_{_run()}", f"org_{_run()}"
    personal = _as(user)
    key = f"org:{org}"
    url = "/api/service/follows"
    group = url + "/groups/roads"
    await db.execute(
        text("INSERT INTO org_ai_settings (tenant_key, ai_connectors_enabled) VALUES (:tk, false)"),
        {"tk": key},
    )
    await db.commit()
    for value in (org, key):
        headers = {**personal, "x-stategov-acting-org": value}
        for response in (
            service.get(url, headers=headers),
            service.put(group, headers=headers, json={"label": "Roads", "items": []}),
            service.delete(group, headers=headers),
        ):
            assert response.status_code == 403
            assert response.json() == {"code": "ai_connectors_blocked"}
            assert response.headers["cache-control"] == "private, no-store"
    await db.execute(
        text("UPDATE org_ai_settings SET ai_connectors_enabled = true WHERE tenant_key = :tk"),
        {"tk": key},
    )
    await db.commit()
    response = service.get(url, headers=headers)
    assert response.status_code == 200
    assert response.json()["owner"] == f"user:{user}"


@pytest.mark.parametrize("org", ["", "org:", "org_", "user_1234567890", "org:org_bad!", " ", "org:org:org_abc"])
def test_rejects_malformed_acting_org(service, org):
    headers = {**_as(f"user_{_run()}"), "x-stategov-acting-org": org}
    assert service.get("/api/service/follows", headers=headers).status_code == 422


def test_acting_org_outage_and_no_org_behavior(service, monkeypatch):
    read = AsyncMock(side_effect=SQLAlchemyError())
    monkeypatch.setattr(org_ai_settings, "read_settings", read)
    personal = _as(f"user_{_run()}")
    url = "/api/service/follows"
    assert service.get(url, headers=personal).status_code == 200
    read.assert_not_awaited()
    headers = {**personal, "x-stategov-acting-org": f"org_{_run()}"}
    resp = service.get(url, headers=headers)
    assert resp.status_code == 503
    assert resp.headers["cache-control"] == "private, no-store"


def test_acting_org_refused_db_connection_returns_503(service):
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
        headers = {**_as(f"user_{_run()}"), "x-stategov-acting-org": f"org_{_run()}"}
        resp = service.get("/api/service/follows", headers=headers)
        assert resp.status_code == 503
        assert resp.headers["cache-control"] == "private, no-store"
    finally:
        if prev is None:
            app.dependency_overrides.pop(get_session, None)
        else:
            app.dependency_overrides[get_session] = prev
