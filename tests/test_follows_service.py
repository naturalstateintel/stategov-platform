"""The StateGov MCP acting for one person on their own follows
(api/follows_service.py): the service token gate, the acting user, and that a
group written this way is the same group the person's apps read."""

import types
import uuid
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError

from legtrack_platform import org_ai_settings, org_roles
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


def test_org_scope_requires_acting_org_and_rejects_bad_scope(service):
    user = f"user_{_run()}"
    # scope=org without x-stategov-acting-org fails closed (403) across read/write/delete.
    for method, path, body in (
        ("GET", "/api/service/follows?scope=org", None),
        ("PUT", "/api/service/follows/groups/my-roads?scope=org", {"label": "Roads", "items": []}),
        ("DELETE", "/api/service/follows/groups/my-roads?scope=org", None),
        ("PUT", "/api/service/follows/groups/my-roads/alerts?scope=org", {"mode": "off"}),
    ):
        kwargs = {"json": body} if body is not None else {}
        r = service.request(method, path, headers=_as(user), **kwargs)
        assert r.status_code == 403, (method, path, r.text)
        assert r.json()["detail"]["code"] == "org_membership_required"
    assert service.get("/api/service/follows?scope=other", headers=_as(user)).status_code == 422
    # Clerk-session alert and delivery settings routes still refuse the service token.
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


@pytest.mark.asyncio
async def test_org_read_rechecks_membership_and_stored_role(service, db, monkeypatch):
    org, user = f"org_{_run()}", f"user_{_run()}"
    headers = {**_as(user), "x-stategov-acting-org": org}
    path = "/api/service/follows?scope=org"
    member = AsyncMock(return_value="editor")
    monkeypatch.setattr(org_roles, "clerk_member_role", member)
    # Simulate an editor grant still cached in another process.
    cached = AsyncMock(return_value="editor")
    monkeypatch.setattr(org_roles, "app_role", cached)
    params = {"org": org, "user": user}
    await db.execute(
        text("INSERT INTO org_member_roles (org_id, user_id, role) VALUES (:org, :user, 'editor')"),
        params,
    )
    await db.execute(
        text("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES (:org, :user, true)"),
        params,
    )
    await db.execute(
        text("INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label) "
             "VALUES (:tenant, 'my-team', 'Team')"),
        {"tenant": f"org:{org}"},
    )
    await db.commit()

    before = service.get(path, headers=headers)
    assert before.status_code == 200
    assert [g["id"] for g in before.json()["groups"]] == ["my-team"]
    member.assert_awaited_once_with(org, user, fresh=True)

    # The Clerk role stays the same. Only the local application role changes.
    await db.execute(
        text("UPDATE org_member_roles SET role='viewer' WHERE org_id=:org AND user_id=:user"),
        params,
    )
    await db.commit()
    after = service.get(path, headers=headers)
    assert after.status_code == 200 and after.json()["groups"] == []
    cached.assert_not_awaited()
    assert service.delete(
        "/api/service/follows/groups/my-team?scope=org", headers=headers
    ).status_code == 403

    member.return_value = None
    assert service.get(path, headers=headers).status_code == 403
    member.assert_awaited_with(org, user, fresh=True)


