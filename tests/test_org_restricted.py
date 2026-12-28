"""Organization restricted users (auth.drop_restricted_org): a restricted
member of an organization gets a personal workspace and none of the
organization's rows, matched by Clerk user id or by email."""

import asyncio
import uuid

import asyncpg
import pytest

from legtrack_platform import auth, org_roles
from legtrack_platform.api import follows, org_workspace
from tests.conftest import TEST_DB_DSN

H = {"Authorization": "Bearer t"}


def _run() -> str:
    return uuid.uuid4().hex[:8]


def _sql(sql: str, *args) -> None:
    async def go():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(sql, *args)
        finally:
            await conn.close()

    asyncio.run(go())


@pytest.fixture
def signed_in(endpoint_client, monkeypatch):
    """Requests go through the real get_clerk_claims; only the JWT check is stubbed."""
    who: dict = {}

    async def _none(*_a):
        return None

    monkeypatch.setattr(auth, "verify_claims", lambda _token: dict(who))
    monkeypatch.setattr(follows, "clerk_org_member_ids", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    monkeypatch.setattr(org_roles, "clerk_org_name", _none)
    monkeypatch.setattr(org_workspace, "clerk_org_name", _none)

    def as_(sub: str, org: str | None = None, v2: bool = False):
        who.clear()
        who["sub"] = sub
        if org and v2:
            who["o"] = {"id": org, "rol": "admin"}
        elif org:
            who.update(org_id=org, org_role="org:admin", org_slug="firm")
        return endpoint_client

    return as_


def _note(client, body: str) -> None:
    r = client.put(
        f"/api/org/notes/n-{_run()}",
        headers=H,
        json={"bill_ref": "bill:2025R:HB10", "body": body, "visibility": "organization"},
    )
    assert r.status_code == 200, r.text


def _notes(client) -> set[str]:
    r = client.get("/api/org/workspace", headers=H)
    assert r.status_code == 200, r.text
    return {n["body"] for n in r.json()["notes"]}


@pytest.mark.parametrize("v2", [False, True])
def test_restricted_by_user_id_gets_personal_workspace(signed_in, v2):
    run = _run()
    org, member, walled = f"org_{run}", f"user_m{run}", f"user_r{run}"
    _sql("INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)", org, walled)
    _note(signed_in(member, org, v2), f"shared {run}")

    me = signed_in(walled, org, v2).get("/api/me", headers=H).json()
    assert me["org"] is None and me["workspace"] == f"user:{walled}"
    assert f"shared {run}" not in _notes(signed_in(walled, org, v2))
    _note(signed_in(walled, org, v2), f"walled {run}")
    assert _notes(signed_in(member, org, v2)) == {f"shared {run}"}


def test_restricted_by_email(signed_in):
    run = _run()
    org, member, walled = f"org_{run}", f"user_m{run}", f"user_r{run}"
    _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES (gen_random_uuid(), $1, $2)",
        walled, f"Walled.{run}@Example.com",
    )
    _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org, f"walled.{run}@example.com",
    )
    _note(signed_in(member, org), f"shared {run}")
    assert signed_in(walled, org).get("/api/me", headers=H).json()["org"] is None
    assert f"shared {run}" not in _notes(signed_in(walled, org))


def test_restriction_is_per_organization(signed_in):
    run = _run()
    org, other, walled = f"org_{run}", f"org_o{run}", f"user_r{run}"
    _sql("INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)", org, walled)
    _note(signed_in(f"user_m{run}", other), f"other {run}")
    assert signed_in(walled, other).get("/api/me", headers=H).json()["org"]["id"] == other
    assert f"other {run}" in _notes(signed_in(walled, other))


# First requests: no `users` row yet, so the restricted email is only known to Clerk.
@pytest.mark.parametrize("known_email", [True, False], ids=["email from Clerk", "Clerk lookup fails"])
def test_restricted_by_email_before_the_first_profile_load(signed_in, monkeypatch, known_email):
    run = _run()
    org, member, walled = f"org_{run}", f"user_m{run}", f"user_r{run}"
    emails = {member: f"member.{run}@example.com"}
    if known_email:
        emails[walled] = f"Walled.{run}@Example.com"

    async def _email(user_id):
        return emails.get(user_id)

    monkeypatch.setattr(auth, "_fetch_clerk_email", _email)
    _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org, f"walled.{run}@example.com",
    )
    _note(signed_in(member, org), f"shared {run}")
    assert _notes(signed_in(member, org)) == {f"shared {run}"}
    # No /api/me first: the organization's rows and its export are the first calls.
    assert f"shared {run}" not in _notes(signed_in(walled, org))
    export = signed_in(walled, org).get("/api/org/export", headers=H)
    assert f"shared {run}" not in export.text


@pytest.mark.parametrize(
    "path", ["/api/org/export", "/api/org/reports", "/api/org/members", "/api/org/audit", "/api/follows"]
)
def test_first_request_claims_lose_the_restricted_organization(signed_in, monkeypatch, path):
    """Every router on get_clerk_claims sees the session without the organization."""
    run = _run()
    org, walled = f"org_{run}", f"user_r{run}"
    seen = []
    real = auth.recheck_restricted_org

    async def _spy(*args, **kwargs):
        seen.append(auth.active_org_id(await real(*args, **kwargs)))
        return await real(*args, **kwargs)

    async def _email(_user_id):
        return f"walled.{run}@example.com"

    monkeypatch.setattr(auth, "recheck_restricted_org", _spy)
    monkeypatch.setattr(auth, "_fetch_clerk_email", _email)
    _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org, f"walled.{run}@example.com",
    )
    signed_in(walled, org).get(path, headers=H)
    assert seen and set(seen) == {None}
