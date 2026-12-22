"""Organization member admin (api/org_members.py, clerk_admin.py): invitations,
role changes, removal, one-time sign-in links and the access roster.

Clerk's Backend API is a fake served through httpx.MockTransport, so every
request the routes make (path, method, body) is checked against what Clerk
expects, and the guards are exercised against a real member list.
"""

from __future__ import annotations

import json
import secrets
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import asyncpg
import httpx
import pytest

from legtrack_platform import org_roles
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from legtrack_platform.org_mail import send as org_mail_send
from tests.conftest import TEST_DB_DSN

SECRET = "sk_test_fake_member_admin"
_RealAsyncClient = httpx.AsyncClient
# The roles Clerk accepts without the paid custom-roles add-on. Production
# answers 402 unsupported_features org:roles for anything else (org:viewer).
PLAN_ROLES = ("org:admin", "org:member")



async def _seed(run: str) -> dict:
    session_code = f"R{run[:8]}"
    sess, bill = uuid.uuid4(), uuid.uuid4()
    measure = f"HB{1_000_000 + int(run[:5], 16)}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2026,'regular',$3)",
            sess, session_code, "Roster Test Session",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,'H','HB',$4,'An act for the House')",
            bill, sess, measure, int(measure[2:]),
        )
    finally:
        await conn.close()
    return {"session": session_code, "measure": measure, "bill": bill}


def _run() -> str:
    return uuid.uuid4().hex[:10]


