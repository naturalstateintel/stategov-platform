"""Product usage events (usage_analytics.py, api/telemetry.py): what a batch may
store, who is never counted, who may read the analytics, what the summary and
heatmap say, and that the rows go with the person, the organization and time."""

from __future__ import annotations

import hashlib
import uuid
from datetime import UTC, datetime

import asyncpg
import httpx
import pytest
import pytest_asyncio

from legtrack_platform import account_purge, admin_auth, entitlements, rate_limits, usage_analytics
from legtrack_platform.api import org_workspace, telemetry
from legtrack_platform.auth import get_member_claims
from legtrack_platform.config import Settings, get_settings
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN

OPERATOR_EMAIL = "operator.demo@example.com"
OPERATOR = {"X-Admin-Token": "tok_operator_demo"}
BATCH = "/api/telemetry/batch"
SUMMARY = "/api/admin/analytics/summary"
HEATMAP = "/api/admin/analytics/heatmap"

SUMMARY_KEYS = {
    "window_days", "filters", "totals", "orgs", "pages", "components", "friction", "daily_trend",
}
TOTALS_KEYS = {
    "active_users", "active_orgs", "total_views", "total_clicks", "total_rage_clicks",
    "median_dwell_ms",
}
ORG_KEYS = {
    "org_id", "org_name", "tier", "active_users", "views", "clicks", "rage_clicks", "top_route",
}
PAGE_KEYS = {
    "route", "label", "views", "unique_users", "adoption_pct", "median_dwell_ms", "clicks",
    "rage_clicks", "avg_scroll_pct",
}
COMPONENT_KEYS = {"route", "component", "clicks", "unique_users", "rage_clicks"}
FRICTION_KEYS = {"route", "component", "rage_clicks", "unique_users"}
TREND_KEYS = {"day", "views", "clicks", "active_users"}
HEATMAP_KEYS = {
    "route", "window_days", "filters", "total_views", "total_clicks", "total_rage_clicks",
    "components", "page_points",
}
HEATMAP_COMPONENT_KEYS = {
    "component", "clicks", "unique_users", "rage_clicks", "rank", "share_pct", "points",
}


def _run() -> str:
    return uuid.uuid4().hex[:10]


async def _sql(query: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


async def _stored() -> list[dict]:
    return [dict(r) for r in await _sql("SELECT * FROM usage_events ORDER BY id")]


@pytest_asyncio.fixture(autouse=True)
async def _clean(monkeypatch):
    """An empty table, a fresh rate limit and no Clerk for every test."""

    async def no_clerk(_user_id):
        return None

    monkeypatch.setattr(admin_auth, "_fetch_clerk_email", no_clerk)
    monkeypatch.setattr(admin_auth, "_admin_emails", lambda: {OPERATOR_EMAIL})
    monkeypatch.setattr(
        admin_auth, "_admin_api_tokens",
        lambda: {OPERATOR["X-Admin-Token"]: OPERATOR_EMAIL, "tok_member_demo": "member@example.com"},
    )
    admin_auth._EMAIL_CACHE.clear()
    rate_limits.reset()
    await _sql("DELETE FROM usage_events")
    yield
    await _sql("DELETE FROM usage_events")
    admin_auth._EMAIL_CACHE.clear()
    rate_limits.reset()


@pytest_asyncio.fixture
async def api(db):
    async def _override_db():
        yield db

    app.dependency_overrides[get_session] = _override_db
    try:
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://test") as client:
            yield client
    finally:
        for dep in (get_session, org_workspace._member_workspace, get_member_claims):
            app.dependency_overrides.pop(dep, None)


def sign_in(
    user: str, *, org: str | None = None, verified: bool = True, claims: dict | None = None
) -> None:
    """The next requests come from this person, in this workspace."""
    ws = org_workspace.Workspace(
        tenant_key=f"org:{org}" if org else f"user:{user}",
        user_id=user,
        org_id=org,
        role="editor" if org else "owner",
        membership_verified=bool(org) and verified,
    )
    app.dependency_overrides[org_workspace._member_workspace] = lambda: ws
    app.dependency_overrides[get_member_claims] = lambda: {"sub": user, **(claims or {})}


def plan(monkeypatch, name: str) -> None:
    """A person with no organization is on this plan."""

    async def lookup(_org_id, _user_id, **_kw):
        return entitlements.resolve({}, {}, {}, "test", name)

    monkeypatch.setattr(telemetry.entitlements, "lookup", lookup)


def batch(*events: dict, session: str = "sess_demo-1", viewport: str = "desktop") -> dict:
    return {"session_id": session, "viewport": viewport, "events": list(events)}


VIEW = {"event_type": "page_view", "route": "#/bills"}


# ---------------------------------------------------------------------------
# What a batch may store
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "route"),
    [
        ("#/today", "#/today"),
        ("#/onboarding?welcome=workspace&goal=private", "#/onboarding"),
        ("/onboarding", "#/onboarding"),
        ("#/Onboarding/", "#/onboarding"),
        ("#/onboarding/step-2?client=private", "#/onboarding"),
        ("https://app.example.test/?utm=x#/onboarding?goal=private", "#/onboarding"),
        ("#/bills", "#/bills"),
        ("/bills", "#/bills"),
        ("#/Bills/", "#/bills"),
        ("#/bill/HB1234", "#/bill/:id"),
        ("#/bill/:id", "#/bill/:id"),
        ("#/bill/HB1234/votes?tab=2", "#/bill/:id"),
        ("#/hearing/3f2b8c1e-7a4d-4e21-9b55-0c1d2e3f4a5b", "#/hearing/:id"),
        ("#/person/demo-person-42", "#/person/:id"),
        ("#/committee/840", "#/committee/:id"),
        ("#/count", "#/count"),
        ("#/count/demo-count-7", "#/count/:id"),
        ("#/search?q=private+strategy+words", "#/search"),
        ("https://app.example.test/?utm=x#/watch?list=demo-list", "#/watch"),
        ("#/drafts", "#/drafts"),
        ("#/hopper", "#/hopper"),
        ("#/bill", "#/other"),
        ("#/share/tok_demo_share_token", "#/other"),
        ("#/report.html?t=tok_demo_share_token", "#/other"),
        ("https://app.example.test/bills?q=x", "#/other"),
        ("person@example.com", "#/other"),
        ("#/", "#/other"),
        ("", "#/other"),
        (None, "#/other"),
    ],
)
def test_route_is_always_a_known_template(raw, route):
    assert usage_analytics.normalize_route(raw) == route
    assert route in usage_analytics.ROUTE_LABELS


