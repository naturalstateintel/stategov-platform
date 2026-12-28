"""Organizations are held from texts until SMS_ORG_HOLD_LIFTED names them.

Runs the real routes and the real router pass against the fake Twilio server.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime

import pytest

from legtrack_platform import sms_org_hold as hold
from legtrack_platform.config import Settings, get_settings
from tests import test_sms_launch_gate as gate
from tests.test_alert_channels_wave_c import (
    _MADE,
    SMS_LOCK,
    _bill,
    _code,
    _event,
    _org_with,
    _phone,
    _q,
    _user,
)
from tests.test_sms_launch_gate import DUE, _inbound, _pass, _routed, _sms_row

pytestmark = pytest.mark.usefixtures("router_window")
_clean_slate = gate._clean_slate
org_ctx = gate.org_ctx
rdb = gate.rdb
twilio = gate.twilio

HELD = ("suppressed", "sms_org_hold")


@pytest.fixture(autouse=True)
def lift(monkeypatch):
    """Back to the shipped default; call it to lift organizations."""

    def set_to(value: str) -> None:
        monkeypatch.setattr(get_settings(), "sms_org_hold_lifted", value)

    set_to(Settings.model_fields["sms_org_hold_lifted"].default)
    return set_to


@pytest.fixture(autouse=True)
def clerk(monkeypatch):
    """Clerk's answer per person: their organization ids. None is no answer."""
    orgs: dict[str, tuple[str, ...] | None] = {}

    async def fake(user: str, *, fresh: bool = False):
        return orgs.get(user, ())

    monkeypatch.setattr(hold, "clerk_orgs", fake)
    return orgs


async def _own_alert(uid) -> object:
    """An alert on a bill the person tracks themselves, with their own texts on."""
    await _q(
        "INSERT INTO user_alert_policies (user_id, tenant_key, rules) VALUES ($1, NULL, $2::jsonb)",
        uid,
        json.dumps({"bill_moves": {"sms": {"cadence": "immediate", "set_by": "user"}}}),
    )
    (row,) = await _q(
        "INSERT INTO alert_events (user_id, bill_id, event_type, payload) "
        "VALUES ($1, $2, 'status_changed', '{}'::jsonb) RETURNING id",
        uid,
        await _bill(),
    )
    _MADE["events"].append(row["id"])
    return row["id"]


async def _outcome(event) -> tuple[str, str | None]:
    row = await _sms_row(event)
    return row["status"], row["last_error"]


def _refused(r) -> bool:
    return r.status_code == 503 and r.json()["detail"]["code"] == "sms_unavailable"


@pytest.mark.parametrize(
    ("value", "a", "b"),
    [
        ("", True, True),
        ("  ", True, True),
        ("org_a", False, True),
        ("org:org_a, org_b", False, False),
        ("*", False, False),
        # A typo lifts nobody.
        ("org_a,*", True, True),
        ("org_a, Acme", True, True),
        ("true", True, True),
    ],
)
def test_setting_values(lift, value, a, b):
    lift(value)
    assert (hold.org_held("org_a"), hold.org_held("org_b")) == (a, b)


def test_only_a_persons_own_workspace_is_never_held():
    assert Settings.model_fields["sms_org_hold_lifted"].default == ""
    assert not hold.workspace_held(None) and not hold.workspace_held("user:user_a")
    # An integration's own tenant id is treated as an organization's.
    assert hold.workspace_held("org:org_a") and hold.workspace_held("acme")


@pytest.mark.asyncio
async def test_no_code_until_the_organization_is_lifted(org_ctx, twilio, clerk, lift):
    uid, who = await _user()
    org = (await _org_with(who, SMS_LOCK))[4:]
    clerk[who] = (org,)
    org_ctx.members[who] = "editor"
    body = {"phone": _phone()}
    # In the organization's workspace, and in their own with their own paid plan.
    assert _refused(org_ctx.sign_in(who, org).post("/api/me/sms/start", json=body))
    assert _refused(org_ctx.sign_in(who).post("/api/me/sms/start", json=body))
    assert twilio.accepted == []
    assert await _q("SELECT 1 FROM user_sms_channels WHERE user_id = $1", uid) == []

    lift(org)
    client = org_ctx.sign_in(who, org)
    assert client.post("/api/me/sms/start", json=body).status_code == 200
    code = {"code": _code(twilio.accepted[-1]["Body"])}

    # The hold goes back on: the code no longer opts anyone in.
    lift("")
    assert _refused(client.post("/api/me/sms/verify", json=code))
    assert len(twilio.accepted) == 1
    lift(org)
    assert client.post("/api/me/sms/verify", json=code).json()["deliverable"] is True


