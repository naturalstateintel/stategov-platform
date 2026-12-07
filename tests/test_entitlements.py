"""Billed features, provider fallback, and workspace enforcement."""

import logging
import uuid

import asyncpg
import httpx
import pytest

from legtrack_platform import entitlements as ent
from tests.conftest import TEST_DB_DSN
from tests.test_reviews import _send, _token

pytest_plugins = ["tests.test_org_workspace", "tests.test_reviews"]


@pytest.fixture(autouse=True)
def reset_cache():
    ent.clear_entitlements_cache()
    yield
    ent.clear_entitlements_cache()


FREE_MISSING = {
    "clips",
    "connect_ai",
    "alerts_email",
    "alerts_sms",
    "whip",
    "team",
    "reports",
    "feedback",
    "public_tracker",
    "draft_room",
}
PRO_MISSING = {"team", "reports", "feedback", "public_tracker", "draft_room"}


@pytest.mark.parametrize(
    "plan,missing",
    [
        ("", {"draft_room"}),
        ("free", FREE_MISSING),
        ("solo", FREE_MISSING),
        ("pro", PRO_MISSING),
        ("builder", PRO_MISSING),
        ("enterprise", {"draft_room"}),
        ("firm", {"draft_room"}),
        ("core", {"draft_room"}),
        ("tracking", {"draft_room"}),
        ("all_access", set()),
        ("all", set()),
        ("beta", set()),
    ],
)
def test_presets(plan, missing):
    assert len(ent.KEYS) == 19
    assert ent.resolve({}, {}, {"plan": plan}, "d20").allowed == ent.KEYS - missing


def test_resolution_order_and_product_aliases():
    org = {"plan": "core", "products": ["firm"], "deny": ["reviews", "count", "clip"]}
    user = {"plan": "tracking", "tags": {"Reviews": True, "ClIp": False}, "deny": ["calendar"]}
    server = {
        "plan": "ALL ACCESS",
        "products": ["mcp"],
        "deny": ["drafts"],
        "features": ["count", "unknown"],
    }
    snapshot = ent.resolve(org, user, server, "d20")
    assert snapshot.plan == "all_access"
    assert snapshot.allowed == ent.KEYS - {"clips", "whip", "calendar", "draft_room"}
    assert ent.resolve(org, user, {}, "clerk").plan == "enterprise"
    assert ent.resolve({}, {"plan": "solo"}, {}, "clerk").plan == "free"
    for mode in ("strict", "replace"):
        server = {"mode": mode, "products": ["mcp", "firm", "draft-room"], "tags": ["watch lists"]}
        snapshot = ent.resolve({}, {}, server, "d20")
        assert snapshot.mode == "replace"
        assert snapshot.allowed == {
            "connect_ai",
            "whip",
            "feedback",
            "team",
            "reports",
            "draft_room",
            "watch_lists",
        }
        assert "plan" not in snapshot.payload()
        for product in ("all_access", "all"):
            assert (
                ent.resolve({}, {}, {"mode": mode, "products": [product]}, "d20").allowed
                == ent.KEYS
            )
    assert (
        "feedback"
        not in ent.resolve({}, {"features": ["reviews"]}, {"deny": ["feedback"]}, "d20").allowed
    )


@pytest.fixture
def providers(monkeypatch):
    client = httpx.AsyncClient
    settings = ent.get_settings().model_copy(
        update={
            "entitlements_url": "https://d20.example",
            "entitlements_service_token": "test-only",
            "clerk_api_url": "https://clerk.example",
            "clerk_secret_key": "test-only",
        }
    )
    monkeypatch.setattr(ent, "get_settings", lambda: settings)

    def install(handler):
        def make_client(*, timeout):
            assert timeout == 2.0
            return client(transport=httpx.MockTransport(handler), timeout=timeout)

        monkeypatch.setattr(ent.httpx, "AsyncClient", make_client)

    return install


async def test_d20_cache_and_org_fallback(providers, monkeypatch):
    calls = []
    now = [10.0]
    monkeypatch.setattr(ent, "monotonic", lambda: now[0])

    def handler(req):
        calls.append(req.url.path)
        assert req.headers["Authorization"] == "Bearer test-only"
        if "/users/b/" in req.url.path:
            return httpx.Response(404)
        return httpx.Response(200, json={"products": ["mcp"], "plan": "tracking"})

    providers(handler)
    first = await ent.lookup("org_demo", "a")
    assert first.payload() == {
        "source": "d20",
        "mode": "merge",
        "plan": "enterprise",
        "products": ["mcp"],
        "features": [],
        "deny": [],
    }
    now[0] += 59.9
    assert await ent.lookup("org_demo", "a") is first
    now[0] += 0.1
    assert await ent.lookup("org_demo", "a") is not first
    assert (await ent.lookup("org_demo", "b")).source == "d20"
    await ent.lookup("org_other", "a")
    assert calls == ["/v1/orgs/org_demo/users/a/entitlements"] * 2 + [
        "/v1/orgs/org_demo/users/b/entitlements",
        "/v1/orgs/org_demo/entitlements",
        "/v1/orgs/org_other/users/a/entitlements",
    ]


async def test_timeout_to_clerk_public_metadata(providers):
    def handler(req):
        if req.url.host == "d20.example":
            raise httpx.ReadTimeout("test timeout")
        meta = (
            {"plan": "free", "deny": ["drafts"]}
            if "/organizations/" in req.url.path
            else {"features": ["drafts"]}
        )
        return httpx.Response(
            200,
            json={
                "public_metadata": meta,
                "private_metadata": {"plan": "all"},
                "unsafe_metadata": {"products": ["all"]},
            },
        )

    providers(handler)
    snapshot = await ent.lookup("org_demo", "user_demo")
    # D20 is the billing source: with it down, Clerk confirms only what it
    # grants or denies explicitly, and the rest is unknown.
    assert snapshot.source == ent.SOURCE_UNAVAILABLE
    assert "draft_room" in snapshot.allowed and "clips" not in snapshot.allowed
    assert await ent.check_feature("org_demo", "user_demo", "draft_room") is True
    assert await ent.check_feature("org_demo", "user_demo", "clips") is None