@pytest.mark.parametrize(
    ("raw", "kept"),
    [
        ("nav:bills", "nav:bills"),
        ("sec:docket", "sec:docket"),
        ("act:follow", "act:follow"),
        ("btn:export", "btn:export"),
        ("tab:votes/roll-call.v2", "tab:votes/roll-call.v2"),
        ("x" * 80, "x" * 80),
        ("x" * 81, None),
        ("", None),
        ("Act:Follow", None),
        ("act follow", None),
        ("act:follow\n", None),
        ("person@example.com", None),
        ("http://example.test/a", None),
        ("link:https/example.test", None),
        ("bill:hb1234", None),
        ("bill:sjr5", None),
        ("row:20261215", None),
        ("row:3f2b8c1e-7a4d-4e21-9b55-0c1d2e3f4a5b", None),
        ("tok:0a1b2c3d4e5f6a7b", None),
        (None, None),
        (42, None),
    ],
)
def test_component_is_a_fixed_key_or_nothing(raw, kept):
    assert usage_analytics.sanitize_component(raw) == kept


def test_clean_event_restricts_normalized_onboarding_to_views_and_departures():
    for raw_route in (
        "#/onboarding",
        "#/onboarding?goal=QUERYCANARY",
        "/onboarding",
        "#/Onboarding/step?client=private",
        "https://app.example.test/?utm=x#/onboarding?goal=private",
    ):
        assert usage_analytics.clean_event(
            event_type="click", route=raw_route, component="client-canary", x_pct=21, y_pct=67
        ) is None
        assert usage_analytics.clean_event(
            event_type="rage_click", route=raw_route, component="act:retry", x_pct=10, y_pct=20
        ) is None
        assert usage_analytics.clean_event(
            event_type="scroll", route=raw_route, scroll_pct=75
        ) is None
        assert usage_analytics.clean_event(
            event_type="page_view",
            route=raw_route,
            component="goal-canary",
            dwell_ms=500,
            scroll_pct=50,
            x_pct=15,
            y_pct=25,
        ) == {
            "event_type": "page_view",
            "route": "#/onboarding",
            "component": None,
            "dwell_ms": None,
            "scroll_pct": None,
            "x_pct": None,
            "y_pct": None,
        }
        assert usage_analytics.clean_event(
            event_type="page_leave",
            route=raw_route,
            component="leave-canary",
            dwell_ms=1234.9,
            scroll_pct=75,
            x_pct=50,
            y_pct=50,
        ) == {
            "event_type": "page_leave",
            "route": "#/onboarding",
            "component": None,
            "dwell_ms": 1234,
            "scroll_pct": None,
            "x_pct": None,
            "y_pct": None,
        }


async def test_onboarding_keeps_only_views_and_departures_without_extra_fields(api, monkeypatch):
    plan(monkeypatch, "free")
    sign_in(f"user_demo_{_run()}")

    # Disallowed event types on any normalized onboarding route are dropped.
    dropped_only = await api.post(
        BATCH,
        json=batch(
            {"type": "click", "route": "#/onboarding?client=private", "component": "client-canary", "x_pct": 65, "y_pct": 50},
            {"type": "rage_click", "route": "/onboarding", "component": "act:retry", "x_pct": 25, "y_pct": 75},
            {"type": "scroll", "route": "https://app.example.test/?utm=x#/Onboarding/step?goal=QUERYCANARY", "scroll_pct": 75},
        ),
    )
    assert dropped_only.status_code == 200, dropped_only.text
    assert dropped_only.json() == {"ok": True, "accepted": 0}
    assert await _stored() == []

    # Direct synthetic mixed batch: onboarding keeps only page_view and page_leave
    # (with clamped dwell_ms) and clears component/query/scroll/heatmap fields,
    # while other routes and accepted counts remain intact.
    route = "#/onboarding?goal=QUERYCANARY"
    r = await api.post(
        BATCH,
        json=batch(
            {"type": "click", "route": route, "component": "client-canary", "x_pct": 21, "y_pct": 67},
            {"type": "rage_click", "route": "#/onboarding/step?client=private", "component": "rage-canary", "x_pct": 10, "y_pct": 20},
            {"type": "scroll", "route": route, "scroll_pct": 75},
            {"type": "page_view", "route": route, "component": "goal-canary", "dwell_ms": 500, "scroll_pct": 50, "x_pct": 15, "y_pct": 25},
            {"type": "page_leave", "route": "https://app.example.test/#/Onboarding/goal?client=private", "component": "leave-canary", "dwell_ms": 18400.9, "scroll_pct": 100, "x_pct": 80, "y_pct": 90},
            {"type": "page_leave", "route": "/onboarding", "dwell_ms": 99_999_999},
            {"type": "page_leave", "route": "onboarding", "dwell_ms": -20},
            {"type": "page_leave", "route": "#/onboarding"},
            {"type": "click", "route": "#/bills", "component": "act:follow", "x_pct": 52, "y_pct": 48},
            {"type": "scroll", "route": "#/bills", "scroll_pct": 75},
        ),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "accepted": 7}

    rows = await _stored()
    got = [
        (row["event_type"], row["route"], row["component"], row["dwell_ms"], row["scroll_pct"], row["x_pct"], row["y_pct"])
        for row in rows
    ]
    assert got == [
        ("page_view", "#/onboarding", None, None, None, None, None),
        ("page_leave", "#/onboarding", None, 18400, None, None, None),
        ("page_leave", "#/onboarding", None, 3_600_000, None, None, None),
        ("page_leave", "#/onboarding", None, 0, None, None, None),
        ("page_leave", "#/onboarding", None, None, None, None, None),
        ("click", "#/bills", "act:follow", None, None, 50.0, 50.0),
        ("scroll", "#/bills", None, None, 75, None, None),
    ]
    dumped = str(rows)
    for secret in ("QUERYCANARY", "client-canary", "rage-canary", "goal-canary", "leave-canary", "private"):
        assert secret not in dumped

    # Operator summary counts onboarding views and median dwell time, with zero
    # clicks, rage clicks, scroll depth or onboarding component entries.
    s = await _summary(api)
    onboarding_page = next(p for p in s["pages"] if p["route"] == "#/onboarding")
    assert onboarding_page == {
        "route": "#/onboarding",
        "label": "Onboarding",
        "views": 1,
        "unique_users": 1,
        "adoption_pct": 100.0,
        "median_dwell_ms": 18400,
        "clicks": 0,
        "rage_clicks": 0,
        "avg_scroll_pct": 0.0,
    }
    assert all(c["route"] != "#/onboarding" for c in s["components"])
    assert all(f["route"] != "#/onboarding" for f in s["friction"])

    # Out-of-contract extra fields on onboarding are still refused with 422.
    bad = await api.post(
        BATCH,
        json=batch({"type": "page_view", "route": "#/onboarding", "query": "private strategy"}),
    )
    assert bad.status_code == 422
    assert len(await _stored()) == 7


