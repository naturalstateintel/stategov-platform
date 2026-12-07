"""D20 as the authoritative plan for a person outside any organization.

`GET {ENTITLEMENTS_URL}/v1/users/{clerk_user_id}/entitlements` answers for
a solo user the way `/v1/orgs/{id}/entitlements` answers for an organization:

- 200 decides, over whatever Clerk's public metadata says (a paid plan before
  Clerk syncs, a cancellation over a stale Clerk plan, denials last);
- anything else is an outage, a 404 included by default: protected writes
  answer 503 and Pro alert mail is deferred, never silently dropped. A wrong
  base path answers 404 too, and must not finalize a paying person as Free;
- with ENTITLEMENTS_USER_ROUTE_ALLOW_404_FALLBACK on (rolling deploys only),
  a 404 falls back to Clerk metadata and organization membership as a known
  answer, as before D20 knew about people.
"""

from __future__ import annotations

import httpx
import pytest
from fastapi import HTTPException

from legtrack_platform import entitlements as ent
from legtrack_platform.org_mail import send as org_send

pytest_plugins = ["tests.test_org_workspace"]

PAID = ("alerts_email", "alerts_sms", "whip", "clips", "connect_ai")
USER = "user_d20_solo"
D20_PATH = f"/v1/users/{USER}/entitlements"
CLERK_PATH = f"/v1/users/{USER}"


FALLBACK_ENV = "ENTITLEMENTS_USER_ROUTE_ALLOW_404_FALLBACK"


@pytest.fixture(autouse=True)
def free_solo(monkeypatch):
    """Personal accounts resolve to Free with no plan on record, as in production.

    The 404 fallback flag starts unset (the production default) whatever the
    shell running the suite exports.
    """
    monkeypatch.setattr(ent, "SOLO_PLAN", "free")
    monkeypatch.delenv(FALLBACK_ENV, raising=False)
    ent.clear_entitlements_cache()
    yield
    ent.clear_entitlements_cache()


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
    """D20 and Clerk configured, answered by {path: (status, body) or an exception}.

    A path not in the table fails like a network error. Every request is
    recorded in `providers.calls`.
    """

    class Answers(dict):
        calls: list[tuple[str, str]]

    answers = Answers()
    answers.calls = []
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
        answers.calls.append((path, request.headers.get("Authorization", "")))
        if path not in answers:
            raise httpx.ConnectError("down", request=request)
        answer = answers[path]
        if isinstance(answer, Exception):
            raise answer
        status, body = answer
        return httpx.Response(status, json=body)

    real_client = httpx.AsyncClient

    def client(*args, **kwargs):
        assert kwargs.get("timeout") == 2.0
        kwargs["transport"] = httpx.MockTransport(handler)
        return real_client(*args, **kwargs)

    monkeypatch.setattr(ent, "get_settings", lambda: settings)
    monkeypatch.setattr(ent.httpx, "AsyncClient", client)
    ent.clear_entitlements_cache()
    yield answers
    ent.clear_entitlements_cache()


async def _features(user: str = USER) -> dict[str, bool | None]:
    return {k: await ent.check_feature(None, user, k) for k in PAID}


# ---------------------------------------------------------------------------
# 200: D20 decides
# ---------------------------------------------------------------------------


async def test_d20_pro_unlocks_over_empty_clerk_metadata(providers, memberships):
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    providers[D20_PATH] = (200, {"plan": "pro", "products": [], "deny": [], "source": "stripe"})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == "d20" and snapshot.plan == "pro"
    assert set(PAID) <= snapshot.allowed
    assert await _features() == dict.fromkeys(PAID, True)
    # Asked with the service token, once: Clerk is not consulted when D20 answers.
    assert providers.calls == [(D20_PATH, "Bearer d20-token")]


async def test_d20_pro_unlocks_over_stale_clerk_free(providers, memberships):
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "free"}})
    providers[D20_PATH] = (200, {"plan": "builder"})
    assert await _features() == dict.fromkeys(PAID, True)


async def test_d20_free_after_cancellation_revokes_stale_clerk_pro(providers, memberships):
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "pro"}})
    providers[D20_PATH] = (200, {"plan": "free"})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == "d20" and snapshot.plan == "free"
    assert await _features() == dict.fromkeys(PAID, False)
    assert await ent.check_feature(None, USER, "alerts") is True
    # Known: refused as not entitled (403 at the route), never 503.
    assert await ent.has_feature(None, USER, "alerts_email") is False


