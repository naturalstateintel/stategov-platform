"""Wave 106J-E service routes: legislator-link, alert-policy, and group alerts.

Covers:
- GET /api/service/legislator-link/{clerk_user_id} + admin PUT/GET/DELETE
- GET/PATCH /api/service/alert-policy (personal + org, presets, cells, schedule, revision, locks)
- PUT /api/service/follows/groups/{id}/alerts (campus filter preservation, org/user scoping)
- Fail-closed auth, self-declared vs admin-verified separation, cross-tenant isolation
"""

from __future__ import annotations

import json
import types
import uuid
from datetime import datetime

import asyncpg
import pytest
import pytest_asyncio

from legtrack_platform import admin_auth, org_roles
from legtrack_platform.api import follows, follows_service, legislator_links
from legtrack_platform.auth import get_clerk_claims, get_or_create_user
from legtrack_platform.main import app
from legtrack_platform.models import User
from tests.conftest import TEST_DB_DSN

FOLLOWS_TOKEN = "f" * 40
PLATFORM_TOKEN = "p" * 40
ADMIN_TOKEN = "admin-w106j-secret-token"
ADMIN_EMAIL = "ops@example.com"


def _tag() -> str:
    return uuid.uuid4().hex[:12]


async def _exec(sql: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


_CLEANUP: dict[str, list] = {
    "clerk_users": [],
    "org_ids": [],
    "legislator_ids": [],
}


@pytest_asyncio.fixture(autouse=True)
async def _cleanup_rows():
    yield
    users = list(_CLEANUP["clerk_users"])
    orgs = list(_CLEANUP["org_ids"])
    legs = list(_CLEANUP["legislator_ids"])
    for bucket in _CLEANUP.values():
        bucket.clear()
    tenants = [f"user:{u}" for u in users] + [f"org:{o}" for o in orgs]
    org_tenants = [f"org:{o}" for o in orgs]
    if users:
        await _exec("DELETE FROM legislator_links WHERE clerk_user_id = ANY($1::text[])", users)
        await _exec(
            "DELETE FROM user_alert_policies WHERE user_id IN "
            "(SELECT id FROM users WHERE clerk_user_id = ANY($1::text[]))",
            users,
        )
    if org_tenants:
        await _exec("DELETE FROM org_alert_policies WHERE tenant_key = ANY($1::text[])", org_tenants)
        await _exec("DELETE FROM org_ai_settings WHERE tenant_key = ANY($1::text[])", org_tenants)
        await _exec("DELETE FROM org_restricted_users WHERE clerk_org_id = ANY($1::text[])", orgs)
    if tenants:
        await _exec(
            "DELETE FROM tenant_watch_group_alerts WHERE tenant_key = ANY($1::text[])", tenants
        )
        await _exec("DELETE FROM tenant_watch_groups WHERE tenant_key = ANY($1::text[])", tenants)
        await _exec(
            "DELETE FROM tenant_watch_subscriptions WHERE tenant_key = ANY($1::text[])", tenants
        )
        await _exec(
            "DELETE FROM tenant_watch_settings WHERE tenant_key = ANY($1::text[])", tenants
        )
        await _exec("DELETE FROM org_audit_events WHERE tenant_key = ANY($1::text[])", tenants)
    if users:
        await _exec("DELETE FROM users WHERE clerk_user_id = ANY($1::text[])", users)
    if legs:
        await _exec("DELETE FROM legislators WHERE id = ANY($1::uuid[])", legs)


def _new_user_id() -> str:
    uid = f"user_w106j{_tag()}"
    _CLEANUP["clerk_users"].append(uid)
    return uid


def _new_org_id() -> str:
    oid = f"org_w106j{_tag()}"
    _CLEANUP["org_ids"].append(oid)
    return oid


async def _seed_legislator(name: str = "Rep. Test Member") -> uuid.UUID:
    lid = uuid.uuid4()
    member_id = f"T{_tag()[:10]}"
    await _exec(
        "INSERT INTO legislators (id, jurisdiction, arkleg_member_id, full_name, chamber) "
        "VALUES ($1, 'AR', $2, $3, 'H')",
        lid,
        member_id,
        name,
    )
    _CLEANUP["legislator_ids"].append(lid)
    return lid


async def _seed_user(clerk_id: str, email: str | None = None) -> uuid.UUID:
    uid = uuid.uuid4()
    await _exec(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled, email_event_cadences) "
        "VALUES ($1, $2, $3, true, '{}'::jsonb)",
        uid,
        clerk_id,
        email or f"{clerk_id}@example.com",
    )
    return uid