async def test_batch_stores_no_identity_and_nothing_typed(api, monkeypatch):
    user = f"user_demo_{_run()}"
    hearing = "3f2b8c1e-7a4d-4e21-9b55-0c1d2e3f4a5b"
    secrets = [
        user, "HB1234", "hb1234", hearing, "private", "strategy", "tok_demo_share_token",
        "person@example.com", "example.test", "demo-list",
    ]
    plan(monkeypatch, "free")
    sign_in(user)
    r = await api.post(
        BATCH,
        json=batch(
            {"event_type": "page_view", "route": "#/bill/HB1234"},
            {"event_type": "page_view", "route": f"#/hearing/{hearing}"},
            {"event_type": "page_view", "route": "#/search?q=private+strategy"},
            {"event_type": "page_view", "route": "#/share/tok_demo_share_token"},
            {"event_type": "page_view", "route": "https://app.example.test/#/watch?list=demo-list"},
            {"event_type": "click", "route": "#/bill/HB1234", "component": "bill:hb1234"},
            {"event_type": "click", "route": "#/bills", "component": "person@example.com"},
            {"event_type": "click", "route": "#/bills", "component": "http://example.test/private"},
            {"event_type": "click", "route": "#/bills", "component": f"row:{hearing}"},
            {"event_type": "click", "route": "#/bills", "component": "Search: private strategy"},
            {"event_type": "click", "route": "#/bills", "component": "act:follow"},
        ),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "accepted": 11}

    rows = await _stored()
    assert [row["route"] for row in rows] == [
        "#/bill/:id", "#/hearing/:id", "#/search", "#/other", "#/watch",
        "#/bill/:id", "#/bills", "#/bills", "#/bills", "#/bills", "#/bills",
    ]
    assert [row["component"] for row in rows] == [None] * 10 + ["act:follow"]
    for row in rows:
        text_values = " ".join(str(v) for v in row.values())
        for secret in secrets:
            assert secret not in text_values, (secret, row)
        assert row["route"] in usage_analytics.ROUTE_LABELS

    # The person is a salted SHA-256, the same one a purge computes.
    salt = get_settings().email_link_secret
    assert salt
    expected = hashlib.sha256(f"{salt}:{user}".encode()).hexdigest()
    assert {row["user_hash"] for row in rows} == {expected}
    assert expected == usage_analytics.user_hash(user)
    assert len(expected) == 64 and user not in expected
    assert {(row["org_id"], row["tier"], row["viewport"]) for row in rows} == {
        (None, "free", "desktop")
    }
    assert {row["session_id"] for row in rows} == {"sess_demo-1"}


@pytest.mark.parametrize(
    "body",
    [
        batch({**VIEW, "text": "typed words"}),
        batch({**VIEW, "query": "private strategy"}),
        batch({**VIEW, "bill_id": "HB1234"}),
        {**batch(VIEW), "email": "person@example.com"},
        {**batch(VIEW), "user_id": "user_demo_1"},
        batch(VIEW, session="has space"),
        batch(VIEW, session="person@example.com"),
        batch(VIEW, session="s" * 65),
        batch(VIEW, session=""),
        batch(VIEW, viewport="watch"),
        batch(),
        batch(*[VIEW] * 51),
        batch({"event_type": "keypress", "route": "#/bills"}),
        batch({"event_type": "page_view"}),
        batch({"event_type": "click", "route": "#/bills", "x_pct": "NaN", "y_pct": 1}),
        batch({"event_type": "scroll", "route": "#/bills", "scroll_pct": "deep"}),
    ],
)
async def test_batch_outside_the_contract_is_refused(api, body):
    sign_in("user_demo_1")
    r = await api.post(BATCH, json=body)
    assert r.status_code == 422, r.text
    assert await _stored() == []


async def test_measures_are_clamped_binned_and_kept_only_where_they_belong(api, monkeypatch):
    plan(monkeypatch, "free")
    sign_in("user_demo_1")
    click = {"event_type": "click", "route": "#/bills"}
    r = await api.post(
        BATCH,
        json=batch(
            {**click, "x_pct": 12.4, "y_pct": 13.0},
            {**click, "x_pct": -5, "y_pct": 250},
            {**click, "x_pct": 99.9, "y_pct": 0.1, "dwell_ms": 500, "scroll_pct": 50},
            {**click, "x_pct": 40},
            {"event_type": "rage_click", "route": "#/bills", "x_pct": 47.6, "y_pct": 52.4},
            {"event_type": "page_leave", "route": "#/bills", "dwell_ms": 48200.7},
            {"event_type": "page_leave", "route": "#/bills", "dwell_ms": 99_999_999},
            {"event_type": "page_leave", "route": "#/bills", "dwell_ms": -20},
            {"event_type": "page_leave", "route": "#/bills"},
            {"event_type": "page_view", "route": "#/bills", "dwell_ms": 9, "x_pct": 5, "y_pct": 5},
            {"event_type": "scroll", "route": "#/bills", "scroll_pct": 75, "dwell_ms": 9},
            # Not a quarter mark: the event is dropped, the rest of the batch kept.
            {"event_type": "scroll", "route": "#/bills", "scroll_pct": 33},
            {"event_type": "scroll", "route": "#/bills"},
        ),
    )
    assert r.status_code == 200, r.text
    assert r.json() == {"ok": True, "accepted": 11}
    got = [
        (row["event_type"], row["x_pct"], row["y_pct"], row["dwell_ms"], row["scroll_pct"])
        for row in await _stored()
    ]
    assert got == [
        ("click", 10.0, 15.0, None, None),
        ("click", 0.0, 100.0, None, None),
        ("click", 100.0, 0.0, None, None),
        ("click", None, None, None, None),
        ("rage_click", 50.0, 50.0, None, None),
        ("page_leave", None, None, 48200, None),
        ("page_leave", None, None, 3_600_000, None),
        ("page_leave", None, None, 0, None),
        ("page_leave", None, None, None, None),
        ("page_view", None, None, None, None),
        ("scroll", None, None, None, 75),
    ]