class FakeClerk:
    """Just enough of Clerk's Backend API for the member admin routes."""

    def __init__(self) -> None:
        self.orgs: dict[str, dict] = {}
        self.users: dict[str, dict] = {}
        self.calls: list[tuple[str, str, dict | None]] = []
        self.tokens: list[str] = []
        self.fail_members = False
        self.unverified: set[str] = set()
        # email -> (HTTP status, Clerk error code) for an invitation Clerk refuses.
        self.invite_errors: dict[str, tuple[int, str]] = {}

    def add_user(self, uid: str, first: str, last: str, email: str) -> None:
        self.users[uid] = {"first_name": first, "last_name": last, "email": email,
                           "last_active_at": 1_780_000_000_000}

    def add_org(self, org: str, name: str = "Sample Firm") -> None:
        self.orgs[org] = {"name": name, "members": {}, "invitations": {}, "meta": {}}

    def join(self, org: str, uid: str, role: str) -> None:
        self.orgs[org]["members"][uid] = role

    def _membership(self, org: str, uid: str) -> dict:
        u = self.users[uid]
        return {
            "object": "organization_membership",
            "created_at": 1_780_000_000_000,
            "role": self.orgs[org]["members"][uid],
            "public_metadata": dict(self.orgs[org]["meta"].get(uid) or {}),
            "organization": {"id": org},
            "public_user_data": {
                "user_id": uid, "first_name": u["first_name"], "last_name": u["last_name"],
                "identifier": u["email"],
            },
        }

    def handle(self, request: httpx.Request) -> httpx.Response:
        if request.headers.get("authorization") != f"Bearer {SECRET}":
            return httpx.Response(401, json={"errors": [{"code": "unauthorized"}]})
        body = json.loads(request.content) if request.content else None
        path = request.url.path
        self.calls.append((request.method, path, body))
        parts = path.strip("/").split("/")[1:]  # drop "v1"
        q = request.url.params
        m = request.method

        if parts[:1] == ["sign_in_tokens"] and m == "POST":
            tok = "sit_secret_" + secrets.token_urlsafe(16)
            self.tokens.append(tok)
            return httpx.Response(200, json={"id": f"sit_{len(self.tokens)}", "token": tok,
                                             "status": "pending", "user_id": body["user_id"],
                                             "url": f"https://clerk.example/accept?ticket={tok}"})
        if parts[:1] == ["users"] and len(parts) == 1 and m == "GET":
            ids = q.get_list("user_id")
            return httpx.Response(200, json=[
                {"id": i, "last_active_at": self.users[i]["last_active_at"]}
                for i in ids if i in self.users
            ])
        if parts[:1] == ["users"] and len(parts) == 2 and parts[1] in self.users:
            status = "unverified" if parts[1] in self.unverified else "verified"
            return httpx.Response(200, json={
                "id": parts[1], "created_at": 1_780_000_000_000,
                "email_addresses": [{"email_address": self.users[parts[1]]["email"],
                                     "verification": {"status": status}}],
            })
        if parts[:1] == ["users"] and parts[2:] == ["organization_memberships"]:
            uid = parts[1]
            data = [self._membership(o, uid) for o, v in self.orgs.items() if uid in v["members"]]
            return httpx.Response(200, json={"data": data, "total_count": len(data)})
        if parts[:1] != ["organizations"] or len(parts) < 2 or parts[1] not in self.orgs:
            return httpx.Response(404, json={"errors": [{"code": "resource_not_found"}]})
        org = parts[1]
        o = self.orgs[org]
        rest = parts[2:]
        if not rest and m == "GET":
            return httpx.Response(200, json={"id": org, "name": o["name"]})
        if rest == ["memberships"] and m == "GET":
            if self.fail_members:
                return httpx.Response(500, json={"errors": [{"code": "internal"}]})
            ids = [u for u in o["members"] if not q.get("user_id") or u == q.get("user_id")]
            off, lim = int(q.get("offset", 0)), int(q.get("limit", 100))
            page = ids[off : off + lim]
            return httpx.Response(200, json={"data": [self._membership(org, u) for u in page],
                                             "total_count": len(ids)})
        if rest[:1] == ["memberships"] and rest[2:] == ["metadata"] and m == "PATCH":
            uid = rest[1]
            if uid not in o["members"]:
                return httpx.Response(404, json={"errors": [{"code": "resource_not_found"}]})
            meta = o["meta"].setdefault(uid, {})
            for k, v in (body.get("public_metadata") or {}).items():
                if v is None:
                    meta.pop(k, None)
                else:
                    meta[k] = v
            return httpx.Response(200, json=self._membership(org, uid))
        if rest[:1] == ["memberships"] and len(rest) == 2:
            uid = rest[1]
            if uid not in o["members"]:
                return httpx.Response(404, json={"errors": [{"code": "resource_not_found"}]})
            if m == "PATCH":
                if body["role"] not in PLAN_ROLES:
                    return httpx.Response(402, json={"errors": [{"code": "unsupported_features",
                                                                 "meta": {"unsupported_features": ["org:roles"]}}]})
                o["members"][uid] = body["role"]
                return httpx.Response(200, json=self._membership(org, uid))
            if m == "DELETE":
                out = self._membership(org, uid)
                del o["members"][uid]
                return httpx.Response(200, json=out)
        if rest == ["invitations"] and m == "GET":
            pending = [i for i in o["invitations"].values() if i["status"] == q.get("status", i["status"])]
            return httpx.Response(200, json={"data": pending, "total_count": len(pending)})
        if rest == ["invitations"] and m == "POST":
            if body["role"] not in PLAN_ROLES:
                return httpx.Response(402, json={"errors": [{"code": "unsupported_features",
                                                             "meta": {"unsupported_features": ["org:roles"]}}]})
            if body["email_address"] in self.invite_errors:
                st, code = self.invite_errors[body["email_address"]]
                return httpx.Response(st, json={"errors": [{"code": code,
                                                            "message": body["email_address"]}]})
            if any(i["email_address"] == body["email_address"] and i["status"] == "pending"
                   for i in o["invitations"].values()):
                return httpx.Response(400, json={"errors": [{"code": "duplicate_record",
                                                             "message": body["email_address"]}]})
            iid = f"orginv_{len(o['invitations']) + 1}{_run()}"
            inv = {"id": iid, "object": "organization_invitation", "organization_id": org,
                   "email_address": body["email_address"], "role": body["role"],
                   "public_metadata": body.get("public_metadata") or {},
                   "status": "pending", "created_at": 1_780_000_000_000,
                   "expires_at": 1_780_600_000_000, "url": "https://clerk.example/inv?ticket=x"}
            o["invitations"][iid] = inv
            return httpx.Response(200, json=inv)
        if len(rest) == 3 and rest[0] == "invitations" and rest[2] == "revoke" and m == "POST":
            inv = o["invitations"].get(rest[1])
            if inv is None:
                return httpx.Response(404, json={"errors": [{"code": "resource_not_found"}]})
            inv["status"] = "revoked"
            return httpx.Response(200, json=inv)
        return httpx.Response(404, json={"errors": [{"code": "resource_not_found"}]})


def _settings(monkeypatch, **env: str) -> None:
    for k, v in env.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()


