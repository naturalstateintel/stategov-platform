"""GET /me/alerts includes the active organization's watch-list alerts.

Org watch lists write their events under `org:<clerk org id>`. The inbox reads
the organization only from the verified session token, after
auth.drop_restricted_org, so: a member sees the org's alerts beside their own,
a non-member and a restricted member see none of them, and switching the
active organization switches which org's alerts show. Requests go through the
real get_clerk_claims; only the JWT signature check is stubbed.
"""

import asyncio
import datetime
import uuid

import asyncpg
import pytest

from legtrack_platform import auth, org_roles
from legtrack_platform.auth import get_or_create_user
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN

H = {"Authorization": "Bearer t"}
UTC = datetime.UTC


def _run() -> str:
    return uuid.uuid4().hex[:8]


def _sql(sql: str, *args):
    async def go():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            return await conn.fetchval(sql, *args)
        finally:
            await conn.close()

    return asyncio.run(go())


@pytest.fixture
def signed_in(endpoint_client, monkeypatch):
    who: dict = {}

    async def _none(*_a):
        return None

    monkeypatch.setattr(auth, "verify_claims", lambda _token: dict(who))
    monkeypatch.setattr(auth, "_fetch_clerk_email", _none)
    monkeypatch.setattr(org_roles, "clerk_member_role", _none)
    # Resolve the person from the token, as production does, so per-person
    # state (alerts_seen_at) lands on the caller and not the fixture user.
    app.dependency_overrides.pop(get_or_create_user, None)

    def as_(sub: str, org: str | None = None, v2: bool = False):
        who.clear()
        who["sub"] = sub
        if org and v2:
            who["o"] = {"id": org, "rol": "member"}
        elif org:
            who.update(org_id=org, org_role="org:member", org_slug="firm")
        return endpoint_client

    return as_


def _bill(run: str) -> uuid.UUID:
    sess = _sql("SELECT id FROM sessions WHERE code = '2025R'")
    if sess is None:
        sess = _sql(
            "INSERT INTO sessions (id, code, year, session_type, name) "
            "VALUES (gen_random_uuid(), '2025R', 2025, 'regular', '2025 Regular Session') "
            "RETURNING id"
        )
    return _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES (gen_random_uuid(), $1, $2, 'H', 'HB', 1, 'Inbox org bill', 'pending') RETURNING id",
        sess, f"HBO{run}",
    )


def _event(tenant_key: str, bill: uuid.UUID, list_id: str = "my-list") -> str:
    """An agenda alert on one list of `tenant_key`, as the emitter writes it."""
    sub = _sql(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, bill_id, jurisdiction) "
        "VALUES (gen_random_uuid(), $1, $2, 'bill', $3, 'AR') RETURNING id",
        tenant_key, list_id, bill,
    )
    eid = _sql(
        "INSERT INTO alert_events (id, tenant_key, subscription_item_id, bill_id, event_type, payload) "
        "VALUES (gen_random_uuid(), $1, $2, $3, 'agenda_changed', "
        "'{\"change\": \"added\", \"new_agenda\": true}'::jsonb) RETURNING id",
        tenant_key, sub, bill,
    )
    return str(eid)


def _inbox(client, **headers) -> dict[str, dict]:
    r = client.get("/api/me/alerts?limit=200", headers={**H, **headers})
    assert r.status_code == 200, r.text
    return {a["id"]: a for a in r.json()}


@pytest.mark.parametrize("v2", [False, True])
def test_member_sees_org_alerts_and_own(signed_in, v2):
    run = _run()
    org, other, member = f"org_{run}", f"org_o{run}", f"user_m{run}"
    bill = _bill(run)
    org_e = _event(f"org:{org}", bill)
    own_e = _event(f"user:{member}", bill)
    other_e = _event(f"org:{other}", bill)

    got = _inbox(signed_in(member, org, v2))
    assert org_e in got and own_e in got
    assert other_e not in got
    assert got[org_e]["group_id"] == "my-list"
    assert got[org_e]["bill_id"] == f"HBO{run}"


def test_non_member_sees_no_org_alerts(signed_in):
    run = _run()
    org = f"org_{run}"
    bill = _bill(run)
    org_e = _event(f"org:{org}", bill)

    # No organization on the session, or a different one.
    assert org_e not in _inbox(signed_in(f"user_n{run}"))
    assert org_e not in _inbox(signed_in(f"user_n{run}", f"org_x{run}"))
    # The page's X-SG-Org header never widens what the token allows.
    assert org_e not in _inbox(signed_in(f"user_n{run}"), **{"X-SG-Org": org})