async def test_d20_server_denial_wins_last(providers, memberships):
    providers[D20_PATH] = (200, {"plan": "pro", "deny": ["alerts_sms"], "products": ["mcp"]})
    snapshot = await ent.lookup(None, USER)
    assert "alerts_sms" not in snapshot.allowed
    assert await ent.check_feature(None, USER, "alerts_sms") is False
    assert await ent.check_feature(None, USER, "alerts_email") is True
    assert snapshot.payload()["deny"] == ["alerts_sms"]
    assert snapshot.payload()["products"] == ["mcp"]


async def test_d20_answer_is_cached_for_a_minute(providers, memberships, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ent, "monotonic", lambda: now[0])
    providers[D20_PATH] = (200, {"plan": "pro"})
    first = await ent.lookup(None, USER)
    now[0] += ent.CACHE_SECONDS - 0.1
    assert await ent.lookup(None, USER) is first
    now[0] += 0.1
    assert await ent.lookup(None, USER) is not first
    assert [p for p, _ in providers.calls] == [D20_PATH, D20_PATH]


def test_me_reports_the_d20_plan(providers, memberships, as_member):
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    providers[D20_PATH] = (200, {"plan": "pro"})
    c = as_member(USER)
    me = c.get("/api/me")
    assert me.status_code == 200, me.text
    assert me.json()["entitlements"]["plan"] == "pro"
    assert me.json()["entitlements"]["source"] == "d20"
    # Email alerts turn on even though Clerk has not synced the plan yet.
    assert c.put("/api/me/digest", json={"enabled": True}).status_code == 200
    assert c.put("/api/me/digest", json={"enabled": False}).status_code == 200


def test_me_reports_free_after_cancellation(providers, memberships, as_member):
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "pro"}})
    providers[D20_PATH] = (200, {"plan": "free"})
    c = as_member(USER)
    me = c.get("/api/me")
    assert me.json()["entitlements"]["plan"] == "free"
    r = c.put("/api/me/digest", json={"enabled": True})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "feature_not_entitled"


# ---------------------------------------------------------------------------
# 404 by default: an outage, never a known Free
# ---------------------------------------------------------------------------


class _Db:
    """Stands in for the session `deliver` commits on; claims are recorded."""

    async def commit(self):
        return None


@pytest.fixture
def mail_rows(monkeypatch):
    """org_mail claims and finishes, recorded instead of written."""
    rows: dict[str, list] = {"claimed": [], "finished": []}

    async def claim(db, m):
        rows["claimed"].append(m.dedupe_key)
        return len(rows["claimed"])

    async def finish(db, rid, status, error=None, provider_id=None):
        rows["finished"].append((rid, status, error))

    monkeypatch.setattr(org_send, "_claim", claim)
    monkeypatch.setattr(org_send, "_finish", finish)
    return rows


@pytest.fixture
def warnings_logged(monkeypatch):
    """Messages `entitlements` logs at WARNING, formatted.

    Recorded on the module logger directly: Alembic's logging setup in the
    suite disables existing loggers, so caplog never sees them.
    """
    messages: list[str] = []

    def warning(msg, *args, **kwargs):
        messages.append(msg % args if args else msg)

    monkeypatch.setattr(ent.logger, "warning", warning)
    return messages


def _digest(owner: str, key: str) -> org_send.Message:
    return org_send.Message(
        kind="evening_digest",
        dedupe_key=key,
        to="reader@example.com",
        subject="s",
        html="<p>h</p>",
        text="t",
        owner_key=owner,
    )


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        (None, False),
        ("", False),
        ("0", False),
        ("false", False),
        ("no", False),
        ("off", False),
        ("2", False),
        ("1", True),
        ("true", True),
        ("TRUE", True),
        ("yes", True),
        (" Yes ", True),
    ],
)
def test_404_fallback_flag_is_opt_in(monkeypatch, value, expected):
    assert ent.USER_ROUTE_404_FALLBACK_ENV == FALLBACK_ENV
    if value is None:
        monkeypatch.delenv(FALLBACK_ENV, raising=False)
    else:
        monkeypatch.setenv(FALLBACK_ENV, value)
    assert ent.user_route_404_fallback() is expected


