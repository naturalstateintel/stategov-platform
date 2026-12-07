"""Client onboarding part 1: the provisioning command (onboarding/provision.py)
and the welcome email (onboarding/emails.py).

Clerk and Resend are fakes; nothing here reaches either. The command logic
runs against an in-memory store, and one test runs the real Postgres store
against the test database so the migration and the SQL are exercised too.
"""

from __future__ import annotations

import uuid
from datetime import date

import asyncpg
import pytest

from legtrack_platform import account_purge
from legtrack_platform.config import Settings
from legtrack_platform.onboarding import emails
from legtrack_platform.onboarding.provision import (
    WELCOME,
    OrgRequest,
    PgStore,
    ProvisionError,
    live_run_problems,
    provision,
)
from tests.conftest import TEST_DB_DSN

INVITE_URL = "https://example.clerk.accounts.dev/v1/tickets/accept?ticket=abc"


def _settings(**over) -> Settings:
    base = dict(
        clerk_secret_key="sk_test_x",
        resend_api_key="re_x",
        onboarding_reply_to="reply@example.com",
        onboarding_welcome_enabled=True,
        org_mail_mode="live",
    )
    return Settings(**{**base, **over})


def _req(**over) -> OrgRequest:
    base = dict(
        name="Example Public Affairs",
        org_type="lobbying_firm",
        admin_name="Pat Doe",
        admin_email="Pat@Example.com",
        signed_on=date(2026, 11, 20),
        renews_on=date(2027, 11, 20),
    )
    return OrgRequest(**{**base, **over})


class FakeClerk:
    def __init__(self, orgs=None, pending=None, invite_url=INVITE_URL):
        self.orgs = list(orgs or [])
        self.pending = list(pending or [])
        self.invite_url = invite_url
        self.writes: list[tuple] = []

    async def orgs_named(self, name):
        return [o for o in self.orgs if o["name"] == name]

    async def create_org(self, name):
        org = {"id": f"org_new{len(self.orgs)}", "name": name}
        self.orgs.append(org)
        self.writes.append(("create_org", name))
        return org

    async def pending_invitations(self, org_id):
        return [i for i in self.pending if i["organization_id"] == org_id]

    async def create_invitation(self, org_id, email, redirect_url):
        self.writes.append(("create_invitation", org_id, email, redirect_url))
        return {"id": "orginv_new", "organization_id": org_id, "url": self.invite_url}


class FakeStore:
    def __init__(self, sent=None):
        self.sent = dict(sent or {})
        self.writes: list[tuple] = []

    async def welcome_sent(self, tenant_key):
        return self.sent.get(tenant_key)

    async def write_org(self, tenant_key, req):
        self.writes.append(("write_org", tenant_key, req.org_type))

    async def allowed(self, tenant_key, recipient):
        return True

    async def claim_send(self, tenant_key, email_key, recipient):
        self.writes.append(("claim", tenant_key, email_key, recipient))
        return "new"

    async def mark_sent(self, tenant_key, email_key, recipient, resend_id):
        self.writes.append(("mark", tenant_key, email_key, recipient, resend_id))


class FakeMailer:
    def __init__(self):
        self.sent: list[dict] = []

    async def send(self, **kw):
        self.sent.append(kw)
        return "resend_123"


def _quiet(_line: str) -> None:
    pass


async def test_dry_run_writes_nothing_and_prints_only_ids():
    clerk, store, lines = FakeClerk(), FakeStore(), []
    out = await provision(
        _req(), settings=_settings(), clerk=clerk, store=store, mailer=None,
        dry_run=True, say=lines.append,
    )
    assert clerk.writes == [] and store.writes == []
    assert out.org_id is None and out.send_id is None
    printed = "\n".join(lines)
    assert "would create" in printed and "would send" in printed
    for secret in ("Example Public Affairs", "Pat", "example.com", "sk_test_x", "re_x"):
        assert secret not in printed


