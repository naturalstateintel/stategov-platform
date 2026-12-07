"""Client provisioning, milestone data, lifecycle scheduling and the Resend boundary."""

from __future__ import annotations

import asyncio
import os
import subprocess
import sys
import uuid
from dataclasses import replace
from datetime import datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.email_links import onboarding_unsubscribe_url
from legtrack_platform.onboarding import provision_org
from legtrack_platform.onboarding.lifecycle import (
    CENTRAL,
    Milestones,
    due_email,
    milestones,
    run_org,
)
from legtrack_platform.onboarding.provision import ORG_TYPES, PgStore, RejectedEmailError
from legtrack_platform.workers.onboarding import next_run
from tests.conftest import TEST_DB_URL
from tests.test_org_audit import as_member  # noqa: F401
from tests.test_org_deletion import seed_org
from tests.test_provision_org import INVITE_URL, FakeClerk, FakeMailer, _req, _settings

START = datetime(2027, 1, 4, 8, 30, tzinfo=CENTRAL)  # Monday
KEYS = "day2_invite,day3_watch,day7_report,day7_moments,day10_team,day14_checkin"


class Directory(FakeClerk):
    def __init__(self, admin):
        super().__init__()
        self.roster = [{"email": admin, "role": "org:admin", "last_sign_in": START}]

    async def members(self, org_id):
        return self.roster

    async def aclose(self):
        pass


@pytest.fixture
def settings():
    return _settings(onboarding_enabled_emails=KEYS)


@pytest.fixture
async def org(db):
    tk = "org:org_" + uuid.uuid4().hex
    admin = f"{uuid.uuid4().hex}@example.com"
    await PgStore(db).write_org(tk, _req(admin_email=admin))
    await db.execute(
        text("UPDATE onboarding_orgs SET started_at=:start WHERE tenant_key=:tk"),
        {"tk": tk, "start": START},
    )
    await db.commit()
    return tk, admin, Directory(admin)


def test_module_cli_preview():
    env = dict(os.environ, CLERK_SECRET_KEY="", DATABASE_URL=TEST_DB_URL)
    cmd = [
        sys.executable,
        "-m",
        "legtrack_platform.onboarding.provision_org",
        "--name",
        "Example",
        "--type",
        "in_house",
        "--admin",
        "p@example.com",
        "--signed",
        "2026-12-01",
        "--renews",
        "2027-12-01",
        "--dry-run",
    ]
    result = subprocess.run(cmd, env=env, capture_output=True, text=True, check=True)
    assert "would initialize" in result.stdout and "would send" in result.stdout


async def test_live_mocked_cli_rerun(db, settings, monkeypatch):
    oid = "org_" + uuid.uuid4().hex
    req = _req(name=oid)
    clerk = Directory(req.admin_email)
    clerk.orgs = [{"name": oid, "id": oid}]
    mailer = FakeMailer()
    monkeypatch.setenv("DATABASE_URL", TEST_DB_URL)
    monkeypatch.setattr(
        provision_org,
        "get_settings",
        lambda: settings.model_copy(update={"database_url": TEST_DB_URL}),
    )
    monkeypatch.setattr(provision_org, "Clerk", lambda *_: clerk)
    monkeypatch.setattr(provision_org, "ResendMailer", lambda *_: mailer)
    tk = "org:" + oid
    assert await provision_org.run(req, True) == 0
    assert not clerk.writes and not mailer.sent
    assert not await db.scalar(
        text("SELECT 1 FROM onboarding_orgs WHERE tenant_key=:tk"), {"tk": tk}
    )
    assert await provision_org.run(req, False) == 0
    assert await provision_org.run(req, False) == 0
    assert len(clerk.writes) == len(mailer.sent) == 1
    for table in ("onboarding_orgs", "onboarding_sends", "org_profiles", "tenant_watch_groups"):
        assert (
            await db.scalar(text(f"SELECT count(*) FROM {table} WHERE tenant_key=:tk"), {"tk": tk})
            == 1
        )
    assert (
        await db.scalar(text("SELECT count(*) FROM tenants WHERE clerk_org_id=:id"), {"id": oid})
        == 1
    )