@pytest.fixture(params=[None, "0"], ids=["unset", "zero"])
def default_mode(request, monkeypatch):
    """The fail-closed default: the flag unset or set to something false."""
    if request.param is None:
        monkeypatch.delenv(FALLBACK_ENV, raising=False)
    else:
        monkeypatch.setenv(FALLBACK_ENV, request.param)


async def test_d20_404_with_empty_clerk_metadata_is_unknown(
    providers, memberships, default_mode, warnings_logged
):
    # A paying person whose Clerk sync is pending, behind a wrong D20 base path.
    providers[D20_PATH] = (404, {"detail": "not found"})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == ent.SOURCE_UNAVAILABLE
    assert await _features() == dict.fromkeys(PAID, None)
    assert await ent.check_feature(None, USER, "alerts") is True
    assert any(
        "d20_user_route_404" in m and FALLBACK_ENV in m and "ENTITLEMENTS_URL" in m
        for m in warnings_logged
    )
    # Unknown: 503 entitlements_unavailable, never a 403 upgrade prompt.
    with pytest.raises(HTTPException) as refused:
        await ent.has_feature(None, USER, "alerts_email")
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "entitlements_unavailable"


async def test_d20_404_is_cached_as_an_outage(providers, memberships, default_mode, monkeypatch):
    now = [100.0]
    monkeypatch.setattr(ent, "monotonic", lambda: now[0])
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    first = await ent.lookup(None, USER)
    expires, _ = ent._cache[("", USER)]
    assert expires == now[0] + ent.UNAVAILABLE_CACHE_SECONDS
    now[0] += ent.UNAVAILABLE_CACHE_SECONDS - 0.1
    assert await ent.lookup(None, USER) is first
    now[0] += 0.1
    # Asked again after ten seconds: a fixed URL takes effect on the next pass.
    providers[D20_PATH] = (200, {"plan": "pro"})
    fixed = await ent.lookup(None, USER)
    assert fixed.source == "d20" and fixed.plan == "pro"
    assert [p for p, _ in providers.calls].count(D20_PATH) == 2


async def test_d20_404_defers_pro_alert_mail(providers, memberships, default_mode, mail_rows):
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    owner = f"user:{USER}"
    assert await ent.workspace_feature(owner, None, "alerts_email") is None
    gates = await ent.channel_gates(owner, None, unknown_allows=True)
    assert gates == {"email": True, "sms": True}  # routed now, checked again before sending
    # Deferred before anything is claimed: no plan_not_entitled row is final.
    assert await org_send.deliver(_Db(), _digest(owner, "d20-404-defer")) == "plan_unknown"
    assert mail_rows == {"claimed": [], "finished": []}

    # The base path is fixed and D20 answers Pro: the same mail is entitled.
    providers[D20_PATH] = (200, {"plan": "pro"})
    ent.clear_entitlements_cache()
    assert await ent.workspace_feature(owner, None, "alerts_email") is True


async def test_d20_404_with_clerk_pro_still_answers(providers, memberships, default_mode):
    # As in any outage, an explicit Clerk grant confirms and a denial refuses.
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "pro", "deny": ["alerts_sms"]}})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == ent.SOURCE_UNAVAILABLE and snapshot.plan == "pro"
    assert await ent.check_feature(None, USER, "alerts_email") is True
    assert await ent.check_feature(None, USER, "whip") is True
    assert await ent.check_feature(None, USER, "alerts_sms") is False


async def test_d20_404_with_clerk_pro_sends_alert_mail(
    providers, memberships, default_mode, mail_rows, monkeypatch
):
    monkeypatch.setattr(org_send, "mode", lambda: "dry_run")

    async def not_suppressed(db, to):
        return False

    monkeypatch.setattr(org_send.notifier, "is_suppressed", not_suppressed)
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "pro"}})
    status = await org_send.deliver(_Db(), _digest(f"user:{USER}", "d20-404-clerk-pro"))
    assert status == "dry_run"
    assert mail_rows["finished"] == [(1, "dry_run", None)]


async def test_d20_404_keeps_enterprise_membership_alerts(providers, memberships, default_mode):
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    providers["/v1/orgs/org_paying/users/user_d20_solo/entitlements"] = (
        200,
        {"plan": "enterprise"},
    )
    memberships[USER] = ("org_paying",)
    assert await ent.check_feature(None, USER, "alerts_email") is True
    assert await ent.check_feature(None, USER, "alerts_sms") is True
    # Membership lends alerts on private lists only; the person's own paid
    # tools stay unknown until D20 answers.
    assert await ent.check_feature(None, USER, "whip") is None