async def test_dry_run_without_credentials_still_plans():
    lines: list[str] = []
    await provision(
        _req(), settings=_settings(clerk_secret_key=""), clerk=None, store=None,
        mailer=None, dry_run=True, say=lines.append,
    )
    assert any(line.startswith("organization: not looked up") for line in lines)
    assert any(line.startswith("welcome: would send") for line in lines)


async def test_dry_run_reports_existing_org_and_pending_invitation():
    clerk = FakeClerk(
        orgs=[{"id": "org_abc", "name": "Example Public Affairs"}],
        pending=[{"id": "orginv_1", "organization_id": "org_abc",
                  "email_address": "pat@example.com", "url": INVITE_URL}],
    )
    lines: list[str] = []
    out = await provision(
        _req(), settings=_settings(), clerk=clerk, store=FakeStore(), mailer=None,
        dry_run=True, say=lines.append,
    )
    assert out.org_id == "org_abc" and out.invitation_id == "orginv_1"
    assert clerk.writes == []
    assert "organization: org_abc (existing, reused)" in lines


async def test_live_run_creates_org_invites_writes_row_and_sends():
    clerk, store, mailer = FakeClerk(), FakeStore(), FakeMailer()
    out = await provision(
        _req(), settings=_settings(), clerk=clerk, store=store, mailer=mailer,
        dry_run=False, say=_quiet,
    )
    assert out.org_created and out.invitation_created and out.send_id == "resend_123"
    tk = f"org:{out.org_id}"
    assert clerk.writes[1] == (
        "create_invitation", out.org_id, "pat@example.com", "https://app.stategov.io/signin.html"
    )
    # Row, then the claim, then the send, then the stamp.
    assert [w[0] for w in store.writes] == ["write_org", "claim", "mark"]
    assert store.writes[1] == ("claim", tk, WELCOME, "pat@example.com")
    assert store.writes[2][-1] == "resend_123"
    (msg,) = mailer.sent
    assert msg["to"] == "pat@example.com"
    assert msg["idempotency_key"] == f"onboarding/{tk}/{WELCOME}"
    assert INVITE_URL in msg["text_body"] and "Hi Pat," in msg["text_body"]


async def test_existing_org_is_reused_not_duplicated():
    clerk = FakeClerk(orgs=[{"id": "org_abc", "name": "Example Public Affairs"},
                            {"id": "org_other", "name": "Example Public Affairs Two"}])
    store, mailer = FakeStore(), FakeMailer()
    out = await provision(
        _req(), settings=_settings(), clerk=clerk, store=store, mailer=mailer,
        dry_run=False, say=_quiet,
    )
    assert out.org_id == "org_abc" and not out.org_created
    assert [w[0] for w in clerk.writes] == ["create_invitation"]
    assert store.writes[0] == ("write_org", "org:org_abc", "lobbying_firm")


async def test_pending_invitation_is_reused():
    clerk = FakeClerk(
        orgs=[{"id": "org_abc", "name": "Example Public Affairs"}],
        pending=[{"id": "orginv_1", "organization_id": "org_abc",
                  "email_address": "PAT@example.com", "url": INVITE_URL}],
    )
    out = await provision(
        _req(), settings=_settings(), clerk=clerk, store=FakeStore(), mailer=FakeMailer(),
        dry_run=False, say=_quiet,
    )
    assert out.invitation_id == "orginv_1" and not out.invitation_created
    assert clerk.writes == []


async def test_two_orgs_with_the_same_exact_name_stop():
    clerk = FakeClerk(orgs=[{"id": "org_a", "name": "Example Public Affairs"},
                            {"id": "org_b", "name": "Example Public Affairs"}])
    with pytest.raises(ProvisionError, match="org_a, org_b"):
        await provision(
            _req(), settings=_settings(), clerk=clerk, store=FakeStore(),
            mailer=FakeMailer(), dry_run=False, say=_quiet,
        )
    assert clerk.writes == []


async def test_missing_invite_link_stops_before_row_and_send():
    clerk, store, mailer = FakeClerk(invite_url=None), FakeStore(), FakeMailer()
    with pytest.raises(ProvisionError, match="no invitation link") as e:
        await provision(
            _req(), settings=_settings(), clerk=clerk, store=store, mailer=mailer,
            dry_run=False, say=_quiet,
        )
    assert "orginv_new" in str(e.value) and "example.com" not in str(e.value)
    assert store.writes == [] and mailer.sent == []


