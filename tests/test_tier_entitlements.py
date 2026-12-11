"""Plan tiers and the alert channels they unlock.

Free keeps alerts in the app. Pro adds email alerts, text alerts and the whip
count; Enterprise adds the team features; All Access adds the Draft Room.

Covers the plan matrix and its aliases, the routes that turn on email or text
alerts refusing a Free caller with 403 feature_not_entitled (while every way
to turn alerts off stays open), the alert policy clamping a Free caller's
email and text cells, and every delivery path suppressing mail or texts for a
workspace whose plan lacks the channel, including one that was downgraded
after the alert was routed. No provider is called for a suppressed alert.
"""

from __future__ import annotations

import datetime
import uuid
from datetime import UTC, timedelta

import asyncpg
import httpx
import pytest
from fastapi import HTTPException

from legtrack_platform import entitlements as ent
from legtrack_platform.email_links import PURPOSE_CONFIRM, PURPOSE_PREFERENCES, sign_email_token
from legtrack_platform.org_mail import send as org_send
from legtrack_platform.org_mail.send import already_had
from legtrack_platform.workers import notification_router as nr
from legtrack_platform.workers import notifier
from tests import test_alert_channels_wave_c as wave_c
from tests import test_preferences_api
from tests.conftest import TEST_DB_DSN
from tests.test_alert_channels_wave_c import (
    SMS_LOCK,
    URL_ME,
    FakeSms,
    _event,
    _org_with,
    _phone,
    _q,
    _rows,
    _user,
)
from tests.test_notifier_policy import _add_event, _create_user, _patch, _seed_bill

# Fixtures shared with the alert channel and preferences tests. _clean_slate is
# autouse there and here: it settles earlier routing and removes what a test made.
_clean_slate = wave_c._clean_slate
org_ctx = wave_c.org_ctx
rdb = wave_c.rdb
texts = wave_c.texts
client = test_preferences_api.client

UNKNOWN = object()


@pytest.fixture
def plans(monkeypatch):
    """{org id or clerk user id: plan}. Callers not named resolve as usual.

    UNKNOWN stands for a plan provider that did not answer for that person.
    """
    table: dict[str, object] = {}
    real = ent.lookup

    async def lookup(org_id, user_id):
        key = org_id or user_id
        if key in table:
            plan = table[key]
            if plan is UNKNOWN:
                return ent._unavailable()
            return ent.resolve({}, {}, {"plan": plan}, "d20")
        return await real(org_id, user_id)

    monkeypatch.setattr(ent, "lookup", lookup)
    return table


@pytest.fixture
def free_solo(monkeypatch):
    """Personal accounts resolve to Free, as they do with no plan on record."""
    monkeypatch.setattr(ent, "SOLO_PLAN", "free")
    ent.clear_entitlements_cache()


def _refused(r, feature: str) -> None:
    assert r.status_code == 403, r.text
    detail = r.json()["detail"]
    assert detail["code"] == "feature_not_entitled"
    assert detail["feature"] == feature


# ── The plan matrix ───────────────────────────────────────────────────────


def test_plan_matrix_and_aliases():
    plan = {
        name: ent.resolve({}, {}, {"plan": name}, "d20")
        for name in ("free", "pro", "enterprise", "all_access")
    }
    assert {"alerts", "watch", "bills"} <= plan["free"].allowed
    assert not {"alerts_email", "alerts_sms", "whip", "public_tracker"} & plan["free"].allowed
    assert {"alerts_email", "alerts_sms", "whip"} <= plan["pro"].allowed
    assert not {"team", "reports", "public_tracker"} & plan["pro"].allowed
    assert {"team", "reports", "feedback", "public_tracker"} <= plan["enterprise"].allowed
    assert "draft_room" not in plan["enterprise"].allowed
    assert plan["all_access"].allowed == ent.KEYS
    for alias, name in (
        ("solo", "free"),
        ("builder", "pro"),
        ("firm", "enterprise"),
        ("tracking", "enterprise"),
        ("core", "enterprise"),
        ("beta", "all_access"),
        ("all", "all_access"),
    ):
        snapshot = ent.resolve({}, {}, {"plan": alias}, "d20")
        assert snapshot.plan == name and snapshot.allowed == plan[name].allowed
    # An organization with no plan on record paid before tiers: Enterprise.
    assert ent.resolve({}, {}, {}, "d20").allowed == plan["enterprise"].allowed
    # A person with no plan on record is on Free, from any source.
    assert ent.resolve({}, {}, {}, "clerk", "free").plan == "free"
    assert ent.resolve({}, {"plan": "nonsense"}, {}, "clerk", "free").plan == "free"