@pytest.fixture
def svc_client(endpoint_client, monkeypatch):
    """TestClient configured with both service tokens and admin token."""
    monkeypatch.setattr(
        legislator_links,
        "get_settings",
        lambda: types.SimpleNamespace(platform_service_token=PLATFORM_TOKEN),
    )
    monkeypatch.setattr(
        follows_service,
        "get_settings",
        lambda: types.SimpleNamespace(follows_service_token=FOLLOWS_TOKEN),
    )
    monkeypatch.setattr(
        admin_auth,
        "get_settings",
        lambda: types.SimpleNamespace(
            admin_emails_csv=ADMIN_EMAIL,
            admin_api_tokens_json=json.dumps({ADMIN_TOKEN: ADMIN_EMAIL}),
        ),
    )

    async def _no_members(_org):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _no_members)
    return endpoint_client


def _svc_headers(
    user: str,
    *,
    token: str = FOLLOWS_TOKEN,
    org: str | None = None,
) -> dict[str, str]:
    headers = {
        "x-stategov-service-token": token,
        "x-stategov-acting-user": user,
    }
    if org is not None:
        headers["x-stategov-acting-org"] = org
    return headers


def _plat_headers(token: str = PLATFORM_TOKEN) -> dict[str, str]:
    return {"x-stategov-service-token": token}


def _admin_headers(token: str = ADMIN_TOKEN) -> dict[str, str]:
    return {"x-admin-token": token}


# ═══════════════════════════════════════════════════════════════════════════
# 1. Legislator-link service & admin routes
# ═══════════════════════════════════════════════════════════════════════════


def test_legislator_link_service_auth_fails_closed(endpoint_client, monkeypatch):
    uid = _new_user_id()
    # Unconfigured or < 32 char server secret -> 503.
    for configured in ("", "too-short-token-under-32-chars!"):
        monkeypatch.setattr(
            legislator_links,
            "get_settings",
            lambda v=configured: types.SimpleNamespace(platform_service_token=v),
        )
        r = endpoint_client.get(
            f"/api/service/legislator-link/{uid}",
            headers=_plat_headers(configured or PLATFORM_TOKEN),
        )
        assert r.status_code == 503
        assert r.headers["cache-control"] == "private, no-store"

    # Configured >= 32 chars: missing, short, wrong, FOLLOWS token, or Bearer JWT -> 401.
    monkeypatch.setattr(
        legislator_links,
        "get_settings",
        lambda: types.SimpleNamespace(platform_service_token=PLATFORM_TOKEN),
    )
    assert endpoint_client.get(f"/api/service/legislator-link/{uid}").status_code == 401
    assert (
        endpoint_client.get(
            f"/api/service/legislator-link/{uid}", headers=_plat_headers("short")
        ).status_code
        == 401
    )
    assert (
        endpoint_client.get(
            f"/api/service/legislator-link/{uid}", headers=_plat_headers("x" * 40)
        ).status_code
        == 401
    )
    assert (
        endpoint_client.get(
            f"/api/service/legislator-link/{uid}", headers=_plat_headers(FOLLOWS_TOKEN)
        ).status_code
        == 401
    )
    assert (
        endpoint_client.get(
            f"/api/service/legislator-link/{uid}",
            headers={"authorization": f"Bearer {PLATFORM_TOKEN}"},
        ).status_code
        == 401
    )