@pytest.fixture
def clerk(monkeypatch):
    fake = FakeClerk()

    def client(*a, **kw):
        kw.pop("transport", None)
        return _RealAsyncClient(*a, transport=httpx.MockTransport(fake.handle), **kw)

    monkeypatch.setattr(httpx, "AsyncClient", client)
    _settings(monkeypatch, CLERK_SECRET_KEY=SECRET, CLERK_API_URL="https://api.clerk.test")
    org_roles.reset_caches()
    yield fake
    org_roles.reset_caches()
    for k in ("CLERK_SECRET_KEY", "CLERK_API_URL", "ORG_MAIL_MODE", "ORG_MAIL_KILL",
              "ORG_MAIL_NEW_KINDS_ONLY_TO", "RESEND_API_KEY", "ORG_MAIL_ONLY_TO"):
        monkeypatch.delenv(k, raising=False)
    get_settings.cache_clear()


@pytest.fixture
def as_caller(endpoint_client):
    who: dict = {}

    async def _claims() -> dict:
        if not who:
            from fastapi import HTTPException
            raise HTTPException(status_code=401, detail="Missing Authorization: Bearer token")
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None = None, role: str | None = "org:admin", **extra):
        who.clear()
        who.update(extra)
        who["sub"] = sub
        if org:
            who["org_id"] = org
            if role:
                who["org_role"] = role
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


@pytest.fixture
def firm(clerk):
    """An organization with one admin, one editor and one viewer."""
    run = _run()
    org = f"org_m{run}"
    ids = {
        "admin": f"user_adm{run}",
        "editor": f"user_edt{run}",
        "viewer": f"user_vwr{run}",
    }
    clerk.add_org(org)
    clerk.add_user(ids["admin"], "Ada", "Admin", f"ada.{run}@firm.example")
    clerk.add_user(ids["editor"], "Eli", "Editor", f"eli.{run}@firm.example")
    clerk.add_user(ids["viewer"], "Vic", "Viewer", f"vic.{run}@firm.example")
    clerk.join(org, ids["admin"], "org:admin")
    clerk.join(org, ids["editor"], "org:member")
    clerk.join(org, ids["viewer"], "org:viewer")
    return {"org": org, "run": run, **ids}


