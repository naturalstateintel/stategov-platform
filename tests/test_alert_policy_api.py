"""Alert policy routes (api/alert_policy.py) and the legacy preference shims.

Covers the spec's acceptance cases: an org lock refuses a member edit whole
with 403 rule_locked_by_org, an admin lock on one member, consent gates shown
beside locks, validation 422s, audit events (and none for a no-op), the member
list, phone masking, and `/me/preferences` + `/email/preferences` staying in
step with the unified policy while one-click unsubscribe always succeeds.
"""

from __future__ import annotations

import json
import uuid
from typing import Annotated

import asyncpg
import pytest
import pytest_asyncio
from fastapi import Depends
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform import org_roles
from legtrack_platform.api import follows
from legtrack_platform.auth import get_clerk_claims, get_optional_claims, get_or_create_user
from legtrack_platform.db import get_session
from legtrack_platform.email_links import (
    PURPOSE_PREFERENCES,
    PURPOSE_UNSUBSCRIBE,
    sign_email_token,
)
from legtrack_platform.main import app
from legtrack_platform.models import User
from tests.conftest import TEST_DB_DSN

URL_ME = "/api/me/alert-policy"
URL_ORG = "/api/org/alert-policy"
URL_MEMBERS = "/api/org/members/alert-policies"


# What each test made, removed again after it so the legacy notifier's own
# tests never see these users or policies.
_MADE: dict[str, list] = {"runs": [], "users": [], "emails": []}


def _run() -> str:
    token = uuid.uuid4().hex[:10]
    _MADE["runs"].append(token)
    return token


async def _q(sql: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(sql, *args)
    finally:
        await conn.close()


async def _seed_user(clerk_id: str, email: str | None = None, **kw) -> uuid.UUID:
    uid = uuid.uuid4()
    await _q(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled, email_event_cadences) "
        "VALUES ($1, $2, $3, $4, $5::jsonb)",
        uid,
        clerk_id,
        email,
        kw.get("email_enabled", True),
        json.dumps(kw.get("cadences", {})),
    )
    _MADE["users"].append(uid)
    if email:
        _MADE["emails"].append(email)
    return uid


@pytest_asyncio.fixture(autouse=True)
async def _cleanup():
    """Put the shared test account back and remove what the test made."""
    before = await _q(
        "SELECT email_enabled, email_event_cadences FROM users "
        "WHERE clerk_user_id = 'user_test_123'"
    )
    yield
    made = {k: list(v) for k, v in _MADE.items()}
    for v in _MADE.values():
        v.clear()
    tenants = [f"org:org_{t}" for t in made["runs"]]
    users = made["users"]
    await _q(
        "DELETE FROM org_alert_policies WHERE tenant_key = ANY($1::text[]) "
        "OR updated_by = ANY($2::uuid[])",
        tenants,
        users,
    )
    await _q(
        "DELETE FROM user_alert_policies WHERE tenant_key = ANY($1::text[]) "
        "OR updated_by = ANY($2::uuid[]) OR user_id = ANY($2::uuid[]) "
        "OR user_id = (SELECT id FROM users WHERE clerk_user_id = 'user_test_123')",
        tenants,
        users,
    )
    await _q("DELETE FROM email_suppressions WHERE email = ANY($1::text[])", made["emails"])
    await _q("DELETE FROM users WHERE id = ANY($1::uuid[])", users)
    if before:
        await _q(
            "UPDATE users SET email_enabled = $1, email_event_cadences = $2 "
            "WHERE clerk_user_id = 'user_test_123'",
            before[0]["email_enabled"],
            before[0]["email_event_cadences"],
        )