@pytest.mark.asyncio
async def test_org_scope_reads_writes_alerts_and_enforces_roles_and_viewer_scoping(
    service, db, monkeypatch
):
    run = _run()
    seed = await _seed(run[:8])
    org = f"org_{run}"
    other_org = f"org_other{run}"
    admin = f"user_admin{run}"
    editor = f"user_editor{run}"
    viewer = f"user_viewer{run}"
    outsider = f"user_out{run}"

    memberships = {
        (org, admin): "admin",
        (org, editor): "editor",
        (org, viewer): "viewer",
    }

    async def _fake_role(oid: str, uid: str, *, fresh: bool = False):
        return memberships.get((oid, uid))

    async def _not_viewer_marker(oid: str, uid: str) -> bool:
        return False

    monkeypatch.setattr(org_roles, "clerk_member_role", _fake_role)
    monkeypatch.setattr(org_roles, "clerk_viewer_marker", _not_viewer_marker)
    org_roles.reset_caches()

    def _org_headers(user: str, oid: str = org) -> dict:
        return {**_as(user), "x-stategov-acting-org": oid}

    # Outsider cannot read or write org watch lists.
    denied = service.get("/api/service/follows?scope=org", headers=_org_headers(outsider))
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "org_membership_required"
    assert service.put(
        "/api/service/follows/groups/my-team?scope=org",
        headers=_org_headers(outsider),
        json={"label": "Team", "items": []},
    ).status_code == 403

    # Editor writes two team watch lists (my- and carried UUID) under org:<org>.
    uuid_gid = str(uuid.uuid4())
    r_write = service.put(
        "/api/service/follows/groups/my-team?scope=org",
        headers=_org_headers(editor),
        json={
            "label": "Team Energy",
            "items": [{"type": "bill", "bill": seed["measure"], "label": seed["measure"]}],
            "goals": ["Track grid reliability"],
        },
    )
    assert r_write.status_code == 200, r_write.text
    assert r_write.headers["cache-control"] == "private, no-store"
    assert r_write.json()["accepted"] == 1

    r_write_uuid = service.put(
        f"/api/service/follows/groups/{uuid_gid}?scope=org",
        headers=_org_headers(admin),
        json={"label": "Legacy Client", "items": [{"type": "bill", "bill": seed["measure"]}], "goals": ["Legacy client"]},
    )
    assert r_write_uuid.status_code == 200, r_write_uuid.text

    # Editor also has a personal list; org and personal stay strictly isolated.
    assert service.put(
        "/api/service/follows/groups/priv-mine",
        headers=_org_headers(editor),
        json={"label": "My Private", "items": [], "goals": ["Private goal"]},
    ).status_code == 200

    got_org = service.get("/api/service/follows?scope=org", headers=_org_headers(editor))
    assert got_org.status_code == 200
    assert got_org.headers["cache-control"] == "private, no-store"
    assert got_org.json()["owner"] == f"org:{org}"
    assert {g["id"] for g in got_org.json()["groups"]} == {"my-team", uuid_gid}

    got_user = service.get("/api/service/follows", headers=_org_headers(editor))
    assert got_user.status_code == 200
    assert got_user.json()["owner"] == f"user:{editor}"
    assert [g["id"] for g in got_user.json()["groups"]] == ["priv-mine"]

    # Another org sees nothing of org:<org>.
    memberships[(other_org, admin)] = "admin"
    got_other = service.get("/api/service/follows?scope=org", headers=_org_headers(admin, other_org))
    assert got_other.status_code == 200
    assert got_other.json()["groups"] == []

    # Scoped viewer sees ONLY their granted org list (never ungranted lists).
    await db.execute(
        text(
            "INSERT INTO org_member_list_scope (org_id, user_id, scoped) "
            "VALUES (:o, :u, true)"
        ),
        {"o": org, "u": viewer},
    )
    await db.execute(
        text(
            "INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) "
            "VALUES (:o, :u, :lid)"
        ),
        {"o": org, "u": viewer, "lid": "my-team"},
    )
    await db.commit()

    got_viewer = service.get("/api/service/follows?scope=org", headers=_org_headers(viewer))
    assert got_viewer.status_code == 200
    assert [g["id"] for g in got_viewer.json()["groups"]] == ["my-team"]
    assert got_viewer.json()["groups"][0]["assigned"] is True

    # Viewer is refused (403 role) on org group PUT, DELETE, and group alerts.
    for method, path, body in (
        ("PUT", "/api/service/follows/groups/my-team?scope=org", {"label": "Hack", "items": []}),
        ("DELETE", "/api/service/follows/groups/my-team?scope=org", None),
        ("PUT", "/api/service/follows/groups/my-team/alerts?scope=org", {"mode": "off"}),
    ):
        kwargs = {"json": body} if body is not None else {}
        refused = service.request(method, path, headers=_org_headers(viewer), **kwargs)
        assert refused.status_code == 403, (method, path, refused.text)
        assert refused.json()["detail"]["code"] == "role"

    # Org group alerts: editor updates org alerts and preserves org campuses when omitted.
    r_al1 = service.put(
        "/api/service/follows/groups/my-team/alerts?scope=org",
        headers=_org_headers(editor),
        json={"mode": "stages", "stages": ["hearing"], "campuses": ["Main Campus"], "excluded": ["Annex"]},
    )
    assert r_al1.status_code == 200, r_al1.text
    r_al2 = service.put(
        "/api/service/follows/groups/my-team/alerts?scope=org",
        headers=_org_headers(editor),
        json={"mode": "stages", "stages": ["final"]},
    )
    assert r_al2.status_code == 200, r_al2.text
    assert r_al2.json() == {
        "mode": "stages",
        "stages": ["final"],
        "campuses": ["Main Campus"],
        "excluded": ["Annex"],
    }

    # Editor cannot delete an org list made by admin; admin can.
    assert service.delete(
        f"/api/service/follows/groups/{uuid_gid}?scope=org",
        headers=_org_headers(editor),
    ).status_code == 403
    assert service.delete(
        f"/api/service/follows/groups/{uuid_gid}?scope=org",
        headers=_org_headers(admin),
    ).status_code == 200

    # Org AI connectors disabled blocks scope=org read, write, alerts, and delete (403 ai_connectors_blocked).
    await db.execute(
        text("INSERT INTO org_ai_settings (tenant_key, ai_connectors_enabled) VALUES (:tk, false)"),
        {"tk": f"org:{org}"},
    )
    await db.commit()
    for method, path, body in (
        ("GET", "/api/service/follows?scope=org", None),
        ("PUT", "/api/service/follows/groups/my-team?scope=org", {"label": "Team", "items": []}),
        ("DELETE", "/api/service/follows/groups/my-team?scope=org", None),
        ("PUT", "/api/service/follows/groups/my-team/alerts?scope=org", {"mode": "off"}),
    ):
        kwargs = {"json": body} if body is not None else {}
        blocked = service.request(method, path, headers=_org_headers(admin), **kwargs)
        assert blocked.status_code == 403
        assert blocked.json() == {"code": "ai_connectors_blocked"}
        assert blocked.headers["cache-control"] == "private, no-store"