async def test_tier_and_organization_come_from_the_server(api, monkeypatch):
    for name, user in (("free", "user_demo_free"), ("pro", "user_demo_pro"),
                       ("enterprise", "user_demo_ent")):
        plan(monkeypatch, name)
        sign_in(user)
        assert (await api.post(BATCH, json=batch(VIEW))).json()["accepted"] == 1
    # In an organization the plan is the organization's, whatever the person's own is.
    plan(monkeypatch, "free")
    sign_in("user_demo_member", org="org_demo_edu")
    assert (await api.post(BATCH, json=batch(VIEW))).json()["accepted"] == 1
    # A membership Clerk has not confirmed names no organization.
    sign_in("user_demo_guest", org="org_demo_edu", verified=False)
    assert (await api.post(BATCH, json=batch(VIEW, viewport="mobile"))).json()["accepted"] == 1

    by_user = {row["user_hash"]: row for row in await _stored()}

    def got(user):
        row = by_user[usage_analytics.user_hash(user)]
        return row["tier"], row["org_id"], row["viewport"]

    assert got("user_demo_free") == ("free", None, "desktop")
    assert got("user_demo_pro") == ("pro", None, "desktop")
    assert got("user_demo_ent") == ("enterprise", None, "desktop")
    assert got("user_demo_member") == ("enterprise", "org_demo_edu", "desktop")
    assert got("user_demo_guest") == ("free", None, "mobile")


async def test_batch_needs_a_signed_in_person(api):
    r = await api.post(BATCH, json=batch(VIEW))
    assert r.status_code == 401
    assert await _stored() == []


# ---------------------------------------------------------------------------
# Staff are not counted
# ---------------------------------------------------------------------------


async def test_operator_batches_are_answered_and_dropped(api, monkeypatch):
    skipped = {"ok": True, "accepted": 0, "skipped": "operator"}
    plan(monkeypatch, "free")

    # By the session's role.
    sign_in("user_demo_op1", claims={"public_metadata": {"role": "operator"}})
    r = await api.post(BATCH, json=batch(VIEW))
    assert (r.status_code, r.json()) == (200, skipped)

    # By the address this database holds for them.
    by_row = f"user_demo_op2_{_run()}"
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1, $2, $3)",
        uuid.uuid4(), by_row, "Operator.Demo@example.com",
    )
    try:
        sign_in(by_row, org="org_demo_edu")
        r = await api.post(BATCH, json=batch(VIEW))
        assert (r.status_code, r.json()) == (200, skipped)
    finally:
        await _sql("DELETE FROM users WHERE clerk_user_id = $1", by_row)

    # By the address Clerk holds, when this database has none.
    async def clerk_email(user_id):
        return OPERATOR_EMAIL if user_id == "user_demo_op3" else None

    monkeypatch.setattr(admin_auth, "_fetch_clerk_email", clerk_email)
    sign_in("user_demo_op3")
    r = await api.post(BATCH, json=batch(VIEW))
    assert (r.status_code, r.json()) == (200, skipped)

    assert await _stored() == []

    # Anyone else is counted, a member with another role included.
    sign_in("user_demo_1", claims={"public_metadata": {"role": "member"}})
    r = await api.post(BATCH, json=batch(VIEW))
    assert r.json() == {"ok": True, "accepted": 1}
    assert len(await _stored()) == 1


# ---------------------------------------------------------------------------
# Limits
# ---------------------------------------------------------------------------


async def test_sixty_batches_a_minute_per_person(api, monkeypatch):
    plan(monkeypatch, "free")
    sign_in("user_demo_1")
    for _ in range(telemetry.BATCHES_PER_MINUTE):
        assert (await api.post(BATCH, json=batch(VIEW))).status_code == 200
    r = await api.post(BATCH, json=batch(VIEW))
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "rate_limited"
    assert int(r.headers["Retry-After"]) >= 1
    assert len(await _stored()) == telemetry.BATCHES_PER_MINUTE

    # The limit is the person's own.
    sign_in("user_demo_2")
    assert (await api.post(BATCH, json=batch(VIEW))).status_code == 200


async def test_body_over_32_kb_is_refused_unread(api, monkeypatch):
    plan(monkeypatch, "free")
    sign_in("user_demo_1")
    assert telemetry.TELEMETRY_BODY_LIMIT_BYTES == 32 * 1024
    padded = batch(*[{**VIEW, "route": "#/bills?" + "q" * 500}] * 50)
    padded["events"] = padded["events"] * 2
    r = await api.post(BATCH, json=padded)
    assert r.status_code == 413
    r = await api.post(
        BATCH, content=b" " * (32 * 1024 + 1), headers={"content-type": "application/json"}
    )
    assert r.status_code == 413
    assert await _stored() == []

    # A full batch of the longest events allowed still fits.
    full = batch(*[{**VIEW, "route": "#/bills?" + "q" * 500}] * 50)
    r = await api.post(BATCH, json=full)
    assert (r.status_code, r.json()) == (200, {"ok": True, "accepted": 50})


# ---------------------------------------------------------------------------
# Who may read
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("path", [SUMMARY, f"{HEATMAP}?route=%23%2Fbills"])
async def test_analytics_are_for_operators_only(api, monkeypatch, path):
    await seed(Event("user_demo_1", "page_view", "#/bills"))
    # No credentials.
    assert (await api.get(path)).status_code == 401
    # A token whose owner is not on the allowlist.
    assert (await api.get(path, headers={"X-Admin-Token": "tok_member_demo"})).status_code == 403
    # An unknown token is no credential at all.
    assert (await api.get(path, headers={"X-Admin-Token": "tok_unknown"})).status_code == 401

    # A signed-in customer, an organization admin included.
    monkeypatch.setattr(admin_auth, "_verify_token", lambda _token: "user_demo_1")

    async def member_email(_user_id):
        return "member@example.com"

    monkeypatch.setattr(admin_auth, "_fetch_clerk_email", member_email)
    sign_in("user_demo_1", org="org_demo_edu")
    r = await api.get(path, headers={"Authorization": "Bearer session-demo"})
    assert r.status_code == 403
    assert "totals" not in r.text and "components" not in r.text

    # The operator, by token or by session.
    assert (await api.get(path, headers=OPERATOR)).status_code == 200
    admin_auth._EMAIL_CACHE.clear()

    async def operator_email(_user_id):
        return OPERATOR_EMAIL

    monkeypatch.setattr(admin_auth, "_fetch_clerk_email", operator_email)
    r = await api.get(path, headers={"Authorization": "Bearer session-demo"})
    assert r.status_code == 200


# ---------------------------------------------------------------------------
# What the operator reads
# ---------------------------------------------------------------------------