async def test_d20_404_with_no_clerk_key_is_unknown(
    providers, memberships, default_mode, monkeypatch
):
    settings = ent.get_settings()
    settings.clerk_secret_key = ""
    providers[D20_PATH] = (404, {})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == ent.SOURCE_UNAVAILABLE
    assert await ent.check_feature(None, USER, "alerts_email") is None
    assert CLERK_PATH not in [p for p, _ in providers.calls]


def test_d20_404_refuses_a_protected_write_with_503(
    providers, memberships, as_member, monkeypatch, default_mode
):
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "1")
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    c = as_member(USER)
    r = c.put("/api/me/digest", json={"enabled": True})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "entitlements_unavailable"
    assert c.put("/api/me/digest", json={"enabled": False}).status_code == 200
    me = c.get("/api/me")
    assert me.status_code == 200
    assert me.json()["entitlements"]["source"] == ent.SOURCE_UNAVAILABLE


# ---------------------------------------------------------------------------
# 404 with ENTITLEMENTS_USER_ROUTE_ALLOW_404_FALLBACK on: Clerk decides
# ---------------------------------------------------------------------------


@pytest.fixture(params=["1", "true", "YES"])
def allow_404_fallback(request, monkeypatch):
    """Rolling-deploy mode: D20 without the user route reads as "no record"."""
    monkeypatch.setenv(FALLBACK_ENV, request.param)


async def test_opt_in_404_falls_back_to_clerk_pro(providers, memberships, allow_404_fallback):
    providers[D20_PATH] = (404, {"detail": "not found"})
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "pro"}})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == "clerk" and snapshot.plan == "pro"
    assert await _features() == dict.fromkeys(PAID, True)


async def test_opt_in_404_with_empty_clerk_metadata_is_a_known_free(
    providers, memberships, allow_404_fallback, warnings_logged
):
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    snapshot = await ent.lookup(None, USER)
    # Not an outage: nothing on record anywhere is Free.
    assert snapshot.source == "clerk" and snapshot.plan == "free"
    assert await _features() == dict.fromkeys(PAID, False)
    assert not any("d20_user_route_404" in m for m in warnings_logged)
    # Known: refused as not entitled (403 at the route), never 503.
    assert await ent.has_feature(None, USER, "alerts_email") is False


async def test_opt_in_404_is_cached_for_a_minute(
    providers, memberships, allow_404_fallback, monkeypatch
):
    now = [100.0]
    monkeypatch.setattr(ent, "monotonic", lambda: now[0])
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    first = await ent.lookup(None, USER)
    expires, _ = ent._cache[("", USER)]
    assert expires == now[0] + ent.CACHE_SECONDS
    now[0] += ent.CACHE_SECONDS - 0.1
    assert await ent.lookup(None, USER) is first
    assert [p for p, _ in providers.calls].count(D20_PATH) == 1


async def test_opt_in_404_with_empty_clerk_suppresses_alert_mail(
    providers, memberships, allow_404_fallback, mail_rows
):
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    status = await org_send.deliver(_Db(), _digest(f"user:{USER}", "d20-404-opt-in"))
    assert status == org_send.PLAN_NOT_ENTITLED
    assert mail_rows["finished"] == [(1, "suppressed", org_send.PLAN_NOT_ENTITLED)]