def test_restricted_member_sees_no_org_alerts(signed_in):
    run = _run()
    org, walled, by_mail = f"org_{run}", f"user_r{run}", f"user_e{run}"
    _sql("INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)", org, walled)
    _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES (gen_random_uuid(), $1, $2)",
        by_mail, f"Walled.{run}@Example.com",
    )
    _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org, f"walled.{run}@example.com",
    )
    bill = _bill(run)
    org_e = _event(f"org:{org}", bill)
    own_e = _event(f"user:{walled}", bill)

    got = _inbox(signed_in(walled, org))
    assert org_e not in got
    assert own_e in got  # their own alerts still show
    assert org_e not in _inbox(signed_in(by_mail, org))
    # A member of the same org who is not restricted does see it (their email
    # is known, so the email restriction clears them).
    _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES (gen_random_uuid(), $1, $2)",
        f"user_m{run}", f"member.{run}@example.com",
    )
    assert org_e in _inbox(signed_in(f"user_m{run}", org))


def test_restricted_by_email_on_first_request_sees_no_org_alerts(signed_in, monkeypatch):
    # No users row yet: the email only arrives from Clerk during this request.
    run = _run()
    org, newcomer = f"org_{run}", f"user_f{run}"
    _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org, f"first.{run}@example.com",
    )
    bill = _bill(run)
    org_e = _event(f"org:{org}", bill)

    async def _mail(_sub):
        return f"First.{run}@Example.com"

    monkeypatch.setattr(auth, "_fetch_clerk_email", _mail)
    assert org_e not in _inbox(signed_in(newcomer, org))
    r = signed_in(newcomer, org).get("/api/me/digest", headers=H)
    assert r.json()["workspace"] == f"user:{newcomer}"


def test_unknown_email_with_email_restrictions_stays_personal(signed_in):
    # Clerk gives no email, and the org walls someone off by email: the caller
    # cannot be cleared, so they see only their own workspace.
    run = _run()
    org, member = f"org_{run}", f"user_u{run}"
    _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1, $2)",
        org, f"someone.{run}@example.com",
    )
    bill = _bill(run)
    org_e = _event(f"org:{org}", bill)
    own_e = _event(f"user:{member}", bill)

    got = _inbox(signed_in(member, org))
    assert org_e not in got and own_e in got
    # The same caller in an org with no email restrictions is not affected.
    other = f"org_o{run}"
    other_e = _event(f"org:{other}", bill)
    assert other_e in _inbox(signed_in(member, other))


def test_org_switch_switches_org_alerts(signed_in):
    run = _run()
    org_a, org_b, member = f"org_a{run}", f"org_b{run}", f"user_m{run}"
    bill = _bill(run)
    a_e = _event(f"org:{org_a}", bill)
    b_e = _event(f"org:{org_b}", bill)
    own_e = _event(f"user:{member}", bill)

    in_a = _inbox(signed_in(member, org_a))
    assert a_e in in_a and b_e not in in_a and own_e in in_a
    in_b = _inbox(signed_in(member, org_b))
    assert b_e in in_b and a_e not in in_b and own_e in in_b
    personal = _inbox(signed_in(member))
    assert own_e in personal and a_e not in personal and b_e not in personal
    # A page still drawn for org A, holding a token minted for org B, gets B.
    stale = _inbox(signed_in(member, org_b), **{"X-SG-Org": org_a})
    assert b_e in stale and a_e not in stale


def test_org_alert_read_state_is_per_person(signed_in):
    run = _run()
    org, reader, other = f"org_{run}", f"user_r{run}", f"user_o{run}"
    bill = _bill(run)
    org_e = _event(f"org:{org}", bill)

    c = signed_in(reader, org)
    assert _inbox(c)[org_e]["read"] is False
    r = c.post("/api/me/alerts/seen", headers=H, json={})
    assert r.status_code == 200, r.text
    assert _inbox(signed_in(reader, org))[org_e]["read"] is True
    # Another member's read state is their own.
    assert _inbox(signed_in(other, org))[org_e]["read"] is False


def test_org_list_alert_setting_off_hides_its_alerts(signed_in):
    run = _run()
    org, member = f"org_{run}", f"user_m{run}"
    bill = _bill(run)
    muted = _event(f"org:{org}", bill, "my-muted")
    kept = _event(f"org:{org}", bill, "my-kept")
    _sql(
        "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode) VALUES ($1, 'my-muted', 'off')",
        f"org:{org}",
    )

    got = _inbox(signed_in(member, org))
    assert kept in got and muted not in got


# ---------------------------------------------------------------------------
# /me/digest: the evening digest preference, per reader per workspace
# ---------------------------------------------------------------------------


def test_digest_defaults_off_at_six(signed_in):
    run = _run()
    r = signed_in(f"user_d{run}", f"org_{run}").get("/api/me/digest", headers=H)
    assert r.status_code == 200, r.text
    assert r.json()["workspace"] == f"org:org_{run}"
    assert (r.json()["enabled"], r.json()["hour"]) == (False, 18)