async def test_feature_checks_are_tri_state(free_solo, plans):
    plans.update({"user_t_pro": "pro", "user_t_gone": UNKNOWN, "org_t_free": "free"})
    assert await ent.check_feature(None, "user_t_free", "alerts_email") is False
    assert await ent.check_feature(None, "user_t_free", "alerts") is True
    assert await ent.check_feature(None, "user_t_pro", "alerts_sms") is True
    # A person whose provider did not answer is unknown for anything beyond Free.
    assert await ent.check_feature(None, "user_t_gone", "alerts_email") is None
    assert await ent.check_feature(None, "user_t_gone", "alerts") is True
    with pytest.raises(HTTPException) as unknown:
        await ent.has_feature(None, "user_t_gone", "alerts_email")
    assert unknown.value.status_code == 503
    # An organization with no provider answer keeps everything it had.
    assert await ent.check_feature("org_t_other", None, "alerts_email") is True
    assert await ent.check_feature("org_t_free", "user_t_pro", "alerts_email") is False
    # Workspace keys: org:<id> asks the organization, user:<id> the person, and
    # a key naming neither (an integration's own tenant id) has no plan.
    assert await ent.workspace_feature("org:org_t_free", None, "alerts_email") is False
    assert await ent.workspace_feature("user:user_t_pro", None, "alerts_email") is True
    assert await ent.workspace_feature("user:user_t_free", None, "alerts_email") is False
    assert await ent.workspace_feature("integration-tenant", None, "alerts_email") is True


# ── Routes ────────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_free_caller_cannot_turn_on_email_or_text_alerts(org_ctx, texts, free_solo):
    _uid, clerk = await _user()
    c = org_ctx.sign_in(clerk)

    me = c.get("/api/me").json()
    assert me["entitlements"]["plan"] == "free"
    assert me["entitlements"]["source"] == "default"

    _refused(c.post("/api/me/sms/start", json={"phone": _phone()}), "alerts_sms")
    _refused(c.post("/api/me/sms/verify", json={"code": "123456"}), "alerts_sms")
    _refused(c.patch("/api/me/sms/preferences", json={"hot_bills_only": True}), "alerts_sms")
    assert texts == []

    _refused(c.patch(URL_ME, json={"rules": {"bill_moves": {"email": "immediate"}}}), "alerts_email")
    _refused(c.patch(URL_ME, json={"rules": {"bill_moves": {"sms": "immediate"}}}), "alerts_sms")
    _refused(c.put("/api/me/digest", json={"enabled": True}), "alerts_email")
    _refused(c.post("/api/me/test-alert"), "alerts_email")
    _refused(c.get("/api/me/digest/preview"), "alerts_email")

    # Turning things off is never refused.
    assert c.put("/api/me/digest", json={"enabled": False}).status_code == 200
    assert c.patch(URL_ME, json={"rules": {"bill_moves": {"email": "off"}}}).status_code == 200
    assert c.post("/api/me/sms/opt-out").status_code != 403
    assert c.delete("/api/me/sms").status_code != 403


def test_free_account_preferences_refuse_turning_email_on(client, free_solo):
    url = "/api/me/preferences"
    current = client.get(url).json()["email_event_cadences"]
    cadence = "daily" if current.get("status_changed") == "weekly" else "weekly"
    _refused(
        client.patch(url, json={"email_event_cadences": {**current, "status_changed": cadence}}),
        "alerts_email",
    )
    # Turning a type off, or email off, is never refused.
    fewer = {k: v for k, v in current.items() if k != "status_changed"}
    assert client.patch(url, json={"email_event_cadences": fewer}).status_code == 200
    assert client.patch(url, json={"email_enabled": False}).status_code == 200
    _refused(client.patch(url, json={"email_enabled": True}), "alerts_email")
    assert client.get(url).json()["email_enabled"] is False


