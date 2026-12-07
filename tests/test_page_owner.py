"""A write from a page drawn for another account or organization is refused
(auth.check_page_owner): the web app names the page's owner in X-SG-User and
X-SG-Org, and the session token names who is active now."""

import uuid

import pytest
from starlette.requests import Request

from legtrack_platform import auth, org_roles
from legtrack_platform.api import follows, org_workspace

H = {"Authorization": "Bearer t"}


def _run() -> str:
    return uuid.uuid4().hex[:8]


def _request(method: str, headers: dict[str, str]) -> Request:
    return Request(
        {
            "type": "http",
            "method": method,
            "path": "/api/org/notes/x",
            "headers": [(k.lower().encode(), v.encode()) for k, v in headers.items()],
        }
    )


def _refused(method: str, headers: dict[str, str], claims: dict) -> bool:
    try:
        auth.check_page_owner(_request(method, headers), claims)
    except auth.HTTPException as e:
        assert e.status_code == 409 and e.detail == "owner_changed"
        return True
    return False


V1 = {"sub": "user_a", "org_id": "org_1", "org_role": "org:admin"}
V2 = {"sub": "user_a", "o": {"id": "org_1", "rol": "admin"}}
PERSONAL = {"sub": "user_a"}


@pytest.mark.parametrize("claims", [V1, V2])
def test_matching_page_writes(claims):
    assert not _refused("PUT", {"x-sg-user": "user_a", "x-sg-org": "org_1"}, claims)


@pytest.mark.parametrize("claims", [V1, V2])
def test_page_for_another_organization_is_refused(claims):
    assert _refused("PUT", {"x-sg-user": "user_a", "x-sg-org": "org_2"}, claims)
    assert _refused("DELETE", {"x-sg-user": "user_a", "x-sg-org": "org_2"}, claims)
    assert _refused("POST", {"x-sg-org": "org_2"}, claims)


def test_personal_page_under_an_organization_token_is_refused():
    assert _refused("PUT", {"x-sg-user": "user_a", "x-sg-org": "-"}, V1)
    assert _refused("PUT", {"x-sg-user": "user_a", "x-sg-org": ""}, V1)


def test_organization_page_under_a_personal_token_is_refused():
    assert _refused("PUT", {"x-sg-user": "user_a", "x-sg-org": "org_1"}, PERSONAL)


def test_personal_page_under_a_personal_token_writes():
    assert not _refused("PUT", {"x-sg-user": "user_a", "x-sg-org": "-"}, PERSONAL)


def test_page_for_another_account_is_refused():
    assert _refused("PUT", {"x-sg-user": "user_b", "x-sg-org": "org_1"}, V1)
    assert _refused("PATCH", {"x-sg-user": "user_b"}, PERSONAL)


def test_reads_and_callers_without_the_headers_are_not_checked():
    assert not _refused("GET", {"x-sg-user": "user_b", "x-sg-org": "org_2"}, V1)
    assert not _refused("HEAD", {"x-sg-org": "org_2"}, V1)
    assert not _refused("PUT", {}, V1)
    auth.check_page_owner(None, V1)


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

    def as_(sub: str, org: str | None = None):
        who.clear()
        who["sub"] = sub
        if org:
            who.update(org_id=org, org_role="org:admin", org_slug="firm")
        return endpoint_client

    return as_


def _put_note(client, body: str, headers: dict[str, str]):
    return client.put(
        f"/api/org/notes/n-{_run()}",
        headers={**H, **headers},
        json={"bill_ref": "bill:2025R:HB10", "body": body, "visibility": "organization"},
    )


def _notes(client, headers: dict[str, str] | None = None) -> set[str]:
    r = client.get("/api/org/workspace", headers={**H, **(headers or {})})
    assert r.status_code == 200, r.text
    return {n["body"] for n in r.json()["notes"]}


def test_stale_tab_write_never_reaches_the_other_organization(signed_in):
    run = _run()
    a, b, me = f"org_a{run}", f"org_b{run}", f"user_{run}"
    page_a = {"x-sg-user": me, "x-sg-org": a}

    # drawn for A, token for A: the note lands in A
    assert _put_note(signed_in(me, a), f"for A {run}", page_a).status_code == 200
    # another tab switched to B; this tab's next token names B: refused, nothing written to B
    r = _put_note(signed_in(me, b), f"stale {run}", page_a)
    assert r.status_code == 409, r.text
    assert r.json()["detail"] == "owner_changed"
    # a read from the stale tab still answers (it reloads on its next write or token check)
    assert f"stale {run}" not in _notes(signed_in(me, b), page_a)
    assert f"stale {run}" not in _notes(signed_in(me, a))
    assert f"for A {run}" in _notes(signed_in(me, a))
    # the reloaded tab, drawn for B, writes to B
    assert (
        _put_note(signed_in(me, b), f"for B {run}", {"x-sg-user": me, "x-sg-org": b}).status_code
        == 200
    )
    assert f"for B {run}" in _notes(signed_in(me, b))


def test_restricted_member_page_matches_its_raw_token(signed_in):
    """The app draws a restricted member's page with the organization Clerk reports; the server then walls them
    into their personal workspace. The check compares the raw token, so their writes still go through."""
    import asyncio

    import asyncpg

    from tests.conftest import TEST_DB_DSN

    run = _run()
    org, walled = f"org_{run}", f"user_r{run}"

    async def go():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)",
                org,
                walled,
            )
        finally:
            await conn.close()

    asyncio.run(go())
    assert (
        _put_note(
            signed_in(walled, org), f"mine {run}", {"x-sg-user": walled, "x-sg-org": org}
        ).status_code
        == 200
    )