@pytest.mark.asyncio
async def test_a_person_in_no_organization_is_not_held(org_ctx, twilio):
    _uid, who = await _user()
    r = org_ctx.sign_in(who).post("/api/me/sms/start", json={"phone": _phone()})
    assert r.status_code == 200 and len(twilio.accepted) == 1


@pytest.mark.asyncio
async def test_unknown_memberships_get_no_code(org_ctx, twilio, clerk):
    _uid, who = await _user()
    clerk[who] = None
    r = org_ctx.sign_in(who).post("/api/me/sms/start", json={"phone": _phone()})
    assert _refused(r) and twilio.accepted == []


@pytest.mark.asyncio
async def test_a_role_in_our_own_table_holds_when_clerk_shows_none(org_ctx, twilio):
    _uid, who = await _user()
    org = (await _org_with(who, SMS_LOCK))[4:]
    await _q(
        "INSERT INTO org_member_roles (org_id, user_id, role) VALUES ($1, $2, 'viewer')", org, who
    )
    try:
        r = org_ctx.sign_in(who).post("/api/me/sms/start", json={"phone": _phone()})
    finally:
        await _q("DELETE FROM org_member_roles WHERE org_id = $1", org)
    assert _refused(r) and twilio.accepted == []


@pytest.mark.asyncio
async def test_a_member_with_their_own_plan_gets_no_alert_of_either_kind(rdb, twilio, clerk, lift):
    uid, who = await _user(phone=_phone())
    org = await _org_with(who, SMS_LOCK)
    clerk[who] = (org[4:],)
    now = datetime.now(UTC)
    theirs = await _own_alert(uid)
    works = await _routed(rdb, org, now)
    await _pass(rdb, now + DUE)
    assert twilio.accepted == []
    assert await _outcome(works) == HELD and await _outcome(theirs) == HELD

    # Lifted, new alerts go. The held ones are never sent late.
    lift(org[4:])
    later = await _routed(rdb, org, now + DUE)
    await _pass(rdb, now + 2 * DUE)
    assert len(twilio.accepted) == 1
    assert (await _outcome(later))[0] == "sent" and await _outcome(works) == HELD


@pytest.mark.asyncio
async def test_one_held_organization_holds_the_person(rdb, twilio, clerk, lift):
    _uid, who = await _user(phone=_phone())
    first, second = await _org_with(who, SMS_LOCK), await _org_with(who, SMS_LOCK)
    clerk[who] = (first[4:], second[4:])
    lift(first[4:])
    now = datetime.now(UTC)
    a, b = await _event(first), await _routed(rdb, second, now)
    await _pass(rdb, now + DUE)
    assert twilio.accepted == []
    assert await _outcome(a) == HELD and await _outcome(b) == HELD


@pytest.mark.asyncio
async def test_a_held_workspaces_row_is_cut_out_of_a_mixed_batch(rdb, twilio):
    """The person has left the organization, whose notify list still names them."""
    uid, who = await _user(phone=_phone())
    org = await _org_with(who, SMS_LOCK)
    now = datetime.now(UTC)
    theirs = await _own_alert(uid)
    works = await _routed(rdb, org, now)
    assert (await _sms_row(works))["batch_key"] == (await _sms_row(theirs))["batch_key"]
    await _pass(rdb, now + DUE)
    assert len(twilio.accepted) == 1
    assert (await _outcome(theirs))[0] == "sent" and await _outcome(works) == HELD
    (bill,) = await _q(
        "SELECT b.bill_id FROM bills b JOIN alert_events e ON e.bill_id = b.id WHERE e.id = $1",
        works,
    )
    assert bill["bill_id"] not in twilio.accepted[0]["Body"]


@pytest.mark.asyncio
@pytest.mark.parametrize("event_type", ["watchlist_bill_added", "new_bill_filed"])
async def test_the_hold_reads_the_delivery_row_not_the_event(rdb, twilio, event_type):
    """These two events carry no organization key. Their delivery rows do."""
    uid, _who = await _user(phone=_phone())
    now = datetime.now(UTC)
    (event,) = await _q(
        "INSERT INTO alert_events (user_id, bill_id, event_type, payload) "
        "VALUES ($1, $2, $3, '{}'::jsonb) RETURNING id",
        uid,
        await _bill(),
        event_type,
    )
    _MADE["events"].append(event["id"])
    await _q(
        "INSERT INTO notification_deliveries (alert_event_id, user_id, tenant_key, channel, "
        "cadence, status, scheduled_for, batch_key, idempotency_key) "
        "VALUES ($1, $2, 'org:org_heldworkspace', 'sms', 'immediate', 'pending', $3, $4, $4)",
        event["id"],
        uid,
        now,
        f"hold-test:{event['id']}",
    )
    await _pass(rdb, now + DUE)
    assert twilio.accepted == [] and await _outcome(event["id"]) == HELD