@pytest.fixture
def org_ctx(endpoint_client, monkeypatch):
    """Sign requests in as a Clerk user, optionally in an org; Clerk's member
    roles and member list come from `roles`."""
    who: dict = {}
    roles: dict[str, str] = {}

    async def _claims() -> dict:
        return dict(who)

    async def _role(_org, user):
        return roles.get(user)

    async def _members(_org):
        return (
            [
                {"user_id": u, "name": u, "email": f"{u}@example.com", "role": r}
                for u, r in sorted(roles.items())
            ],
            True,
        )

    async def _none(*_a):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _role)
    monkeypatch.setattr(org_roles, "clerk_org_members", _members)
    monkeypatch.setattr(org_roles, "clerk_org_name", _none)
    app.dependency_overrides[get_clerk_claims] = _claims

    class Ctx:
        client = endpoint_client
        members = roles

        @staticmethod
        def sign_in(sub: str, org: str | None = None, role: str = "org:member"):
            who.clear()
            who["sub"] = sub
            if org:
                who["org_id"] = org
                who["org_role"] = role
            return endpoint_client

    yield Ctx
    app.dependency_overrides.pop(get_clerk_claims, None)
    app.dependency_overrides.pop(get_optional_claims, None)


def _no_store(r) -> None:
    assert r.headers["cache-control"] == "private, no-store"


async def _audit_rows(tk: str, action: str) -> list:
    return await _q(
        "SELECT actor_id, object_id, detail FROM org_audit_events "
        "WHERE tenant_key = $1 AND action = $2 ORDER BY id",
        tk,
        action,
    )


# ── /me/alert-policy ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_personal_policy_reads_legacy_email_map(org_ctx):
    sub = f"user_p{_run()}"
    await _seed_user(sub, f"{sub}@example.com", cadences={"hearing_scheduled": "immediate"})
    r = org_ctx.sign_in(sub).get(URL_ME)
    assert r.status_code == 200
    _no_store(r)
    body = r.json()
    assert body["tenant_key"] is None
    assert body["rules"]["hearings"]["email"]["cadence"] == "immediate"
    assert body["rules"]["agendas"]["email"]["cadence"] == "off"
    assert body["rules"]["hearings"]["in_app"]["cadence"] == "immediate"
    assert body["digest_schedule"]["frequency"] == "daily"
    assert body["channels"]["sms"]["blocked_reason"] == "no_verified_phone"
    assert body["channels"]["push"]["blocked_reason"] == "no_push_device"
    assert body["push_device_count"] == 0
    assert body["can_manage_org"] is False
    assert body["catalog"]["categories"][0]["key"] == "agendas"


@pytest.mark.asyncio
async def test_personal_patch_mirrors_email_to_legacy_map(org_ctx):
    sub = f"user_m{_run()}"
    uid = await _seed_user(sub, f"{sub}@example.com")
    client = org_ctx.sign_in(sub)
    r = client.patch(URL_ME, json={"rules": {"bill_moves": {"email": "digest"}}})
    assert r.status_code == 200, r.text
    assert r.json()["rules"]["bill_moves"]["email"]["source"] == "user_override"
    (row,) = await _q("SELECT email_event_cadences FROM users WHERE id = $1", uid)
    cadences = json.loads(row["email_event_cadences"])
    assert cadences["status_changed"] == "daily"
    assert cadences["vote_recorded"] == "daily"
    # A weekly schedule moves digest rows to the weekly legacy cadence.
    r = client.patch(URL_ME, json={"digest_schedule": {"frequency": "weekly"}})
    assert r.status_code == 200, r.text
    (row,) = await _q("SELECT email_event_cadences FROM users WHERE id = $1", uid)
    assert json.loads(row["email_event_cadences"])["status_changed"] == "weekly"


@pytest.mark.asyncio
async def test_org_lock_refuses_member_edit_atomically(org_ctx):
    """Acceptance 1: an org-locked rule refuses the whole member write."""
    org, admin, member = f"org_{_run()}", f"user_a{_run()}", f"user_b{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    member_id = await _seed_user(member, f"{member}@example.com")
    org_ctx.members.update({admin: "admin", member: "editor"})
    r = org_ctx.sign_in(admin, org, "org:admin").patch(
        URL_ORG, json={"rules": {"hearings": {"email": {"cadence": "immediate", "locked": True}}}}
    )
    assert r.status_code == 200, r.text
    _no_store(r)
    assert r.json()["rules"]["hearings"]["email"] == {
        "cadence": "immediate",
        "source": "org_locked",
        "locked": True,
    }

    client = org_ctx.sign_in(member, org)
    r = client.patch(
        URL_ME,
        json={"rules": {"hearings": {"email": "off"}, "topics": {"email": "immediate"}}},
    )
    assert r.status_code == 403
    _no_store(r)
    assert r.json()["code"] == "rule_locked_by_org"
    assert r.json()["locked_paths"] == ["rules.hearings.email"]
    assert await _q("SELECT 1 FROM user_alert_policies WHERE user_id = $1", member_id) == []

    body = client.get(URL_ME).json()
    assert body["rules"]["hearings"]["email"]["locked"] is True
    assert body["rules"]["hearings"]["email"]["source"] == "org_locked"
    assert body["locked_count"] == 1
    # The unlocked edit alone goes through.
    r = client.patch(URL_ME, json={"rules": {"topics": {"email": "immediate"}}})
    assert r.status_code == 200
    assert r.json()["rules"]["topics"]["email"]["source"] == "user_override"


