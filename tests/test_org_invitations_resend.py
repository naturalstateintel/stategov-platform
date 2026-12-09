# ruff: noqa: F811  (the shared fixtures are imported, then named as arguments)
"""Re-sending an organization invitation, and revoking one that is already gone
(api/org_members.py, issue 94).

Clerk is the fake from test_org_members_admin.py, served through
httpx.MockTransport, so the calls the routes make are checked as Clerk sees them.
"""

from __future__ import annotations

import httpx
import pytest

from legtrack_platform.config import get_settings
from tests.test_org_members_admin import (  # noqa: F401  (fixtures)
    SECRET,
    _events,
    as_caller,
    clerk,
    firm,
)

GONE = "That invitation is already revoked or accepted."


def _invite(c, email: str, role: str = "editor") -> dict:
    r = c.post("/api/org/invitations", json={"email": email, "role": role})
    assert r.status_code == 201, r.text
    return r.json()


@pytest.mark.asyncio
async def test_resend_revokes_the_old_invitation_and_sends_a_new_one(as_caller, firm, clerk):
    c = as_caller(firm["admin"], firm["org"])
    old = _invite(c, f"julie.{firm['run']}@example.edu", "viewer")
    clerk.calls.clear()

    r = c.post(f"/api/org/invitations/{old['id']}/resend")
    assert r.status_code == 200, r.text
    assert r.headers["cache-control"] == "private, no-store"
    new = r.json()
    assert new["id"] != old["id"]
    assert new["email"] == old["email"] and new["role"] == "viewer" and new["status"] == "pending"
    assert "url" not in new

    org = firm["org"]
    assert [(m, p) for m, p, _ in clerk.calls] == [
        ("GET", f"/v1/organizations/{org}/invitations"),
        ("POST", f"/v1/organizations/{org}/invitations/{old['id']}/revoke"),
        ("POST", f"/v1/organizations/{org}/invitations"),
    ]
    assert clerk.calls[2][2] == {
        "email_address": old["email"],
        # Viewer at $0: Clerk's built-in member role, marked viewer.
        "role": "org:member",
        "public_metadata": {"sg_role": "viewer"},
        "inviter_user_id": firm["admin"],
        "redirect_url": get_settings().onboarding_invite_redirect_url,
    }
    pending = c.get("/api/org/invitations").json()["invitations"]
    assert [i["id"] for i in pending] == [new["id"]]

    events = await _events(org)
    assert [e["action"] for e in events] == ["invitation.created", "invitation.resent"]
    assert events[-1]["object_id"] == new["id"]
    assert events[-1]["detail"] == {"email": old["email"], "role": "viewer", "previous_id": old["id"],
                                  "emailed_by": "clerk"}


@pytest.mark.asyncio
async def test_resend_of_an_invitation_that_is_not_pending_is_404(as_caller, firm, clerk):
    c = as_caller(firm["admin"], firm["org"])
    inv = _invite(c, f"gone.{firm['run']}@example.edu")
    assert c.post(f"/api/org/invitations/{inv['id']}/revoke").status_code == 200
    for iid in (inv["id"], "orginv_never"):
        r = c.post(f"/api/org/invitations/{iid}/resend")
        assert r.status_code == 404
        assert r.json()["detail"] == {"code": "invitation_not_found", "message": GONE}
    assert not [x for x in clerk.calls if x[1].endswith("/invitations") and x[0] == "POST"][1:]
    assert c.post("/api/org/invitations/bad%20id/resend").status_code == 422


@pytest.mark.asyncio
async def test_resend_carries_on_when_clerk_already_revoked_it(as_caller, firm, clerk, monkeypatch):
    # Accepted or revoked in Clerk between the list and the revoke.
    c = as_caller(firm["admin"], firm["org"])
    inv = _invite(c, f"race.{firm['run']}@example.edu", "admin")
    handle = clerk.handle

    def racing(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/revoke"):
            clerk.orgs[firm["org"]]["invitations"][inv["id"]]["status"] = "revoked"
            return httpx.Response(
                400, json={"errors": [{"code": "organization_invitation_not_pending"}]}
            )
        return handle(request)

    monkeypatch.setattr(clerk, "handle", racing)
    r = c.post(f"/api/org/invitations/{inv['id']}/resend")
    assert r.status_code == 200, r.text
    assert r.json()["role"] == "admin" and r.json()["id"] != inv["id"]


@pytest.mark.asyncio
async def test_resend_reports_clerk_refusing_the_new_invitation(as_caller, firm, clerk):
    c = as_caller(firm["admin"], firm["org"])
    email = f"blocked.{firm['run']}@example.edu"
    inv = _invite(c, email)
    clerk.invite_errors[email] = (422, "organization_domain_blocked")
    r = c.post(f"/api/org/invitations/{inv['id']}/resend")
    assert r.status_code == 422 and r.json()["detail"]["code"] == "domain_blocked"
    assert email not in r.text
    assert [e["action"] for e in await _events(firm["org"])] == ["invitation.created"]


def test_resend_is_for_admins_only(as_caller, firm, clerk):
    for sub, role in ((firm["editor"], "org:member"), (firm["viewer"], "org:viewer")):
        r = as_caller(sub, firm["org"], role).post("/api/org/invitations/orginv_1/resend")
        assert r.status_code == 403 and r.json()["detail"]["code"] == "role"
    r = as_caller(f"user_solo{firm['run']}").post("/api/org/invitations/orginv_1/resend")
    assert r.status_code == 403 and r.json()["detail"]["code"] == "org_required"
    assert not [x for x in clerk.calls if x[0] == "POST"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("status", "code", "expect", "key"),
    [
        (404, "resource_not_found", 404, "invitation_not_found"),
        (400, "organization_invitation_not_pending", 409, "already_revoked"),
        (422, "organization_invitation_already_accepted", 409, "already_revoked"),
        (409, "conflict", 409, "already_revoked"),
    ],
)
async def test_revoking_an_invitation_that_is_gone_is_a_clear_answer(
    as_caller, firm, clerk, monkeypatch, status, code, expect, key
):
    c = as_caller(firm["admin"], firm["org"])
    handle = clerk.handle

    def gone(request: httpx.Request) -> httpx.Response:
        if request.method == "POST" and request.url.path.endswith("/revoke"):
            return httpx.Response(status, json={"errors": [{"code": code}]})
        return handle(request)

    monkeypatch.setattr(clerk, "handle", gone)
    r = c.post("/api/org/invitations/orginv_gone/revoke")
    assert r.status_code == expect
    assert r.json()["detail"]["code"] == key
    assert r.json()["detail"]["message"] == GONE
    assert await _events(firm["org"]) == []


def test_revoke_still_reports_clerk_being_down(as_caller, firm, clerk, monkeypatch):
    handle = clerk.handle

    def down(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/revoke"):
            return httpx.Response(503, json={"errors": [{"code": "unavailable"}]})
        return handle(request)

    monkeypatch.setattr(clerk, "handle", down)
    r = as_caller(firm["admin"], firm["org"]).post("/api/org/invitations/orginv_x/revoke")
    assert r.status_code == 502 and r.json()["detail"]["code"] == "clerk_unavailable"
    assert SECRET not in r.text
