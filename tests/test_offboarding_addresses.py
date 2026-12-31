"""A person who leaves a firm stops getting its email (account_purge._drop_addresses).

Their address comes off the firm's alert list, the people added to a list's alerts
and the recipients of its weekly reports, on removal and on account deletion, and a
late Clerk message never puts them back."""

from __future__ import annotations

import base64
import json
import time
import types
from datetime import UTC, datetime

import pytest

from legtrack_platform import account_purge
from legtrack_platform.api import clerk_webhooks
from legtrack_platform.org_mail import sources
from legtrack_platform.workers import notification_router as nr
from tests.test_notification_router import (  # noqa: F401
    IMMEDIATE_BILL_MOVES,
    _clean_slate,
    _event,
    _q,
    _rows,
    _run,
    _user,
    rdb,
    sent,
)
from tests.test_w105a_security_fixes import _membership, _post_event

pytestmark = pytest.mark.usefixtures("router_window")
OUTSIDER = "client@outside.example"


async def _firm(leaver_mail: str | None = None):
    """A firm with one member staying, one leaving, and the leaver's address
    everywhere the firm sends, beside an outsider the firm added on purpose."""
    org = f"org_{_run()}"
    tk = f"org:{org}"
    _, stay = await _user(IMMEDIATE_BILL_MOVES)
    _, leave = await _user(IMMEDIATE_BILL_MOVES)
    mail = leaver_mail or f"{leave}@example.com"
    for uid in (stay, leave):
        await _q("INSERT INTO org_member_roles (org_id,user_id,email,role) VALUES ($1,$2,$3,'editor')",
                 org, uid, f"{uid}@example.com")
    # Typed with other capitals and spaces, as people do.
    typed = f" {mail.capitalize()} "
    await _q("INSERT INTO tenant_watch_settings (tenant_key, notify_emails) VALUES ($1,$2::jsonb)",
             tk, json.dumps([OUTSIDER, typed]))
    await _q("INSERT INTO org_alert_routing (tenant_key,list_id,default_level,added) "
             "VALUES ($1,'clients','digest',$2::jsonb)", tk,
             json.dumps([{"id": "p1", "name": "Leaver", "email": typed},
                         {"id": "p2", "name": "Client", "email": OUTSIDER},
                         {"id": "p3", "name": "No address"}]))
    await _q("INSERT INTO org_saved_reports (tenant_key,report_id,doc) VALUES ($1,'r1',$2::jsonb)", tk,
             json.dumps({"kind": "weekly", "scope": "all",
                         "send": {"on": True, "to": [typed, OUTSIDER], "day": 5}}))
    await _q("INSERT INTO org_saved_reports (tenant_key,report_id,doc) VALUES ($1,'r2',$2::jsonb)", tk,
             json.dumps({"kind": "client", "title": "No schedule"}))
    return org, tk, stay, leave, mail


async def _held(tk: str) -> dict:
    s = (await _q("SELECT notify_emails FROM tenant_watch_settings WHERE tenant_key=$1", tk))[0]
    a = (await _q("SELECT added, revision FROM org_alert_routing WHERE tenant_key=$1", tk))[0]
    r = (await _q("SELECT doc, revision FROM org_saved_reports WHERE tenant_key=$1 AND report_id='r1'", tk))[0]
    return {
        "alert_list": json.loads(s["notify_emails"]),
        "added": [p["id"] for p in json.loads(a["added"])],
        "added_rev": a["revision"],
        "to": json.loads(r["doc"])["send"]["to"],
        "report_rev": r["revision"],
    }


async def _emailed(db, tk: str) -> set[str]:
    ev = await _event(tenant_key=tk)
    await nr.route_pending_events(db, datetime.now(UTC))
    return {r["idempotency_key"] for r in await _rows([ev]) if r["channel"] == "email"}


@pytest.mark.parametrize("how", ["removed", "account_deleted"])
async def test_leaver_gets_no_more_firm_email(rdb, sent, how):  # noqa: F811
    org, tk, _stay, leave, mail = await _firm()
    before = await _held(tk)
    if how == "removed":
        await account_purge.remove_org_member(rdb, org, leave)
    else:
        await account_purge.purge_clerk_user(rdb, leave)
    await rdb.commit()

    after = await _held(tk)
    assert after["alert_list"] == [OUTSIDER]
    assert after["added"] == ["p2", "p3"]
    assert after["to"] == [OUTSIDER]
    # An editor with the old copy open gets a conflict, not a silent re-add.
    assert after["added_rev"] == before["added_rev"] + 1
    assert after["report_rev"] == before["report_rev"] + 1
    assert not await _q("SELECT 1 FROM org_member_roles WHERE org_id=$1 AND user_id=$2", org, leave)

    keys = await _emailed(rdb, tk)
    assert not [k for k in keys if mail in k], keys
    assert [k for k in keys if OUTSIDER in k], "the outsider the firm added still hears"
    mine = [s for s in await sources.report_schedules(rdb) if s.owner_key == tk]
    assert [s.to for s in mine] == [[OUTSIDER]]


