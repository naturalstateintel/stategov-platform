"""Hot Bills (P1 B-12): pins, the Hot-Bills SMS gate, and same-poll burst collapse.

Covers GET/PUT/DELETE /me/hot-bills (idempotent pin, unpin, workspace scoping,
the pin cap), PATCH /me/sms/preferences, the router texting only pinned bills
while email and in-app still go out, `hot_bills_only = FALSE` texting every
bill, a four-step floor sequence on one bill collapsing into one text, one
push and one email subject naming the vote plus "+ 3 more updates", and the
account purge and exports covering user_hot_bills.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from legtrack_platform import account_purge, org_export
from legtrack_platform.api import hot_bills
from legtrack_platform.workers import notification_router as nr
from tests import test_alert_channels_wave_c as wave_c
from tests.test_alert_channels_wave_c import (
    _MADE,
    FakePush,
    FakeSms,
    _bill,
    _phone,
    _q,
    _rows,
    _run,
    _user,
)

# Wave C's fixtures: its clean slate (autouse), the signed-in client and a session.
_clean_slate = wave_c._clean_slate
org_ctx = wave_c.org_ctx
rdb = wave_c.rdb

URL_HOT = "/api/me/hot-bills"
URL_SMS_PREFS = "/api/me/sms/preferences"

# Text, push and immediate email for every category a floor sequence touches.
_NOW = {"cadence": "immediate", "locked": True}
FLOOR_RULES = {
    cat: {"sms": _NOW, "push": _NOW, "email": _NOW}
    for cat in ("bill_moves", "amendments", "documents", "hearings")
}


async def _sms_user(*, hot_only: bool = True) -> tuple[uuid.UUID, str, str]:
    phone = _phone()
    uid, clerk = await _user(phone=phone)
    await _q("UPDATE user_sms_channels SET hot_bills_only = $2 WHERE user_id = $1", uid, hot_only)
    return uid, clerk, phone


async def _org(clerk: str, rules: dict) -> str:
    org = f"org:org_{_run()}"
    await _q(
        "INSERT INTO tenant_watch_settings (tenant_key, notify_clerk_user_ids) "
        "VALUES ($1, $2::jsonb)",
        org,
        json.dumps([clerk]),
    )
    await _q(
        "INSERT INTO org_alert_policies (tenant_key, rules) VALUES ($1, $2::jsonb)",
        org,
        json.dumps(rules),
    )
    return org


async def _bill_key(bill: uuid.UUID) -> str:
    (row,) = await _q(
        "SELECT s.code || ':' || b.bill_id AS key FROM bills b "
        "JOIN sessions s ON s.id = b.session_id WHERE b.id = $1",
        bill,
    )
    return row["key"]


async def _event(tenant: str, bill: uuid.UUID, event_type: str, payload: dict | None = None):
    rows = await _q(
        "INSERT INTO alert_events (tenant_key, bill_id, event_type, payload) "
        "VALUES ($1, $2, $3, $4::jsonb) RETURNING id",
        tenant,
        bill,
        event_type,
        json.dumps(payload or {}),
    )
    _MADE["events"].append(rows[0]["id"])
    return rows[0]["id"]


async def _pin(uid: uuid.UUID, tenant: str | None, ref: str) -> None:
    await _q(
        "INSERT INTO user_hot_bills (user_id, tenant_key, bill_ref) VALUES ($1, $2, $3)",
        uid,
        tenant,
        ref,
    )


# ── /me/hot-bills ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_pin_list_repin_and_unpin(org_ctx):
    _uid, clerk = await _user()
    client = org_ctx.sign_in(clerk)

    r = client.get(URL_HOT)
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-store"
    assert r.json() == {"hot_bills": [], "hot_bills_only": False, "max": hot_bills.MAX_HOT_BILLS}

    r = client.put(f"{URL_HOT}/2025R:HB1001")
    assert r.status_code == 201
    assert r.headers["cache-control"] == "private, no-store"
    first = r.json()
    assert first["bill_ref"] == "2025R:HB1001" and first["created_at"]

    # Idempotent: the same pin again is the same record.
    again = client.put(f"{URL_HOT}/2025R:HB1001")
    assert again.status_code == 200 and again.json() == first

    client.put(f"{URL_HOT}/bill:2025R:SB7")
    listed = client.get(URL_HOT).json()["hot_bills"]
    assert [h["bill_ref"] for h in listed] == ["2025R:HB1001", "bill:2025R:SB7"]

    r = client.delete(f"{URL_HOT}/2025R:HB1001")
    assert r.status_code == 204
    assert r.headers["cache-control"] == "private, no-store"
    assert [h["bill_ref"] for h in client.get(URL_HOT).json()["hot_bills"]] == ["bill:2025R:SB7"]
    # Unpinning what is not pinned is still fine.
    assert client.delete(f"{URL_HOT}/2025R:HB1001").status_code == 204

    bad = client.put(f"{URL_HOT}/HB 1001")
    assert bad.status_code == 422 and bad.json()["detail"]["code"] == "invalid_bill_ref"


@pytest.mark.asyncio
async def test_pins_are_scoped_to_the_workspace(org_ctx):
    uid, clerk = await _user()
    other_uid, other = await _user()
    org_a, org_b = f"org_{_run()}", f"org_{_run()}"
    org_ctx.members.update({clerk: "editor", other: "editor"})

    org_ctx.sign_in(clerk, org_a).put(f"{URL_HOT}/2025R:HB1")
    org_ctx.sign_in(clerk).put(f"{URL_HOT}/2025R:HB2")
    org_ctx.sign_in(other, org_a).put(f"{URL_HOT}/2025R:HB3")

    def refs(client) -> list[str]:
        return [h["bill_ref"] for h in client.get(URL_HOT).json()["hot_bills"]]

    assert refs(org_ctx.sign_in(clerk, org_a)) == ["2025R:HB1"]
    assert refs(org_ctx.sign_in(clerk)) == ["2025R:HB2"]
    assert refs(org_ctx.sign_in(clerk, org_b)) == []
    assert refs(org_ctx.sign_in(other, org_a)) == ["2025R:HB3"]

    rows = await _q(
        "SELECT user_id, tenant_key, bill_ref FROM user_hot_bills "
        "WHERE user_id = ANY($1::uuid[]) ORDER BY bill_ref",
        [uid, other_uid],
    )
    assert [(r["user_id"], r["tenant_key"], r["bill_ref"]) for r in rows] == [
        (uid, f"org:{org_a}", "2025R:HB1"),
        (uid, None, "2025R:HB2"),
        (other_uid, f"org:{org_a}", "2025R:HB3"),
    ]

    # Unpinning in one workspace leaves the others alone.
    org_ctx.sign_in(clerk).delete(f"{URL_HOT}/2025R:HB1")
    assert refs(org_ctx.sign_in(clerk, org_a)) == ["2025R:HB1"]


@pytest.mark.asyncio
async def test_pin_cap(org_ctx, monkeypatch):
    monkeypatch.setattr(hot_bills, "MAX_HOT_BILLS", 3)
    _uid, clerk = await _user()
    client = org_ctx.sign_in(clerk)
    for n in range(3):
        assert client.put(f"{URL_HOT}/2025R:HB{n}").status_code == 201
    r = client.put(f"{URL_HOT}/2025R:HB99")
    assert r.status_code == 422
    assert r.headers["cache-control"] == "private, no-store"
    assert r.json()["detail"]["code"] == "hot_bills_cap" and r.json()["detail"]["max"] == 3
    # A pin already held is not a new one.
    assert client.put(f"{URL_HOT}/2025R:HB0").status_code == 200
    # The cap is per workspace.
    assert org_ctx.sign_in(clerk, f"org_{_run()}").put(f"{URL_HOT}/2025R:HB99").status_code == 201


@pytest.mark.asyncio
async def test_sms_preferences_toggle_hot_bills_only(org_ctx):
    uid, clerk = await _user()
    client = org_ctx.sign_in(clerk)
    # No number yet: the preference is still saved.
    r = client.patch(URL_SMS_PREFS, json={"hot_bills_only": False})
    assert r.status_code == 200
    assert r.headers["cache-control"] == "private, no-store"
    assert r.json()["hot_bills_only"] is False and r.json()["deliverable"] is False
    assert client.get(URL_HOT).json()["hot_bills_only"] is False
    (row,) = await _q("SELECT hot_bills_only FROM user_sms_channels WHERE user_id = $1", uid)
    assert row["hot_bills_only"] is False

    r = client.patch(URL_SMS_PREFS, json={"hot_bills_only": True})
    assert r.json()["hot_bills_only"] is True
    assert client.patch(URL_SMS_PREFS, json={"hot_bills_only": "maybe"}).status_code == 422
    assert client.patch(URL_SMS_PREFS, json={}).status_code == 422


# ── The Hot-Bills SMS gate ────────────────────────────────────────────────


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_sms_only_for_hot_bills_and_other_channels_unchanged(rdb):
    uid, clerk, phone = await _sms_user(hot_only=True)
    org = await _org(clerk, FLOOR_RULES)
    hot, cold = await _bill(), await _bill()
    # Pinned in this organization's workspace, with the app's `bill:` prefix.
    await _pin(uid, org, f"bill:{await _bill_key(hot)}")
    # A personal pin of the cold bill does not unlock the organization's alerts.
    await _pin(uid, None, await _bill_key(cold))

    now = datetime.now(UTC)
    hot_event = await _event(org, hot, "status_changed")
    cold_event = await _event(org, cold, "status_changed")
    await nr.route_pending_events(rdb, now)

    (hot_sms,) = await _rows([hot_event], "sms")
    assert hot_sms["status"] == "pending"
    assert await _rows([cold_event], "sms") == []
    for channel in ("email", "in_app"):
        (row,) = await _rows([cold_event], channel)
        assert row["status"] == "pending", channel
    # Push is untouched by the gate (suppressed here only for want of a device).
    (push,) = await _rows([cold_event], "push")
    assert push["last_error"] == "no_push_device"

    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 1 and out.sent == 1
    ((to, body),) = sender.sent
    assert to == phone and len(body) <= nr.SMS_MAX_CHARS
    assert (await _bill_key(hot)).split(":")[1] in body
    assert (await _bill_key(cold)).split(":")[1] not in body


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_hot_bills_only_off_texts_every_bill(rdb, org_ctx):
    _uid, clerk, phone = await _sms_user(hot_only=True)
    org = await _org(clerk, FLOOR_RULES)
    now = datetime.now(UTC)
    first = await _event(org, await _bill(), "status_changed")
    await nr.route_pending_events(rdb, now)
    assert await _rows([first], "sms") == []

    r = org_ctx.sign_in(clerk).patch(URL_SMS_PREFS, json={"hot_bills_only": False})
    assert r.status_code == 200 and r.json()["hot_bills_only"] is False

    second = await _event(org, await _bill(), "status_changed")
    await nr.route_pending_events(rdb, now + timedelta(seconds=1))
    (row,) = await _rows([second], "sms")
    assert row["status"] == "pending"
    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=62))
    assert out.sent == 1 and [to for to, _b in sender.sent] == [phone]


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_personal_alerts_use_personal_pins(rdb):
    uid, _clerk, _phone_number = await _sms_user(hot_only=True)
    await _q(
        "INSERT INTO user_alert_policies (user_id, tenant_key, rules) VALUES ($1, NULL, $2::jsonb)",
        uid,
        json.dumps({"bill_moves": {"sms": {"cadence": "immediate", "set_by": "user"}}}),
    )
    hot, cold = await _bill(), await _bill()
    await _pin(uid, None, await _bill_key(hot))
    events = []
    for bill in (hot, cold):
        rows = await _q(
            "INSERT INTO alert_events (user_id, bill_id, event_type, payload) "
            "VALUES ($1, $2, 'status_changed', '{}'::jsonb) RETURNING id",
            uid,
            bill,
        )
        _MADE["events"].append(rows[0]["id"])
        events.append(rows[0]["id"])
    await nr.route_pending_events(rdb, datetime.now(UTC))
    (hot_sms,) = await _rows([events[0]], "sms")
    assert hot_sms["status"] == "pending"
    assert await _rows([events[1]], "sms") == []


# ── Burst collapse ────────────────────────────────────────────────────────

VOTE = {"chamber": "H", "yeas": 88, "nays": 5, "result": "passed"}
FLOOR_SEQUENCE = (
    ("amendment_filed", {"amendment_number": "2"}),
    ("important_action", {"label": "Placed on third reading"}),
    ("vote_recorded", VOTE),
    ("status_changed", {}),
)


async def _floor_sequence(org: str, bill: uuid.UUID, now: datetime, rdb) -> list:
    """Four alerts on one bill inside one 60-second burst, routed in two polls."""
    events = [await _event(org, bill, t, p) for t, p in FLOOR_SEQUENCE[:2]]
    await nr.route_pending_events(rdb, now)
    events += [await _event(org, bill, t, p) for t, p in FLOOR_SEQUENCE[2:]]
    await nr.route_pending_events(rdb, now + timedelta(seconds=20))
    return events


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_floor_sequence_collapses_into_one_text(rdb):
    uid, clerk, phone = await _sms_user(hot_only=True)
    org = await _org(clerk, FLOOR_RULES)
    bill = await _bill()
    key = await _bill_key(bill)
    await _pin(uid, org, key)
    now = datetime.now(UTC)
    events = await _floor_sequence(org, bill, now, rdb)
    rows = await _rows(events, "sms")
    assert len(rows) == 4 and len({r["batch_key"] for r in rows}) == 1

    sender = FakeSms()
    out = await nr.SmsAdapter(sender).drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 1 and out.sent == 4
    ((to, body),) = sender.sent
    number = key.split(":")[1]
    assert to == phone
    assert len(body) <= nr.SMS_MAX_CHARS
    assert body.startswith(f"StateGov: {number}: House vote passed 88-5 + 3 more updates ")
    assert f"/bills/{number}?session=2025R" in body
    assert body.endswith("Reply STOP to opt out.")
    assert "Amendment 2" not in body
    assert {r["status"] for r in await _rows(events, "sms")} == {"sent"}


@pytest.mark.asyncio
@pytest.mark.usefixtures("router_window")
async def test_floor_sequence_collapses_into_one_push_and_one_email(rdb, monkeypatch):
    uid, clerk, _phone_number = await _sms_user(hot_only=True)
    org = await _org(clerk, FLOOR_RULES)
    await _q(
        "INSERT INTO notification_devices (user_id, platform, token) VALUES ($1, 'ios', $2)",
        uid,
        f"ExponentPushToken[{uuid.uuid4().hex}]",
    )
    bill = await _bill()
    number = (await _bill_key(bill)).split(":")[1]
    now = datetime.now(UTC)
    await _floor_sequence(org, bill, now, rdb)

    push = FakePush()
    out = await nr.PushAdapter(push).drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 1 and out.sent == 4
    ((message,),) = push.calls
    assert message.title == "StateGov"
    assert message.body == f"{number}: House vote passed 88-5 + 3 more updates"

    sent: list[tuple[str, str, str]] = []

    async def _fake_send(_settings, to, subject, html, body, **_kw):
        sent.append((to, subject, html))
        return True

    monkeypatch.setattr(nr, "_send_alert_email", _fake_send)
    out = await nr.EmailAdapter().drain(rdb, now + timedelta(seconds=61))
    assert out.messages == 1 and out.sent == 4
    ((to, subject, html),) = sent
    assert to == f"{clerk}@example.com"
    assert subject == f"{number}: House vote passed 88-5 + 3 more updates"
    assert f"<title>{subject}</title>" in html


def test_collapse_ranks_and_counts():
    lines = [
        nr.AlertLine("HB1: An amendment filed", "u1", "b1", "amendment_filed"),
        nr.AlertLine("SB2: Hearing scheduled", "u2", "b2", "hearing_scheduled"),
        nr.AlertLine("HB1: Passed House", "u1", "b1", "vote_recorded"),
        nr.AlertLine("HB1: Status changed", "u1", "b1", "status_changed"),
        nr.AlertLine("No bill here", None, None, "review_comment"),
    ]
    out = nr.collapse_lines(lines)
    assert [(x.headline, x.more) for x in out] == [
        ("HB1: Passed House", 2),
        ("SB2: Hearing scheduled", 0),
        ("No bill here", 0),
    ]
    text = nr.render_sms(lines, "https://app.stategov.io")
    assert text.startswith("StateGov: 5 updates. HB1: Passed House + 2 more updates; SB2")
    assert len(text) <= nr.SMS_MAX_CHARS
    # A long headline is clipped; the count survives.
    long = [
        nr.AlertLine("HB1: " + "Passed the House of Representatives " * 20, "u", "b", "vote_recorded"),
        *(nr.AlertLine(f"HB1: step {n}", "u", "b", "document_added") for n in range(3)),
    ]
    text = nr.render_sms(long, "https://app.stategov.io")
    assert len(text) <= nr.SMS_MAX_CHARS
    assert "... + 3 more updates u Reply STOP to opt out." in text
    one_more = nr.render_sms(long[:2], "https://app.stategov.io")
    assert "+ 1 more update u" in one_more
    # Pairs (no bill) never collapse.
    assert nr.render_sms([("A", None), ("B", None)], "x").startswith("StateGov: 2 updates. A; B")
    assert nr.SIGNAL_RANK[:2] == ("vote_recorded", "status_changed")
    assert nr.hot_bill_key("bill:2025r:hb1") == nr.hot_bill_key("2025R:HB1") == "2025R:HB1"


# ── Purge and export ──────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_purge_and_exports_cover_hot_bills(rdb):
    uid, clerk = await _user()
    org = f"org:org_{_run()}"
    await _pin(uid, None, "2025R:HB1")
    await _pin(uid, org, "2025R:HB2")

    personal = await org_export.export_workspace(rdb, f"user:{clerk}")
    assert [h["bill_ref"] for h in personal["hot_bills"]] == ["2025R:HB1"]
    firm = await org_export.export_workspace(rdb, org)
    assert [(h["user_id"], h["bill_ref"]) for h in firm["member_hot_bills"]] == [
        (str(uid), "2025R:HB2")
    ]
    assert "user_hot_bills" in org_export.EXPORTED
    assert "user_hot_bills" in org_export.PERSONAL_EXPORTED
    assert ("user_hot_bills", "tenant_key = :tk") in account_purge.OWNER_TABLES

    # A member who leaves the firm loses their pins there, not their own.
    await account_purge.remove_org_member(rdb, org[4:], clerk)
    await rdb.commit()
    rows = await _q("SELECT tenant_key FROM user_hot_bills WHERE user_id = $1", uid)
    assert [r["tenant_key"] for r in rows] == [None]

    await _pin(uid, org, "2025R:HB2")
    counts = await account_purge.purge_clerk_org(rdb, org[4:])
    await rdb.commit()
    assert counts["user_hot_bills"] == 1

    await _pin(uid, f"org:org_{_run()}", "2025R:HB3")
    await account_purge.purge_clerk_user(rdb, clerk)
    await rdb.commit()
    assert await _q("SELECT 1 FROM user_hot_bills WHERE user_id = $1", uid) == []