def test_legislator_link_rejects_malformed_user_id(svc_client):
    for bad in ("org_1234567890", "not_a_user", "user_bad!id"):
        r = svc_client.get(f"/api/service/legislator-link/{bad}", headers=_plat_headers())
        assert r.status_code == 422


@pytest.mark.asyncio
async def test_self_declared_preferences_never_produces_verified_link(svc_client):
    """Security invariant: self-declared /me/preferences legislator_id must NEVER
    return a non-null verified_at on GET /api/service/legislator-link/{clerk_user_id}."""
    uid = _new_user_id()
    user_uuid = await _seed_user(uid)
    leg_id = await _seed_legislator("Rep. Self Declared")

    # Override CurrentUser so PATCH /api/me/preferences writes to this test user
    # within the request's own SQLAlchemy session.
    from fastapi import Depends
    from sqlalchemy import select

    from legtrack_platform.db import get_session

    async def _as_user(db=Depends(get_session)) -> User:  # noqa: B008
        return (await db.execute(select(User).where(User.id == user_uuid))).scalar_one()

    prev = app.dependency_overrides.get(get_or_create_user)
    app.dependency_overrides[get_or_create_user] = _as_user
    try:
        patch_resp = svc_client.patch(
            "/api/me/preferences", json={"legislator_id": str(leg_id)}
        )
        assert patch_resp.status_code == 200, patch_resp.text
        assert patch_resp.json()["legislator_id"] == str(leg_id)
    finally:
        if prev is None:
            app.dependency_overrides.pop(get_or_create_user, None)
        else:
            app.dependency_overrides[get_or_create_user] = prev

    # Service endpoint MUST NOT treat self-declared preference as verified.
    svc_resp = svc_client.get(f"/api/service/legislator-link/{uid}", headers=_plat_headers())
    assert svc_resp.status_code == 200
    assert svc_resp.headers["cache-control"] == "private, no-store"
    assert svc_resp.json() == {"legislator_id": None, "verified_at": None}


