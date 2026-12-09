# ruff: noqa: F811  (the shared fixtures are imported, then named as arguments)
"""Wave 106H: an organization invitation as StateGov's own email, with the one
line on email-code sign-in (ORG_MAIL_MEMBER_INVITES), and the fall back to
Clerk's email whenever StateGov's is not sent.

Clerk is the fake from test_org_members_admin.py; Resend is a fake.
"""

from __future__ import annotations

import pytest

from legtrack_platform.org_mail import send as org_mail_send
from tests.test_org_members_admin import (  # noqa: F401  (fixtures)
    _events,
    _settings,
    _sql,
    as_caller,
    clerk,
    firm,
)

CODE_LINE = "Sign in anytime with your email code at app.stategov.io."


@pytest.fixture
def resend(monkeypatch):
    sent: list[dict] = []

    async def _post(payload, idem):
        sent.append(payload)
        return True, f"re_{len(sent)}", None

    monkeypatch.setattr(org_mail_send, "resend_post", _post)
    yield sent
    monkeypatch.delenv("ORG_MAIL_MEMBER_INVITES", raising=False)


def _invite_posts(clerk, org):
    return [b for m, p, b in clerk.calls if m == "POST" and p == f"/v1/organizations/{org}/invitations"]


@pytest.mark.asyncio
async def test_flag_off_clerk_sends_the_invitation_as_before(as_caller, firm, clerk, resend):
    c = as_caller(firm["admin"], firm["org"])
    r = c.post("/api/org/invitations", json={"email": f"tl.{firm['run']}@example.org", "role": "team_leader"})
    assert r.status_code == 201, r.text
    (body,) = _invite_posts(clerk, firm["org"])
    assert "notify" not in body
    assert resend == []


@pytest.mark.asyncio
async def test_team_leader_invitation_is_stategovs_email_with_the_code_line(
    as_caller, firm, clerk, resend, monkeypatch
):
    _settings(monkeypatch, ORG_MAIL_MEMBER_INVITES="true", ORG_MAIL_MODE="live",
              RESEND_API_KEY="re_test_fake")
    org = firm["org"]
    c = as_caller(firm["admin"], org)
    email = f"tl.{firm['run']}@example.org"
    r = c.post("/api/org/invitations", json={"email": email, "role": "team_leader"})
    assert r.status_code == 201, r.text
    assert "url" not in r.json()
    (body,) = _invite_posts(clerk, org)
    assert body["notify"] is False and body["public_metadata"] == {"sg_role": "viewer"}
    (msg,) = resend
    assert msg["to"] == [email]
    assert msg["subject"] == "Join Sample Firm on StateGov"
    assert msg["text"].count(CODE_LINE) == 1
    assert "Ada Admin invited you to Sample Firm on StateGov as a team leader." in msg["text"]
    assert "https://clerk.example/inv?ticket=x" in msg["text"]
    events = await _events(org)
    assert events[-1]["action"] == "invitation.created"
    assert events[-1]["detail"]["emailed_by"] == "stategov"
    rows = await _sql("SELECT kind, status, row_to_json(s)::text AS j FROM org_mail_sends s WHERE org_id = $1", org)
    assert [(x["kind"], x["status"]) for x in rows] == [("member_invite", "sent")]
    assert "ticket" not in rows[0]["j"]


@pytest.mark.asyncio
async def test_invitation_held_by_stategov_mail_falls_back_to_clerk(
    as_caller, firm, clerk, resend, monkeypatch
):
    _settings(monkeypatch, ORG_MAIL_MEMBER_INVITES="true", ORG_MAIL_MODE="live",
              RESEND_API_KEY="re_test_fake", ORG_MAIL_ONLY_TO="someone.else@example.org")
    org = firm["org"]
    c = as_caller(firm["admin"], org)
    email = f"ed.{firm['run']}@example.org"
    r = c.post("/api/org/invitations", json={"email": email, "role": "editor"})
    assert r.status_code == 201, r.text
    quiet, loud = _invite_posts(clerk, org)
    assert quiet["notify"] is False and "notify" not in loud
    assert resend == []
    pending = c.get("/api/org/invitations").json()["invitations"]
    assert [i["id"] for i in pending] == [r.json()["id"]]
    events = await _events(org)
    assert events[-1]["detail"]["emailed_by"] == "clerk"