@pytest.mark.asyncio
async def test_free_policy_reports_plan_required_and_presets_clamp(org_ctx, free_solo):
    _uid, clerk = await _user()
    c = org_ctx.sign_in(clerk)

    body = c.get(URL_ME).json()
    assert body["channels"]["email"]["entitled"] is False
    assert body["channels"]["sms"]["entitled"] is False
    email = body["rules"]["bill_moves"]["email"]
    assert email["deliverable"] is False and email["blocked_reason"] == "plan_required"
    assert email["cadence"] == "off"

    r = c.patch(URL_ME, json={"preset": "session_live"})
    assert r.status_code == 200, r.text
    for cells in r.json()["rules"].values():
        for channel in ("email", "sms"):
            if channel in cells:
                assert cells[channel]["cadence"] == "off"


@pytest.mark.asyncio
async def test_pro_caller_can_turn_on_text_and_email_alerts(org_ctx, texts, plans):
    _uid, clerk = await _user()
    plans[clerk] = "pro"
    c = org_ctx.sign_in(clerk)

    r = c.post("/api/me/sms/start", json={"phone": _phone()})
    assert r.status_code == 200, r.text
    assert len(texts) == 1
    assert c.put("/api/me/digest", json={"enabled": True}).status_code == 200
    r = c.patch(URL_ME, json={"rules": {"bill_moves": {"email": "immediate"}}})
    assert r.status_code == 200, r.text
    assert c.get(URL_ME).json()["channels"]["email"]["entitled"] is True


@pytest.mark.asyncio
async def test_enterprise_org_member_is_entitled(org_ctx, texts, plans):
    _uid, clerk = await _user()
    org = await _org_with(clerk, SMS_LOCK)
    plans[org[4:]] = "enterprise"
    org_ctx.members[clerk] = "editor"
    c = org_ctx.sign_in(clerk, org[4:])

    assert c.post("/api/me/sms/start", json={"phone": _phone()}).status_code == 200
    cell = c.get(URL_ME).json()["rules"]["bill_moves"]["sms"]
    assert cell["blocked_reason"] != "plan_required"


@pytest.mark.asyncio
async def test_preferences_page_unsubscribe_is_open_and_resubscribe_needs_a_plan(
    org_ctx, free_solo
):
    _uid, clerk = await _user()
    email = f"{clerk}@example.com"
    token = sign_email_token(email, PURPOSE_PREFERENCES)
    c = org_ctx.client
    r = c.post(f"/api/email/preferences?token={token}", data={"action": "unsubscribe"})
    assert r.status_code == 200
    r = c.post(f"/api/email/preferences?token={token}", data={"action": "resubscribe"})
    assert r.status_code == 403
    rows = await _q("SELECT 1 FROM email_suppressions WHERE lower(email) = $1", email)
    assert len(rows) == 1
    await _q("DELETE FROM email_suppressions WHERE lower(email) = $1", email)


# ── Delivery: notification router (text and email channels) ───────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_suppresses_texts_for_a_free_org(rdb, plans):
    _uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    plans[org[4:]] = "free"

    event = await _event(org)
    await nr.route_pending_events(rdb, datetime.datetime.now(UTC))
    (sms,) = await _rows([event], "sms")
    assert sms["status"] == "suppressed" and sms["last_error"] == "plan_not_entitled"

    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, datetime.datetime.now(UTC) + timedelta(seconds=61))
    assert sender.sent == [] and out.sent == 0


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_suppresses_texts_after_a_downgrade(rdb, plans):
    _uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    plans[org[4:]] = "enterprise"

    event = await _event(org)
    now = datetime.datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    (pending,) = await _rows([event], "sms")
    assert pending["status"] == "pending"

    plans[org[4:]] = "free"
    ent.clear_entitlements_cache()
    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert sender.sent == [] and out.suppressed == 1
    (after,) = await _rows([event], "sms")
    assert after["status"] == "suppressed" and after["last_error"] == "plan_not_entitled"


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_org_plan_decides_org_texts(rdb, plans):
    _uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)

    event = await _event(org)
    now = datetime.datetime.now(UTC)
    await nr.route_pending_events(rdb, now)
    # The person's own lookup is unknown, but the organization's plan decides
    # organization mail, and an organization with no answer keeps its features.
    plans[clerk] = UNKNOWN
    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert len(sender.sent) == 1 and out.sent == 1
    (row,) = await _rows([event], "sms")
    assert row["status"] == "sent"