async def _sql(query: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


async def _events(org: str) -> list[dict]:
    rows = await _sql("SELECT * FROM org_audit_events WHERE tenant_key = $1 ORDER BY id", f"org:{org}")
    return [dict(r) | {"detail": json.loads(r["detail"]) if isinstance(r["detail"], str) else r["detail"]}
            for r in rows]


ADMIN_ROUTES = [
    ("GET", "/api/org/invitations", None),
    ("POST", "/api/org/invitations", {"email": "new.person@firm.example", "role": "editor"}),
    ("POST", "/api/org/invitations/orginv_123/revoke", None),
    ("PATCH", "/api/org/members/user_x/role", {"role": "viewer"}),
    ("DELETE", "/api/org/members/user_x", None),
    ("POST", "/api/org/members/user_x/signin-link", {"send_email": False}),
]
ALL_ROUTES = [*ADMIN_ROUTES, ("GET", "/api/org/access-roster", None)]


def _call(c, method: str, path: str, body):
    return c.request(method, path, json=body) if body is not None else c.request(method, path)


# ---------------------------------------------------------------------------
# Who may call
# ---------------------------------------------------------------------------


def test_every_route_needs_a_session(endpoint_client, clerk):
    for method, path, body in ALL_ROUTES:
        r = _call(endpoint_client, method, path, body)
        assert r.status_code == 401, (method, path, r.status_code)


def test_a_personal_workspace_gets_403(as_caller, clerk):
    c = as_caller(f"user_solo{_run()}")
    for method, path, body in ALL_ROUTES:
        r = _call(c, method, path, body)
        assert r.status_code == 403, (method, path)
        assert r.json()["detail"]["code"] == "org_required"
        assert r.headers["cache-control"] == "private, no-store"


def test_non_admins_get_403_on_admin_routes(as_caller, firm, clerk):
    for sub, role in ((firm["editor"], "org:member"), (firm["viewer"], "org:viewer")):
        c = as_caller(sub, firm["org"], role)
        for method, path, body in ADMIN_ROUTES:
            r = _call(c, method, path, body)
            assert r.status_code == 403, (role, method, path)
            assert r.json()["detail"]["code"] == "role"
    # Nothing reached Clerk's write endpoints.
    assert not [x for x in clerk.calls if x[0] in ("POST", "PATCH", "DELETE")]


def test_unconfigured_clerk_is_a_clean_503(as_caller, firm, monkeypatch):
    monkeypatch.setenv("CLERK_SECRET_KEY", "")
    get_settings.cache_clear()
    c = as_caller(firm["admin"], firm["org"])
    for method, path, body in ADMIN_ROUTES:
        r = _call(c, method, path, body)
        assert r.status_code == 503, (method, path, r.status_code)
        assert r.json()["detail"]["code"] == "clerk_not_configured"
        assert SECRET not in r.text


# ---------------------------------------------------------------------------
# Invitations
# ---------------------------------------------------------------------------


async def test_invite_list_and_revoke(as_caller, firm, clerk):
    c = as_caller(firm["admin"], firm["org"])
    for bad in (
        {"email": "not-an-email", "role": "editor"},
        {"email": "a@b", "role": "editor"},
        {"email": "ok@firm.example", "role": "owner"},
        {"email": "ok@firm.example", "role": "superuser"},
        {"role": "editor"},
    ):
        r = c.post("/api/org/invitations", json=bad)
        assert r.status_code == 422, bad
    assert not [x for x in clerk.calls if x[0] == "POST"]

    r = c.post("/api/org/invitations", json={"email": " New.Person@Firm.example ", "role": "member"})
    assert r.status_code == 201, r.text
    assert r.headers["cache-control"] == "private, no-store"
    inv = r.json()
    assert inv["email"] == "new.person@firm.example" and inv["role"] == "editor"
    assert inv["status"] == "pending" and "url" not in inv
    _, path, sent = next(x for x in clerk.calls if x[0] == "POST")
    assert path == f"/v1/organizations/{firm['org']}/invitations"
    assert sent == {
        "email_address": "new.person@firm.example",
        "role": "org:member",
        "inviter_user_id": firm["admin"],
        "redirect_url": get_settings().onboarding_invite_redirect_url,
    }
    r = c.post("/api/org/invitations", json={"email": "boss@firm.example", "role": "admin"})
    assert r.status_code == 201 and r.json()["clerk_role"] == "org:admin"

    # Clerk refuses a duplicate: 409 with a plain message and Clerk's code,
    # never Clerk's echoed message.
    r = c.post("/api/org/invitations", json={"email": "boss@firm.example", "role": "admin"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "invitation_exists"
    assert r.json()["detail"]["clerk_codes"] == ["duplicate_record"]
    assert "boss@firm.example" not in r.text

    r = c.get("/api/org/invitations")
    assert r.status_code == 200
    assert {i["email"] for i in r.json()["invitations"]} == {
        "new.person@firm.example", "boss@firm.example"}

    r = c.post(f"/api/org/invitations/{inv['id']}/revoke")
    assert r.status_code == 200 and r.json() == {"ok": True, "id": inv["id"]}
    _, path, sent = clerk.calls[-1]
    assert path == f"/v1/organizations/{firm['org']}/invitations/{inv['id']}/revoke"
    assert sent == {"requesting_user_id": firm["admin"]}
    assert [i["email"] for i in c.get("/api/org/invitations").json()["invitations"]] == [
        "boss@firm.example"]
    assert c.post("/api/org/invitations/orginv_nope/revoke").status_code == 404
    assert c.post("/api/org/invitations/bad%20id/revoke").status_code == 422

    events = await _events(firm["org"])
    assert [e["action"] for e in events] == [
        "invitation.created", "invitation.created", "invitation.revoked"]
    assert all(e["actor_id"] == firm["admin"] and e["actor_role"] == "admin" for e in events)
    assert events[0]["object_id"] == inv["id"]
    assert events[0]["detail"] == {"email": "new.person@firm.example", "role": "editor",
                                   "emailed_by": "clerk"}


# ---------------------------------------------------------------------------
# Roles and removal
# ---------------------------------------------------------------------------


async def test_role_change_keeps_the_last_admin(as_caller, firm, clerk):
    c = as_caller(firm["admin"], firm["org"])
    r = c.patch(f"/api/org/members/{firm['admin']}/role", json={"role": "editor"})
    assert r.status_code == 409
    assert r.json() == {"code": "last_admin", "detail": "An organization must keep at least one admin."}
    assert r.headers["cache-control"] == "private, no-store"
    assert clerk.orgs[firm["org"]]["members"][firm["admin"]] == "org:admin"
    assert not [x for x in clerk.calls if x[0] == "PATCH"]

    assert c.patch(f"/api/org/members/{firm['editor']}/role", json={"role": "owner"}).status_code == 422
    assert c.patch(f"/api/org/members/{firm['editor']}/role", json={}).status_code == 422
    r = c.patch("/api/org/members/user_stranger/role", json={"role": "admin"})
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_member"

    r = c.patch(f"/api/org/members/{firm['editor']}/role", json={"role": "admin"})
    assert r.status_code == 200, r.text
    assert r.json() == {"user_id": firm["editor"], "name": "Eli Editor",
                        "email": f"eli.{firm['run']}@firm.example", "role": "admin"}
    assert clerk.calls[-1] == (
        "PATCH", f"/v1/organizations/{firm['org']}/memberships/{firm['editor']}", {"role": "org:admin"})

    # Two admins now: the first may step down, to viewer.
    r = c.patch(f"/api/org/members/{firm['admin']}/role", json={"role": "viewer"})
    assert r.status_code == 200 and r.json()["role"] == "viewer"
    # No custom role in Clerk: the built-in member role, marked viewer.
    assert clerk.orgs[firm["org"]]["members"][firm["admin"]] == "org:member"
    assert clerk.orgs[firm["org"]]["meta"][firm["admin"]] == {"sg_role": "viewer"}

    events = await _events(firm["org"])
    assert [(e["action"], e["object_id"], e["detail"]) for e in events] == [
        ("member.role_changed", firm["editor"], {"from": "editor", "to": "admin"}),
        ("member.role_changed", firm["admin"], {"from": "admin", "to": "viewer"}),
    ]


async def test_remove_member_keeps_the_last_admin(as_caller, firm, clerk):
    org = firm["org"]
    c = as_caller(firm["admin"], org)
    r = c.delete(f"/api/org/members/{firm['admin']}")
    assert r.status_code == 409 and r.json()["code"] == "last_admin"
    assert firm["admin"] in clerk.orgs[org]["members"]

    await _sql(
        "INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES ($1, 'l1', $2, 'now')",
        f"org:{org}", f"u:{firm['editor']}",
    )
    r = c.delete(f"/api/org/members/{firm['editor']}")
    assert r.status_code == 200 and r.json() == {"ok": True, "user_id": firm["editor"]}
    assert r.headers["cache-control"] == "private, no-store"
    assert firm["editor"] not in clerk.orgs[org]["members"]
    assert await _sql(
        "SELECT 1 FROM mcp_revocations WHERE member_org=$1 AND member_user=$2",
        org, firm["editor"],
    )
    assert not await _sql(
        "SELECT 1 FROM org_alert_levels WHERE tenant_key = $1 AND person_key = $2",
        f"org:{org}", f"u:{firm['editor']}",
    )
    assert c.delete(f"/api/org/members/{firm['editor']}").status_code == 404

    # Clerk could not give the whole list: no guess at the admin count.
    clerk.fail_members = True
    r = c.delete(f"/api/org/members/{firm['viewer']}")
    assert r.status_code == 503 and r.json()["detail"]["code"] == "clerk_unavailable"
    clerk.fail_members = False

    events = await _events(org)
    assert [(e["action"], e["object_id"], e["detail"]) for e in events] == [
        ("member.removed", firm["editor"], {"role": "editor"}),
    ]


def test_an_admin_cannot_touch_an_owner(as_caller, firm, clerk):
    owner = f"user_own{firm['run']}"
    clerk.add_user(owner, "Oona", "Owner", f"oona.{firm['run']}@firm.example")
    clerk.join(firm["org"], owner, "org:owner")
    c = as_caller(firm["admin"], firm["org"])
    for method, path, body in (
        ("PATCH", f"/api/org/members/{owner}/role", {"role": "viewer"}),
        ("DELETE", f"/api/org/members/{owner}", None),
        ("POST", f"/api/org/members/{owner}/signin-link", None),
    ):
        r = _call(c, method, path, body)
        assert r.status_code == 403 and r.json()["detail"]["code"] == "outranked", (method, path)
    assert clerk.tokens == []


# ---------------------------------------------------------------------------
# Sign-in links
# ---------------------------------------------------------------------------


async def test_signin_link_only_for_this_organizations_members(as_caller, firm, clerk):
    other = f"org_o{firm['run']}"
    outsider = f"user_out{firm['run']}"
    clerk.add_org(other, "Other Firm")
    clerk.add_user(outsider, "Oscar", "Outside", f"oscar.{firm['run']}@other.example")
    clerk.join(other, outsider, "org:member")
    c = as_caller(firm["admin"], firm["org"])

    r = c.post(f"/api/org/members/{outsider}/signin-link")
    assert r.status_code == 404 and r.json()["detail"]["code"] == "not_member"
    assert clerk.tokens == []
    assert not [x for x in clerk.calls if x[1] == "/v1/sign_in_tokens"]

    # A member who also belongs to another organization: the link would open both.
    clerk.join(other, firm["viewer"], "org:admin")
    r = c.post(f"/api/org/members/{firm['viewer']}/signin-link")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "other_organizations"
    assert clerk.tokens == []
    assert await _events(firm["org"]) == []


def _mail_open(monkeypatch) -> list[dict]:
    """Live mail with every gate open; returns the payloads handed to Resend."""
    sent: list[dict] = []

    async def _resend(payload, idem):
        sent.append(payload)
        return True, "re_msg_1", None

    monkeypatch.setattr(org_mail_send, "resend_post", _resend)
    _settings(monkeypatch, ORG_MAIL_KILL="false", ORG_MAIL_MODE="live",
              RESEND_API_KEY="re_test_fake", ORG_MAIL_NEW_KINDS_ONLY_TO="*")
    return sent


@pytest.mark.parametrize("body", [None, {"send_email": False}, {"send_email": True}])
async def test_signin_link_goes_to_the_member_and_never_to_the_admin(
    as_caller, firm, clerk, monkeypatch, body
):
    sent = _mail_open(monkeypatch)
    c = as_caller(firm["admin"], firm["org"])
    r = _call(c, "POST", f"/api/org/members/{firm['editor']}/signin-link", body)
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    token = clerk.tokens[-1]
    assert r.json() == {
        "ok": True, "user_id": firm["editor"], "email": f"eli.{firm['run']}@firm.example",
        "expires_in_seconds": 3600, "emailed": True, "mail_status": "sent",
    }
    assert token not in r.text and "__clerk_ticket" not in r.text
    assert ("POST", "/v1/sign_in_tokens",
            {"user_id": firm["editor"], "expires_in_seconds": 3600}) in clerk.calls
    assert [x["to"] for x in sent] == [[f"eli.{firm['run']}@firm.example"]]
    link = next(w for w in sent[0]["text"].split() if "__clerk_ticket" in w)
    u = urlparse(link)
    assert f"{u.scheme}://{u.netloc}{u.path}" == get_settings().org_member_signin_url
    assert parse_qs(u.query)["__clerk_ticket"] == [token]

    events = await _events(firm["org"])
    assert [(e["action"], e["object_type"], e["object_id"]) for e in events] == [
        ("member.signin_link_sent", "member", firm["editor"])]
    raw = await _sql("SELECT row_to_json(e)::text AS j FROM org_audit_events e WHERE tenant_key = $1",
                     f"org:{firm['org']}")
    assert token not in raw[0]["j"] and "__clerk_ticket" not in raw[0]["j"]


async def test_signin_link_needs_the_members_own_verified_email(as_caller, firm, clerk, monkeypatch):
    sent = _mail_open(monkeypatch)
    clerk.unverified.add(firm["editor"])
    r = as_caller(firm["admin"], firm["org"]).post(f"/api/org/members/{firm['editor']}/signin-link")
    assert r.status_code == 409 and r.json()["detail"]["code"] == "no_verified_email"
    assert clerk.tokens == [] and sent == []


async def test_signin_link_is_rate_limited_per_member(as_caller, firm, clerk, monkeypatch):
    sent = _mail_open(monkeypatch)
    c = as_caller(firm["admin"], firm["org"])
    path = f"/api/org/members/{firm['editor']}/signin-link"
    assert [c.post(path).status_code for _ in range(6)] == [200] * 5 + [429]
    assert len(clerk.tokens) == len(sent) == 5
    assert c.post(f"/api/org/members/{firm['viewer']}/signin-link").status_code == 200


async def test_signin_link_email_respects_the_mail_gates(as_caller, firm, clerk, monkeypatch):
    org = firm["org"]
    c = as_caller(firm["admin"], org)
    path = f"/api/org/members/{firm['editor']}/signin-link"

    def not_sent():
        r = c.post(path)
        assert r.status_code == 409 and r.json()["detail"]["code"] == "signin_link_not_sent"
        assert clerk.tokens[-1] not in r.text

    not_sent()  # Default dry run: logged, not sent.
    _settings(monkeypatch, ORG_MAIL_KILL="true")
    not_sent()  # Kill switch.
    _settings(monkeypatch, ORG_MAIL_KILL="false", ORG_MAIL_MODE="live", RESEND_API_KEY="re_test_fake")
    not_sent()  # Live, but the pilot gate is unset: held.

    # Live and open: sent through Resend with the link in the body only.
    sent = _mail_open(monkeypatch)
    r = c.post(path)
    assert r.status_code == 200
    assert r.json()["emailed"] is True and r.json()["mail_status"] == "sent"
    token = clerk.tokens[-1]
    assert sent[0]["to"] == [f"eli.{firm['run']}@firm.example"]
    assert token in sent[0]["html"] and token in sent[0]["text"]
    assert token not in sent[0]["subject"]
    assert "Sample Firm" in sent[0]["from"]

    rows = await _sql(
        "SELECT kind, status, row_to_json(s)::text AS j FROM org_mail_sends s WHERE org_id = $1 "
        "ORDER BY created_at", org,
    )
    assert [(x["kind"], x["status"]) for x in rows] == [
        ("member_signin_link", "dry_run"), ("member_signin_link", "killed"),
        ("member_signin_link", "held"), ("member_signin_link", "sent")]
    for x in rows:
        assert not any(t in x["j"] for t in clerk.tokens)
        assert "__clerk_ticket" not in x["j"]
    audit = await _sql(
        "SELECT row_to_json(e)::text AS j FROM org_audit_events e WHERE tenant_key = $1 ORDER BY id",
        f"org:{org}",
    )
    assert len(audit) == 4
    for x in audit:
        assert not any(t in x["j"] for t in clerk.tokens)
    assert json.loads(audit[-1]["j"])["detail"]["emailed"] is True


# ---------------------------------------------------------------------------
# The access roster
# ---------------------------------------------------------------------------


async def _seed_roster(firm: dict) -> dict:
    run, org = firm["run"], firm["org"]
    tk = f"org:{org}"
    editor_email = f"eli.{run}@firm.example"
    viewer_email = f"vic.{run}@firm.example"
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled) VALUES ($1,$2,$3,true), ($4,$5,$6,true)",
        uuid.uuid4(), firm["editor"], editor_email, uuid.uuid4(), firm["viewer"], viewer_email,
    )
    await _sql("INSERT INTO email_suppressions (email) VALUES ($1)", viewer_email)
    await _sql(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_emails, notify_clerk_user_ids) "
        "VALUES ($1, $2::jsonb, $3::jsonb)",
        tk, json.dumps([f"watcher.{run}@outside.example", editor_email.upper()]),
        json.dumps([firm["admin"]]),
    )
    await _sql(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, watchlist_label, "
        "item_type, topic_terms, jurisdiction) VALUES ($1,$2,'clients','Clients','topic','[\"water\"]'::jsonb,'AR')",
        uuid.uuid4(), tk,
    )
    await _sql(
        "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1,'clients','digest',$2::jsonb)",
        tk, json.dumps([
            {"id": "p1", "name": "Pat Partner", "email": f"pat.{run}@partner.example"},
            {"id": f"u:{firm['editor']}", "name": "Eli Editor", "email": editor_email},
        ]),
    )
    await _sql(
        "INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES "
        "($1,'clients','p1','now'), ($1,'clients',$2,'app')",
        tk, f"u:{firm['editor']}",
    )
    await _sql(
        "INSERT INTO org_digest_prefs (tenant_key, clerk_user_id, enabled) VALUES ($1,$2,true)",
        tk, firm["editor"],
    )
    # Review links sent from this workspace: one guest with an open link on two
    # bills, one whose only link was revoked, and a member.
    seed, seed2 = await _seed(run), await _seed(uuid.uuid4().hex[:10])
    sender = (await _sql("SELECT id FROM users WHERE clerk_user_id = $1", firm["editor"]))[0]["id"]
    later = datetime.now(UTC) + timedelta(days=10)
    guest = f"gail.{run}@guest.example"
    for bill, who, name, st in (
        (seed["bill"], guest, "Gail Guest", "active"),
        (seed2["bill"], guest, "Gail Guest", "active"),
        (seed["bill"], f"rex.{run}@guest.example", "Rex Revoked", "revoked"),
        (seed["bill"], viewer_email, "Vic Viewer", "active"),
    ):
        req = uuid.uuid4()
        await _sql(
            "INSERT INTO review_requests (id, sender_user_id, sender_tenant_key, sender_name, bill_id) "
            "VALUES ($1,$2,$3,'Eli Editor',$4)", req, sender, tk, bill,
        )
        await _sql(
            "INSERT INTO review_recipients (id, request_id, token_hash, email, name, status, expires_at) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            uuid.uuid4(), req, secrets.token_hex(16), who, name, st, later,
        )
    return {"guest": guest, "editor_email": editor_email, "viewer_email": viewer_email}