@pytest.mark.asyncio
async def test_consent_gate_shown_beside_org_lock(org_ctx):
    """Acceptance 3: a suppressed address keeps the lock but is not deliverable."""
    org, admin, member = f"org_{_run()}", f"user_a{_run()}", f"user_c{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    await _seed_user(member, f"{member}@example.com")
    await _q(
        "INSERT INTO email_suppressions (email, source) VALUES ($1, 'test')",
        f"{member}@example.com",
    )
    org_ctx.members.update({admin: "admin", member: "editor"})
    org_ctx.sign_in(admin, org, "org:admin").patch(
        URL_ORG, json={"rules": {"hearings": {"email": {"cadence": "immediate", "locked": True}}}}
    )
    cell = org_ctx.sign_in(member, org).get(URL_ME).json()["rules"]["hearings"]["email"]
    assert cell == {
        "cadence": "immediate",
        "source": "org_locked",
        "locked": True,
        "deliverable": False,
        "blocked_reason": "email_suppressed",
    }
    listing = org_ctx.sign_in(admin, org, "org:admin").get(URL_MEMBERS).json()
    row = next(m for m in listing["members"] if m["user_id"] == member)
    assert row["channels"]["email"] == {
        "ready": False,
        "blocked": True,
        "blocked_reason": "email_suppressed",
    }


@pytest.mark.parametrize(
    ("body", "path"),
    [
        ({"rules": {"nope": {"email": "off"}}}, "rules.nope"),
        ({"rules": {"hearings": {"fax": "off"}}}, "rules.hearings.fax"),
        ({"rules": {"hearings": {"email": "loud"}}}, "rules.hearings.email"),
        ({"rules": {"hearings": {"in_app": "digest"}}}, "rules.hearings.in_app"),
        ({"digest_schedule": {"timezone": "Not/AZone"}}, "digest_schedule.timezone"),
        ({"digest_schedule": {"times": ["7:30"]}}, "digest_schedule.times"),
        ({"digest_schedule": {"frequency": "weekly", "weekday": 9}}, "digest_schedule.weekday"),
        ({}, "body"),
        ({"preset": None}, "preset"),
        ({"preset": "loud"}, "preset"),
    ],
)
@pytest.mark.asyncio
async def test_invalid_me_patches_are_422(org_ctx, body, path):
    sub = f"user_v{_run()}"
    await _seed_user(sub, f"{sub}@example.com")
    r = org_ctx.sign_in(sub).patch(URL_ME, json=body)
    assert r.status_code == 422, r.text
    assert r.json()["code"] == "invalid_policy"
    assert r.json()["path"].startswith(path)


@pytest.mark.asyncio
async def test_unknown_body_field_is_422(org_ctx):
    sub = f"user_u{_run()}"
    await _seed_user(sub, f"{sub}@example.com")
    assert org_ctx.sign_in(sub).patch(URL_ME, json={"bogus": 1}).status_code == 422


@pytest.mark.asyncio
async def test_stale_revision_is_409(org_ctx):
    sub = f"user_s{_run()}"
    await _seed_user(sub, f"{sub}@example.com")
    client = org_ctx.sign_in(sub)
    assert client.patch(URL_ME, json={"preset": "quiet", "revision": 0}).status_code == 200
    r = client.patch(URL_ME, json={"preset": "daily_brief", "revision": 0})
    assert r.status_code == 409