@pytest.mark.asyncio
async def test_admin_verify_update_and_revoke_legislator_link(svc_client):
    uid = _new_user_id()
    leg_a = await _seed_legislator("Rep. Alpha")
    leg_b = await _seed_legislator("Sen. Beta")

    # Non-admin / unauthenticated cannot PUT or DELETE.
    assert (
        svc_client.put(
            f"/api/admin/legislator-links/{uid}", json={"legislator_id": str(leg_a)}
        ).status_code
        == 401
    )
    assert (
        svc_client.delete(f"/api/admin/legislator-links/{uid}").status_code == 401
    )
    assert (
        svc_client.put(
            f"/api/admin/legislator-links/{uid}",
            headers=_plat_headers(),
            json={"legislator_id": str(leg_a)},
        ).status_code
        == 401
    )

    # Unknown legislator UUID -> 404.
    missing = svc_client.put(
        f"/api/admin/legislator-links/{uid}",
        headers=_admin_headers(),
        json={"legislator_id": str(uuid.uuid4())},
    )
    assert missing.status_code == 404

    # Before verification: service returns nulls, admin GET returns 404.
    assert svc_client.get(
        f"/api/service/legislator-link/{uid}", headers=_plat_headers()
    ).json() == {"legislator_id": None, "verified_at": None}
    assert (
        svc_client.get(
            f"/api/admin/legislator-links/{uid}", headers=_admin_headers()
        ).status_code
        == 404
    )

    # Admin verifies link to leg_a.
    put_r = svc_client.put(
        f"/api/admin/legislator-links/{uid}",
        headers=_admin_headers(),
        json={"legislator_id": str(leg_a), "note": "Verified on onboarding call"},
    )
    assert put_r.status_code == 200, put_r.text
    admin_body = put_r.json()
    assert admin_body["clerk_user_id"] == uid
    assert admin_body["legislator_id"] == str(leg_a)
    assert admin_body["verified_by"] == ADMIN_EMAIL
    assert admin_body["note"] == "Verified on onboarding call"
    datetime.fromisoformat(admin_body["verified_at"])

    # Service endpoint returns the exact contract {legislator_id, verified_at}.
    svc_r = svc_client.get(f"/api/service/legislator-link/{uid}", headers=_plat_headers())
    assert svc_r.status_code == 200
    assert svc_r.headers["cache-control"] == "private, no-store"
    svc_body = svc_r.json()
    assert set(svc_body.keys()) == {"legislator_id", "verified_at"}
    assert svc_body["legislator_id"] == str(leg_a)
    assert svc_body["verified_at"] == admin_body["verified_at"]

    # Admin GET matches.
    get_admin = svc_client.get(f"/api/admin/legislator-links/{uid}", headers=_admin_headers())
    assert get_admin.status_code == 200
    assert get_admin.json()["legislator_id"] == str(leg_a)

    # Admin re-links to leg_b.
    put_r2 = svc_client.put(
        f"/api/admin/legislator-links/{uid}",
        headers=_admin_headers(),
        json={"legislator_id": str(leg_b)},
    )
    assert put_r2.status_code == 200
    assert svc_client.get(
        f"/api/service/legislator-link/{uid}", headers=_plat_headers()
    ).json()["legislator_id"] == str(leg_b)

    # Admin revokes link.
    del_r = svc_client.delete(f"/api/admin/legislator-links/{uid}", headers=_admin_headers())
    assert del_r.status_code == 200
    assert del_r.json() == {"clerk_user_id": uid, "deleted": True}

    # Idempotent repeat delete.
    del_r2 = svc_client.delete(f"/api/admin/legislator-links/{uid}", headers=_admin_headers())
    assert del_r2.status_code == 200
    assert del_r2.json() == {"clerk_user_id": uid, "deleted": False}

    # Service now returns nulls again.
    assert svc_client.get(
        f"/api/service/legislator-link/{uid}", headers=_plat_headers()
    ).json() == {"legislator_id": None, "verified_at": None}


# ═══════════════════════════════════════════════════════════════════════════
# 2. Service alert-policy routes (GET/PATCH /api/service/alert-policy)
# ═══════════════════════════════════════════════════════════════════════════


def test_alert_policy_service_auth_failures(svc_client, monkeypatch):
    uid = _new_user_id()
    # Missing / wrong / platform token / Bearer JWT -> 401.
    for hdrs in (
        {},
        _svc_headers(uid, token="w" * 40),
        _svc_headers(uid, token=PLATFORM_TOKEN),
        _svc_headers("bad_user"),
        {"authorization": "Bearer some.jwt.token"},
    ):
        assert svc_client.get("/api/service/alert-policy", headers=hdrs).status_code == 401
        assert (
            svc_client.patch(
                "/api/service/alert-policy", headers=hdrs, json={"preset": "quiet"}
            ).status_code
            == 401
        )

    # Short or empty server token -> 401.
    for short in ("", "short-follows-token"):
        monkeypatch.setattr(
            follows_service,
            "get_settings",
            lambda v=short: types.SimpleNamespace(follows_service_token=v),
        )
        assert (
            svc_client.get(
                "/api/service/alert-policy", headers=_svc_headers(uid, token=short or FOLLOWS_TOKEN)
            ).status_code
            == 401
        )