# ── Delivery: the account notifier ────────────────────────────────────────


async def _dispatched(eid) -> bool:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetchval(
            "SELECT dispatched_at IS NOT NULL FROM alert_events WHERE id = $1", eid
        )
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_notifier_retires_alerts_for_free_and_holds_unknown(db, monkeypatch, plans, free_solo):
    sends = _patch(monkeypatch)
    run = uuid.uuid4().hex[:8]
    now = datetime.datetime.now(UTC)
    free, pro, gone = (f"tier_{k}_{run}" for k in ("free", "pro", "gone"))
    plans.update({pro: "pro", gone: UNKNOWN})
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        u_free = await _create_user(conn, free, email_enabled=True)
        u_pro = await _create_user(conn, pro, email_enabled=True)
        u_gone = await _create_user(conn, gone, email_enabled=True)
        bill = await _seed_bill(conn, f"HB{3000 + int(run, 16) % 3000}")
        e_free = await _add_event(conn, u_free, bill, "status_changed", now)
        e_pro = await _add_event(conn, u_pro, bill, "status_changed", now)
        e_gone = await _add_event(conn, u_gone, bill, "status_changed", now)
        # A weekly digest for a Free account is retired the same way.
        u_weekly = await _create_user(
            conn, f"{free}_wk", email_enabled=True, cadence="weekly"
        )
        e_weekly = await _add_event(conn, u_weekly, bill, "status_changed", now)
    finally:
        await conn.close()

    await notifier.dispatch_pending_alerts(db)

    mine = {f"{k}@example.com" for k in (free, pro, gone, f"{free}_wk")}
    assert [to for to in sends["to"] if to in mine] == [f"{pro}@example.com"]
    assert await _dispatched(e_pro) is True
    assert await _dispatched(e_free) is True  # retired, never sent
    assert await _dispatched(e_weekly) is True
    assert await _dispatched(e_gone) is False  # left for the next poll

    plans[gone] = "pro"
    ent.clear_entitlements_cache()
    await notifier.dispatch_pending_alerts(db)
    assert f"{gone}@example.com" in sends["to"]
    assert await _dispatched(e_gone) is True


# ── Delivery: organization mail (amendment, agenda and evening digests) ────


def _message(kind: str, owner_key: str) -> org_send.Message:
    return org_send.Message(
        kind=kind,
        dedupe_key=f"tier-test:{kind}:{owner_key}:{uuid.uuid4().hex}",
        to=f"tier-{uuid.uuid4().hex[:8]}@example.com",
        subject="s",
        html="<p>h</p>",
        text="t",
        owner_key=owner_key,
    )


@pytest.mark.asyncio
async def test_org_mail_suppresses_alert_kinds_without_a_plan(rdb, monkeypatch, plans, free_solo):
    posts: list = []

    async def fake_post(payload, idem):
        posts.append(payload)
        return True, "re_x", None

    monkeypatch.setattr(org_send, "resend_post", fake_post)
    plans.update({"org_tier_free": "free", "user_tier_gone": UNKNOWN})
    keys: list[str] = []
    try:
        for kind, owner in (
            ("amend_now", "org:org_tier_free"),
            ("amend_digest", "org:org_tier_free"),
            ("agenda_now", "user:user_tier_free"),
            ("evening_digest", "user:user_tier_free"),
            ("weekly_report", "org:org_tier_free"),
        ):
            m = _message(kind, owner)
            keys.append(m.dedupe_key)
            assert await org_send.deliver(rdb, m) == "plan_not_entitled"
            (row,) = await _q(
                "SELECT status, error FROM org_mail_sends WHERE dedupe_key = $1", m.dedupe_key
            )
            assert row["status"] == "suppressed" and row["error"] == "plan_not_entitled"
            # Final: the same alert is not retried after an upgrade.
            assert await org_send.deliver(rdb, m) == "duplicate"

        m = _message("evening_digest", "user:user_tier_gone")
        keys.append(m.dedupe_key)
        assert await org_send.deliver(rdb, m) == "plan_unknown"
        assert await _q("SELECT 1 FROM org_mail_sends WHERE dedupe_key = $1", m.dedupe_key) == []

        # Mail a person asked for is not alert mail and is not gated.
        m = _message("feedback_request", "user:user_tier_free")
        keys.append(m.dedupe_key)
        assert await org_send.deliver(rdb, m) != "plan_not_entitled"
        assert posts == []
    finally:
        await _q("DELETE FROM org_mail_sends WHERE dedupe_key = ANY($1::text[])", keys)