class Event:
    def __init__(
        self, user, event_type, route, component=None, *, n=1, org=None, tier="enterprise",
        viewport="desktop", session=None, dwell_ms=None, scroll_pct=None, at=None, age_days=1.0,
        salt=None,
    ):
        self.n = n
        self.row = (
            usage_analytics._hash(salt, user) if salt else usage_analytics.user_hash(user),
            org, tier, session or f"sess-{user}", viewport, event_type, route, component,
            dwell_ms, scroll_pct, at[0] if at else None, at[1] if at else None, age_days,
        )


async def seed(*events: Event) -> None:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.executemany(
            "INSERT INTO usage_events (user_hash, org_id, tier, session_id, viewport, event_type, "
            "route, component, dwell_ms, scroll_pct, x_pct, y_pct, created_at) "
            "VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, "
            "now() - make_interval(secs => $13::float8 * 86400))",
            [e.row for e in events for _ in range(e.n)],
        )
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def usage():
    """Two organizations, a Free person and a Pro person, a day ago; plus older use."""
    run = _run()
    a, b = f"org_demo_edu_{run}", f"org_demo_assoc_{run}"
    await _sql(
        "INSERT INTO org_profiles (tenant_key, name) VALUES ($1, 'Demo Education Org')", f"org:{a}"
    )
    in_a = dict(org=a, tier="enterprise", viewport="desktop")
    in_b = dict(org=b, tier="enterprise", viewport="mobile")
    await seed(
        # A1
        Event("user_demo_a1", "page_view", "#/bills", n=3, **in_a),
        Event("user_demo_a1", "page_view", "#/today", **in_a),
        Event("user_demo_a1", "page_view", "#/bill/:id", n=2, **in_a),
        Event("user_demo_a1", "page_leave", "#/bills", dwell_ms=10_000, **in_a),
        Event("user_demo_a1", "page_leave", "#/bills", dwell_ms=30_000, **in_a),
        Event("user_demo_a1", "click", "#/bills", "act:follow", n=3, at=(50, 50), **in_a),
        Event("user_demo_a1", "click", "#/bills", "act:follow", at=(10, 20), **in_a),
        Event("user_demo_a1", "click", "#/bills", "nav:today", at=(5, 5), **in_a),
        Event("user_demo_a1", "click", "#/bills", at=(90, 90), **in_a),
        Event("user_demo_a1", "scroll", "#/bills", scroll_pct=25, **in_a),
        Event("user_demo_a1", "scroll", "#/bills", scroll_pct=50, **in_a),
        Event("user_demo_a1", "scroll", "#/bills", scroll_pct=75, **in_a),
        # A2
        Event("user_demo_a2", "page_view", "#/bills", n=2, **in_a),
        Event("user_demo_a2", "page_view", "#/hearing/:id", **in_a),
        Event("user_demo_a2", "page_leave", "#/bills", dwell_ms=50_000, **in_a),
        Event("user_demo_a2", "click", "#/bills", "act:follow", n=2, at=(50, 50), **in_a),
        Event("user_demo_a2", "rage_click", "#/hearing/:id", "sec:transcript", n=3, at=(30, 60), **in_a),
        Event("user_demo_a2", "rage_click", "#/bills", "act:follow", at=(50, 50), **in_a),
        Event("user_demo_a2", "scroll", "#/bills", scroll_pct=25, **in_a),
        # B1
        Event("user_demo_b1", "page_view", "#/watch", n=4, **in_b),
        Event("user_demo_b1", "page_view", "#/bills", **in_b),
        Event("user_demo_b1", "click", "#/watch", "btn:export", at=(80, 10), **in_b),
        Event("user_demo_b1", "rage_click", "#/hearing/:id", "sec:transcript", **in_b),
        # A Free person and a Pro person, no organization.
        Event("user_demo_f1", "page_view", "#/today", n=2, tier="free"),
        Event("user_demo_f1", "click", "#/today", "nav:bills", tier="free", at=(5, 10)),
        Event("user_demo_p1", "page_view", "#/count", tier="pro", viewport="tablet"),
        Event("user_demo_p1", "page_view", "#/drafts", tier="pro", viewport="tablet"),
        # Older: inside 60 days but not 30, and past retention.
        Event("user_demo_a1", "page_view", "#/reports", n=5, age_days=45, **in_a),
        Event("user_demo_a1", "page_view", "#/team", n=7, age_days=120, **in_a),
    )
    try:
        yield a, b
    finally:
        await _sql("DELETE FROM org_profiles WHERE tenant_key = $1", f"org:{a}")


async def _summary(api, **params) -> dict:
    r = await api.get(SUMMARY, params=params, headers=OPERATOR)
    assert r.status_code == 200, r.text
    return r.json()