def test_alert_policy_personal_get_patch_preset_cells_schedule_revision(svc_client):
    uid = _new_user_id()
    hdrs = _svc_headers(uid)

    # Initial GET matches /me/alert-policy shape.
    r0 = svc_client.get("/api/service/alert-policy", headers=hdrs)
    assert r0.status_code == 200, r0.text
    assert r0.headers["cache-control"] == "private, no-store"
    p0 = r0.json()
    assert p0["user_id"] == uid
    assert p0["workspace"] == f"user:{uid}"
    assert p0["tenant_key"] is None
    assert p0["revision"] == 0
    assert p0["can_manage_org"] is False
    assert "rules" in p0 and "digest_schedule" in p0 and "channels" in p0 and "catalog" in p0

    # Apply preset + single cell + digest_schedule with revision check.
    r1 = svc_client.patch(
        "/api/service/alert-policy",
        headers=hdrs,
        json={
            "preset": "quiet",
            "rules": {"hearings": {"email": "immediate"}},
            "digest_schedule": {
                "frequency": "twice_daily",
                "times": ["07:00", "17:00"],
                "timezone": "America/Chicago",
            },
            "revision": 0,
        },
    )
    assert r1.status_code == 200, r1.text
    assert r1.headers["cache-control"] == "private, no-store"
    p1 = r1.json()
    assert p1["revision"] == 1
    assert p1["rules"]["agendas"]["email"]["cadence"] == "off"
    assert p1["rules"]["hearings"]["email"]["cadence"] == "immediate"
    assert p1["rules"]["hearings"]["in_app"]["cadence"] == "immediate"
    assert p1["digest_schedule"]["frequency"] == "twice_daily"
    assert p1["digest_schedule"]["times"] == ["07:00", "17:00"]

    # Stale revision -> 409 stale.
    stale = svc_client.patch(
        "/api/service/alert-policy",
        headers=hdrs,
        json={"preset": "daily_brief", "revision": 0},
    )
    assert stale.status_code == 409
    assert stale.json()["detail"]["code"] == "stale"
    assert stale.json()["detail"]["revision"] == 1

    # Invalid policy -> 422 invalid_policy.
    bad = svc_client.patch(
        "/api/service/alert-policy",
        headers=hdrs,
        json={"rules": {"hearings": {"in_app": "digest"}}},
    )
    assert bad.status_code == 422
    assert bad.json()["code"] == "invalid_policy"

    # User actor cannot set locked flag -> 422.
    lock_attempt = svc_client.patch(
        "/api/service/alert-policy",
        headers=hdrs,
        json={"rules": {"hearings": {"email": {"cadence": "off", "locked": True}}}},
    )
    assert lock_attempt.status_code == 422
    assert lock_attempt.json()["code"] == "invalid_policy"

    # Reset clears overrides back to defaults and bumps revision.
    r2 = svc_client.patch(
        "/api/service/alert-policy",
        headers=hdrs,
        json={"reset": True, "revision": 1},
    )
    assert r2.status_code == 200
    assert r2.json()["revision"] == 2
    assert r2.json()["has_overrides"] is False