# ── Security review fixes ─────────────────────────────────────────────────


@pytest.fixture
def memberships(monkeypatch):
    """{clerk user id: org ids, or None for a Clerk membership lookup that failed}."""
    table: dict[str, tuple[str, ...] | None] = {}

    async def user_org_ids(user_id):
        return table.get(user_id, ())

    monkeypatch.setattr(ent, "user_org_ids", user_org_ids)
    return table


@pytest.fixture
def providers(monkeypatch):
    """D20 and Clerk configured, answered by `answers` {path: (status, body)}.

    A path not in the table fails like a network error.
    """
    answers: dict[str, tuple[int, object]] = {}
    settings = type(
        "S",
        (),
        {
            "entitlements_url": "https://d20.test",
            "entitlements_service_token": "d20-token",
            "clerk_secret_key": "sk_test",
            "clerk_api_url": "https://clerk.test",
        },
    )()

    def handler(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path not in answers:
            raise httpx.ConnectError("down", request=request)
        status, body = answers[path]
        return httpx.Response(status, json=body)

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(ent, "get_settings", lambda: settings)
    monkeypatch.setattr(ent.httpx, "AsyncClient", client)
    ent.clear_entitlements_cache()
    yield answers
    ent.clear_entitlements_cache()


async def _deliver_owned(rdb, monkeypatch, kind: str, owner: str) -> str:
    async def fake_post(payload, idem):
        return True, "re_x", None

    monkeypatch.setattr(org_send, "resend_post", fake_post)
    m = _message(kind, owner)
    try:
        return await org_send.deliver(rdb, m)
    finally:
        await _q("DELETE FROM org_mail_sends WHERE dedupe_key = $1", m.dedupe_key)


# Blocker 1: an organization whose plan provider is down is unknown, not allowed.


async def test_org_provider_outage_is_unknown_not_allowed(providers, free_solo):
    # D20 and Clerk both down: the organization is unknown for paid features.
    snapshot = await ent.lookup("org_outage", None)
    assert snapshot is not None and snapshot.source == ent.SOURCE_UNAVAILABLE
    assert await ent.check_feature("org_outage", None, "alerts_email") is None
    assert await ent.check_feature("org_outage", "user_x", "alerts_sms") is None
    assert await ent.check_feature("org_outage", None, "alerts") is True
    # Cached briefly, so the next poll asks again.
    expires, _ = ent._cache[("org_outage", "")]
    assert expires - ent.monotonic() <= ent.UNAVAILABLE_CACHE_SECONDS
    with pytest.raises(HTTPException) as refused:
        await ent.has_feature("org_outage", "user_x", "alerts_sms")
    assert refused.value.status_code == 503

    # D20 down and Clerk answering with no plan: not the pre-tier Enterprise default.
    providers["/v1/organizations/org_outage"] = (200, {"public_metadata": {}})
    ent.clear_entitlements_cache()
    assert await ent.check_feature("org_outage", None, "alerts_email") is None
    # An explicit Clerk grant or denial still answers.
    providers["/v1/organizations/org_outage"] = (200, {"public_metadata": {"plan": "pro"}})
    ent.clear_entitlements_cache()
    assert await ent.check_feature("org_outage", None, "alerts_email") is True
    providers["/v1/organizations/org_outage"] = (
        200,
        {"public_metadata": {"plan": "pro", "deny": ["alerts_email"]}},
    )
    ent.clear_entitlements_cache()
    assert await ent.check_feature("org_outage", None, "alerts_email") is False
    # With D20 answering, D20 decides.
    providers["/v1/orgs/org_outage/entitlements"] = (200, {"plan": "free"})
    ent.clear_entitlements_cache()
    assert await ent.check_feature("org_outage", None, "alerts_email") is False


@pytest.mark.asyncio
async def test_org_outage_refuses_text_and_email_writes(org_ctx, texts, plans):
    _uid, clerk = await _user()
    org = await _org_with(clerk, SMS_LOCK)
    plans[org[4:]] = UNKNOWN
    org_ctx.members[clerk] = "editor"
    c = org_ctx.sign_in(clerk, org[4:])

    for r in (
        c.post("/api/me/sms/start", json={"phone": _phone()}),
        c.put("/api/me/digest", json={"enabled": True}),
    ):
        assert r.status_code == 503, r.text
        assert r.json()["detail"]["code"] == "entitlements_unavailable"
    assert texts == []
    # Turning things off still works during the outage.
    assert c.put("/api/me/digest", json={"enabled": False}).status_code == 200


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_org_outage_defers_texts_in_the_router(rdb, plans):
    _uid, clerk = await _user(phone=_phone())
    org = await _org_with(clerk, SMS_LOCK)
    plans[org[4:]] = "enterprise"
    event = await _event(org)
    now = datetime.datetime.now(UTC)
    await nr.route_pending_events(rdb, now)

    plans[org[4:]] = UNKNOWN
    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert sender.sent == [] and out.sent == 0 and out.suppressed == 0
    (row,) = await _rows([event], "sms")
    assert row["status"] == "pending"

    plans[org[4:]] = "enterprise"
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=122))
    assert len(sender.sent) == 1