# ── /org/alert-policy ─────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_org_policy_read_by_member_write_by_admin_only(org_ctx):
    org, admin, member = f"org_{_run()}", f"user_a{_run()}", f"user_d{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    await _seed_user(member, f"{member}@example.com")
    org_ctx.members.update({admin: "admin", member: "editor"})
    r = org_ctx.sign_in(member, org).get(URL_ORG)
    assert r.status_code == 200
    _no_store(r)
    assert r.json()["can_manage"] is False
    assert r.json()["revision"] == 0
    r = org_ctx.sign_in(member, org).patch(URL_ORG, json={"preset": "quiet"})
    assert r.status_code == 403
    assert org_ctx.sign_in(member).get(URL_ORG).status_code == 403  # personal workspace
    for url in (URL_MEMBERS, f"/api/org/members/{admin}/alert-policy"):
        assert org_ctx.sign_in(member, org).get(url).status_code == 403


@pytest.mark.asyncio
async def test_org_patch_audits_changes_and_noop_writes_nothing(org_ctx):
    org, admin = f"org_{_run()}", f"user_a{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    org_ctx.members[admin] = "owner"
    client = org_ctx.sign_in(admin, org, "org:admin")
    patch = {
        "rules": {"agendas": {"email": {"cadence": "immediate", "locked": True}}},
        "digest_schedule": {"frequency": "twice_daily", "times": ["08:00", "17:00"]},
    }
    r = client.patch(URL_ORG, json=patch)
    assert r.status_code == 200, r.text
    assert r.json()["revision"] == 1
    assert r.json()["digest_schedule"]["frequency"] == "twice_daily"
    rows = await _audit_rows(f"org:{org}", "org.alerts.policy_updated")
    assert len(rows) == 1
    assert rows[0]["actor_id"] == admin
    detail = json.loads(rows[0]["detail"])
    assert detail["org"] == f"org:{org}"
    assert detail["at"].endswith("+00:00")
    paths = {c["path"]: c for c in detail["changes"]}
    assert paths["rules.agendas.email.locked"] == {
        "path": "rules.agendas.email.locked",
        "before": None,
        "after": True,
    }
    assert "digest_schedule.frequency" in paths

    r = client.patch(URL_ORG, json=patch)
    assert r.status_code == 200
    assert r.json()["revision"] == 1
    assert len(await _audit_rows(f"org:{org}", "org.alerts.policy_updated")) == 1


@pytest.mark.asyncio
async def test_org_patch_validates(org_ctx):
    org, admin = f"org_{_run()}", f"user_a{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    org_ctx.members[admin] = "admin"
    client = org_ctx.sign_in(admin, org, "org:admin")
    assert client.patch(URL_ORG, json={}).status_code == 422
    assert client.patch(URL_ORG, json={"rules": {"team": {"in_app": "digest"}}}).status_code == 422
    assert (
        client.patch(URL_ORG, json={"digest_schedule": {"timezone": "Nowhere"}}).status_code == 422
    )