@pytest.mark.asyncio
async def test_alert_policy_org_locks_membership_and_cross_tenant_isolation(
    svc_client, monkeypatch
):
    member = _new_user_id()
    outsider = _new_user_id()
    restricted = _new_user_id()
    org_a = _new_org_id()
    org_b = _new_org_id()

    await _seed_user(member)
    await _seed_user(outsider)
    await _seed_user(restricted)

    # Seed an org_alert_policies row for org_a locking hearings.email = immediate.
    admin_uid = await _seed_user(_new_user_id())
    await _exec(
        "INSERT INTO org_alert_policies (tenant_key, rules, digest_schedule, revision, updated_by) "
        "VALUES ($1, $2::jsonb, '{}'::jsonb, 1, $3)",
        f"org:{org_a}",
        json.dumps({"hearings": {"email": {"cadence": "immediate", "locked": True}}}),
        admin_uid,
    )
    # Restrict `restricted` from org_a.
    await _exec(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id, reason) "
        "VALUES ($1, $2, 'contractual_firewall')",
        org_a,
        restricted,
    )

    memberships = {
        (org_a, member): "editor",
        (org_a, restricted): "editor",
        (org_b, outsider): "editor",
    }

    async def _fake_role(org_id: str, user_id: str, *, fresh: bool = False):
        return memberships.get((org_id, user_id))

    monkeypatch.setattr(org_roles, "clerk_member_role", _fake_role)

    # Non-member cannot read or patch org_a policy -> 403.
    for method in ("GET", "PATCH"):
        kwargs = {"json": {"preset": "quiet"}} if method == "PATCH" else {}
        resp = svc_client.request(
            method,
            "/api/service/alert-policy",
            headers=_svc_headers(outsider, org=org_a),
            **kwargs,
        )
        assert resp.status_code == 403
        assert resp.json()["detail"]["code"] == "org_membership_required"

    # Restricted user cannot access org_a policy even when Clerk reports membership -> 403.
    resp_res = svc_client.get(
        "/api/service/alert-policy", headers=_svc_headers(restricted, org=org_a)
    )
    assert resp_res.status_code == 403
    assert resp_res.json()["detail"]["code"] == "org_membership_required"

    # Verified member reads org_a policy and sees org lock.
    get_org = svc_client.get("/api/service/alert-policy", headers=_svc_headers(member, org=org_a))
    assert get_org.status_code == 200, get_org.text
    body = get_org.json()
    assert body["tenant_key"] == f"org:{org_a}"
    assert body["workspace"] == f"org:{org_a}"
    assert body["locked_count"] == 1
    assert body["rules"]["hearings"]["email"]["locked"] is True
    assert body["rules"]["hearings"]["email"]["cadence"] == "immediate"

    # Member cannot override org-locked cell -> 403 rule_locked_by_org; unlocked cell also not saved.
    locked_r = svc_client.patch(
        "/api/service/alert-policy",
        headers=_svc_headers(member, org=org_a),
        json={"rules": {"hearings": {"email": "off"}, "agendas": {"email": "off"}}},
    )
    assert locked_r.status_code == 403
    assert locked_r.json()["code"] == "rule_locked_by_org"
    assert locked_r.json()["locked_paths"] == ["rules.hearings.email"]

    # Member CAN patch unlocked cell in org_a; personal workspace and org_b stay untouched.
    ok_r = svc_client.patch(
        "/api/service/alert-policy",
        headers=_svc_headers(member, org=org_a),
        json={"rules": {"agendas": {"email": "off"}}},
    )
    assert ok_r.status_code == 200
    assert ok_r.json()["rules"]["agendas"]["email"]["cadence"] == "off"
    assert ok_r.json()["revision"] == 1

    # Member's personal policy was NOT changed by org_a write.
    personal_r = svc_client.get("/api/service/alert-policy", headers=_svc_headers(member))
    assert personal_r.status_code == 200
    assert personal_r.json()["tenant_key"] is None
    assert personal_r.json()["revision"] == 0

    # Outsider's policy in org_b was NOT changed.
    org_b_r = svc_client.get(
        "/api/service/alert-policy", headers=_svc_headers(outsider, org=org_b)
    )
    assert org_b_r.status_code == 200
    assert org_b_r.json()["revision"] == 0

    # When org_a turns AI connectors off, service alert-policy returns 403 ai_connectors_blocked.
    await _exec(
        "INSERT INTO org_ai_settings (tenant_key, ai_connectors_enabled) VALUES ($1, false)",
        f"org:{org_a}",
    )
    blocked_get = svc_client.get(
        "/api/service/alert-policy", headers=_svc_headers(member, org=org_a)
    )
    assert blocked_get.status_code == 403
    assert blocked_get.json() == {"code": "ai_connectors_blocked"}
    blocked_patch = svc_client.patch(
        "/api/service/alert-policy",
        headers=_svc_headers(member, org=org_a),
        json={"preset": "quiet"},
    )
    assert blocked_patch.status_code == 403
    assert blocked_patch.json() == {"code": "ai_connectors_blocked"}