@pytest.mark.asyncio
async def test_org_outage_defers_org_mail(rdb, monkeypatch, plans):
    plans["org_tier_down"] = UNKNOWN
    assert await _deliver_owned(rdb, monkeypatch, "amend_now", "org:org_tier_down") == (
        "plan_unknown"
    )


# Blocker 2: D20 down and an empty Clerk record is unknown, not a final Free.


async def test_d20_outage_with_empty_clerk_metadata_is_unknown(
    providers, memberships, free_solo
):
    providers["/v1/users/user_paying"] = (200, {"public_metadata": {}})
    snapshot = await ent.lookup(None, "user_paying")
    assert snapshot.source == ent.SOURCE_UNAVAILABLE
    assert await ent.check_feature(None, "user_paying", "alerts_email") is None
    assert await ent.check_feature(None, "user_paying", "alerts") is True

    # Clerk confirming a paid plan or an explicit grant answers yes.
    providers["/v1/users/user_paying"] = (200, {"public_metadata": {"plan": "pro"}})
    ent.clear_entitlements_cache()
    assert await ent.check_feature(None, "user_paying", "alerts_email") is True
    providers["/v1/users/user_paying"] = (200, {"public_metadata": {"features": ["alerts_sms"]}})
    ent.clear_entitlements_cache()
    assert await ent.check_feature(None, "user_paying", "alerts_sms") is True
    assert await ent.check_feature(None, "user_paying", "alerts_email") is None
    # An explicit denial answers no.
    providers["/v1/users/user_paying"] = (200, {"public_metadata": {"deny": ["alerts_email"]}})
    ent.clear_entitlements_cache()
    assert await ent.check_feature(None, "user_paying", "alerts_email") is False

    # D20 answering decides, Free included.
    providers["/v1/users/user_paying/entitlements"] = (200, {})
    ent.clear_entitlements_cache()
    assert (await ent.lookup(None, "user_paying")).source == "d20"
    assert await ent.check_feature(None, "user_paying", "alerts_email") is False


@pytest.mark.asyncio
async def test_d20_outage_defers_personal_mail_instead_of_suppressing(
    rdb, monkeypatch, providers, memberships, free_solo
):
    providers["/v1/users/user_tier_d20"] = (200, {"public_metadata": {}})
    assert await _deliver_owned(rdb, monkeypatch, "evening_digest", "user:user_tier_d20") == (
        "plan_unknown"
    )
    gate = await ent.workspace_feature("user:user_tier_d20", None, "alerts_email")
    assert gate is None


# Blocker 3: a Free account cannot get email alerts as a public subscriber.


async def _subscriber(email: str, *, confirmed: bool, cadences: dict | None = None):
    sid = uuid.uuid4()
    await _q(
        "INSERT INTO email_subscribers (id, email, tenant_key, confirmed_at, event_cadences) "
        "VALUES ($1, $2, $3, CASE WHEN $4 THEN now() END, $5::jsonb)",
        sid,
        email,
        f"sub:{sid}",
        confirmed,
        __import__("json").dumps(cadences or {}),
    )
    return sid