@pytest.mark.parametrize("kind", ORG_TYPES)
def test_required_milestones(kind):
    complete = Milestones(START, 1, 5, True, True, True, True, True)
    assert complete.set_up(kind) and not complete.teammate_invited
    assert replace(complete, member_count=2).teammate_invited
    assert not replace(complete, watch_items=4).set_up(kind)
    assert not replace(complete, alert_received=False).set_up(kind)
    assert not replace(complete, last_sign_in=None).set_up(kind)
    assert replace(complete, report_sent=False).set_up(kind) == (kind == "legislator_office")
    assert replace(complete, moments_viewed=False).set_up(kind) == (kind != "legislator_office")
    incomplete = replace(complete, watch_items=0)
    assert not incomplete.at_risk(kind, START, START + timedelta(days=9), True)
    assert incomplete.at_risk(kind, START, START + timedelta(days=10), True)
    assert not incomplete.at_risk(kind, START, START + timedelta(days=13), False)
    assert incomplete.at_risk(kind, START, START + timedelta(days=14), False)


async def test_weekdays_spacing_recipients_and_final_checkin(db, org, settings):
    tk, admin, clerk = org
    mailer = FakeMailer()
    clerk.roster = []
    clerk.pending = [
        {"organization_id": tk[4:], "url": INVITE_URL, "role": "org:admin", "email_address": admin}
    ]

    async def run(day, expected, count):
        moment = START + timedelta(days=day)
        assert await run_org(db, settings, clerk, mailer, tk, moment) == (expected, count)
        if count:
            # Move confirmed receipts to the simulated day's clock.
            await db.execute(
                text(
                    "UPDATE onboarding_sends SET sent_at=:at WHERE tenant_key=:tk AND email_key=:k"
                ),
                {"at": moment, "tk": tk, "k": expected},
            )
            await db.commit()
            assert (await run_org(db, settings, clerk, mailer, tk, moment))[1] == 0

    await run(0, None, 0)
    await run(2, "day2_invite", 1)
    assert INVITE_URL in mailer.sent[-1]["text_body"]
    clerk.roster = [{"email": admin, "role": "org:admin", "last_sign_in": START}]
    await run(3, None, 0)
    await run(4, "day3_watch", 1)
    await run(5, None, 0)
    clerk.roster.append({"email": "peer@example.org", "role": "org:member", "last_sign_in": None})
    await run(7, "day7_report", 2)
    assert {m["to"] for m in mailer.sent[-2:]} == {admin, "peer@example.org"}
    clerk.roster.pop()
    await run(10, "day10_team", 1)
    await run(14, "day14_checkin", 1)
    assert (
        await db.scalar(text("SELECT stage FROM onboarding_orgs WHERE tenant_key=:tk"), {"tk": tk})
        == "nurture"
    )
    assert len({m["idempotency_key"] for m in mailer.sent}) == len(mailer.sent) == 6


async def test_milestone_sources_and_early_handoff(db, settings):
    oid = "org_" + uuid.uuid4().hex
    await seed_org(oid)
    tk = "org:" + oid
    clerk = Directory("pat@example.com")
    p = {"tk": tk, "at": START}
    await db.execute(text("UPDATE onboarding_orgs SET started_at=:at WHERE tenant_key=:tk"), p)
    await db.execute(
        text("""
        INSERT INTO tenant_watch_subscriptions (id,tenant_key,item_type,jurisdiction,bill_id)
        SELECT gen_random_uuid(), :tk, 'bill', 'AR', e.bill_id FROM alert_events e,
        generate_series(1,4) WHERE e.tenant_key=:tk
    """),
        p,
    )
    await db.commit()
    state = await milestones(db, tk, clerk.roster)
    assert state.watch_items == 5 and state.list_created and state.bill_followed
    assert state.report_sent and state.alert_received and state.moments_viewed
    assert state == await milestones(db, tk, clerk.roster)
    assert due_email(7, "legislator_office", replace(state, moments_viewed=False)) == "day7_moments"
    assert due_email(7, "association", replace(state, alert_received=False)) is None
    mailer = FakeMailer()
    assert await run_org(db, settings, clerk, mailer, tk, START + timedelta(days=3)) == (None, 0)
    assert (
        await db.scalar(text("SELECT stage FROM onboarding_orgs WHERE tenant_key=:tk"), p)
        == "nurture"
    )
    assert await run_org(db, settings, clerk, mailer, tk, START + timedelta(days=14)) == (
        "day14_checkin",
        1,
    )