async def test_access_roster_for_an_admin(as_caller, firm, clerk):
    seeded = await _seed_roster(firm)
    c = as_caller(firm["admin"], firm["org"])
    assert c.post("/api/org/invitations", json={"email": "newbie@firm.example"}).status_code == 201

    r = c.get("/api/org/access-roster")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    body = r.json()
    assert body["is_admin"] is True and body["members_known"] is True

    members = {m["user_id"]: m for m in body["members"]}
    assert set(members) == {firm["admin"], firm["editor"], firm["viewer"]}
    assert members[firm["editor"]]["role"] == "editor"
    assert members[firm["editor"]]["last_active_at"].startswith("2026-")
    ed = members[firm["editor"]]["alert_channels"]
    assert ed == {"in_app": True, "email": True, "email_enabled": True, "email_suppressed": False,
                  "workspace_email": False, "evening_digest": True, "list_levels": {"clients": "app"}}
    vw = members[firm["viewer"]]["alert_channels"]
    assert vw["email_suppressed"] is True and vw["email"] is False
    ad = members[firm["admin"]]["alert_channels"]
    assert ad["workspace_email"] is True and ad["email_enabled"] is None

    assert [i["email"] for i in body["invitations"]] == ["newbie@firm.example"]

    recips = {x["email"]: x for x in body["alert_recipients"]}
    assert set(recips) == {f"watcher.{firm['run']}@outside.example", f"pat.{firm['run']}@partner.example"}
    assert recips[f"watcher.{firm['run']}@outside.example"]["targets"] == [
        {"source": "watch_settings", "list_id": None, "list_name": None, "level": "immediate"}]
    assert recips[f"pat.{firm['run']}@partner.example"] == {
        "email": f"pat.{firm['run']}@partner.example", "name": "Pat Partner", "suppressed": False,
        "targets": [{"source": "alert_routing", "list_id": "clients", "list_name": "Clients", "level": "now"}],
    }

    guests = body["guest_reviewers"]
    assert [g["email"] for g in guests] == [seeded["guest"]]
    assert guests[0]["name"] == "Gail Guest" and guests[0]["active_bills"] == 2
    # The team view reads bill_count; active_bills stays for older callers.
    assert guests[0]["bill_count"] == guests[0]["active_bills"] == 2
    assert guests[0]["latest_status"] == "sent"