# ═══════════════════════════════════════════════════════════════════════════
# 3. Service watch-list group alerts (PUT /api/service/follows/groups/{id}/alerts)
# ═══════════════════════════════════════════════════════════════════════════


def test_group_alerts_service_auth_and_validation(svc_client):
    uid = _new_user_id()
    assert (
        svc_client.put(
            "/api/service/follows/groups/my-water/alerts",
            json={"mode": "off"},
        ).status_code
        == 401
    )
    assert (
        svc_client.put(
            "/api/service/follows/groups/my-water/alerts",
            headers=_svc_headers(uid, token="wrong" * 10),
            json={"mode": "off"},
        ).status_code
        == 401
    )
    # Invalid group id -> 400.
    assert (
        svc_client.put(
            "/api/service/follows/groups/bad%20id/alerts",
            headers=_svc_headers(uid),
            json={"mode": "off"},
        ).status_code
        == 400
    )
    # Invalid stage / stages mode without stages -> 400.
    assert (
        svc_client.put(
            "/api/service/follows/groups/my-water/alerts",
            headers=_svc_headers(uid),
            json={"mode": "stages", "stages": []},
        ).status_code
        == 400
    )
    assert (
        svc_client.put(
            "/api/service/follows/groups/my-water/alerts",
            headers=_svc_headers(uid),
            json={"mode": "stages", "stages": ["bogus_stage"]},
        ).status_code
        == 400
    )


