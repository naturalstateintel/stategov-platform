"""GET and DELETE /api/me/ai-connections relay the caller's MCP credentials to D20.

The organization and the person come only from the verified session token, so
a member sees and revokes only their own connections: under the active
organization when there is one, as a person (Solo Pro) when there is none.
Requests go through the real get_member_claims; only the JWT signature check
is stubbed, and D20 is an httpx MockTransport. Every D20 call names the Clerk
instance from the verified issuer.
"""

from __future__ import annotations

import uuid

import httpx
import pytest

from legtrack_platform import auth, entitlements, org_roles
from legtrack_platform.api import ai_connections
from legtrack_platform.auth import get_or_create_user
from legtrack_platform.main import app

H = {"Authorization": "Bearer t"}
USER = "user_" + "A1b2C3d4E5f6"
ORG = "org_" + "Z9y8X7w6V5u4"
BASE = "https://d20.example"
TOKEN = "test-only-service-token"
CRED_OLD = "11111111-1111-4111-8111-111111111111"
CRED_NEW = "22222222-2222-4222-8222-222222222222"
CRED_GONE = "33333333-3333-4333-8333-333333333333"
ISS = "https://clerk.example.org"
INSTANCE = "clerk.example.org"
Q = f"?instance={INSTANCE}"
_MISSING = object()