def test_digest_saves_per_workspace(signed_in):
    run = _run()
    me, org = f"user_d{run}", f"org_{run}"
    c = signed_in(me, org)
    r = c.put("/api/me/digest", headers=H, json={"enabled": True, "hour": 20})
    assert r.status_code == 200, r.text
    assert (r.json()["enabled"], r.json()["hour"]) == (True, 20)
    # Switching off without an hour keeps the saved hour.
    r = c.put("/api/me/digest", headers=H, json={"enabled": False})
    assert (r.json()["enabled"], r.json()["hour"]) == (False, 20)
    assert _sql(
        "SELECT hour FROM org_digest_prefs WHERE tenant_key = $1 AND clerk_user_id = $2",
        f"org:{org}", me,
    ) == 20
    # The personal workspace is a separate setting.
    personal = signed_in(me).get("/api/me/digest", headers=H).json()
    assert personal["workspace"] == f"user:{me}"
    assert (personal["enabled"], personal["hour"]) == (False, 18)


@pytest.mark.parametrize("hour", [14, 23, -1])
def test_digest_hour_out_of_range_is_422(signed_in, hour):
    run = _run()
    r = signed_in(f"user_d{run}", f"org_{run}").put(
        "/api/me/digest", headers=H, json={"enabled": True, "hour": hour}
    )
    assert r.status_code == 422, r.text


def test_digest_restricted_member_sets_only_personal(signed_in):
    run = _run()
    org, walled = f"org_{run}", f"user_r{run}"
    _sql("INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1, $2)", org, walled)
    r = signed_in(walled, org).put("/api/me/digest", headers=H, json={"enabled": True})
    assert r.status_code == 200, r.text
    assert r.json()["workspace"] == f"user:{walled}"
    assert _sql("SELECT count(*) FROM org_digest_prefs WHERE tenant_key = $1", f"org:{org}") == 0


def test_digest_follows_org_switch(signed_in):
    run = _run()
    me, org_a, org_b = f"user_d{run}", f"org_a{run}", f"org_b{run}"
    assert signed_in(me, org_a).put("/api/me/digest", headers=H, json={"enabled": True, "hour": 16}).status_code == 200
    in_b = signed_in(me, org_b, v2=True).get("/api/me/digest", headers=H).json()
    assert in_b["workspace"] == f"org:{org_b}"
    assert (in_b["enabled"], in_b["hour"]) == (False, 18)
    in_a = signed_in(me, org_a).get("/api/me/digest", headers=H).json()
    assert (in_a["enabled"], in_a["hour"]) == (True, 16)


def test_inbox_asks_clerk_for_an_unknown_email_once_per_request(signed_in, monkeypatch):
    # The member check and the route both need the caller's users row. While
    # the email is unknown each lookup asks Clerk, so the row is resolved once.
    run = _run()
    org, member = f"org_{run}", f"user_c{run}"
    calls: list[str] = []

    async def _mail(sub):
        calls.append(sub)
        return None

    monkeypatch.setattr(auth, "_fetch_clerk_email", _mail)
    _inbox(signed_in(member, org))
    assert calls == [member]


async def test_first_sight_race_takes_the_row_the_other_request_made(db, monkeypatch):
    # Two first requests for one person: the other one inserts the users row
    # while this one is still asking Clerk for the email.
    run = _run()
    sub = f"user_race{run}"

    async def _mail(_sub):
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "INSERT INTO users (id, clerk_user_id, email) VALUES (gen_random_uuid(), $1, $2)",
                sub,
                f"winner.{run}@example.com",
            )
        finally:
            await conn.close()
        return f"loser.{run}@example.com"

    monkeypatch.setattr(auth, "_fetch_clerk_email", _mail)
    user = await auth.user_for_clerk_id(db, sub)
    assert (user.clerk_user_id, user.email) == (sub, f"winner.{run}@example.com")


def test_scoped_viewer_sees_only_granted_lists_alerts(signed_in):
    """A viewer an admin scoped to some lists gets those lists' org alerts only;
    an unscoped viewer, and an editor, keep every list (W105A)."""
    run = _run()
    org, viewer = f"org_{run}", f"user_v{run}"
    bill = _bill(run)
    granted = _event(f"org:{org}", bill, "granted")
    other = _event(f"org:{org}", bill, "other")
    _sql("INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'viewer')", org, viewer)
    got = _inbox(signed_in(viewer, org))
    assert granted in got and other in got
    _sql("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)", org, viewer)
    _sql("INSERT INTO watch_list_viewer_grants (org_id, user_id, list_id) VALUES ($1, $2, 'granted')",
         org, viewer)
    got = _inbox(signed_in(viewer, org))
    assert granted in got and other not in got
    editor = f"user_e{run}"
    _sql("INSERT INTO org_member_list_scope (org_id, user_id, scoped) VALUES ($1, $2, true)", org, editor)
    got = _inbox(signed_in(editor, org))
    assert granted in got and other in got