async def _drop_subscribers(email: str) -> None:
    await _q("DELETE FROM email_subscribers WHERE lower(email) = lower($1)", email)
    await _q("DELETE FROM email_suppressions WHERE lower(email) = lower($1)", email)
    await _q("DELETE FROM alert_email_batches WHERE lower(recipient) = lower($1)", email)


@pytest.mark.asyncio
async def test_free_account_cannot_sign_up_or_confirm_as_a_subscriber(org_ctx, free_solo):
    _uid, clerk = await _user()
    email = f"{clerk}@example.com"
    c = org_ctx.client
    try:
        r = c.post("/api/email/subscribers", json={"email": email.upper()})
        assert r.status_code == 200 and r.json() == {"status": "pending_confirmation"}
        assert await _q("SELECT 1 FROM email_subscribers WHERE lower(email) = $1", email) == []

        # A subscriber row made before the account (or by any other path) cannot be confirmed.
        await _subscriber(email, confirmed=False)
        token = sign_email_token(email, PURPOSE_CONFIRM)
        r = c.post(f"/api/email/confirm?token={token}")
        assert r.status_code == 403
        (row,) = await _q(
            "SELECT confirmed_at FROM email_subscribers WHERE lower(email) = $1", email
        )
        assert row["confirmed_at"] is None
    finally:
        await _drop_subscribers(email)


@pytest.mark.asyncio
async def test_free_account_subscriber_preferences_cannot_widen(org_ctx, free_solo):
    _uid, clerk = await _user()
    email = f"{clerk}@example.com"
    c = org_ctx.client
    try:
        await _subscriber(email, confirmed=True)
        token = sign_email_token(email, PURPOSE_PREFERENCES)
        r = c.post(
            f"/api/email/preferences?token={token}",
            data={"action": "save", "row_hearings": "immediate"},
        )
        assert r.status_code == 403, r.text
        (row,) = await _q(
            "SELECT event_cadences FROM email_subscribers WHERE lower(email) = $1", email
        )
        assert row["event_cadences"] in ({}, "{}")
        # Unsubscribing is always open.
        r = c.post(f"/api/email/preferences?token={token}", data={"action": "unsubscribe"})
        assert r.status_code == 200
    finally:
        await _drop_subscribers(email)


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_router_suppresses_subscriber_mail_to_a_free_account(
    rdb, monkeypatch, free_solo, memberships
):
    sent: list[str] = []

    async def fake_send(_settings, to, subject, html, text_body, *, idempotency_key=None):
        sent.append(to)
        return True

    monkeypatch.setattr(nr, "_send_alert_email", fake_send)
    monkeypatch.setattr(nr, "_RESEND_MIN_INTERVAL_S", 0)
    _uid, clerk = await _user()
    email = f"{clerk}@example.com"
    try:
        sid = await _subscriber(
            email.upper(), confirmed=True, cadences={"status_changed": "immediate"}
        )
        event = await _event(f"sub:{sid}")
        now = datetime.datetime.now(UTC)
        await nr.route_pending_events(rdb, now)
        await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
        assert sent == []
        (row,) = await _rows([event], "email")
        assert row["status"] == "suppressed" and row["last_error"] == "plan_not_entitled"
    finally:
        await _drop_subscribers(email)


async def test_router_subscriber_rows_follow_the_matching_account(free_solo, memberships):
    row = type("R", (), {"user_id": None, "tenant_key": "sub:x", "clerk_user_id": None})
    free = type("R", (row,), {"account_clerk_user_id": "user_free_sub"})
    plain = type("R", (row,), {"account_clerk_user_id": None})
    kept, denied, deferred = await nr.plan_filter([free, plain], "email")
    assert kept == [plain] and denied == [free] and deferred == []


# Blocker 4: another workspace's suppressed row never stands in for a paying org's mail.