async def test_opt_in_404_keeps_enterprise_membership_alerts(
    providers, memberships, allow_404_fallback
):
    providers[D20_PATH] = (404, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    providers["/v1/orgs/org_paying/users/user_d20_solo/entitlements"] = (
        200,
        {"plan": "enterprise"},
    )
    memberships[USER] = ("org_paying",)
    assert await ent.check_feature(None, USER, "alerts_email") is True
    assert await ent.check_feature(None, USER, "alerts_sms") is True
    # Membership lends alerts on private lists only, not the paid tools.
    assert await ent.check_feature(None, USER, "whip") is False


async def test_opt_in_404_with_no_clerk_key_is_free(
    providers, memberships, allow_404_fallback, monkeypatch
):
    settings = ent.get_settings()
    settings.clerk_secret_key = ""
    providers[D20_PATH] = (404, {})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == ent.SOURCE_DEFAULT and snapshot.plan == "free"
    assert await ent.check_feature(None, USER, "alerts_email") is False


@pytest.mark.parametrize("flag", [None, "1"], ids=["default", "opt_in"])
async def test_d20_404_and_clerk_down_is_unknown(providers, memberships, monkeypatch, flag):
    if flag is None:
        monkeypatch.delenv(FALLBACK_ENV, raising=False)
    else:
        monkeypatch.setenv(FALLBACK_ENV, flag)
    providers[D20_PATH] = (404, {})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == ent.SOURCE_UNAVAILABLE
    assert await ent.check_feature(None, USER, "alerts_email") is None


async def test_org_lookup_is_unchanged_by_the_user_route(providers, memberships):
    # A member's own org row missing (404) still falls back to the org's grant.
    providers["/v1/orgs/org_x/users/user_d20_solo/entitlements"] = (404, {})
    providers["/v1/orgs/org_x/entitlements"] = (200, {"plan": "pro"})
    providers[D20_PATH] = (200, {"plan": "free"})
    assert await ent.check_feature("org_x", USER, "alerts_email") is True
    assert D20_PATH not in [p for p, _ in providers.calls]


# ---------------------------------------------------------------------------
# 500 and timeouts: W78B fail-closed outage behavior
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "failure",
    [
        (500, {"detail": "boom"}),
        (503, {}),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
    ],
    ids=["500", "503", "timeout", "connect"],
)
async def test_d20_outage_with_empty_clerk_is_unknown_and_writes_503(
    providers, memberships, failure
):
    providers[D20_PATH] = failure
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    snapshot = await ent.lookup(None, USER)
    assert snapshot.source == ent.SOURCE_UNAVAILABLE
    assert await _features() == dict.fromkeys(PAID, None)
    assert await ent.check_feature(None, USER, "alerts") is True
    # Cached briefly, so the next request asks again.
    expires, _ = ent._cache[("", USER)]
    assert expires - ent.monotonic() <= ent.UNAVAILABLE_CACHE_SECONDS
    with pytest.raises(HTTPException) as refused:
        await ent.has_feature(None, USER, "alerts_email")
    assert refused.value.status_code == 503
    assert refused.value.detail["code"] == "entitlements_unavailable"


async def test_d20_outage_with_stale_clerk_pro_still_answers(providers, memberships):
    # During an outage an explicit Clerk grant still confirms; a denial still refuses.
    providers[D20_PATH] = (500, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {"plan": "pro", "deny": ["alerts_sms"]}})
    assert await ent.check_feature(None, USER, "alerts_email") is True
    assert await ent.check_feature(None, USER, "alerts_sms") is False


def test_d20_outage_refuses_a_protected_write_with_503(
    providers, memberships, as_member, monkeypatch
):
    monkeypatch.setenv("ENFORCE_ENTITLEMENTS", "1")
    providers[D20_PATH] = (500, {})
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    c = as_member(USER)
    r = c.put("/api/me/digest", json={"enabled": True})
    assert r.status_code == 503, r.text
    assert r.json()["detail"]["code"] == "entitlements_unavailable"
    assert r.headers["Retry-After"] == str(ent.UNAVAILABLE_CACHE_SECONDS)
    # Turning email off stays open during the outage.
    assert c.put("/api/me/digest", json={"enabled": False}).status_code == 200
    # GET /me still answers, with the unknown plan reported for a solo user.
    me = c.get("/api/me")
    assert me.status_code == 200
    assert me.json()["entitlements"]["source"] == ent.SOURCE_UNAVAILABLE


async def test_d20_outage_defers_pro_alert_mail(providers, memberships):
    providers[D20_PATH] = httpx.ReadTimeout("slow")
    providers[CLERK_PATH] = (200, {"public_metadata": {}})
    owner = f"user:{USER}"
    assert await ent.workspace_feature(owner, None, "alerts_email") is None
    gates = await ent.channel_gates(owner, None, unknown_allows=True)
    assert gates == {"email": True, "sms": True}  # routed now, checked again before sending
    m = org_send.Message(
        kind="evening_digest",
        dedupe_key="d20-outage-defer",
        to="reader@example.com",
        subject="s",
        html="<p>h</p>",
        text="t",
        owner_key=owner,
    )
    # Deferred before anything is claimed: the next pass asks again.
    assert await org_send.deliver(None, m) == "plan_unknown"

    # D20 recovers with Pro: the same mail is entitled.
    providers[D20_PATH] = (200, {"plan": "pro"})
    ent.clear_entitlements_cache()
    assert await ent.workspace_feature(owner, None, "alerts_email") is True