async def test_access_roster_for_a_non_admin(as_caller, firm, clerk):
    await _seed_roster(firm)
    c = as_caller(firm["editor"], firm["org"], "org:member")
    r = c.get("/api/org/access-roster")
    assert r.status_code == 200
    body = r.json()
    assert body["is_admin"] is False and body["invitations"] == []
    assert not [x for x in clerk.calls if x[1].endswith("/invitations")]
    members = {m["user_id"]: m for m in body["members"]}
    assert members[firm["editor"]]["alert_channels"]["evening_digest"] is True
    assert members[firm["admin"]]["alert_channels"] is None
    assert members[firm["viewer"]]["alert_channels"] is None
    assert len(body["alert_recipients"]) == 2 and len(body["guest_reviewers"]) == 1


@pytest.mark.parametrize(
    ("clerk_status", "clerk_code", "status", "code", "message"),
    [
        (400, "already_a_member_in_organization", 409, "already_member",
         "That person is already a member of this organization."),
        (400, "duplicate_record", 409, "invitation_exists",
         "An invitation for that email is already pending."),
        (403, "organization_domain_blocked", 422, "domain_blocked",
         "Clerk blocked that email domain for this organization."),
        (422, "form_param_value_invalid", 422, "role_unavailable",
         "That role is not enabled in Clerk for this organization."),
        (400, "role_not_found", 422, "role_unavailable",
         "That role is not enabled in Clerk for this organization."),
    ],
)
async def test_invite_refusals_say_what_to_do(
    as_caller, firm, clerk, clerk_status, clerk_code, status, code, message
):
    email = f"someone.{firm['run']}@firm.example"
    clerk.invite_errors[email] = (clerk_status, clerk_code)
    c = as_caller(firm["admin"], firm["org"])
    r = c.post("/api/org/invitations", json={"email": email, "role": "viewer"})
    assert r.status_code == status, r.text
    detail = r.json()["detail"]
    assert detail == {"code": code, "message": message, "clerk_codes": [clerk_code]}
    assert email not in r.text
    assert r.headers["cache-control"] == "private, no-store"
    assert await _events(firm["org"]) == []


async def test_invite_refusal_with_an_unknown_code_stays_generic(as_caller, firm, clerk):
    email = f"odd.{firm['run']}@firm.example"
    clerk.invite_errors[email] = (422, "something_new")
    r = as_caller(firm["admin"], firm["org"]).post(
        "/api/org/invitations", json={"email": email, "role": "editor"})
    assert r.status_code == 422
    assert r.json()["detail"] == {"code": "clerk_rejected", "message": "Clerk refused the change.",
                                  "clerk_codes": ["something_new"]}