@pytest.mark.asyncio
async def test_free_personal_suppression_does_not_dedupe_paying_org_amendments(rdb):
    to = f"tier-{uuid.uuid4().hex[:8]}@example.com"
    item = f"bill:{uuid.uuid4().hex[:6]}|A1"
    keys = [f"tier-dedupe:{uuid.uuid4().hex}" for _ in range(3)]
    try:
        await _q(
            "INSERT INTO org_mail_sends (id, kind, dedupe_key, owner_key, to_email, subject, "
            "items, meta, attempts, status, error) VALUES "
            "($1, 'amend_now', $2, 'user:user_tier_free', $3, 's', $4, '{}'::jsonb, 1, "
            "'suppressed', 'plan_not_entitled')",
            uuid.uuid4(),
            keys[0],
            to,
            [item],
        )
        # The paying organization still owes this item.
        assert await already_had(rdb, to, "amend_now", [item], own_key="org:org_paying") == set()
        # The Free workspace's own suppression stays final for itself.
        assert await already_had(
            rdb, to, "amend_now", [item], own_key="user:user_tier_free"
        ) == {item}
        # Mail another workspace actually delivered still counts.
        await _q(
            "INSERT INTO org_mail_sends (id, kind, dedupe_key, owner_key, to_email, subject, "
            "items, meta, attempts, status) VALUES "
            "($1, 'amend_now', $2, 'org:org_other', $3, 's', $4, '{}'::jsonb, 1, 'sent')",
            uuid.uuid4(),
            keys[1],
            to,
            [item],
        )
        assert await already_had(rdb, to, "amend_now", [item], own_key="org:org_paying") == {
            item
        }
    finally:
        await _q("DELETE FROM org_mail_sends WHERE dedupe_key = ANY($1::text[])", keys)


# Caveat 3: a paying organization's member keeps alerts on their private lists.


async def test_paying_org_membership_grants_personal_alert_channels(plans, memberships, free_solo):
    plans.update({"org_tier_ent": "enterprise", "org_tier_freeorg": "free"})
    memberships["user_tier_member"] = ("org_tier_ent",)
    memberships["user_tier_freeorg"] = ("org_tier_freeorg",)
    memberships["user_tier_lost"] = None
    for key in ("alerts_email", "alerts_sms"):
        assert await ent.check_feature(None, "user_tier_member", key) is True
        assert await ent.workspace_feature("user:user_tier_member", None, key) is True
        assert await ent.check_feature(None, "user_tier_freeorg", key) is False
        # Clerk did not answer about memberships: unknown, never a final no.
        assert await ent.check_feature(None, "user_tier_lost", key) is None
    # Only alert channels come from membership, not the organization's other features.
    assert await ent.check_feature(None, "user_tier_member", "team") is False


async def test_user_org_ids_reads_clerk_memberships(providers):
    providers["/v1/users/user_m/organization_memberships"] = (
        200,
        {"data": [{"organization": {"id": "org_b"}}, {"organization": {"id": "org_a"}}]},
    )
    assert await ent.user_org_ids("user_m") == ("org_a", "org_b")
    assert await ent.user_org_ids("user_down") is None


@pytest.mark.asyncio
async def test_enterprise_member_turns_on_private_list_alerts(
    org_ctx, texts, plans, memberships, free_solo
):
    _uid, clerk = await _user()
    plans["org_tier_ent2"] = "enterprise"
    memberships[clerk] = ("org_tier_ent2",)
    c = org_ctx.sign_in(clerk)  # personal workspace, no organization in the session

    body = c.get(URL_ME).json()
    assert body["channels"]["email"]["entitled"] is True
    assert body["channels"]["sms"]["entitled"] is True
    r = c.patch(URL_ME, json={"rules": {"bill_moves": {"email": "immediate"}}})
    assert r.status_code == 200, r.text
    assert c.post("/api/me/sms/start", json={"phone": _phone()}).status_code == 200
    assert len(texts) == 1


@pytest.mark.asyncio
async def test_enterprise_member_gets_private_list_mail(
    rdb, monkeypatch, plans, memberships, free_solo
):
    plans["org_tier_ent3"] = "enterprise"
    memberships["user_tier_m3"] = ("org_tier_ent3",)
    assert await _deliver_owned(rdb, monkeypatch, "evening_digest", "user:user_tier_m3") not in (
        "plan_not_entitled",
        "plan_unknown",
    )
    memberships["user_tier_m4"] = None
    assert await _deliver_owned(rdb, monkeypatch, "evening_digest", "user:user_tier_m4") == (
        "plan_unknown"
    )