# ── /org/members ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_admin_member_override_lock_list_and_mask(org_ctx):
    """Acceptance 2: an admin-locked member cell; list statuses; masked phone."""
    org = f"org_{_run()}"
    admin, lead, quiet = f"user_a{_run()}", f"user_l{_run()}", f"user_q{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    lead_id = await _seed_user(lead, f"{lead}@example.com")
    await _seed_user(quiet, f"{quiet}@example.com")
    await _q(
        "INSERT INTO user_sms_channels (user_id, phone_e164, verified_at, opted_in_at) "
        "VALUES ($1, '+15015551234', now(), now())",
        lead_id,
    )
    org_ctx.members.update({admin: "admin", lead: "editor", quiet: "viewer"})
    admin_client = org_ctx.sign_in(admin, org, "org:admin")
    url = f"/api/org/members/{lead}/alert-policy"
    r = admin_client.patch(
        url, json={"rules": {"hearings": {"sms": {"cadence": "immediate", "locked": True}}}}
    )
    assert r.status_code == 200, r.text
    _no_store(r)
    body = r.json()
    assert body["rules"]["hearings"]["sms"]["source"] == "admin_locked"
    assert body["rules"]["hearings"]["sms"]["deliverable"] is True
    assert body["channels"]["sms"]["phone_masked"] == "***-***-1234"
    assert "+15015551234" not in r.text
    assert body["status"] == "admin_set"

    audit = await _audit_rows(f"org:{org}", "org.alerts.member_policy_updated")
    assert len(audit) == 1
    detail = json.loads(audit[0]["detail"])
    assert detail["target_user_id"] == lead
    assert audit[0]["object_id"] == lead
    # A repeat is a no-op: no second event.
    admin_client.patch(
        url, json={"rules": {"hearings": {"sms": {"cadence": "immediate", "locked": True}}}}
    )
    assert len(await _audit_rows(f"org:{org}", "org.alerts.member_policy_updated")) == 1

    # The member cannot change what the admin locked.
    r = org_ctx.sign_in(lead, org).patch(URL_ME, json={"rules": {"hearings": {"sms": "off"}}})
    assert r.status_code == 403
    assert r.json()["locked_paths"] == ["rules.hearings.sms"]

    listing = org_ctx.sign_in(admin, org, "org:admin").get(URL_MEMBERS)
    assert listing.status_code == 200
    _no_store(listing)
    by_id = {m["user_id"]: m for m in listing.json()["members"]}
    assert by_id[lead]["status"] == "admin_set"
    assert by_id[lead]["locked_count"] == 1
    assert by_id[lead]["channels"]["sms"]["ready"] is True
    assert by_id[quiet]["status"] == "inheriting"
    assert by_id[quiet]["channels"]["sms"]["blocked_reason"] == "no_verified_phone"

    # A member who edits their own unlocked cell reads as custom.
    org_ctx.sign_in(quiet, org).patch(URL_ME, json={"preset": "quiet"})
    listing = org_ctx.sign_in(admin, org, "org:admin").get(URL_MEMBERS).json()
    assert {m["user_id"]: m for m in listing["members"]}[quiet]["status"] == "custom"


@pytest.mark.asyncio
async def test_admin_cannot_bypass_org_lock_for_a_member(org_ctx):
    org, admin, member = f"org_{_run()}", f"user_a{_run()}", f"user_e{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    await _seed_user(member, f"{member}@example.com")
    org_ctx.members.update({admin: "admin", member: "editor"})
    client = org_ctx.sign_in(admin, org, "org:admin")
    client.patch(
        URL_ORG, json={"rules": {"team": {"email": {"cadence": "immediate", "locked": True}}}}
    )
    r = client.patch(
        f"/api/org/members/{member}/alert-policy", json={"rules": {"team": {"email": "off"}}}
    )
    assert r.status_code == 403
    assert r.json()["code"] == "rule_locked_by_org"


@pytest.mark.asyncio
async def test_member_endpoints_404_for_non_members(org_ctx):
    org, admin = f"org_{_run()}", f"user_a{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    org_ctx.members[admin] = "admin"
    client = org_ctx.sign_in(admin, org, "org:admin")
    assert client.get("/api/org/members/user_stranger/alert-policy").status_code == 404
    assert client.get(f"/api/org/members/{uuid.uuid4()}/alert-policy").status_code == 404