@pytest.mark.asyncio
async def test_alerts_wait_while_memberships_are_unknown(rdb, twilio, clerk):
    uid, who = await _user(phone=_phone())
    clerk[who] = None
    now = datetime.now(UTC)
    theirs = await _own_alert(uid)
    works = await _routed(rdb, await _org_with(who, SMS_LOCK), now)
    await _pass(rdb, now + DUE)
    assert twilio.accepted == []
    assert (await _outcome(theirs))[0] == "pending" and await _outcome(works) == HELD
    clerk[who] = ()
    await _pass(rdb, now + 2 * DUE)
    assert len(twilio.accepted) == 1


@pytest.mark.asyncio
async def test_stop_opt_out_and_remove_work_during_the_hold(org_ctx, twilio, clerk):
    for way in ("stop", "opt-out", "remove"):
        phone = _phone()
        uid, who = await _user(phone=phone)
        clerk[who] = ("org_held",)
        client = org_ctx.sign_in(who)
        if way == "stop":
            assert _inbound(client, phone, "STOP").status_code == 200
        elif way == "opt-out":
            assert client.post("/api/me/sms/opt-out").status_code == 200
        else:
            assert client.delete("/api/me/sms").status_code == 200
        (row,) = await _q("SELECT * FROM user_sms_channels WHERE user_id = $1", uid)
        assert row["phone_e164"] is None if way == "remove" else row["opted_out_at"] is not None


@pytest.mark.asyncio
async def test_no_clerk_key_is_unknown_not_no_organizations(monkeypatch, rdb):
    monkeypatch.undo()
    s = get_settings()
    monkeypatch.setattr(s, "sms_org_hold_lifted", "")
    monkeypatch.setattr(s, "clerk_secret_key", "")
    assert await hold.person_held(rdb, "user_nobody") is None
    assert await hold.person_held(rdb, None) is None


async def _offered(org_ctx, who: str, org: str | None = None) -> bool:
    client = org_ctx.sign_in(who, org) if org else org_ctx.sign_in(who)
    return client.get("/api/me/alert-policy").json()["channels"]["sms"]["available"]


@pytest.mark.asyncio
async def test_settings_offers_texts_only_when_they_can_go_out(
    org_ctx, twilio, clerk, lift, monkeypatch
):
    settings = get_settings()
    _uid, alone = await _user()
    _uid, member = await _user()
    org = (await _org_with(member, SMS_LOCK))[4:]
    clerk[member] = (org,)
    org_ctx.members[member] = "editor"

    # Open to everyone: offered to a person on their own, never to a held member.
    assert await _offered(org_ctx, alone)
    assert not await _offered(org_ctx, member)
    assert not await _offered(org_ctx, member, org)
    clerk[alone] = None
    assert not await _offered(org_ctx, alone)
    clerk[alone] = ()
    lift(org)
    assert await _offered(org_ctx, member, org)

    # The pilot: a listed number on file, or one of our admins.
    phone = _phone()
    monkeypatch.setattr(settings, "sms_send_to", phone)
    assert not await _offered(org_ctx, alone)
    await _q(
        "INSERT INTO user_sms_channels (user_id, phone_e164) "
        "SELECT id, $2 FROM users WHERE clerk_user_id = $1",
        alone,
        phone,
    )
    assert await _offered(org_ctx, alone)
    (row,) = await _q("SELECT email FROM users WHERE clerk_user_id = $1", member)
    assert not await _offered(org_ctx, member, org)
    monkeypatch.setattr(settings, "admin_emails_csv", row["email"])
    assert await _offered(org_ctx, member, org)

    # Off, as it ships: offered to nobody, admins included.
    monkeypatch.setattr(settings, "sms_send_to", "")
    assert not await _offered(org_ctx, alone)
    assert not await _offered(org_ctx, member, org)
    assert twilio.accepted == []


@pytest.mark.asyncio
async def test_with_texts_off_the_policy_asks_clerk_nothing(org_ctx, monkeypatch):
    async def boom(*_a, **_k):
        raise AssertionError("asked about organizations while texts are off")

    monkeypatch.setattr(hold, "clerk_orgs", boom)
    monkeypatch.setattr(get_settings(), "sms_send_to", "")
    _uid, who = await _user()
    assert not await _offered(org_ctx, who)