async def test_summary_ranks_pages_components_and_friction(api, usage):
    a, b = usage
    s = await _summary(api)

    assert set(s) == SUMMARY_KEYS
    assert s["window_days"] == 30
    assert s["filters"] == {"tier": "all", "org_id": None, "viewport": "all"}
    assert s["totals"] == {
        "active_users": 5,
        "active_orgs": 2,
        "total_views": 18,
        "total_clicks": 10,
        "total_rage_clicks": 5,
        "median_dwell_ms": 30_000,
    }
    assert set(s["totals"]) == TOTALS_KEYS

    # Pages: most viewed first, and every tracked page listed, viewed or not.
    pages = s["pages"]
    assert all(set(p) == PAGE_KEYS for p in pages)
    routes = [p["route"] for p in pages]
    assert set(usage_analytics.CANONICAL_ROUTES) <= set(routes)
    assert len(routes) == len(set(routes)) == len(usage_analytics.CANONICAL_ROUTES) + 1
    assert routes[:7] == [
        "#/bills", "#/watch", "#/today", "#/bill/:id", "#/hearing/:id", "#/count", "#/drafts",
    ]
    assert [p["views"] for p in pages[:7]] == [6, 4, 3, 2, 1, 1, 1]
    assert pages[0] == {
        "route": "#/bills",
        "label": "Bills",
        "views": 6,
        "unique_users": 3,
        "adoption_pct": 60.0,
        "median_dwell_ms": 30_000,
        "clicks": 8,
        "rage_clicks": 1,
        "avg_scroll_pct": 50.0,
    }
    unviewed = [p for p in pages if p["views"] == 0]
    assert pages[7:] == unviewed and len(unviewed) == 13
    # Unviewed pages keep the canonical order, and say so in numbers, not nulls.
    assert [p["route"] for p in unviewed] == [
        r for r in usage_analytics.CANONICAL_ROUTES if r not in routes[:7]
    ]
    assert {"#/reports", "#/team", "#/settings", "#/search", "#/upgrade", "#/study"} <= {
        p["route"] for p in unviewed
    }
    for p in unviewed:
        assert (p["unique_users"], p["adoption_pct"], p["median_dwell_ms"]) == (0, 0.0, 0)
        assert (p["clicks"], p["avg_scroll_pct"]) == (0, 0.0)
        assert p["label"] == usage_analytics.ROUTE_LABELS[p["route"]]
    # A rage click with no page view still shows on its page.
    hearing = next(p for p in pages if p["route"] == "#/hearing/:id")
    assert (hearing["views"], hearing["unique_users"], hearing["rage_clicks"]) == (1, 1, 4)

    # Components: most clicked first, least clicked last.
    assert all(set(c) == COMPONENT_KEYS for c in s["components"])
    assert s["components"] == [
        {"route": "#/bills", "component": "act:follow", "clicks": 6, "unique_users": 2,
         "rage_clicks": 1},
        {"route": "#/bills", "component": "nav:today", "clicks": 1, "unique_users": 1,
         "rage_clicks": 0},
        {"route": "#/today", "component": "nav:bills", "clicks": 1, "unique_users": 1,
         "rage_clicks": 0},
        {"route": "#/watch", "component": "btn:export", "clicks": 1, "unique_users": 1,
         "rage_clicks": 0},
        {"route": "#/hearing/:id", "component": "sec:transcript", "clicks": 0, "unique_users": 2,
         "rage_clicks": 4},
    ]

    # Friction: where people click in frustration, worst first.
    assert all(set(f) == FRICTION_KEYS for f in s["friction"])
    assert s["friction"] == [
        {"route": "#/hearing/:id", "component": "sec:transcript", "rage_clicks": 4,
         "unique_users": 2},
        {"route": "#/bills", "component": "act:follow", "rage_clicks": 1, "unique_users": 1},
    ]

    # Organizations, with the name this database holds or the id.
    assert all(set(o) == ORG_KEYS for o in s["orgs"])
    assert s["orgs"] == [
        {"org_id": a, "org_name": "Demo Education Org", "tier": "enterprise", "active_users": 2,
         "views": 9, "clicks": 8, "rage_clicks": 4, "top_route": "#/bills"},
        {"org_id": b, "org_name": b, "tier": "enterprise", "active_users": 1,
         "views": 5, "clicks": 1, "rage_clicks": 1, "top_route": "#/watch"},
    ]

    # One row a day, oldest first, ending today (UTC).
    trend = s["daily_trend"]
    assert all(set(d) == TREND_KEYS for d in trend)
    assert len(trend) == 31
    assert [d["day"] for d in trend] == sorted(d["day"] for d in trend)
    assert trend[-1]["day"] == datetime.now(UTC).date().isoformat()
    assert sum(d["views"] for d in trend) == 18
    assert sum(d["clicks"] for d in trend) == 10
    busy = [d for d in trend if d["views"]]
    assert len(busy) == 1 and busy[0]["active_users"] == 5


async def test_summary_window_reaches_back_no_further_than_asked(api, usage):
    def reports(s):
        return next(p for p in s["pages"] if p["route"] == "#/reports")["views"]

    def team(s):
        return next(p for p in s["pages"] if p["route"] == "#/team")["views"]

    month, two, quarter = [await _summary(api, days=d) for d in (30, 60, 90)]
    assert (reports(month), reports(two), reports(quarter)) == (0, 5, 5)
    assert (team(month), team(two), team(quarter)) == (0, 0, 0)
    assert (month["window_days"], two["window_days"]) == (30, 60)
    assert len(two["daily_trend"]) == 61
    assert two["totals"]["total_views"] == 23
    # Use from a day ago is just outside a one-day window.
    assert (await _summary(api, days=1))["totals"]["total_views"] == 0

    for bad in ({"days": 0}, {"days": 91}, {"tier": "gold"}, {"viewport": "watch"},
                {"org_id": "org demo"}, {"org_id": "x" * 65}):
        r = await api.get(SUMMARY, params=bad, headers=OPERATOR)
        assert r.status_code == 422, bad


async def test_summary_filters_by_tier_and_viewport(api, usage):
    a, b = usage
    free = await _summary(api, tier="free")
    assert free["filters"] == {"tier": "free", "org_id": None, "viewport": "all"}
    assert (free["totals"]["active_users"], free["totals"]["active_orgs"]) == (1, 0)
    assert (free["totals"]["total_views"], free["totals"]["total_clicks"]) == (2, 1)
    assert free["orgs"] == []
    assert free["pages"][0]["route"] == "#/today" and free["pages"][0]["adoption_pct"] == 100.0
    assert [c["component"] for c in free["components"]] == ["nav:bills"]
    assert free["friction"] == []

    pro = await _summary(api, tier="pro")
    assert (pro["totals"]["active_users"], pro["totals"]["total_views"]) == (1, 2)
    assert {p["route"] for p in pro["pages"] if p["views"]} == {"#/count", "#/drafts"}

    enterprise = await _summary(api, tier="enterprise")
    assert enterprise["totals"]["active_users"] == 3
    assert enterprise["totals"]["total_views"] == 14
    assert [o["org_id"] for o in enterprise["orgs"]] == [a, b]

    mobile = await _summary(api, viewport="mobile")
    assert mobile["filters"]["viewport"] == "mobile"
    assert (mobile["totals"]["active_users"], mobile["totals"]["total_views"]) == (1, 5)
    assert [o["org_id"] for o in mobile["orgs"]] == [b]
    assert mobile["pages"][0]["route"] == "#/watch"

    tablet = await _summary(api, viewport="tablet")
    assert (tablet["totals"]["total_views"], tablet["orgs"]) == (2, [])
    desktop = await _summary(api, viewport="desktop")
    assert desktop["totals"]["total_views"] == 11
    assert [o["org_id"] for o in desktop["orgs"]] == [a]
    # Filters combine.
    none = await _summary(api, viewport="mobile", tier="free")
    assert none["totals"]["active_users"] == 0 and none["totals"]["median_dwell_ms"] == 0
    assert len(none["pages"]) == len(usage_analytics.CANONICAL_ROUTES)