# ── Legacy shims ──────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_me_preferences_refuses_an_org_locked_email_row(org_ctx):
    """PATCH /me/preferences mirrors into the policy and honours org locks."""
    org, admin = f"org_{_run()}", f"user_a{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    org_ctx.members.update({admin: "admin", "user_test_123": "editor"})
    org_ctx.sign_in(admin, org, "org:admin").patch(
        URL_ORG, json={"rules": {"hearings": {"email": {"cadence": "immediate", "locked": True}}}}
    )
    client = org_ctx.client

    # The account loaded in the request's own session, as the real dependency does.
    async def _user_in_session(db: Annotated[AsyncSession, Depends(get_session)]) -> User:
        return (
            await db.execute(select(User).where(User.clerk_user_id == "user_test_123"))
        ).scalar_one()

    app.dependency_overrides[get_or_create_user] = _user_in_session

    async def _personal():
        return None

    app.dependency_overrides[get_optional_claims] = _personal
    r = client.patch(
        "/api/me/preferences", json={"email_event_cadences": {"hearing_scheduled": "immediate"}}
    )
    assert r.status_code == 200, r.text

    async def _in_org():
        return {"sub": "user_test_123", "org_id": org, "org_role": "org:member"}

    app.dependency_overrides[get_optional_claims] = _in_org
    r = client.patch(
        "/api/me/preferences",
        json={"email_event_cadences": {"hearing_scheduled": "off", "status_changed": "daily"}},
    )
    assert r.status_code == 403
    assert r.json()["code"] == "rule_locked_by_org"
    assert r.json()["locked_paths"] == ["rules.hearings.email"]
    (row,) = await _q(
        "SELECT email_event_cadences FROM users WHERE clerk_user_id = 'user_test_123'"
    )
    assert json.loads(row["email_event_cadences"]).get("hearing_scheduled") == "immediate"

    # An unlocked change goes through and lands in both workspaces' policy.
    r = client.patch(
        "/api/me/preferences",
        json={
            "email_event_cadences": {"hearing_scheduled": "immediate", "status_changed": "daily"}
        },
    )
    assert r.status_code == 200, r.text
    rows = await _q(
        "SELECT p.tenant_key, p.rules FROM user_alert_policies p JOIN users u ON u.id = p.user_id "
        "WHERE u.clerk_user_id = 'user_test_123' AND (p.tenant_key IS NULL OR p.tenant_key = $1)",
        f"org:{org}",
    )
    by_tk = {r["tenant_key"]: json.loads(r["rules"]) for r in rows}
    assert by_tk[None]["bill_moves"]["email"]["cadence"] == "digest"
    assert by_tk[f"org:{org}"]["bill_moves"]["email"]["cadence"] == "digest"


@pytest.mark.asyncio
async def test_email_preferences_page_honours_locks_and_unsubscribe_always_works(org_ctx):
    org = f"org_{_run()}"
    sub = f"user_f{_run()}"
    email = f"{sub}@example.com"
    uid = await _seed_user(sub, email, cadences={"hearing_scheduled": "immediate"})
    await _q(
        "INSERT INTO org_alert_policies (tenant_key, rules) VALUES ($1, $2::jsonb)",
        f"org:{org}",
        json.dumps({"hearings": {"email": {"cadence": "immediate", "locked": True}}}),
    )
    await _q(
        "INSERT INTO user_alert_policies (user_id, tenant_key) VALUES ($1, $2)", uid, f"org:{org}"
    )
    client = org_ctx.client
    token = sign_email_token(email, PURPOSE_PREFERENCES)
    rows = {
        "row_agendas": "off",
        "row_hearings": "off",
        "row_documents": "off",
        "row_bill_moves": "off",
        "row_amendments": "off",
        "row_topics": "off",
    }
    r = client.post(f"/api/email/preferences?token={token}", data={"action": "save", **rows})
    assert r.status_code == 403
    assert "locked" in r.text
    (row,) = await _q("SELECT email_event_cadences FROM users WHERE id = $1", uid)
    assert json.loads(row["email_event_cadences"]) == {"hearing_scheduled": "immediate"}

    r = client.post(
        f"/api/email/preferences?token={token}",
        data={"action": "save", **rows, "row_hearings": "immediate", "row_topics": "daily"},
    )
    assert r.status_code == 200, r.text
    (row,) = await _q(
        "SELECT rules FROM user_alert_policies WHERE user_id = $1 AND tenant_key IS NULL", uid
    )
    assert json.loads(row["rules"])["topics"]["email"]["cadence"] == "digest"

    # One-click unsubscribe never consults a lock.
    r = client.post(f"/api/email/unsubscribe?token={sign_email_token(email, PURPOSE_UNSUBSCRIBE)}")
    assert r.status_code == 200
    assert await _q("SELECT 1 FROM email_suppressions WHERE lower(email) = $1", email)