@pytest.mark.asyncio
async def test_group_alerts_preserves_campus_filters_and_isolates_tenants(
    svc_client, monkeypatch
):
    user_a = _new_user_id()
    user_b = _new_user_id()
    org_id = _new_org_id()

    # Seed personal group + existing campus filters for user_a, user_b, and org_id.
    for owner in (f"user:{user_a}", f"user:{user_b}", f"org:{org_id}"):
        await _exec(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label) "
            "VALUES ($1, 'my-water', 'Water')",
            owner,
        )
        await _exec(
            "INSERT INTO tenant_watch_group_alerts "
            "(tenant_key, watchlist_id, mode, stages, campuses, excluded, updated_by) "
            "VALUES ($1, 'my-water', 'stages', ARRAY['hearing'], "
            "ARRAY['North Campus'], ARRAY['Old Hall'], $2)",
            owner,
            user_a,
        )

    # 1. Updating mode/stages while OMITTING campuses & excluded preserves existing campus filters.
    r1 = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_a),
        json={"mode": "stages", "stages": ["amended", "floor_vote"]},
    )
    assert r1.status_code == 200, r1.text
    assert r1.headers["cache-control"] == "private, no-store"
    assert r1.json() == {
        "mode": "stages",
        "stages": ["amended", "floor_vote"],
        "campuses": ["North Campus"],
        "excluded": ["Old Hall"],
    }

    # 2. Switching to mode='all' while omitting campuses ALSO preserves existing campus filters.
    r2 = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_a),
        json={"mode": "all"},
    )
    assert r2.status_code == 200
    assert r2.json() == {
        "mode": "all",
        "stages": [],
        "campuses": ["North Campus"],
        "excluded": ["Old Hall"],
    }

    # Verify GET /api/service/follows reflects the updated group alerts.
    snap = svc_client.get("/api/service/follows", headers=_svc_headers(user_a)).json()
    my_water = next(g for g in snap["groups"] if g["id"] == "my-water")
    assert my_water["alerts"] == {
        "mode": "all",
        "stages": [],
        "campuses": ["North Campus"],
        "excluded": ["Old Hall"],
    }

    # 3. Explicitly passing campuses/excluded (as stategov-mcp does) works as expected.
    r3 = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_a),
        json={
            "mode": "stages",
            "stages": ["final"],
            "campuses": ["North Campus"],
            "excluded": ["Old Hall"],
        },
    )
    assert r3.status_code == 200
    assert r3.json() == {
        "mode": "stages",
        "stages": ["final"],
        "campuses": ["North Campus"],
        "excluded": ["Old Hall"],
    }

    # 4a. ?scope=org without x-stategov-acting-org fails closed (403) and touches nothing.
    r4_denied = svc_client.put(
        "/api/service/follows/groups/my-water/alerts?scope=org",
        headers=_svc_headers(user_a),
        json={"mode": "off"},
    )
    assert r4_denied.status_code == 403
    assert r4_denied.json()["detail"]["code"] == "org_membership_required"

    # 4b. Turning alerts off (default scope=user) clears stages/campuses/excluded on user_a only.
    r4 = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_a),
        json={"mode": "off"},
    )
    assert r4.status_code == 200
    assert r4.json() == {"mode": "off", "stages": [], "campuses": [], "excluded": []}

    # 5. Cross-user & cross-org isolation: user_b and org_id rows are completely untouched.
    rows = await _exec(
        "SELECT tenant_key, mode, stages, campuses, excluded "
        "FROM tenant_watch_group_alerts WHERE watchlist_id = 'my-water' "
        "AND tenant_key = ANY($1::text[])",
        [f"user:{user_b}", f"org:{org_id}"],
    )
    assert len(rows) == 2
    for row in rows:
        assert row["mode"] == "stages"
        assert list(row["stages"]) == ["hearing"]
        assert list(row["campuses"]) == ["North Campus"]
        assert list(row["excluded"]) == ["Old Hall"]

    # 6. Acting org enforcement on group alerts: non-member refused, member allowed, AI-blocked refused.
    memberships = {(org_id, user_a): "editor"}

    async def _fake_role(oid: str, uid: str, *, fresh: bool = False):
        return memberships.get((oid, uid))

    monkeypatch.setattr(org_roles, "clerk_member_role", _fake_role)

    # Non-member (user_b claiming org_id) -> 403.
    denied = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_b, org=org_id),
        json={"mode": "off"},
    )
    assert denied.status_code == 403
    assert denied.json()["detail"]["code"] == "org_membership_required"

    # Member (user_a with org_id) succeeds and writes ONLY user_a's personal group.
    ok = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_a, org=org_id),
        json={"mode": "stages", "stages": ["hearing"]},
    )
    assert ok.status_code == 200
    assert ok.json()["mode"] == "stages"

    # Org AI connectors disabled -> 403 ai_connectors_blocked.
    await _exec(
        "INSERT INTO org_ai_settings (tenant_key, ai_connectors_enabled) VALUES ($1, false)",
        f"org:{org_id}",
    )
    blocked = svc_client.put(
        "/api/service/follows/groups/my-water/alerts",
        headers=_svc_headers(user_a, org=org_id),
        json={"mode": "off"},
    )
    assert blocked.status_code == 403
    assert blocked.json() == {"code": "ai_connectors_blocked"}


def test_clerk_session_cannot_bypass_service_routes(svc_client):
    """A Clerk session override does not authenticate service routes."""
    uid = _new_user_id()

    async def _claims() -> dict:
        return {"sub": uid}

    app.dependency_overrides[get_clerk_claims] = _claims
    try:
        for method, path, body in (
            ("GET", f"/api/service/legislator-link/{uid}", None),
            ("GET", "/api/service/alert-policy", None),
            ("PATCH", "/api/service/alert-policy", {"preset": "quiet"}),
            ("PUT", "/api/service/follows/groups/my-water/alerts", {"mode": "off"}),
        ):
            kwargs = {"json": body} if body is not None else {}
            r = svc_client.request(
                method, path, headers={"authorization": "Bearer fake-jwt"}, **kwargs
            )
            assert r.status_code == 401
    finally:
        app.dependency_overrides.pop(get_clerk_claims, None)