async def test_summary_for_one_organization_shows_only_its_use(api, usage):
    a, b = usage
    everyone = await _summary(api)
    one = await _summary(api, org_id=a)

    assert one["filters"] == {"tier": "all", "org_id": a, "viewport": "all"}
    assert one["totals"] == {
        "active_users": 2, "active_orgs": 1, "total_views": 9, "total_clicks": 8,
        "total_rage_clicks": 4, "median_dwell_ms": 30_000,
    }
    viewed = {p["route"]: p["views"] for p in one["pages"] if p["views"]}
    assert viewed == {"#/bills": 5, "#/bill/:id": 2, "#/today": 1, "#/hearing/:id": 1}
    # Nothing of the other organization, or of people in no organization.
    assert next(p for p in one["pages"] if p["route"] == "#/watch")["views"] == 0
    assert {c["component"] for c in one["components"]} == {
        "act:follow", "nav:today", "sec:transcript",
    }
    assert one["friction"][0] == {
        "route": "#/hearing/:id", "component": "sec:transcript", "rage_clicks": 3,
        "unique_users": 1,
    }
    assert sum(d["views"] for d in one["daily_trend"]) == 9
    # Every organization stays in the list, with its own numbers.
    assert one["orgs"] == everyone["orgs"]
    assert [o["org_id"] for o in one["orgs"]] == [a, b]

    other = await _summary(api, org_id=b)
    assert other["totals"]["total_views"] == 5 and other["totals"]["active_users"] == 1
    assert {p["route"]: p["views"] for p in other["pages"] if p["views"]} == {
        "#/watch": 4, "#/bills": 1,
    }
    assert {c["component"] for c in other["components"]} == {"btn:export", "sec:transcript"}
    assert other["orgs"] == everyone["orgs"]

    # The list of organizations still follows the other filters.
    assert [o["org_id"] for o in (await _summary(api, org_id=a, viewport="mobile"))["orgs"]] == [b]
    unknown = await _summary(api, org_id="org_demo_nobody")
    assert unknown["totals"]["active_users"] == 0 and len(unknown["orgs"]) == 2


async def test_organization_name_falls_back_to_the_tenant_row_then_the_id(api):
    run = _run()
    kept, legacy, bare = (f"org_demo_{k}_{run}" for k in ("kept", "legacy", "bare"))
    await _sql("INSERT INTO org_profiles (tenant_key, name) VALUES ($1, 'Demo Kept')", f"org:{kept}")
    await _sql("INSERT INTO org_profiles (tenant_key, name) VALUES ($1, '  ')", f"org:{legacy}")
    await _sql(
        "INSERT INTO tenants (id, clerk_org_id, name) VALUES ($1, $2, 'Demo Legacy')",
        uuid.uuid4(), legacy,
    )
    try:
        await seed(*(Event(f"user_demo_{o}", "page_view", "#/today", org=o)
                     for o in (kept, legacy, bare)))
        names = {o["org_id"]: o["org_name"] for o in (await _summary(api))["orgs"]}
        assert names == {kept: "Demo Kept", legacy: "Demo Legacy", bare: bare}
    finally:
        await _sql("DELETE FROM org_profiles WHERE tenant_key = ANY($1::text[])",
                   [f"org:{kept}", f"org:{legacy}"])
        await _sql("DELETE FROM tenants WHERE clerk_org_id = $1", legacy)


async def test_heatmap_ranks_components_with_share_and_binned_points(api, usage):
    a, b = usage

    async def heat(**params) -> dict:
        r = await api.get(HEATMAP, params=params, headers=OPERATOR)
        assert r.status_code == 200, r.text
        return r.json()

    h = await heat(route="#/bills")
    assert set(h) == HEATMAP_KEYS
    assert all(set(c) == HEATMAP_COMPONENT_KEYS for c in h["components"])
    assert h == {
        "route": "#/bills",
        "window_days": 30,
        "filters": {"tier": "all", "org_id": None, "viewport": "all"},
        "total_views": 6,
        "total_clicks": 8,
        "total_rage_clicks": 1,
        "components": [
            {
                "component": "act:follow", "clicks": 6, "unique_users": 2, "rage_clicks": 1,
                "rank": 1, "share_pct": 75.0,
                "points": [
                    {"x_pct": 50.0, "y_pct": 50.0, "count": 5},
                    {"x_pct": 10.0, "y_pct": 20.0, "count": 1},
                ],
            },
            {
                "component": "nav:today", "clicks": 1, "unique_users": 1, "rage_clicks": 0,
                "rank": 2, "share_pct": 12.5,
                "points": [{"x_pct": 5.0, "y_pct": 5.0, "count": 1}],
            },
        ],
        # Unanchored viewport clicks only (component IS NULL).
        "page_points": [
            {"x_pct": 90.0, "y_pct": 90.0, "count": 1},
        ],
    }
    for point in h["page_points"]:
        assert point["x_pct"] % 5 == 0 and point["y_pct"] % 5 == 0

    # Rage only: ranked, with no share of clicks to claim.
    hearing = await heat(route="#/hearing/:id")
    assert (hearing["total_views"], hearing["total_clicks"], hearing["total_rage_clicks"]) == (
        1, 0, 4,
    )
    assert hearing["components"] == [
        {"component": "sec:transcript", "clicks": 0, "unique_users": 2, "rage_clicks": 4,
         "rank": 1, "share_pct": 0.0, "points": []},
    ]
    assert hearing["page_points"] == []

    # The same filters as the summary.
    only_b = await heat(route="#/bills", org_id=b)
    assert only_b["filters"]["org_id"] == b
    assert (only_b["total_views"], only_b["total_clicks"], only_b["components"]) == (1, 0, [])
    only_a = await heat(route="#/bills", org_id=a, days=7, tier="enterprise", viewport="desktop")
    assert (only_a["total_views"], only_a["total_clicks"], only_a["window_days"]) == (5, 8, 7)
    assert (await heat(route="#/bills", viewport="mobile"))["total_views"] == 1
    assert (await heat(route="#/today", tier="free"))["components"][0]["share_pct"] == 100.0
    empty = await heat(route="#/study")
    assert (empty["total_views"], empty["components"], empty["page_points"]) == (0, [], [])

    # Only a route template names a page.
    for bad in ("#/bill/HB1234", "#/nowhere", "bills", "#/onboarding"):
        r = await api.get(HEATMAP, params={"route": bad}, headers=OPERATOR)
        assert r.status_code == 422, bad
    assert (await api.get(HEATMAP, headers=OPERATOR)).status_code == 422


# ---------------------------------------------------------------------------
# The rows go with the person, the organization and time
# ---------------------------------------------------------------------------


async def _count(where: str = "true", *args) -> int:
    return (await _sql(f"SELECT count(*) AS n FROM usage_events WHERE {where}", *args))[0]["n"]