@pytest.fixture
def signed_in(endpoint_client, monkeypatch):
    who: dict = {}

    async def _none(*_a):
        return None

    monkeypatch.setattr(auth, "verify_claims", lambda _token: dict(who))
    monkeypatch.setattr(auth, "_fetch_clerk_email", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    app.dependency_overrides.pop(get_or_create_user, None)

    def as_(
        sub: str = USER,
        org: str | None = None,
        v2: bool = False,
        role: str = "org:member",
        iss: object = ISS,
    ):
        who.clear()
        who["sub"] = sub
        if iss is not _MISSING:
            who["iss"] = iss
        if org and v2:
            who["o"] = {"id": org, "rol": role.removeprefix("org:")}
        elif org:
            who.update(org_id=org, org_role=role, org_slug="firm")
        endpoint_client.headers.update(H)
        return endpoint_client

    return as_


@pytest.fixture
def d20(monkeypatch):
    """A fake D20. `reply` decides each answer; every request and client is recorded."""
    settings = ai_connections.get_settings().model_copy(
        update={"entitlements_url": BASE + "/", "entitlements_service_token": TOKEN}
    )
    monkeypatch.setattr(ai_connections, "get_settings", lambda: settings)
    state: dict = {"requests": [], "clients": [], "reply": None, "settings": settings}
    real = httpx.AsyncClient

    def handler(request: httpx.Request) -> httpx.Response:
        state["requests"].append(request)
        return state["reply"](request)

    def make_client(**kwargs):
        state["clients"].append(kwargs)
        return real(transport=httpx.MockTransport(handler), **kwargs)

    monkeypatch.setattr(ai_connections.httpx, "AsyncClient", make_client)
    return state


def _rows():
    return {
        "credentials": [
            {
                "id": CRED_OLD,
                "prefix": "sg_live_old1",
                "label": "Claude (connected)",
                "createdAt": "2026-11-01T12:00:00.000Z",
                "lastUsedAt": "2026-11-02T12:00:00.000Z",
                "revokedAt": None,
                "secretHash": "never-relayed",
            },
            {
                "id": CRED_GONE,
                "prefix": "sg_live_gone",
                "label": "ChatGPT (connected)",
                "createdAt": "2026-12-01T12:00:00.000Z",
                "lastUsedAt": None,
                "revokedAt": "2026-12-02T12:00:00.000Z",
            },
            {
                "id": CRED_NEW.upper(),
                "prefix": "sg_live_new2",
                "label": None,
                "createdAt": "2026-12-05T09:30:00.000Z",
                "lastUsedAt": "not a date",
                "extra": {"nested": True},
            },
            {"id": "not-a-uuid", "prefix": "sg_live_bad", "createdAt": "2026-12-06T00:00:00Z"},
            {"id": str(uuid.uuid4()), "prefix": 7, "createdAt": "2026-12-06T00:00:00Z"},
            {"id": str(uuid.uuid4()), "prefix": "sg_live_nodate"},
            "not a row",
        ]
    }


EXPECTED = [
    {
        "id": CRED_NEW,
        "prefix": "sg_live_new2",
        "label": None,
        "created_at": "2026-12-05T09:30:00.000Z",
        "last_used_at": None,
    },
    {
        "id": CRED_OLD,
        "prefix": "sg_live_old1",
        "label": "Claude (connected)",
        "created_at": "2026-11-01T12:00:00.000Z",
        "last_used_at": "2026-11-02T12:00:00.000Z",
    },
]


def _ok_list(_request):
    return httpx.Response(200, json=_rows())


# --- authentication -------------------------------------------------------


def test_unauthenticated_get_and_delete_are_401(endpoint_client, d20):
    app.dependency_overrides.pop(get_or_create_user, None)
    assert endpoint_client.get("/api/me/ai-connections").status_code == 401
    assert endpoint_client.delete(f"/api/me/ai-connections/{CRED_OLD}").status_code == 401
    assert d20["requests"] == []


# --- organization member --------------------------------------------------


def test_org_member_list_uses_org_route_filters_maps_and_sorts(signed_in, d20):
    d20["reply"] = _ok_list
    r = signed_in(org=ORG).get("/api/me/ai-connections")
    assert r.status_code == 200
    assert r.json() == {"connections": EXPECTED}
    assert r.headers["cache-control"] == "no-store"
    (req,) = d20["requests"]
    assert req.method == "GET"
    assert str(req.url) == f"{BASE}/v1/orgs/{ORG}/users/{USER}/mcp-credentials{Q}"
    assert req.headers["authorization"] == f"Bearer {TOKEN}"
    assert "never-relayed" not in r.text


def test_org_member_on_session_token_v2(signed_in, d20):
    d20["reply"] = _ok_list
    r = signed_in(org=ORG, v2=True).get("/api/me/ai-connections")
    assert r.status_code == 200
    assert d20["requests"][0].url.path == f"/v1/orgs/{ORG}/users/{USER}/mcp-credentials"


def test_org_viewer_lists_and_revokes_their_own(signed_in, d20):
    d20["reply"] = lambda req: httpx.Response(204) if req.method == "DELETE" else _ok_list(req)
    client = signed_in(org=ORG, role="org:viewer")
    assert client.get("/api/me/ai-connections").status_code == 200
    r = client.delete(f"/api/me/ai-connections/{CRED_OLD}")
    assert r.status_code == 200
    assert r.json() == {"revoked": True, "id": CRED_OLD}


def test_org_member_delete_uses_org_route(signed_in, d20):
    d20["reply"] = lambda _req: httpx.Response(204)
    r = signed_in(org=ORG).delete(f"/api/me/ai-connections/{CRED_OLD.upper()}")
    assert r.status_code == 200
    assert r.json() == {"revoked": True, "id": CRED_OLD}
    (req,) = d20["requests"]
    assert req.method == "DELETE"
    assert str(req.url) == f"{BASE}/v1/orgs/{ORG}/users/{USER}/mcp-credentials/{CRED_OLD}{Q}"


# --- personal workspace (Solo Pro) ----------------------------------------


def test_solo_list_uses_user_route(signed_in, d20):
    d20["reply"] = _ok_list
    r = signed_in().get("/api/me/ai-connections")
    assert r.status_code == 200
    assert r.json() == {"connections": EXPECTED}
    (req,) = d20["requests"]
    assert str(req.url) == f"{BASE}/v1/users/{USER}/mcp-credentials{Q}"


def test_solo_delete_uses_user_route(signed_in, d20):
    d20["reply"] = lambda _req: httpx.Response(200, json={})
    r = signed_in().delete(f"/api/me/ai-connections/{CRED_NEW}")
    assert r.status_code == 200
    assert r.json() == {"revoked": True, "id": CRED_NEW}
    (req,) = d20["requests"]
    assert str(req.url) == f"{BASE}/v1/users/{USER}/mcp-credentials/{CRED_NEW}{Q}"


def test_empty_list(signed_in, d20):
    d20["reply"] = lambda _req: httpx.Response(200, json={"credentials": []})
    r = signed_in().get("/api/me/ai-connections")
    assert r.status_code == 200
    assert r.json() == {"connections": []}


def test_caller_cannot_steer_the_ids(signed_in, d20):
    """Headers, query and body never pick the user or organization."""
    d20["reply"] = lambda req: httpx.Response(204) if req.method == "DELETE" else _ok_list(req)
    client = signed_in()
    other_user, other_org = "user_" + "Q" * 12, "org_" + "Q" * 12
    r = client.get(
        f"/api/me/ai-connections?clerk_user_id={other_user}&clerk_org_id={other_org}"
        f"&org_id={other_org}",
        headers={**H, "X-Clerk-User-Id": other_user, "X-Clerk-Org-Id": other_org},
    )
    assert r.status_code == 200
    r = client.request(
        "DELETE",
        f"/api/me/ai-connections/{CRED_OLD}?user_id={other_user}",
        headers=H,
        json={"clerk_user_id": other_user, "clerk_org_id": other_org},
    )
    assert r.status_code == 200
    assert [req.url.path for req in d20["requests"]] == [
        f"/v1/users/{USER}/mcp-credentials",
        f"/v1/users/{USER}/mcp-credentials/{CRED_OLD}",
    ]
    assert all(req.url.query == Q[1:].encode() for req in d20["requests"])


# --- already revoked vs a misrouted 404 -----------------------------------


def test_delete_already_revoked_is_top_level_not_found(signed_in, d20):
    d20["reply"] = lambda _req: httpx.Response(404, json={"error": "not_found"})
    r = signed_in(org=ORG).delete(f"/api/me/ai-connections/{CRED_GONE}")
    assert r.status_code == 404
    assert r.json() == {
        "code": "not_found",
        "error": "not_found",
        "detail": "AI connection not found.",
    }


@pytest.mark.parametrize(
    "reply",
    [
        lambda _r: httpx.Response(404, text="<html>Not Found</html>"),
        lambda _r: httpx.Response(404),
        lambda _r: httpx.Response(404, json={"error": "route_missing"}),
        lambda _r: httpx.Response(404, json=["not_found"]),
    ],
)
def test_delete_misrouted_404_is_503_not_not_found(signed_in, d20, reply):
    d20["reply"] = reply
    r = signed_in().delete(f"/api/me/ai-connections/{CRED_OLD}")
    assert r.status_code == 503
    assert r.json()["code"] == "unavailable"


# --- credential id validation ---------------------------------------------


@pytest.mark.parametrize(
    "bad",
    ["not-a-uuid", "..%2Fother", "%2E%2E%2Fother", f"{CRED_OLD}%3Fx%3D1", f"{CRED_OLD}x", "1"],
)
def test_malformed_credential_id_never_reaches_d20(signed_in, d20, bad):
    d20["reply"] = lambda _req: httpx.Response(204)
    r = signed_in(org=ORG).delete(f"/api/me/ai-connections/{bad}")
    assert r.status_code in (404, 422)
    assert d20["requests"] == []


def test_path_traversal_never_reaches_d20(signed_in, d20):
    d20["reply"] = lambda _req: httpx.Response(204)
    r = signed_in(org=ORG).delete("/api/me/ai-connections/../other")
    assert r.status_code in (404, 405, 422)
    assert d20["requests"] == []


# --- session id validation ------------------------------------------------


@pytest.mark.parametrize(
    ("sub", "org"),
    [
        ("user_short", None),
        ("user_" + "a" * 61, None),
        ("bob", None),
        ("user_abc/../../x1234", None),
        ("user_abcdefghij?x=1", None),
        (USER, "org_short"),
        (USER, "acme"),
        (USER, "org_abcdefghij/../x"),
        (USER, "org_abcdefghij%2F"),
    ],
)
def test_malformed_session_ids_are_400_without_calling_d20(signed_in, d20, sub, org):
    d20["reply"] = lambda _req: httpx.Response(204)
    client = signed_in(sub=sub, org=org)
    for r in (
        client.get("/api/me/ai-connections"),
        client.delete(f"/api/me/ai-connections/{CRED_OLD}"),
    ):
        assert r.status_code == 400
        assert r.json()["code"] == "invalid_session"
    assert d20["requests"] == []


# --- Clerk instance from the verified issuer -------------------------------


def _list_or_revoke(req):
    return httpx.Response(204) if req.method == "DELETE" else _ok_list(req)


def test_solo_on_non_default_issuer_names_its_instance(signed_in, d20):
    """A solo user under a second issuer is looked up there, not in D20's default."""
    d20["reply"] = _list_or_revoke
    client = signed_in(iss="https://clerk.staging.stategov.io/")
    assert client.get("/api/me/ai-connections").status_code == 200
    assert client.delete(f"/api/me/ai-connections/{CRED_OLD}").status_code == 200
    assert [str(req.url) for req in d20["requests"]] == [
        f"{BASE}/v1/users/{USER}/mcp-credentials?instance=clerk.staging.stategov.io",
        f"{BASE}/v1/users/{USER}/mcp-credentials/{CRED_OLD}?instance=clerk.staging.stategov.io",
    ]


def test_org_member_names_the_session_instance(signed_in, d20):
    """An org with grants under several instances is never ambiguous to D20."""

    def reply(req):
        if req.url.params.get("instance") != "clerk.preview.stategov.io":
            return httpx.Response(400, json={"error": "ambiguous_instance"})
        return _list_or_revoke(req)

    d20["reply"] = reply
    client = signed_in(org=ORG, iss="https://Clerk.Preview.StateGov.io")
    assert client.get("/api/me/ai-connections").status_code == 200
    assert client.delete(f"/api/me/ai-connections/{CRED_OLD}").status_code == 200
    base = f"{BASE}/v1/orgs/{ORG}/users/{USER}/mcp-credentials"
    assert [str(req.url) for req in d20["requests"]] == [
        f"{base}?instance=clerk.preview.stategov.io",
        f"{base}/{CRED_OLD}?instance=clerk.preview.stategov.io",
    ]


@pytest.mark.parametrize(
    "iss",
    [
        _MISSING,
        None,
        "",
        7,
        "clerk.example.org",
        "http://evil.local",
        "http://clerk.example.org",
        "https://localhost",
        "https://clerk.example.org:8443",
        "https://user@clerk.example.org",
        "https://user:pw@clerk.example.org",
        "https://clerk.example.org/path",
        "https://clerk.example.org?instance=other.example",
        "https://clerk.example.org#frag",
        "https://clerk_x.stategov.io",
        "https://clerk.example.org.",
        "https://[::1]",
        "https://",
    ],
)
def test_missing_or_malformed_issuer_is_400_without_calling_d20(signed_in, d20, iss):
    d20["reply"] = _list_or_revoke
    for org in (None, ORG):
        client = signed_in(org=org, iss=iss)
        for r in (
            client.get("/api/me/ai-connections"),
            client.delete(f"/api/me/ai-connections/{CRED_OLD}"),
        ):
            assert r.status_code == 400
            assert r.json()["code"] == "invalid_session"
            assert r.headers["cache-control"] == "no-store"
    assert d20["requests"] == []


# --- D20 unavailable --------------------------------------------------------


def _timeout(request):
    raise httpx.ReadTimeout("timed out", request=request)


def _refused(request):
    raise httpx.ConnectError("refused", request=request)


@pytest.mark.parametrize(
    "reply",
    [
        lambda _r: httpx.Response(500, text="Traceback secret-internal"),
        lambda _r: httpx.Response(403, json={"error": "forbidden_caller"}),
        lambda _r: httpx.Response(401, json={"error": "unauthorized"}),
        lambda _r: httpx.Response(400, json={"error": "ambiguous_instance"}),
        _timeout,
        _refused,
    ],
)
def test_upstream_failure_is_clean_503(signed_in, d20, reply):
    d20["reply"] = reply
    client = signed_in(org=ORG)
    for r in (
        client.get("/api/me/ai-connections"),
        client.delete(f"/api/me/ai-connections/{CRED_OLD}"),
    ):
        assert r.status_code == 503
        assert r.json() == {
            "code": "unavailable",
            "error": "unavailable",
            "detail": "AI connections unavailable.",
        }
        assert "secret-internal" not in r.text
        assert TOKEN not in r.text


def test_list_404_is_503(signed_in, d20):
    """D20 without the solo routes yet: the list is unavailable, not empty."""
    d20["reply"] = lambda _r: httpx.Response(404, json={"error": "not_found"})
    r = signed_in().get("/api/me/ai-connections")
    assert r.status_code == 503
    assert r.json()["code"] == "unavailable"


@pytest.mark.parametrize(
    "body",
    [b"not json", b"[]", b'{"credentials": null}', b'{"keys": []}'],
)
def test_list_off_contract_is_503(signed_in, d20, body):
    d20["reply"] = lambda _r: httpx.Response(200, content=body)
    r = signed_in().get("/api/me/ai-connections")
    assert r.status_code == 503


@pytest.mark.parametrize(
    "update",
    [
        {"entitlements_url": ""},
        {"entitlements_service_token": ""},
        {"entitlements_url": "", "entitlements_service_token": ""},
    ],
)
def test_unconfigured_is_503_without_calling(signed_in, d20, monkeypatch, update):
    settings = d20["settings"].model_copy(update=update)
    monkeypatch.setattr(ai_connections, "get_settings", lambda: settings)
    d20["reply"] = _ok_list
    client = signed_in()
    assert client.get("/api/me/ai-connections").status_code == 503
    assert client.delete(f"/api/me/ai-connections/{CRED_OLD}").status_code == 503
    assert d20["requests"] == []


# --- client settings ------------------------------------------------------


def test_redirects_are_not_followed(signed_in, d20):
    def reply(request):
        if request.url.host == "evil.example":
            return httpx.Response(200, json={"credentials": []})
        return httpx.Response(302, headers={"Location": "https://evil.example/steal"})

    d20["reply"] = reply
    client = signed_in(org=ORG)
    assert client.get("/api/me/ai-connections").status_code == 503
    assert client.delete(f"/api/me/ai-connections/{CRED_OLD}").status_code == 503
    assert {req.url.host for req in d20["requests"]} == {"d20.example"}
    assert d20["clients"]
    assert all(
        c == {"timeout": ai_connections.TIMEOUT_SECONDS, "follow_redirects": False}
        for c in d20["clients"]
    )
    assert ai_connections.TIMEOUT_SECONDS == 5.0


# --- no plan gate -----------------------------------------------------------


def test_free_user_still_lists_and_revokes(signed_in, d20, monkeypatch):
    """A lapsed plan keeps the right to see and revoke existing connections."""
    monkeypatch.setattr(entitlements, "SOLO_PLAN", "free")
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "1")
    ent_settings = entitlements.get_settings().model_copy(
        update={"entitlements_url": BASE, "entitlements_service_token": TOKEN}
    )
    monkeypatch.setattr(entitlements, "get_settings", lambda: ent_settings)
    entitlements.clear_entitlements_cache()

    def reply(request):
        if request.url.path.endswith("/entitlements"):
            return httpx.Response(200, json={"plan": "free"})
        if request.method == "DELETE":
            return httpx.Response(204)
        return _ok_list(request)

    d20["reply"] = reply
    for org in (None, ORG):
        client = signed_in(org=org)
        r = client.get("/api/me/ai-connections")
        assert r.status_code == 200
        assert r.json() == {"connections": EXPECTED}
        r = client.delete(f"/api/me/ai-connections/{CRED_OLD}")
        assert r.status_code == 200
    assert not [req for req in d20["requests"] if req.url.path.endswith("/entitlements")]