async def test_already_welcomed_org_does_nothing():
    clerk = FakeClerk(orgs=[{"id": "org_abc", "name": "Example Public Affairs"}])
    store = FakeStore(sent={"org:org_abc": {"resend_id": "resend_old"}})
    mailer = FakeMailer()
    out = await provision(
        _req(), settings=_settings(), clerk=clerk, store=store, mailer=mailer,
        dry_run=False, say=_quiet,
    )
    assert out.already_sent and out.send_id == "resend_old"
    assert clerk.writes == [] and store.writes == [] and mailer.sent == []


def test_request_validation():
    with pytest.raises(ProvisionError):
        _req(org_type="campaign")
    with pytest.raises(ProvisionError):
        _req(admin_email="not-an-address")
    with pytest.raises(ProvisionError):
        _req(renews_on=date(2026, 1, 1))


def test_live_run_needs_every_setting_and_the_switch():
    assert live_run_problems(_settings(), have_database=True) == []
    problems = live_run_problems(
        _settings(onboarding_reply_to="", onboarding_welcome_enabled=False),
        have_database=False,
    )
    assert any("ONBOARDING_REPLY_TO" in p for p in problems)
    assert any("ONBOARDING_WELCOME_ENABLED" in p for p in problems)
    assert any("DATABASE_URL" in p for p in problems)


def test_welcome_omits_team_step_for_legislator_offices():
    kw = dict(contact_name="Pat Doe", invite_url=INVITE_URL, booking_url="https://cal.example/x")
    firm = emails.welcome(org_type="lobbying_firm", **kw)
    office = emails.welcome(org_type="legislator_office", **kw)
    assert "Invite your team" in firm.text and "Invite your team" in firm.html
    assert "Invite your team" not in office.text and "Invite your team" not in office.html
    for r in (firm, office):
        assert "[team]" not in r.text + r.html and "$" not in r.text + r.html
        for dash in (chr(0x2014), chr(0x2013)):
            assert dash not in r.text + r.html


def test_welcome_escapes_html_and_falls_back_without_a_name():
    r = emails.welcome(
        org_type="association", contact_name=None,
        invite_url='https://x.example/?a=1&b="2"', booking_url="https://cal.example/x",
    )
    assert "Hi there," in r.text
    assert "a=1&amp;b=&quot;2&quot;" in r.html


async def test_pg_store_round_trip_and_org_purge(db):
    org = f"org_test{uuid.uuid4().hex[:16]}"
    tk = f"org:{org}"
    store = PgStore(db)
    await store.write_org(tk, _req())
    assert await store.welcome_sent(tk) is None
    await store.claim_send(tk, WELCOME, "pat@example.com")
    await store.claim_send(tk, WELCOME, "pat@example.com")  # a rerun's claim is a no-op
    assert await store.welcome_sent(tk) is None  # claimed, not yet sent
    await store.mark_sent(tk, WELCOME, "pat@example.com", "resend_1")
    assert (await store.welcome_sent(tk))["resend_id"] == "resend_1"
    # After the welcome, a rerun does not rewrite the row.
    await store.write_org(tk, _req(org_type="association"))

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT org_type, stage, paused, started_at FROM onboarding_orgs WHERE tenant_key = $1",
            tk,
        )
        assert row["org_type"] == "lobbying_firm" and row["stage"] == "onboarding"
        assert row["paused"] is False and row["started_at"] is not None
        assert await conn.fetchval(
            "SELECT count(*) FROM onboarding_sends WHERE tenant_key = $1", tk
        ) == 1
    finally:
        await conn.close()

    await account_purge.purge_clerk_org(db, org)
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for table in ("onboarding_orgs", "onboarding_sends"):
            n = await conn.fetchval(f"SELECT count(*) FROM {table} WHERE tenant_key = $1", tk)
            assert n == 0, table
    finally:
        await conn.close()