async def test_another_firm_and_other_members_are_untouched(rdb):  # noqa: F811
    org, tk, _stay, leave, mail = await _firm()
    _other, other_tk, *_ = await _firm(leaver_mail=mail)
    other_before = await _held(other_tk)
    counts = await account_purge.remove_org_member(rdb, org, leave)
    await rdb.commit()
    assert counts == {"alert_list": 1, "added_people": 1, "reports": 1}
    assert await _held(other_tk) == other_before
    # Again finds nothing and changes nothing.
    held = await _held(tk)
    assert await account_purge.remove_org_member(rdb, org, leave) == {}
    await rdb.commit()
    assert await _held(tk) == held


async def test_address_a_current_member_also_uses_stays(rdb):  # noqa: F811
    org, tk, stay, leave, mail = await _firm()
    await _q("UPDATE org_member_roles SET email=$3 WHERE org_id=$1 AND user_id=$2", org, stay, mail)
    before = await _held(tk)
    assert await account_purge.remove_org_member(rdb, org, leave) == {}
    await rdb.commit()
    assert await _held(tk) == before


async def test_a_value_that_is_not_a_list_never_blocks_a_removal(rdb):  # noqa: F811
    org, tk, _stay, leave, _mail = await _firm()
    await _q("UPDATE org_saved_reports SET doc='{\"send\": {\"to\": \"x\"}}'::jsonb WHERE tenant_key=$1", tk)
    assert await account_purge.remove_org_member(rdb, org, leave) == {"alert_list": 1, "added_people": 1}
    await rdb.commit()


def _hook(client, monkeypatch, org, uid):
    secret = "whsec_" + base64.b64encode(b"s" * 24).decode()
    monkeypatch.setattr(clerk_webhooks, "get_settings",
                        lambda: types.SimpleNamespace(clerk_webhook_secret=secret))

    def send(kind, stamp, updated):
        r = _post_event(client, secret, {
            "type": f"organizationMembership.{kind}", "timestamp": stamp,
            "data": _membership(org, uid, "org:member", None, updated)})
        assert r.status_code == 200, r.text
        return r.json()

    return send


async def _role(org, uid):
    return await _q("SELECT role FROM org_member_roles WHERE org_id=$1 AND user_id=$2", org, uid)


async def test_late_message_never_puts_a_removed_member_back(endpoint_client, monkeypatch):
    org, uid = f"org_{_run()}", f"user_{_run()}"
    send = _hook(endpoint_client, monkeypatch, org, uid)
    now = int(time.time() * 1000)
    send("created", now - 120_000, now - 120_000)
    send("deleted", now - 30_000, now - 60_000)
    assert send("updated", now - 60_000, now - 60_000) == {"ok": True, "ignored": "stale"}
    assert send("created", now - 120_000, now - 120_000) == {"ok": True, "ignored": "stale"}
    assert not await _role(org, uid)
    # Added back after the removal: a member again, even though our own record of
    # the removal is newer than the message.
    assert send("created", now - 10_000, now - 10_000) == {"ok": True}
    assert await _role(org, uid)


async def test_removal_message_takes_the_address_with_no_account_or_role_row(endpoint_client, monkeypatch):
    org, uid = f"org_{_run()}", f"user_{_run()}"
    tk = f"org:{org}"
    send = _hook(endpoint_client, monkeypatch, org, uid)
    await _q("INSERT INTO tenant_watch_settings (tenant_key, notify_emails) VALUES ($1,$2::jsonb)",
             tk, json.dumps([OUTSIDER, f"{uid}@firm.example"]))
    now = int(time.time() * 1000)
    send("deleted", now, now)
    row = (await _q("SELECT notify_emails FROM tenant_watch_settings WHERE tenant_key=$1", tk))[0]
    assert json.loads(row["notify_emails"]) == [OUTSIDER]
    ev = (await _q("SELECT detail FROM org_audit_events WHERE tenant_key=$1 AND action='member.removed'", tk))[0]
    detail = json.loads(ev["detail"])
    assert detail["address_removed"] == {"alert_list": 1}
    assert "@" not in ev["detail"], "the log counts, it never names"
