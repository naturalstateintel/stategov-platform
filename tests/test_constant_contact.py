"""Constant Contact drafts from approved reports, against a mocked Constant Contact.

Nothing here reaches the real service: every outbound call goes through an
httpx MockTransport that records it, and the tests assert no send, schedule,
test-send, contact or list call is ever made.
"""

from __future__ import annotations

import base64
import json
import uuid
from datetime import UTC, datetime, timedelta
from urllib.parse import parse_qs, urlparse

import asyncpg
import httpx
import pytest
from cryptography.exceptions import InvalidTag

from legtrack_platform import constant_contact as cc
from legtrack_platform.api import constant_contact as cc_api
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN

KEY = base64.b64encode(b"k" * 32).decode()
RETURN = "https://app.example.test/#/report-branding"


# Organizations on CONSTANT_CONTACT_ORGS for this run; _org() hands them out.
ALLOWED = [f"org_cc{uuid.uuid4().hex[:16]}" for _ in range(64)]
_allowed = iter(ALLOWED)


def _org() -> str:
    return next(_allowed)


@pytest.fixture
def cc_on(monkeypatch):
    for k, v in {
        "CONSTANT_CONTACT_CLIENT_ID": "client-id-test",
        "CONSTANT_CONTACT_CLIENT_SECRET": "client-secret-test",
        "CONSTANT_CONTACT_REDIRECT_URI": "https://api.example.test/api/constant-contact/callback",
        "CONSTANT_CONTACT_STATE_SECRET": "s" * 40,
        "CONSTANT_CONTACT_TOKEN_KEY": KEY,
        "CONSTANT_CONTACT_RETURN_URL": RETURN,
        "CONSTANT_CONTACT_ORGS": ",".join(ALLOWED),
    }.items():
        monkeypatch.setenv(k, v)
    get_settings.cache_clear()

    # Clerk's answer for the person finishing a connect: user_admin is an admin, user_m a member.
    async def role(org: str, user: str) -> str | None:
        return {"user_admin": "admin", "user_m": "editor"}.get(user)

    monkeypatch.setattr(cc_api, "clerk_member_role", role)
    yield
    get_settings.cache_clear()