@pytest.mark.parametrize(
    "gate",
    (
        "dry_run",
        "org_mail_mode",
        "org_mail_kill",
        "org_mail_only_to",
        "alert_email_only_to",
        "onboarding_enabled_emails",
        "paused",
        "email_suppressions",
        "onboarding_opt_outs",
    ),
)
async def test_delivery_gates(db, org, settings, gate):
    tk, admin, clerk = org
    if gate == "paused":
        await db.execute(
            text("UPDATE onboarding_orgs SET paused=true WHERE tenant_key=:tk"), {"tk": tk}
        )
    elif gate == "email_suppressions":
        await db.execute(
            text("INSERT INTO email_suppressions (email,source) VALUES (:e,'link')"), {"e": admin}
        )
    elif gate == "onboarding_opt_outs":
        await db.execute(text("INSERT INTO onboarding_opt_outs VALUES (:e)"), {"e": admin})
    elif gate != "dry_run":
        value = {
            "org_mail_mode": "dry_run",
            "org_mail_kill": True,
            "onboarding_enabled_emails": "",
        }.get(gate, "someone-else@example.org")
        setattr(settings, gate, value)
    await db.commit()
    mailer = FakeMailer()
    key, count = await run_org(
        db, settings, clerk, mailer, tk, START + timedelta(days=3), dry_run=gate == "dry_run"
    )
    if gate in ("dry_run", "org_mail_mode"):
        assert (key, count) == ("day3_watch", 1)
    assert not mailer.sent
    assert not await db.scalar(
        text("SELECT 1 FROM onboarding_sends WHERE tenant_key=:tk"), {"tk": tk}
    )


async def test_crash_receipt_visible_and_older_ambiguous_delivery_held(db, org, settings):
    tk, admin, clerk = org
    p = {"tk": tk, "to": admin}
    day = START + timedelta(days=3)

    class CrashMailer:
        async def send(self, **kw):
            async with AsyncSession(db.bind) as other:
                row = (
                    await other.execute(
                        text("""
                    SELECT attempted_at, sent_at FROM onboarding_sends WHERE tenant_key=:tk AND recipient=:to
                """),
                        p,
                    )
                ).one()
                assert row.attempted_at and row.sent_at is None
            raise TimeoutError

    with pytest.raises(TimeoutError):
        await run_org(db, settings, clerk, CrashMailer(), tk, day)
    await db.execute(
        text(
            "UPDATE onboarding_sends SET attempted_at=now()-interval '2 days' WHERE tenant_key=:tk"
        ),
        p,
    )
    await db.commit()
    mailer = FakeMailer()
    assert await run_org(db, settings, clerk, mailer, tk, day) == ("day3_watch", 0)
    assert not mailer.sent


async def test_retry_partial_audience_after_rejection(db, org, settings):
    tk, admin, clerk = org
    clerk.roster.append({"email": "z@example.com", "role": "org:member", "last_sign_in": START})

    class Partial(FakeMailer):
        async def send(self, **kw):
            if kw["to"] == "z@example.com":
                raise RejectedEmailError("rate limited")
            return await super().send(**kw)

    first = Partial()
    day = START + timedelta(days=7)
    with pytest.raises(RejectedEmailError):
        await run_org(db, settings, clerk, first, tk, day)
    assert [m["to"] for m in first.sent] == [admin]
    mailer = FakeMailer()
    assert await run_org(db, settings, clerk, mailer, tk, day) == ("day7_report", 1)
    assert [m["to"] for m in mailer.sent] == ["z@example.com"]