@pytest.mark.asyncio
async def test_org_patch_mirrors_email_preset_and_rules_to_legacy_map(org_ctx):
    """Org-workspace saves still mirror the 6 legacy notifier categories onto
    `users.email_event_cadences` — even when `before` came from system default
    Daily Brief while the legacy column still held all-immediate values."""
    org, member = f"org_{_run()}", f"user_om{_run()}"
    all_immediate = {
        "agenda_published": "immediate",
        "agenda_revised": "immediate",
        "agenda_changed": "immediate",
        "hearing_scheduled": "immediate",
        "document_added": "immediate",
        "document_removed": "immediate",
        "document_revised": "immediate",
        "fiscal_impact_posted": "immediate",
        "status_changed": "immediate",
        "important_action": "immediate",
        "vote_recorded": "immediate",
        "recommended_for_study": "immediate",
        "amendment_filed": "immediate",
        "agenda_amendment": "immediate",
        "topic_match": "immediate",
    }
    uid = await _seed_user(member, f"{member}@example.com", cadences=all_immediate)
    org_ctx.members[member] = "editor"
    client = org_ctx.sign_in(member, org)

    # Non-email patch must leave legacy email_event_cadences untouched.
    r = client.patch(URL_ME, json={"rules": {"documents": {"in_app": "off"}}})
    assert r.status_code == 200, r.text
    (row,) = await _q("SELECT email_event_cadences FROM users WHERE id = $1", uid)
    assert json.loads(row["email_event_cadences"]) == all_immediate

    # Applying Daily Brief in an org workspace mirrors documents off + others daily.
    r = client.patch(URL_ME, json={"preset": "daily_brief"})
    assert r.status_code == 200, r.text
    (row,) = await _q("SELECT email_event_cadences FROM users WHERE id = $1", uid)
    cadences = json.loads(row["email_event_cadences"])
    assert "document_added" not in cadences
    assert "document_revised" not in cadences
    assert "fiscal_impact_posted" not in cadences
    assert cadences["hearing_scheduled"] == "immediate"
    assert cadences["status_changed"] == "daily"
    assert cadences["agenda_published"] == "daily"
    assert cadences["topic_match"] == "daily"
    # Post-legacy categories stay scoped to the org policy row.
    assert "watchlist_bill_added" not in cadences
    assert "new_bill_filed" not in cadences


@pytest.mark.asyncio
async def test_admin_member_patch_does_not_overwrite_member_global_legacy_map(org_ctx):
    org, admin, member = f"org_{_run()}", f"user_a{_run()}", f"user_m{_run()}"
    await _seed_user(admin, f"{admin}@example.com")
    member_id = await _seed_user(
        member,
        f"{member}@example.com",
        cadences={"document_added": "immediate", "document_revised": "immediate"},
    )
    org_ctx.members.update({admin: "admin", member: "editor"})
    r = org_ctx.sign_in(admin, org, "org:admin").patch(
        f"/api/org/members/{member}/alert-policy",
        json={"rules": {"documents": {"email": "off"}}},
    )
    assert r.status_code == 200, r.text
    (row,) = await _q("SELECT email_event_cadences FROM users WHERE id = $1", member_id)
    cadences = json.loads(row["email_event_cadences"])
    assert cadences.get("document_added") == "immediate"
    assert cadences.get("document_revised") == "immediate"


@pytest.mark.asyncio
@pytest.mark.parametrize("choice", [
    {"rules": {"amendments": {"in_app": "off"}}},
    {"digest_schedule": {"frequency": "weekly"}},
])
async def test_review_notice_requires_a_personal_choice_before_rollout(org_ctx, choice):
    sub = f"user_notice{_run()}"
    uid = await _seed_user(sub, f"{sub}@example.com")
    client = org_ctx.sign_in(sub)

    def eligible():
        return client.get(URL_ME).json()["review_previous_alerts"]

    assert eligible() is False  # legacy email defaults alone are not evidence
    assert client.patch(URL_ME, json=choice).status_code == 200
    await _q("UPDATE user_alert_policies SET updated_at='2026-12-14' WHERE user_id=$1", uid)
    assert eligible() is False
    await _q("UPDATE user_alert_policies SET updated_at='2026-12-12' WHERE user_id=$1", uid)
    assert eligible() is True
    await _q("UPDATE user_alert_policies SET updated_by=NULL WHERE user_id=$1", uid)
    assert eligible() is False
    await _q(
        "UPDATE user_alert_policies SET updated_by=$1, rules='{}', digest_schedule=NULL "
        "WHERE user_id=$1", uid,
    )
    assert eligible() is False