async def test_deleting_an_account_deletes_its_usage_events(db, monkeypatch):
    gone, stays = f"user_demo_gone_{_run()}", f"user_demo_stays_{_run()}"
    await seed(
        Event(gone, "page_view", "#/bills", n=3),
        Event(gone, "click", "#/bills", "act:follow", org="org_demo_edu"),
        Event(stays, "page_view", "#/bills", n=2, org="org_demo_edu"),
    )
    assert await _count() == 6
    await account_purge.purge_clerk_user(db, gone)
    await db.commit()
    assert await _count() == 2
    assert await _count("user_hash = $1", usage_analytics.user_hash(stays)) == 2


async def test_account_purge_reaches_rows_hashed_before_a_secret_rotation(db, monkeypatch):
    user, other = f"user_demo_rot_{_run()}", f"user_demo_other_{_run()}"
    await seed(
        Event(user, "page_view", "#/bills", salt="demo-old-secret"),
        Event(user, "page_view", "#/today", salt="demo-clerk-key"),
        Event(user, "page_view", "#/watch", salt=usage_analytics._FALLBACK_SALT),
        Event(user, "page_view", "#/count", salt="demo-new-secret"),
        Event(other, "page_view", "#/bills", salt="demo-old-secret"),
    )
    rotated = Settings(
        email_link_secret="demo-new-secret",
        email_link_secret_previous="demo-old-secret",
        clerk_secret_key="demo-clerk-key",
    )
    monkeypatch.setattr(usage_analytics, "get_settings", lambda: rotated)
    assert usage_analytics.user_hash(user) == usage_analytics._hash("demo-new-secret", user)
    assert len(set(usage_analytics.user_hash_candidates(user))) == 4
    assert await usage_analytics.purge_user(db, user) == 4
    await db.commit()
    assert await _count() == 1

    # With no secret at all the hash still has a fixed salt, never the bare id.
    monkeypatch.setattr(
        usage_analytics, "get_settings",
        lambda: Settings(email_link_secret="", clerk_secret_key="", email_link_secret_previous=""),
    )
    bare = usage_analytics.user_hash(user)
    assert bare == usage_analytics._hash(usage_analytics._FALLBACK_SALT, user)
    assert bare != hashlib.sha256(user.encode()).hexdigest()


async def test_deleting_an_organization_deletes_its_usage_events(db):
    a, b = f"org_demo_edu_{_run()}", f"org_demo_assoc_{_run()}"
    await seed(
        Event("user_demo_a1", "page_view", "#/bills", n=4, org=a),
        Event("user_demo_b1", "page_view", "#/bills", n=2, org=b),
        # The same person's use outside the organization is theirs, and stays.
        Event("user_demo_a1", "page_view", "#/today", tier="free"),
    )
    await account_purge.purge_clerk_org(db, a)
    await db.commit()
    assert await _count("org_id = $1", a) == 0
    assert await _count("org_id = $1", b) == 2
    assert await _count("org_id IS NULL") == 1
    assert "usage_events" in account_purge.OWNER_TABLES_EXEMPT


async def test_events_older_than_ninety_days_are_pruned(db):
    await seed(
        Event("user_demo_1", "page_view", "#/bills", n=3, age_days=91),
        Event("user_demo_1", "page_view", "#/bills", n=2, age_days=200),
        Event("user_demo_1", "page_view", "#/today", n=4, age_days=89),
        Event("user_demo_1", "page_view", "#/today", age_days=0),
    )
    assert usage_analytics.RETENTION_DAYS == 90
    assert await usage_analytics.prune_old_usage_events(db) == 5
    await db.commit()
    assert await _count() == 5
    assert await _count("route = '#/bills'") == 0
    assert await usage_analytics.prune_old_usage_events(db) == 0
    # A shorter retention when asked.
    assert await usage_analytics.prune_old_usage_events(db, retention_days=30) == 4
    await db.commit()
    assert await _count() == 1


async def test_cross_lane_client_payload_type_alias_and_empty_org_id(db, monkeypatch):
    """Replay the exact JSON shape telemetry.js posts ({type:...}) and empty org_id= query."""
    import httpx

    from legtrack_platform import admin_auth
    from legtrack_platform.api import org_workspace
    from legtrack_platform.db import get_session
    from legtrack_platform.main import app
    from legtrack_platform.org_roles import Workspace

    uid = f"user_contract_{uuid.uuid4().hex[:8]}"
    ws = Workspace(tenant_key=f"user:{uid}", org_id=None, user_id=uid, role="admin", membership_verified=False)

    async def _override_db():
        yield db

    app.dependency_overrides[get_session] = _override_db
    app.dependency_overrides[org_workspace._member_workspace] = lambda: ws
    app.dependency_overrides[telemetry.get_member_claims] = lambda: {"sub": uid, "public_metadata": {}}
    app.dependency_overrides[admin_auth.require_admin] = lambda: "operator@example.com"
    monkeypatch.setattr(admin_auth, "is_admin_user", lambda *_a, **_kw: _async_false())
    try:
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            r = await client.post(
                "/api/telemetry/batch",
                json={
                    "session_id": "sess-contract-1",
                    "viewport": "desktop",
                    "events": [
                        {"type": "page_view", "route": "#/bills"},
                        {"type": "click", "route": "#/bills", "component": "act:follow", "x_pct": 52, "y_pct": 48},
                        {"type": "click", "route": "#/bills", "x_pct": 20, "y_pct": 30},
                        {"type": "scroll", "route": "#/bills", "scroll_pct": 50},
                        {"type": "page_leave", "route": "#/bills", "dwell_ms": 12400},
                    ],
                },
            )
            assert r.status_code == 200, r.text
            assert r.json() == {"ok": True, "accepted": 5}

            s = await client.get("/api/admin/analytics/summary?days=30&tier=all&org_id=&viewport=all")
            assert s.status_code == 200, s.text
            assert s.json()["totals"]["total_views"] >= 1

            hm = await client.get("/api/admin/analytics/heatmap?days=30&tier=all&org_id=&viewport=all&route=%23%2Fbills")
            assert hm.status_code == 200, hm.text
            body = hm.json()
            assert body["components"][0]["component"] == "act:follow"
            assert body["components"][0]["points"] == [{"x_pct": 50.0, "y_pct": 50.0, "count": 1}]
            # page_points contains only unanchored viewport clicks (component IS NULL).
            assert body["page_points"] == [{"x_pct": 20.0, "y_pct": 30.0, "count": 1}]
    finally:
        for dep in (get_session, org_workspace._member_workspace, telemetry.get_member_claims, admin_auth.require_admin):
            app.dependency_overrides.pop(dep, None)


async def _async_false() -> bool:
    return False