class FakeCC:
    """A stand-in for Constant Contact's token and v3 endpoints."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str, object]] = []
        self.senders = [
            {"email_address": "office@example.org", "confirm_status": "CONFIRMED"},
            {"email_address": "pending@example.org", "confirm_status": "UNCONFIRMED"},
        ]
        self.n = 0
        self.api_status: int | None = None
        self.sender_status = 200
        self.token_status = 200

    def handler(self, request: httpx.Request) -> httpx.Response:
        url = request.url
        body: object = None
        if request.content:
            ctype = request.headers.get("content-type", "")
            body = (
                json.loads(request.content)
                if "json" in ctype
                else parse_qs(request.content.decode())
            )
        self.calls.append((request.method, f"{url.host}{url.path}", body))
        if url.host == "authz.constantcontact.com":
            if url.path.endswith("/revoke"):
                return httpx.Response(200)
            if self.token_status != 200:
                return httpx.Response(self.token_status, json={"error": "invalid_grant"})
            self.n += 1
            return httpx.Response(
                200,
                json={
                    "access_token": f"access-{self.n}",
                    "refresh_token": f"refresh-{self.n}",
                    "expires_in": 7200,
                },
            )
        if self.api_status:
            return httpx.Response(self.api_status)
        if request.method == "GET" and url.path == "/v3/account/emails":
            return httpx.Response(self.sender_status, json=self.senders)
        if request.method == "POST" and url.path == "/v3/emails":
            return httpx.Response(
                201,
                json={
                    "campaign_id": f"camp-{self.n}-{len(self.calls)}",
                    "campaign_activities": [
                        {"role": "primary_email", "campaign_activity_id": f"act-{len(self.calls)}"},
                        {"role": "permalink", "campaign_activity_id": "perma"},
                    ],
                },
            )
        return httpx.Response(404)

    def api_calls(self) -> list[tuple[str, str, object]]:
        return [c for c in self.calls if c[1].startswith("api.cc.email")]


@pytest.fixture
def fake(monkeypatch):
    f = FakeCC()
    monkeypatch.setattr(
        cc_api, "http_client", lambda: httpx.AsyncClient(transport=httpx.MockTransport(f.handler))
    )
    yield f
    # The send guard, end to end: only reads and draft creation ever went out.
    for method, path, body in f.api_calls():
        assert (method, path) in {
            ("GET", "api.cc.email/v3/account/emails"),
            ("POST", "api.cc.email/v3/emails"),
        }
        assert "contact_list_ids" not in json.dumps(body or {})


@pytest.fixture
def as_caller(endpoint_client):
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, org: str | None = None, role: str | None = None):
        who.clear()
        who["sub"] = sub
        if org:
            who["org_id"] = org
        if role:
            who["org_role"] = role
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


def _connect(as_caller, org: str) -> None:
    admin = as_caller("user_admin", org, role="org:admin")
    url = admin.post("/api/org/constant-contact/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = admin.get(
        "/api/constant-contact/callback",
        params={"code": "the-code", "state": state},
        follow_redirects=False,
    )
    assert r.status_code == 302 and r.headers["location"] == f"{RETURN}?constantContact=connected"


def test_callback_needs_a_current_admin_and_a_fresh_state(cc_on, fake, as_caller):
    org = _org()
    admin = as_caller("user_admin", org, role="org:admin")
    url = admin.post("/api/org/constant-contact/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]

    def finish(s: str) -> str:
        r = admin.get(
            "/api/constant-contact/callback",
            params={"code": "the-code", "state": s},
            follow_redirects=False,
        )
        return r.headers["location"].rsplit("=", 1)[1]

    assert finish(state) == "connected"
    # The same state cannot connect again, say to another Constant Contact account.
    assert finish(state) == "error"

    # Someone no longer an admin when they come back cannot connect.
    org2 = _org()
    url = (
        as_caller("user_admin", org2, role="org:admin")
        .post("/api/org/constant-contact/connect")
        .json()["url"]
    )
    demoted = cc.connect_state(cc.config_from(get_settings()), f"org:{org2}", "user_m")
    assert finish(demoted) == "error"
    assert finish(parse_qs(urlparse(url).query)["state"][0]) == "connected"


def _approved(c, approve: bool = True) -> dict:
    r = c.post(
        "/api/org/reports",
        json={
            "scope": "list-1",
            "title": "Weekly report: Higher education",
            "period": {"start": "2026-11-06", "end": "2026-11-13"},
            "sections": [
                {
                    "heading": "Summary",
                    "text": "Two bills moved <b>this</b> week.\nhttps://arkleg.state.ar.us/x",
                }
            ],
            "approve": approve,
        },
    )
    assert r.status_code == 201, r.text
    return r.json()["report"]


# ---------------------------------------------------------------------------
# The guard
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "method,path,body",
    [
        ("POST", "/emails/activities/abc/schedules", None),
        ("POST", "/emails/activities/abc/tests", {"email_addresses": ["a@b.co"]}),
        ("PUT", "/emails/activities/abc", {"contact_list_ids": ["1"]}),
        ("POST", "/emails/activities/abc/send_now", None),
        ("GET", "/contacts", None),
        ("GET", "/contact_lists", None),
        ("POST", "/activities/contacts_file_import", None),
        ("DELETE", "/emails/abc", None),
        ("GET", "/emails/abc-123", None),
        ("POST", "/emails", {"email_campaign_activities": [{"contact_list_ids": ["1"]}]}),
        ("POST", "/emails", {"x": [{"segment_ids": [1]}]}),
    ],
)
def test_guard_refuses_sends_audiences_and_contacts(method, path, body):
    with pytest.raises(cc.ConstantContactError) as e:
        cc.guard_request(method, path, body)
    assert e.value.status == 403


def test_guard_allows_reads_and_drafts():
    cc.guard_request("GET", "/account/emails?confirm_status=CONFIRMED")
    cc.guard_request(
        "POST", "/emails", {"name": "x", "email_campaign_activities": [{"format_type": 5}]}
    )


def test_state_is_signed_and_expires(cc_on):
    config = cc.config_from(get_settings())
    s = cc.connect_state(config, "org:org_a", "user_a", now=1000)
    assert cc.read_state(config, s, now=1001) == ("org:org_a", "user_a", 1000)
    with pytest.raises(cc.ConstantContactError, match="expired"):
        cc.read_state(config, s, now=1000 + cc.STATE_TTL_S + 1)
    _payload, mac = s.split(".")
    forged = cc._b64(json.dumps({"o": "org:org_b", "u": "user_a", "e": 10**10, "n": "x"}).encode())
    with pytest.raises(cc.ConstantContactError):
        cc.read_state(config, f"{forged}.{mac}", now=1001)


def test_tokens_are_bound_to_their_org(cc_on):
    config = cc.config_from(get_settings())
    sealed = cc.seal(config, "org:org_a", "secret-token")
    assert b"secret-token" not in sealed
    assert cc.unseal(config, "org:org_a", sealed) == "secret-token"
    with pytest.raises(InvalidTag):
        cc.unseal(config, "org:org_b", sealed)


@pytest.mark.parametrize(
    "missing",
    ["CONSTANT_CONTACT_CLIENT_SECRET", "CONSTANT_CONTACT_TOKEN_KEY", "CONSTANT_CONTACT_ORGS"],
)
def test_partial_setup_stays_off(cc_on, monkeypatch, missing):
    monkeypatch.setenv(missing, "")
    get_settings.cache_clear()
    assert cc.config_from(get_settings()) is None


def test_email_body_escapes_report_text():
    out = cc.report_email_html(
        cc.ReportDoc("A <b>", "", [{"heading": "S", "text": "x <script>\nhttps://e.org/a?b=1&c=2"}])
    )
    assert "<script>" not in out and "&lt;script&gt;" in out
    assert 'href="https://e.org/a?b=1&amp;c=2"' in out


# ---------------------------------------------------------------------------
# Routes
# ---------------------------------------------------------------------------


def test_off_when_not_configured(as_caller, monkeypatch):
    monkeypatch.setenv("CONSTANT_CONTACT_CLIENT_ID", "")
    get_settings.cache_clear()
    c = as_caller("user_a", _org())
    assert c.get("/api/org/constant-contact").json() == {"enabled": False}
    assert c.post("/api/org/constant-contact/connect").status_code in (403, 404)
    get_settings.cache_clear()


def test_off_for_an_organization_not_on_the_list(cc_on, fake, as_caller):
    other = f"org_cc{uuid.uuid4().hex[:16]}"
    c = as_caller("user_a", other, role="org:admin")
    assert c.get("/api/org/constant-contact").json() == {"enabled": False}
    assert c.post("/api/org/constant-contact/connect").status_code == 404
    report = _approved(c)
    r = c.post(
        f"/api/org/reports/{report['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office"},
    )
    assert r.status_code == 404
    # A state signed for an unlisted organization never stores a token.
    config = cc.config_from(get_settings())
    state = cc.connect_state(config, f"org:{other}", "user_a")
    r = c.get(
        "/api/constant-contact/callback",
        params={"code": "the-code", "state": state},
        follow_redirects=False,
    )
    assert r.headers["location"].endswith("constantContact=error")
    assert fake.calls == []


def test_connect_is_admin_only_and_stores_tokens_encrypted(cc_on, fake, as_caller):
    org = _org()
    member = as_caller("user_m", org, role="org:member")
    st = member.get("/api/org/constant-contact").json()
    assert st == {"enabled": True, "can_connect": False, "connected": False}
    assert member.post("/api/org/constant-contact/connect").status_code == 403

    _connect(as_caller, org)
    token_call = fake.calls[0]
    assert token_call[1] == "authz.constantcontact.com/oauth2/default/v1/token"
    assert token_call[2]["grant_type"] == ["authorization_code"] and token_call[2]["code"] == [
        "the-code"
    ]

    import asyncio

    async def raw():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            return await conn.fetchrow(
                "SELECT * FROM org_constant_contact WHERE tenant_key = $1", f"org:{org}"
            )
        finally:
            await conn.close()

    row = asyncio.run(raw())
    assert row["connected_by"] == "user_admin"
    assert b"access-1" not in bytes(row["access_token_enc"]) and b"refresh-1" not in bytes(
        row["refresh_token_enc"]
    )

    st = as_caller("user_m", org, role="org:member").get("/api/org/constant-contact").json()
    assert st["connected"] is True and st["senders"] == ["office@example.org"]
    # The status never carries a token.
    assert "access" not in json.dumps(st)


def test_callback_refuses_bad_or_declined_state(cc_on, fake, as_caller):
    c = as_caller("user_a", _org(), role="org:admin")
    r = c.get(
        "/api/constant-contact/callback",
        params={"code": "x", "state": "nope.nope"},
        follow_redirects=False,
    )
    assert r.headers["location"].endswith("constantContact=error")
    url = c.post("/api/org/constant-contact/connect").json()["url"]
    state = parse_qs(urlparse(url).query)["state"][0]
    r = c.get(
        "/api/constant-contact/callback",
        params={"error": "access_denied", "state": state},
        follow_redirects=False,
    )
    assert r.headers["location"].endswith("constantContact=declined")
    fake.token_status = 400
    r = c.get(
        "/api/constant-contact/callback",
        params={"code": "bad", "state": state},
        follow_redirects=False,
    )
    assert r.headers["location"].endswith("constantContact=error")


def test_draft_from_an_approved_report(cc_on, fake, as_caller):
    org = _org()
    _connect(as_caller, org)
    c = as_caller("user_a", org, role="org:member")
    draft_rep = _approved(c, approve=False)
    r = c.post(
        f"/api/org/reports/{draft_rep['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office"},
    )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "not_approved"

    rep = _approved(c)
    bad = c.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "pending@example.org", "from_name": "Office"},
    )
    assert bad.status_code == 400 and bad.json()["detail"]["code"] == "bad_sender"

    r = c.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office", "author": "Pat Example"},
    )
    assert r.status_code == 201, r.text
    out = r.json()
    assert out["existing"] is False and out["draft"]["made"]["name"] == "Pat Example"
    post = [x for x in fake.api_calls() if x[0] == "POST"][-1][2]
    act = post["email_campaign_activities"][0]
    assert (
        act["format_type"] == 5
        and act["from_email"] == "office@example.org"
        and act["reply_to_email"] == "office@example.org"
    )
    assert act["subject"] == "Weekly report: Higher education"
    assert act["html_content"].startswith("<html><body>[[trackingImage]]")
    assert "&lt;b&gt;this&lt;/b&gt;" in act["html_content"]

    # Again: the existing draft comes back, nothing new is made.
    n = len(fake.api_calls())
    again = c.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office"},
    ).json()
    assert (
        again["existing"] is True and again["draft"]["campaign_id"] == out["draft"]["campaign_id"]
    )
    assert len(fake.api_calls()) == n
    listed = c.get(f"/api/org/reports/{rep['id']}/constant-contact").json()["drafts"]
    assert [d["campaign_id"] for d in listed] == [out["draft"]["campaign_id"]]

    # A viewer sees the drafts but cannot make one.
    viewer = as_caller("user_v", org, role="org:viewer")
    assert len(viewer.get(f"/api/org/reports/{rep['id']}/constant-contact").json()["drafts"]) == 1
    denied = viewer.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office", "again": True},
    )
    assert denied.status_code == 403

    import asyncio

    async def actions():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            rows = await conn.fetch(
                "SELECT action FROM org_audit_events WHERE tenant_key = $1", f"org:{org}"
            )
            return [r["action"] for r in rows]
        finally:
            await conn.close()

    logged = asyncio.run(actions())
    assert "constant_contact.connect" in logged and logged.count("constant_contact.draft") == 1

    # Another org cannot reach the report.
    other = as_caller("user_x", _org(), role="org:member")
    assert (
        other.post(
            f"/api/org/reports/{rep['id']}/constant-contact",
            json={"from_email": "office@example.org", "from_name": "O"},
        ).status_code
        == 404
    )


def test_campaign_creator_role_still_gets_a_draft(cc_on, fake, as_caller):
    org = _org()
    _connect(as_caller, org)
    fake.sender_status = 403
    c = as_caller("user_a", org, role="org:member")
    assert c.get("/api/org/constant-contact").json()["senders"] is None
    rep = _approved(c)
    r = c.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "any@example.org", "from_name": "Office"},
    )
    assert r.status_code == 201, r.text


def test_expired_token_is_refreshed_and_rotated(cc_on, fake, as_caller):
    org = _org()
    _connect(as_caller, org)
    import asyncio

    async def expire_and_read(expire: bool):
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            if expire:
                await conn.execute(
                    "UPDATE org_constant_contact SET expires_at = $1 WHERE tenant_key = $2",
                    datetime.now(UTC) - timedelta(minutes=1),
                    f"org:{org}",
                )
            return await conn.fetchrow(
                "SELECT * FROM org_constant_contact WHERE tenant_key = $1", f"org:{org}"
            )
        finally:
            await conn.close()

    before = asyncio.run(expire_and_read(True))
    as_caller("user_a", org).get("/api/org/constant-contact")
    refresh = [x for x in fake.calls if x[1].endswith("/token")][-1][2]
    assert refresh["grant_type"] == ["refresh_token"] and refresh["refresh_token"] == ["refresh-1"]
    after = asyncio.run(expire_and_read(False))
    assert after["expires_at"] > datetime.now(UTC) + timedelta(minutes=30)
    assert bytes(after["refresh_token_enc"]) != bytes(before["refresh_token_enc"])
    config = cc.config_from(get_settings())
    assert cc.unseal(config, f"org:{org}", after["refresh_token_enc"]) == "refresh-2"


def test_ended_access_asks_to_reconnect(cc_on, fake, as_caller):
    org = _org()
    _connect(as_caller, org)
    fake.api_status = 401
    c = as_caller("user_a", org, role="org:member")
    st = c.get("/api/org/constant-contact").json()
    assert st["connected"] is True and st["problem"]["code"] == "cc_reconnect"
    rep = _approved(c)
    r = c.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office"},
    )
    assert r.status_code == 409 and r.json()["detail"]["code"] == "cc_reconnect"


def test_disconnect_revokes_and_forgets(cc_on, fake, as_caller):
    org = _org()
    _connect(as_caller, org)
    assert (
        as_caller("user_m", org, role="org:member").delete("/api/org/constant-contact").status_code
        == 403
    )
    admin = as_caller("user_admin", org, role="org:admin")
    assert admin.delete("/api/org/constant-contact").json()["connected"] is False
    revoke = [x for x in fake.calls if x[1].endswith("/revoke")]
    assert revoke and revoke[0][2]["token"] == ["refresh-1"]
    assert admin.get("/api/org/constant-contact").json()["connected"] is False


# ---------------------------------------------------------------------------
# Email layout
# ---------------------------------------------------------------------------

SIDEBAR = {
    "kind": "sidebar",
    "color": "#143e2a",
    "accent": "#c9a646",
    "firm": ["EXAMPLE", "&", "PARTNERS"],
    "people": [
        {
            "name": "Pat Example",
            "title": "Lobbyist",
            "phone": "(501) 555-0100",
            "photo": "https://example.org/pat.jpg",
        },
        {"name": "No Photo", "title": "Counsel", "phone": "", "photo": "javascript:alert(1)"},
    ],
    "logo": {"src": "https://example.org/logo.png", "alt": "Example & Partners"},
    "footer": "1 Main Street, Little Rock, Ark.",
    "link": {"href": "https://example.org", "text": "example.org"},
}


def test_layout_is_cleaned_before_it_is_drawn():
    from legtrack_platform import email_layout

    assert email_layout.clean({"kind": "other"}) is None and email_layout.clean("not json") is None
    bad = email_layout.clean(
        {
            **SIDEBAR,
            "color": "red;background:url(x)",
            "people": [{"name": "<img src=x onerror=1>", "photo": "http://example.org/a.jpg"}],
            "link": {"href": "javascript:alert(1)", "text": "x"},
        }
    )
    assert (
        bad["color"] == "#143e2a" and bad["people"][0]["photo"] == "" and bad["link"]["href"] == ""
    )
    out = email_layout.frame(bad, "<p>report</p>")
    assert "<img src=x" not in out and "&lt;img src=x onerror=1&gt;" in out
    assert "javascript:" not in out and "http://" not in out

    lay = email_layout.clean(SIDEBAR)
    assert lay["people"][1]["photo"] == ""
    html_out = cc.report_email_html(
        cc.ReportDoc("Weekly <b>", "Sub", [{"heading": "Summary", "text": "x\nhttps://e.org/a"}]),
        lay,
    )
    assert 'class="sg-side"' in html_out and "background:#143e2a" in html_out
    assert (
        "EXAMPLE<br>&amp;<br>PARTNERS" in html_out
        and 'src="https://example.org/pat.jpg"' in html_out
    )
    assert (
        "Weekly &lt;b&gt;" in html_out and 'href="https://e.org/a" style="color:#143e2a' in html_out
    )
    assert '<a href="https://example.org"' in html_out and "1 Main Street" in html_out


def _set_layout(org: str, layout: dict) -> None:
    import asyncio

    async def put():
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "INSERT INTO org_email_layouts (tenant_key, layout) VALUES ($1, $2::jsonb)",
                f"org:{org}",
                json.dumps(layout),
            )
        finally:
            await conn.close()

    asyncio.run(put())


def test_draft_uses_the_organizations_layout(cc_on, fake, as_caller):
    org = _org()
    _connect(as_caller, org)
    c = as_caller("user_a", org, role="org:member")
    assert c.get("/api/org/email-layout").json() == {"layout": None}
    _set_layout(org, SIDEBAR)
    got = c.get("/api/org/email-layout").json()["layout"]
    assert got["firm"] == ["EXAMPLE", "&", "PARTNERS"] and got["people"][1]["photo"] == ""

    rep = _approved(c)
    r = c.post(
        f"/api/org/reports/{rep['id']}/constant-contact",
        json={"from_email": "office@example.org", "from_name": "Office"},
    )
    assert r.status_code == 201, r.text
    act = [x for x in fake.api_calls() if x[0] == "POST"][-1][2]["email_campaign_activities"][0]
    doc = act["html_content"]
    assert doc.startswith("<html><head><style>@media") and "<body>[[trackingImage]]" in doc
    assert 'class="sg-side"' in doc and "Pat Example" in doc and "&lt;b&gt;this&lt;/b&gt;" in doc

    # Another organization keeps the plain column and cannot see this layout.
    other = as_caller("user_x", _org(), role="org:member")
    assert other.get("/api/org/email-layout").json() == {"layout": None}