def test_outage_me_omits_and_routes_fail_open(providers, as_member, monkeypatch):
    providers(lambda req: httpx.Response(503))
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "yes")
    c = as_member("user_demo", "org_demo")
    me = c.get("/api/me")
    assert me.status_code == 200 and "entitlements" not in me.json()
    assert c.get("/api/org/experts").status_code == 200
    # A write behind a paid feature fails closed until the plan answers.
    r = c.put("/api/org/branding", json={})
    assert r.status_code == 503 and r.json()["detail"]["code"] == "entitlements_unavailable"


def deny_features(monkeypatch, *features):
    async def lookup(org, user):
        return ent.resolve({}, {}, {"deny": list(features)}, "d20")

    monkeypatch.setattr(ent, "lookup", lookup)


def test_shadow_and_enforcement(as_member, monkeypatch, caplog):
    c = as_member("user_demo", "org_demo", "org:admin")
    deny_features(monkeypatch, "feedback", "reports")
    paths = {
        "feedback": ["org/feedback-requests", "org/experts", "org/feedback-positions"],
        "reports": [
            "org/reports",
            "org/saved-reports",
            "org/report-template",
            "org/email-layout",
            "org/report-notes",
            "me/org-mail/reports/example/preview",
        ],
    }
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "0")
    # Alembic fileConfig disables existing loggers during the migration fixture.
    monkeypatch.setattr(ent.logger, "disabled", False)
    with caplog.at_level(logging.INFO, logger=ent.__name__):
        assert c.get("/api/org/experts").status_code == 200
    record = next(r for r in caplog.records if r.message == "entitlements.would_refuse")
    assert (
        record.org_id,
        record.user_id,
        record.feature,
        record.source,
        record.enforced,
        record.route,
    ) == ("org_demo", "user_demo", "feedback", "d20", False, "/api/org/experts")
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "1")
    for feature, routes in paths.items():
        for route in routes:
            response = c.get(f"/api/{route}")
            assert response.status_code == 403, route
            assert response.json()["detail"] == {
                "error": "feature_not_entitled",
                "feature": feature,
            }


async def test_existing_guest_can_read_and_answer(as_caller, mail, review_seed, monkeypatch):
    run, seed = review_seed
    c = as_caller(f"user_{run}", f"org_{run}")
    deny_features(monkeypatch, "feedback")
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "0")
    sent = _send(c, seed, ["demo@example.org"])
    assert sent.status_code == 201
    token = _token(sent.json()["recipients"][0]["link"])
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "1")
    refused = _send(c, seed, ["demo@example.org"])
    assert refused.status_code == 403 and refused.json()["detail"]["feature"] == "feedback"
    assert c.get(f"/api/reviews/public/{token}").status_code == 200
    assert (
        c.post(f"/api/reviews/public/{token}/comments", json={"body": "Reviewed."}).status_code
        == 201
    )


def test_bulk_workspace_skips_denied_collections(as_member, monkeypatch):
    org = f"org_{uuid.uuid4().hex}"
    c = as_member("user_demo", org, "org:admin")
    deny_features(monkeypatch, "feedback", "reports")
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "true")
    body = {
        "bills": {"bill-1": {"position": "support"}},
        "reports": {"r": {}},
        "experts": {"e": {}},
        "feedback_positions": {"f": {}},
        "feedback_requests": {"req": {}},
        "branding": {"name": "Example Capitol Group"},
    }
    response = c.post("/api/org/workspace/import", json=body)
    assert response.status_code == 200 and response.json()["added"] == {"bills": 1}
    exported = c.get("/api/org/workspace").json()
    assert len(exported["bills"]) == 1
    assert not (set(body) - {"bills"}) & exported.keys()
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "0")
    exported = c.get("/api/org/workspace").json()
    assert all(not exported[key] for key in set(body) - {"bills"})
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "yes")
    deny_features(monkeypatch, "bills", "alerts")
    response = c.post(
        "/api/org/workspace/import",
        json={
            "bills": {"bill-2": {"position": "support"}},
            "alert_routing": {"demo": {}},
            "experts": {"demo": {"name": "Demo User"}},
        },
    )
    assert response.json()["added"] == {"experts": 1}
    exported = c.get("/api/org/workspace").json()
    assert exported["experts"][0]["id"] == "demo"
    assert {"bills", "alert_routing", "alert_levels"}.isdisjoint(exported)


async def test_audit_only_on_changed_member_snapshot(as_member, monkeypatch):
    org = f"org_{uuid.uuid4().hex}"
    c = as_member("user_demo", org)
    deny_features(monkeypatch, "reports")
    assert c.get("/api/me").json()["entitlements"]["deny"] == ["reports"]
    deny_features(monkeypatch, "feedback")
    assert c.get("/api/me").json()["entitlements"]["deny"] == ["feedback"]
    assert c.get("/api/me").status_code == 200
    as_member("user_other", org)
    deny_features(monkeypatch, "reports")
    assert c.get("/api/me").status_code == 200
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT detail->'before'->>'deny' AS old, detail->'after'->>'deny' AS new "
            "FROM org_audit_events WHERE tenant_key=$1 AND action='entitlements_changed'",
            f"org:{org}",
        )
        assert [(r["old"], r["new"]) for r in rows] == [('["reports"]', '["feedback"]')]
    finally:
        await conn.close()