async def test_scoped_unsubscribe_and_resubscribe(endpoint_client, db):
    from legtrack_platform.email_links import preferences_url

    addr = uuid.uuid4().hex + "@example.com"
    url = onboarding_unsubscribe_url(addr)
    assert endpoint_client.get(url).is_success
    assert not await db.scalar(
        text("SELECT 1 FROM onboarding_opt_outs WHERE email=:e"), {"e": addr}
    )
    assert endpoint_client.post(url).is_success
    assert await db.scalar(text("SELECT 1 FROM onboarding_opt_outs WHERE email=:e"), {"e": addr})
    assert not await db.scalar(text("SELECT 1 FROM email_suppressions WHERE email=:e"), {"e": addr})
    prefs = preferences_url(addr)
    assert "Resume onboarding emails" in endpoint_client.get(prefs).text
    assert endpoint_client.post(prefs, data={"action": "onboarding_on"}).is_success
    assert not await db.scalar(
        text("SELECT 1 FROM onboarding_opt_outs WHERE email=:e"), {"e": addr}
    )


async def test_clip_view_bound_to_legislator_workspace(db, as_member):  # noqa: F811
    org = "org_" + uuid.uuid4().hex
    tk = "org:" + org
    await PgStore(db).write_org(tk, _req(org_type="legislator_office"))
    member = as_member("user_example", org)
    for _ in range(2):
        assert member.post("/api/org/own-moments/moment123/view").status_code == 204
    assert (
        await db.scalar(text("SELECT count(*) FROM clip_views WHERE tenant_key=:tk"), {"tk": tk})
        == 1
    )
    assert (await milestones(db, tk, [])).moments_viewed


def test_weekday_schedule_across_dst():
    friday = datetime(2027, 3, 12, 8, 30, tzinfo=CENTRAL)
    assert next_run(friday) == datetime(2027, 3, 15, 8, 30, tzinfo=CENTRAL)
    assert next_run(friday).timestamp() - friday.timestamp() == 71 * 3600


async def test_clerk_uses_primary_email_and_fails_for_incomplete_roster(monkeypatch):
    from legtrack_platform.onboarding.provision import Clerk

    directory = Clerk("test")
    user = {
        "id": "user_1",
        "email_addresses": [
            {"id": "other", "email_address": "other@example.org"},
            {"id": "primary", "email_address": "primary@example.org"},
        ],
        "primary_email_address_id": "primary",
        "last_sign_in_at": int(START.timestamp()) * 1000,
    }
    users = [user]

    async def get(path, params):
        if path == "/users":
            assert params["user_id"] == ["user_1"]
            return users
        assert path == "/organizations/org_example/memberships"
        return {
            "total_count": 1,
            "data": [{"public_user_data": {"user_id": "user_1"}, "role": "org:admin"}],
        }

    monkeypatch.setattr(directory, "_get", get)
    try:
        assert await directory.members("org_example") == [
            {"email": "primary@example.org", "role": "org:admin", "last_sign_in": START}
        ]
        users.clear()
        with pytest.raises(KeyError):
            await directory.members("org_example")
    finally:
        await directory.aclose()


async def test_parallel_passes_and_provider_ack_lost(db, settings, org):
    from legtrack_platform.onboarding.provision import operation_lock

    tk, _, clerk = org
    day = START + timedelta(days=7)

    class Provider:
        def __init__(self):
            self.accepted = {}
            self.attempts = 0

        async def send(self, **kw):
            self.attempts += 1
            key = kw["idempotency_key"]
            if key in self.accepted:
                assert self.accepted[key] == kw
                return "receipt_1"
            self.accepted[key] = kw
            raise TimeoutError

    provider = Provider()

    async def pass_once():
        async with operation_lock(db.bind, tk), AsyncSession(db.bind) as session:
            return await run_org(session, settings, clerk, provider, tk, day)

    with pytest.raises(TimeoutError):
        await pass_once()
    results = await asyncio.gather(pass_once(), pass_once())
    assert sorted(n for _, n in results) == [0, 1]
    assert provider.attempts == 2 and len(provider.accepted) == 1


async def test_new_sign_in_stops_an_invite_after_selection(db, settings, org):
    tk, admin, clerk = org
    clerk.roster = []
    clerk.pending = [
        {"organization_id": tk[4:], "url": INVITE_URL, "role": "org:admin", "email_address": admin}
    ]
    calls = 0

    async def members(org_id):
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        return [{"email": admin, "role": "org:admin", "last_sign_in": START}]

    clerk.members = members
    mailer = FakeMailer()
    assert await run_org(db, settings, clerk, mailer, tk, START + timedelta(days=2)) == (
        "day2_invite",
        0,
    )
    assert not mailer.sent
