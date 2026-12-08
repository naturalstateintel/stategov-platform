"""Organization mail (legtrack_platform/org_mail): every test runs in dry run or
against a fake Resend. Nothing leaves the process.

Covers: amendment alerts right away and as the daily digest by list routing
and personal level, never the same alert twice, the kill switch, the
allowlist, a live send's headers and parts, the weekly report schedule, the
expert-feedback request and nudge, and the send log.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform import org_roles
from legtrack_platform.api import reviews
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from legtrack_platform.org_mail import jobs, send
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

CENTRAL = jobs.CENTRAL


class FakeResend:
    def __init__(self) -> None:
        self.sent: list[dict] = []

    async def __call__(self, payload, idem):
        self.sent.append({"payload": payload, "idem": idem})
        return True, f"re_{len(self.sent)}", None


@pytest.fixture
def resend(monkeypatch) -> FakeResend:
    fake = FakeResend()
    monkeypatch.setattr(send, "resend_post", fake)
    return fake


def _settings(monkeypatch, **kw):
    s = get_settings().model_copy(update=kw)
    monkeypatch.setattr(send, "get_settings", lambda: s)
    return s


@pytest.fixture
def dry(monkeypatch):
    return _settings(monkeypatch, org_mail_mode="dry_run", org_mail_kill=False)


async def _sql(q: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(q, *args)
    finally:
        await conn.close()


async def _db():
    engine = create_async_engine(TEST_DB_URL, future=True)
    return engine, async_sessionmaker(engine, expire_on_commit=False)()


def _run() -> str:
    return uuid.uuid4().hex[:8]


async def _seed(run: str, *, route: dict | None = None, stages: list[str] | None = None) -> dict:
    """An organization, its owner, a session, a bill and a watch list holding it."""
    code = f"{1000 + int(run[:4], 16) % 9000}R{run[4:7].upper()}"
    measure = f"HB{100000 + int(run[:5], 16) % 900000}"
    key = f"{code}:{measure}"
    clerk, org = f"user_om_{run}", f"org_om_{run}"
    sess, bill, tenant = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await _sql(
        "INSERT INTO tenants (id, clerk_org_id, name) VALUES ($1,$2,$3)",
        tenant,
        org,
        "Example University System",
    )
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email, tenant_id) VALUES ($4,$1,$2,$3)",
        clerk,
        f"owner-{run}@example.com",
        tenant,
        uuid.uuid4(),
    )
    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2027,'regular','Org Mail Test')",
        sess,
        code,
    )
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
        "VALUES ($1,$2,$3,'H','HB',$4,'An act concerning campus housing','In committee')",
        bill,
        sess,
        measure,
        int(measure[2:]),
    )
    route = (
        route
        if route is not None
        else {
            "def": "digest",
            "people": {},
            "added": [{"id": "p1", "name": "Campus Lead", "email": f"lead-{run}@example.com"}],
        }
    )
    lst = {"id": f"my-{run}", "name": "Higher education", "bills": [key], "route": route}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        f"user:{clerk}",
        f"my-{run}",
        "Higher education",
        json.dumps({"v": 1, "list": lst}),
    )
    if stages is not None:
        await _sql(
            "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode, stages) VALUES ($1,$2,'stages',$3)",
            f"user:{clerk}",
            f"my-{run}",
            stages,
        )
    return {
        "code": code,
        "measure": measure,
        "key": key,
        "clerk": clerk,
        "org": org,
        "bill": bill,
        "owner": f"owner-{run}@example.com",
        "lead": f"lead-{run}@example.com",
        "list": f"my-{run}",
    }


def _college(seed: dict, found_at: datetime, des: str = "H1") -> dict:
    return {
        "amendments": [[seed["key"], des, found_at.date().isoformat(), "filed"]],
        "found": {f"{seed['key']}|{des}": found_at.isoformat().replace("+00:00", "Z")},
    }


async def _log(owner_clerk: str):
    return await _sql(
        "SELECT kind, to_email, status, items, subject, dedupe_key FROM org_mail_sends WHERE owner_key = $1 ORDER BY created_at",
        f"user:{owner_clerk}",
    )


# ---------------------------------------------------------------------------
# Amendment alerts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_right_away_goes_to_now_people_once(dry):
    run = _run()
    seed = await _seed(run)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    college = _college(seed, now - timedelta(hours=1))
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, college)
        await jobs.amendment_alerts(db, now + timedelta(minutes=10), college)
    finally:
        await db.close()
        await engine.dispose()
    rows = await _log(seed["clerk"])
    # The owner is at Right away by default; the campus lead takes the list default, the digest.
    assert [(r["kind"], r["to_email"], r["status"]) for r in rows] == [
        ("amend_now", seed["owner"], "dry_run")
    ]
    assert rows[0]["items"] == [f"{seed['key']}|H1"]
    assert (
        rows[0]["subject"]
        == f"New amendment on Higher education: {seed['measure']}, House amendment 1"
    )


@pytest.mark.asyncio
async def test_an_organization_list_uses_the_organization_routing(dry, monkeypatch):
    run = _run()
    seed = await _seed(run)
    tk, lid = f"org:{seed['org']}", f"my-org-{run}"
    lst = {"id": lid, "name": "Health care", "bills": [seed["key"]]}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        tk,
        lid,
        "Health care",
        json.dumps({"v": 1, "list": lst}),
    )
    added = [{"id": "p9", "name": "Campus Nurse", "email": f"Nurse-{run}@example.com"}]
    await _sql(
        "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1,$2,'digest',$3::jsonb)",
        tk,
        lid,
        json.dumps(added),
    )
    for who, lv in ((f"u:quiet_{run}", "off"), ("p9", "now")):
        await _sql(
            "INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES ($1,$2,$3,$4)",
            tk,
            lid,
            who,
            lv,
        )

    async def members(org_id):
        if org_id != seed["org"]:  # other tests' organizations
            return [], True
        return [
            {"user_id": f"lead_{run}", "name": "Liaison", "email": f"liaison-{run}@example.com"},
            {"user_id": f"quiet_{run}", "name": "Quiet", "email": f"quiet-{run}@example.com"},
        ], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, _college(seed, now - timedelta(hours=1)))
    finally:
        await db.close()
        await engine.dispose()
    rows = await _sql(
        "SELECT kind, to_email FROM org_mail_sends WHERE owner_key = $1 ORDER BY to_email", tk
    )
    # A member with no level of their own is at Right away; the added person set to
    # Right away gets it too; the member who turned it off does not.
    assert [(r["kind"], r["to_email"]) for r in rows] == [
        ("amend_now", f"liaison-{run}@example.com"),
        ("amend_now", f"nurse-{run}@example.com"),
    ]


@pytest.mark.asyncio
async def test_people_walled_off_from_the_organization_get_none_of_its_mail(dry, monkeypatch):
    run = _run()
    seed = await _seed(run)
    tk, lid = f"org:{seed['org']}", f"my-org-{run}"
    lst = {"id": lid, "name": "Health care", "bills": [seed["key"]]}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        tk,
        lid,
        "Health care",
        json.dumps({"v": 1, "list": lst}),
    )
    added = [
        {"id": "p8", "name": "Walled Guest", "email": f"guest-{run}@example.com"},
        {"id": "p9", "name": "Campus Nurse", "email": f"nurse-{run}@example.com"},
    ]
    await _sql(
        "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1,$2,'now',$3::jsonb)",
        tk,
        lid,
        json.dumps(added),
    )
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1,$2)",
        seed["org"],
        f"walled_{run}",
    )
    for email in (f" Byemail-{run}@Example.com", f"GUEST-{run}@example.com"):
        await _sql(
            "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1,$2)",
            seed["org"],
            email,
        )

    async def members(org_id):
        if org_id != seed["org"]:
            return [], True
        return [
            {"user_id": f"lead_{run}", "name": "Liaison", "email": f"liaison-{run}@example.com"},
            {"user_id": f"walled_{run}", "name": "Walled", "email": f"walled-{run}@example.com"},
            {"user_id": f"other_{run}", "name": "Other", "email": f"byemail-{run}@example.com"},
        ], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    engine, db = await _db()
    try:
        o = await jobs.sources.owner(db, tk)
        wl = next(w for w in await jobs.sources.watch_lists(db) if w.owner_key == tk)
        assert sorted(p.email for p in jobs.sources.people_of(wl, o)) == [
            f"liaison-{run}@example.com",
            f"nurse-{run}@example.com",
        ]
        await jobs.amendment_alerts(db, now, _college(seed, now - timedelta(hours=1)))
    finally:
        await db.close()
        await engine.dispose()
    rows = await _sql(
        "SELECT kind, to_email FROM org_mail_sends WHERE owner_key = $1 ORDER BY to_email", tk
    )
    assert [(r["kind"], r["to_email"]) for r in rows] == [
        ("amend_now", f"liaison-{run}@example.com"),
        ("amend_now", f"nurse-{run}@example.com"),
    ]


@pytest.mark.asyncio
async def test_a_second_amendment_is_a_new_alert_but_never_repeats_the_first(dry):
    run = _run()
    seed = await _seed(run)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    c1 = _college(seed, now - timedelta(hours=2))
    c2 = {
        "amendments": c1["amendments"] + [[seed["key"], "H2", "2027-01-20", "filed"]],
        "found": {**c1["found"], f"{seed['key']}|H2": (now - timedelta(minutes=5)).isoformat()},
    }
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now - timedelta(hours=1), c1)
        await jobs.amendment_alerts(db, now, c2)
    finally:
        await db.close()
        await engine.dispose()
    rows = await _log(seed["clerk"])
    assert [r["items"] for r in rows] == [[f"{seed['key']}|H1"], [f"{seed['key']}|H2"]]


@pytest.mark.asyncio
async def test_daily_digest_after_seven_central_with_the_day_before(dry):
    run = _run()
    seed = await _seed(run)
    found = datetime(2027, 1, 20, 18, 0, tzinfo=UTC)  # noon Central, Jan 20
    college = _college(seed, found)
    engine, db = await _db()
    try:
        early = datetime(2027, 1, 21, 6, 30, tzinfo=CENTRAL).astimezone(UTC)
        await jobs.amendment_alerts(db, early, college)
        assert [
            r["kind"] for r in await _log(seed["clerk"])
        ] == []  # too old for right away, too early for the digest
        at8 = datetime(2027, 1, 21, 8, 0, tzinfo=CENTRAL).astimezone(UTC)
        await jobs.amendment_alerts(db, at8, college)
        await jobs.amendment_alerts(db, at8 + timedelta(hours=2), college)
    finally:
        await db.close()
        await engine.dispose()
    rows = await _log(seed["clerk"])
    assert [(r["kind"], r["to_email"]) for r in rows] == [("amend_digest", seed["lead"])]
    assert rows[0]["subject"].startswith("Daily digest, Wed, Jan 20: 1 new amendment")
    assert rows[0]["dedupe_key"].endswith(":2027-01-20")


@pytest.mark.asyncio
async def test_personal_levels_and_a_list_without_amendment_alerts(dry):
    run = _run()
    seed = await _seed(
        run,
        route={
            "def": "now",
            "people": {"me": "app", "p1": "off"},
            "added": [
                {"id": "p1", "name": "A", "email": f"a-{run}@example.com"},
                {"id": "p2", "name": "B", "email": f"b-{run}@example.com"},
                {"id": "p3", "name": "C", "email": ""},
            ],
        },
    )
    run2 = _run()
    seed2 = await _seed(run2, stages=["hearing", "floor_vote"])
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, _college(seed, now - timedelta(hours=1)))
        await jobs.amendment_alerts(db, now, _college(seed2, now - timedelta(hours=1)))
    finally:
        await db.close()
        await engine.dispose()
    assert [(r["kind"], r["to_email"]) for r in await _log(seed["clerk"])] == [
        ("amend_now", f"b-{run}@example.com")
    ]
    assert await _log(seed2["clerk"]) == []


# ---------------------------------------------------------------------------
# The send path: kill switch, allowlist, live
# ---------------------------------------------------------------------------


def _msg(run: str, to: str, **kw) -> send.Message:
    return send.Message(
        kind="amend_now",
        dedupe_key=f"test:{run}:{to.lower()}",
        to=to,
        subject="Subject",
        html="<p>x</p>",
        text="x",
        owner_key=f"user:test_{run}",
        org_name="Example University System",
        reply_to=f"Owner-{run}@Example.com",
        **kw,
    )


@pytest.mark.asyncio
async def test_kill_switch_wins_and_is_final(monkeypatch, resend):
    run = _run()
    _settings(monkeypatch, org_mail_mode="live", org_mail_kill=True, resend_api_key="re_fake")
    engine, db = await _db()
    try:
        assert await send.deliver(db, _msg(run, "k@example.com")) == "killed"
        _settings(monkeypatch, org_mail_mode="live", org_mail_kill=False, resend_api_key="re_fake")
        assert await send.deliver(db, _msg(run, "k@example.com")) == "duplicate"
    finally:
        await db.close()
        await engine.dispose()
    assert resend.sent == []


@pytest.mark.asyncio
async def test_live_send_allowlist_headers_and_parts(monkeypatch, resend):
    run = _run()
    _settings(
        monkeypatch,
        org_mail_mode="live",
        org_mail_kill=False,
        resend_api_key="re_fake",
        org_mail_only_to=f"ok-{run}@example.com",
        org_mail_from_email="alerts@example.org",
    )
    await _sql(
        "INSERT INTO email_suppressions (email, source) VALUES ($1,'link')",
        f"gone-{run}@example.com",
    )
    engine, db = await _db()
    try:
        assert await send.deliver(db, _msg(run, f"other-{run}@example.com")) == "held"
        assert await send.deliver(db, _msg(run, f"gone-{run}@example.com")) == "suppressed"
        assert await send.deliver(db, _msg(run, f"OK-{run}@example.com")) == "sent"
        assert await send.deliver(db, _msg(run, f"ok-{run}@example.com")) == "duplicate"
    finally:
        await db.close()
        await engine.dispose()
    assert len(resend.sent) == 1
    p = resend.sent[0]["payload"]
    assert p["from"] == "StateGov on behalf of Example University System <alerts@example.org>"
    assert p["to"] == [f"ok-{run}@example.com"] and p["reply_to"] == f"owner-{run}@example.com"
    assert p["text"] == "x" and p["html"] == "<p>x</p>"
    assert p["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"
    assert resend.sent[0]["idem"].startswith("orgmail-")
    row = (
        await _sql(
            "SELECT status, provider_id, sent_at FROM org_mail_sends WHERE dedupe_key = $1",
            f"test:{run}:ok-{run}@example.com",
        )
    )[0]
    assert row["status"] == "sent" and row["provider_id"] == "re_1" and row["sent_at"] is not None


@pytest.mark.asyncio
async def test_a_failed_send_retries_then_stops(monkeypatch):
    run = _run()
    _settings(
        monkeypatch,
        org_mail_mode="live",
        org_mail_kill=False,
        resend_api_key="re_fake",
        org_mail_only_to="",
    )
    calls = []

    async def failing(payload, idem):
        calls.append(idem)
        return False, None, "resend 500"

    monkeypatch.setattr(send, "resend_post", failing)
    engine, db = await _db()
    try:
        results = [await send.deliver(db, _msg(run, f"f-{run}@example.com")) for _ in range(4)]
    finally:
        await db.close()
        await engine.dispose()
    assert results == ["failed", "failed", "failed", "duplicate"]
    assert len(set(calls)) == 1  # the same idempotency key every time


@pytest.mark.asyncio
async def test_a_send_cut_off_mid_flight_is_retried_once_stale(monkeypatch, resend):
    run = _run()
    _settings(
        monkeypatch,
        org_mail_mode="live",
        org_mail_kill=False,
        resend_api_key="re_fake",
        org_mail_only_to="",
    )
    m = _msg(run, f"cut-{run}@example.com")
    engine, db = await _db()
    try:
        # The claim commits, then the process dies before the result is written.
        assert await send._claim(db, m) is not None
        await db.commit()
        assert await send.deliver(db, _msg(run, f"cut-{run}@example.com")) == "duplicate"
        await _sql(
            "UPDATE org_mail_sends SET updated_at = now() - interval '20 minutes' "
            "WHERE dedupe_key = $1",
            m.dedupe_key,
        )
        assert await send.deliver(db, _msg(run, f"cut-{run}@example.com")) == "sent"
    finally:
        await db.close()
        await engine.dispose()
    assert len(resend.sent) == 1


def test_rendered_amendment_email_has_text_part_and_unsubscribe():
    item = jobs.templates.AmendItem(
        id="2027R:HB1001|H1",
        bill_key="2027R:HB1001",
        bill_id="HB1001",
        des="H1",
        status="Filed",
        filed="2027-01-20",
        title="An act <b>concerning</b> campuses",
        pdf=jobs.amend_pdf("2027R:HB1001", "H1"),
        desk_url=jobs.desk_url("my-a", "2027R:HB1001", "H1"),
    )
    g = jobs.templates.AmendGroup("my-a", "Higher education", [item])
    r = jobs.templates.amendment_email(
        "now",
        [g],
        to="a@example.com",
        org_name="Example University System",
        day_label=None,
        change_url="https://app.stategov.io/#/amendment-alerts",
        change_note=None,
    )
    assert "Unsubscribe" in r.text and "/api/email/unsubscribe?token=" in r.text
    assert "&lt;b&gt;concerning" in r.html and "<b>concerning" not in r.html
    assert (
        "Open in StateGov: https://app.stategov.io/?go=/amendments&list=my-a&range=30&focus=amend%3A2027R%3AHB1001%3AH1"
        in r.text
    )
    assert "StateGov on behalf of Example University System" in r.html
    assert "—" not in r.text and "—" not in r.html


# ---------------------------------------------------------------------------
# Weekly reports
# ---------------------------------------------------------------------------


async def _report(seed: dict, run: str, *, day: int = 5, at: str = "16:00", on: bool = True) -> str:
    rid = f"rpt-{run}"
    doc = {
        "id": rid,
        "kind": "weekly",
        "scope": seed["list"],
        "statement": "This week on the Hill.",
        "send": {
            "on": on,
            "day": day,
            "at": at,
            "to": [f"leaders-{run}@example.com", "bad address"],
            "title": "Higher education",
        },
    }
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,'Report',$3::jsonb)",
        f"user:{seed['clerk']}",
        f"sg1-{rid}",
        json.dumps({"v": 1, "doc": doc}),
    )
    return rid


@pytest.mark.asyncio
async def test_weekly_report_on_its_day_after_its_time_once(dry):
    run = _run()
    seed = await _seed(run)
    await _report(seed, run)
    await _sql(
        "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
        "VALUES ($1,$2,$3,'H','Read the first time, rules suspended, referred to Education',1)",
        uuid.uuid4(),
        seed["bill"],
        date(2027, 1, 20),
    )
    fri_3pm = datetime(2027, 1, 22, 15, 0, tzinfo=CENTRAL).astimezone(UTC)
    fri_430 = datetime(2027, 1, 22, 16, 30, tzinfo=CENTRAL).astimezone(UTC)
    engine, db = await _db()
    try:
        await jobs.weekly_reports(db, fri_3pm)
        assert await _log(seed["clerk"]) == []
        await jobs.weekly_reports(db, fri_430)
        await jobs.weekly_reports(db, fri_430 + timedelta(hours=1))
    finally:
        await db.close()
        await engine.dispose()
    rows = await _log(seed["clerk"])
    assert [(r["kind"], r["to_email"], r["status"]) for r in rows] == [
        ("weekly_report", f"leaders-{run}@example.com", "dry_run")
    ]
    assert rows[0]["subject"] == "Weekly report on Higher education, week ending January 22"


@pytest.mark.asyncio
async def test_weekly_report_content_reads_the_record():
    run = _run()
    seed = await _seed(run)
    await _sql(
        "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
        "VALUES ($1,$2,$3,'H','Do pass',2)",
        uuid.uuid4(),
        seed["bill"],
        date(2027, 1, 21),
    )
    engine, db = await _db()
    try:
        keys, name = await jobs.report_bills(db, f"user:{seed['clerk']}", seed["list"])
        moved, quiet = await jobs.week_of(
            db, keys, date(2027, 1, 16), date(2027, 1, 22), seed["list"]
        )
    finally:
        await db.close()
        await engine.dispose()
    assert name == "Higher education" and keys == [seed["key"]]
    assert [b.bill_id for b in moved] == [seed["measure"]] and quiet == 0
    assert moved[0].moves == [("2027-01-21", "Do pass")]
    assert moved[0].url.endswith(f"?go=/bill/{seed['key']}") and "#" not in moved[0].url


async def _org_report(seed: dict, run: str) -> tuple[str, str]:
    """An organization weekly report on an organization list, saved by the seed's owner."""
    tk, lid, rid = f"org:{seed['org']}", f"my-org-{run}", f"rpt-org-{run}"
    lst = {"id": lid, "name": "Health care", "bills": [seed["key"]]}
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        tk,
        lid,
        "Health care",
        json.dumps({"v": 1, "list": lst}),
    )
    doc = {
        "id": rid,
        "kind": "weekly",
        "scope": lid,
        "statement": "This week for the campuses.",
        "send": {"on": True, "day": 5, "at": "16:00", "to": [f"Chancellor-{run}@example.com"]},
    }
    await _sql(
        "INSERT INTO org_saved_reports (tenant_key, report_id, title, kind, doc, created_by, updated_by) "
        "VALUES ($1,$2,'Health care weekly','weekly',$3::jsonb,$4,$4)",
        tk,
        rid,
        json.dumps(doc),
        seed["clerk"],
    )
    await _sql(
        "INSERT INTO org_branding (tenant_key, doc) VALUES ($1,$2::jsonb)",
        tk,
        json.dumps({"name": "Example State System"}),
    )
    return tk, rid


@pytest.mark.asyncio
async def test_an_organization_weekly_report_sends_from_the_organization_workspace(
    dry, monkeypatch
):
    run = _run()
    seed = await _seed(run)
    tk, rid = await _org_report(seed, run)
    # the owner's personal copy of the same report, left behind by the move into the organization
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,'Report',$3::jsonb)",
        f"user:{seed['clerk']}",
        f"sg1-{rid}",
        json.dumps(
            {
                "v": 1,
                "doc": {
                    "id": rid,
                    "kind": "weekly",
                    "send": {"on": True, "day": 5, "to": [f"chancellor-{run}@example.com"]},
                },
            }
        ),
    )

    async def members(_org_id):
        return [], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    sent: list[send.Message] = []
    real = jobs.deliver

    async def capture(db, msg):
        sent.append(msg)
        return await real(db, msg)

    monkeypatch.setattr(jobs, "deliver", capture)
    fri_430 = datetime(2027, 1, 22, 16, 30, tzinfo=CENTRAL).astimezone(UTC)
    engine, db = await _db()
    try:
        await jobs.weekly_reports(db, fri_430)
        await jobs.weekly_reports(db, fri_430 + timedelta(hours=1))
    finally:
        await db.close()
        await engine.dispose()
    rows = await _sql(
        "SELECT kind, to_email, status, subject FROM org_mail_sends WHERE owner_key = $1", tk
    )
    assert [(r["kind"], r["to_email"], r["status"]) for r in rows] == [
        ("weekly_report", f"chancellor-{run}@example.com", "dry_run")
    ]
    assert rows[0]["subject"] == "Weekly report on your watch lists, week ending January 22"
    # Replies go to whoever saved the report; the footer names the organization's branding.
    mine = [m for m in sent if m.owner_key == tk]
    assert mine[0].reply_to == seed["owner"] and mine[0].items == [rid]
    assert "Example State System added you" in mine[0].text
    # Delivery, and only delivery, carries the recipient's signed unsubscribe link.
    assert "/api/email/unsubscribe?token=" in mine[0].text
    assert await _log(seed["clerk"]) == []


@pytest.mark.asyncio
async def test_an_organization_weekly_report_skips_a_walled_off_recipient(dry, monkeypatch):
    run = _run()
    seed = await _seed(run)
    tk, _rid = await _org_report(seed, run)
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1,$2)",
        seed["org"],
        f"chancellor-{run}@example.com",
    )

    async def members(_org_id):
        return [], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    fri_430 = datetime(2027, 1, 22, 16, 30, tzinfo=CENTRAL).astimezone(UTC)
    engine, db = await _db()
    try:
        out = await jobs.weekly_reports(db, fri_430)
    finally:
        await db.close()
        await engine.dispose()
    assert out.get("weekly_report:walled", 0) >= 1
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE owner_key = $1", tk) == []


@pytest.mark.asyncio
async def test_a_restriction_by_user_id_also_walls_off_their_addresses(dry, monkeypatch):
    # Restricted only by Clerk user id; the same person is a report recipient
    # by their users address and an added list person by their Clerk address.
    run = _run()
    seed = await _seed(run)
    tk, _rid = await _org_report(seed, run)
    walled_id = f"walled_{run}"
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
        uuid.uuid4(),
        walled_id,
        f"Chancellor-{run}@example.com",
    )
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1,$2)",
        seed["org"],
        walled_id,
    )
    await _sql(
        "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1,$2,'now',$3::jsonb)",
        tk,
        f"my-org-{run}",
        json.dumps([{"id": "p1", "name": "Clerk Address", "email": f"clerk-{run}@example.com"}]),
    )

    async def members(_org_id):
        return [{"user_id": walled_id, "name": "Walled", "email": f"clerk-{run}@example.com"}], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    fri_430 = datetime(2027, 1, 22, 16, 30, tzinfo=CENTRAL).astimezone(UTC)
    engine, db = await _db()
    try:
        o = await jobs.sources.owner(db, tk)
        wl = next(w for w in await jobs.sources.watch_lists(db) if w.owner_key == tk)
        assert jobs.sources.people_of(wl, o) == []
        out = await jobs.weekly_reports(db, fri_430)
    finally:
        await db.close()
        await engine.dispose()
    assert out.get("weekly_report:walled", 0) >= 1
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE owner_key = $1", tk) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("stored", [False, True])
@pytest.mark.parametrize("complete", [False, True])
async def test_an_incomplete_roster_holds_mail_by_address_for_an_unknown_walled_id(
    dry, monkeypatch, caplog, complete, stored
):
    # Restricted by Clerk user id alone and Clerk's roster could not be read in
    # full: their current address is unknown, so mail addressed only by email
    # (an added list person, a report recipient) is held. A stored users
    # address may be an old one, so it does not lift the hold.
    run = _run()
    seed = await _seed(run)
    tk, _rid = await _org_report(seed, run)
    if stored:
        await _sql(
            "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
            uuid.uuid4(),
            f"unknown_{run}",
            f"old-{run}@example.com",
        )
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1,$2)",
        seed["org"],
        f"unknown_{run}",
    )
    await _sql(
        "INSERT INTO org_alert_routing (tenant_key, list_id, default_level, added) VALUES ($1,$2,'now',$3::jsonb)",
        tk,
        f"my-org-{run}",
        json.dumps([{"id": "p1", "name": "Added", "email": f"added-{run}@example.com"}]),
    )

    async def members(_org_id):
        return [], complete

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    # The suite's Alembic run (logging.config.fileConfig) disables loggers
    # that already exist.
    monkeypatch.setattr(jobs.logger, "disabled", False)
    fri_430 = datetime(2027, 1, 22, 16, 30, tzinfo=CENTRAL).astimezone(UTC)
    engine, db = await _db()
    try:
        o = await jobs.sources.owner(db, tk)
        wl = next(w for w in await jobs.sources.watch_lists(db) if w.owner_key == tk)
        added = [p.email for p in jobs.sources.people_of(wl, o)]
        out = await jobs.weekly_reports(db, fri_430)
    finally:
        await db.close()
        await engine.dispose()
    sent = await _sql("SELECT to_email FROM org_mail_sends WHERE owner_key = $1", tk)
    if complete:
        assert added == [f"added-{run}@example.com"]
        assert [r["to_email"] for r in sent] == [f"chancellor-{run}@example.com"]
    else:
        assert added == []
        # The pass counts every workspace in the shared database; the warning
        # names this one.
        assert out.get("weekly_report:held_roster", 0) >= 1
        assert sent == []
        held = [
            r
            for r in caplog.records
            if "weekly report" in r.getMessage() and seed["org"] in r.getMessage()
        ]
        assert [r.levelname for r in held] == ["WARNING"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("served", "total", "pages_max", "complete"),
    [
        (1050, 1050, 100, True),
        (1050, None, 100, True),
        (300, 400, 100, False),
        (300, 300, 2, False),
    ],
)
async def test_the_clerk_roster_reads_every_page_or_says_it_is_short(
    monkeypatch, served, total, pages_max, complete
):
    # Past 1,000 members the roster keeps paging. It reads as complete only
    # when every member Clerk counts was read; a short read or the page cap
    # with members left reads as incomplete, which holds address-only mail.
    import types

    import httpx

    from legtrack_platform import org_roles

    def handle(request):
        offset = int(request.url.params["offset"])
        limit = int(request.url.params["limit"])
        rows = [
            {
                "role": "org:member",
                "public_user_data": {"user_id": f"u{i}", "identifier": f"u{i}@example.com"},
            }
            for i in range(offset, min(offset + limit, served))
        ]
        body = {"data": rows} if total is None else {"data": rows, "total_count": total}
        return httpx.Response(200, json=body)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        org_roles.httpx,
        "AsyncClient",
        lambda **kwargs: client(transport=httpx.MockTransport(handle), **kwargs),
    )
    monkeypatch.setattr(
        org_roles,
        "get_settings",
        lambda: types.SimpleNamespace(
            clerk_secret_key="unit-test", clerk_api_url="https://clerk.test"
        ),
    )
    monkeypatch.setattr(org_roles, "MEMBER_PAGES_MAX", pages_max)
    members, ok = await org_roles.clerk_org_members("org_test")
    assert ok is complete
    assert len(members) == min(served, pages_max * 100)


@pytest.mark.asyncio
async def test_report_preview_reads_the_organization_report(as_caller, dry, monkeypatch):
    run = _run()
    seed = await _seed(run)
    _tk, rid = await _org_report(seed, run)

    async def members(_org_id):
        return [], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    c = as_caller(f"user_member_{run}", org_id=seed["org"], org_role="org:member")
    res = c.get(f"/api/me/org-mail/reports/{rid}/preview")
    assert res.status_code == 200
    assert res.json()["subject"].startswith("Weekly report on your watch lists")
    assert (
        as_caller(seed["clerk"]).get(f"/api/me/org-mail/reports/{rid}/preview").status_code == 404
    )


@pytest.mark.asyncio
async def test_report_preview_mints_no_unsubscribe_link_for_the_recipient(as_caller, dry):
    """The reader of a preview is not the recipient, and send.to is whatever the
    reader saved. The preview must carry no signed link for that address."""
    import re

    from legtrack_platform.email_links import PURPOSE_UNSUBSCRIBE, verify_email_token
    from legtrack_platform.org_mail import templates

    run = _run()
    seed = await _seed(run)
    victim = f"someone-else-{run}@example.com"
    rid = f"rpt-mine-{run}"
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,'Report',$3::jsonb)",
        f"user:{seed['clerk']}",
        f"sg1-{rid}",
        json.dumps({"v": 1, "doc": {"id": rid, "kind": "weekly", "send": {"to": [victim]}}}),
    )
    res = as_caller(seed["clerk"]).get(f"/api/me/org-mail/reports/{rid}/preview")
    assert res.status_code == 200
    body = res.json()["html"] + res.json()["text"]
    assert "/api/email/unsubscribe?token=" not in body
    assert templates.PREVIEW_UNSUBSCRIBE in res.json()["text"]
    for token in re.findall(r"token=([A-Za-z0-9_.\-]+)", body):
        assert verify_email_token(token, PURPOSE_UNSUBSCRIBE) is None


# ---------------------------------------------------------------------------
# Expert feedback and the log
# ---------------------------------------------------------------------------


@pytest.fixture
def as_caller(endpoint_client):
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    async def _no_name(_sub):
        return None

    reviews.reset_rate_limits()
    orig = reviews._clerk_name
    reviews._clerk_name = _no_name

    def set_caller(sub: str, **extra):
        who.clear()
        who["sub"] = sub
        who.update(extra)
        return endpoint_client

    yield set_caller
    reviews._clerk_name = orig
    app.dependency_overrides.pop(get_clerk_claims, None)


@pytest.mark.asyncio
async def test_feedback_request_and_nudge_go_through_org_mail(as_caller, dry):
    run = _run()
    seed = await _seed(run)
    c = as_caller(seed["clerk"])
    r = c.post(
        "/api/reviews",
        json={
            "bill_id": seed["measure"],
            "session_code": seed["code"],
            "purpose": "feedback",
            "recipients": [{"email": f"expert-{run}@example.com", "name": "Pat Expert"}],
            "question": "How does this affect us? Please answer by Friday, Jan 29.",
            "sender_name": "Lee Liaison",
            "due_text": "Friday, Jan 29",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["mail"]["mode"] == "dry_run" and list(body["mail"]["status"].values()) == [
        "dry_run"
    ]
    assert body["email_sent"] is False
    rid = body["recipients"][0]["id"]
    n1 = c.post(
        f"/api/me/reviews/{body['id']}/recipients/{rid}/nudge", json={"due_text": "Friday, Jan 29"}
    )
    n2 = c.post(f"/api/me/reviews/{body['id']}/recipients/{rid}/nudge", json={})
    assert n1.json()["status"] == "dry_run" and n2.json()["status"] == "duplicate"
    other = as_caller(f"user_someone_{run}")
    assert (
        other.post(f"/api/me/reviews/{body['id']}/recipients/{rid}/nudge", json={}).status_code
        == 404
    )
    rows = await _log(seed["clerk"])
    assert [(r["kind"], r["to_email"]) for r in rows] == [
        ("feedback_request", f"expert-{run}@example.com"),
        ("feedback_nudge", f"expert-{run}@example.com"),
    ]
    assert rows[1]["subject"] == f"Reminder: how does {seed['measure']} affect us?"


@pytest.mark.asyncio
async def test_send_log_owner_and_org_admin(as_caller, dry):
    run = _run()
    seed = await _seed(run)
    now = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)
    engine, db = await _db()
    try:
        await jobs.amendment_alerts(db, now, _college(seed, now - timedelta(hours=1)))
    finally:
        await db.close()
        await engine.dispose()
    mine = as_caller(seed["clerk"]).get("/api/me/org-mail/log").json()
    assert mine["scope"] == "you" and [x["kind"] for x in mine["rows"]] == ["amend_now"]
    admin = (
        as_caller(f"user_admin_{run}", org_id=seed["org"], org_role="org:admin")
        .get("/api/me/org-mail/log")
        .json()
    )
    assert admin["scope"] == "org" and [x["to"] for x in admin["rows"]] == [seed["owner"]]
    member = (
        as_caller(f"user_member_{run}", org_id=seed["org"], org_role="org:member")
        .get("/api/me/org-mail/log")
        .json()
    )
    assert member["scope"] == "you" and member["rows"] == []
    st = as_caller(seed["clerk"]).get("/api/org-mail/status").json()
    assert st["mode"] == "dry_run"



@pytest.mark.asyncio
async def test_a_demoted_org_viewer_cannot_nudge(as_caller, dry, monkeypatch):
    run = _run()
    seed = await _seed(run)
    org = seed["org"]
    expert = f"expert-{run}@example.com"
    c = as_caller(seed["clerk"], org_id=org, org_role="org:member")
    r = c.post(
        "/api/reviews",
        json={
            "bill_id": seed["measure"],
            "session_code": seed["code"],
            "purpose": "feedback",
            "recipients": [{"email": expert, "name": "Pat Expert"}],
            "question": "How does this affect us?",
        },
    )
    assert r.status_code == 201, r.text
    body = r.json()
    url = f"/api/me/reviews/{body['id']}/recipients/{body['recipients'][0]['id']}/nudge"

    async def nudges():
        return await _sql(
            "SELECT 1 FROM org_mail_sends WHERE kind = 'feedback_nudge' AND to_email = $1", expert
        )

    r = as_caller(seed["clerk"], org_id=org, org_role="org:viewer").post(url, json={})
    assert r.status_code == 403, r.text
    assert r.json()["detail"]["code"] == "role" and r.json()["detail"]["needs"] == "editor"

    # The personal workspace reads the role in the organization that sent it.
    async def _viewer(org_id, user_id, **_kw):
        return "viewer" if (org_id, user_id) == (org, seed["clerk"]) else None

    monkeypatch.setattr(org_roles, "clerk_member_role", _viewer)
    assert as_caller(seed["clerk"]).post(url, json={}).status_code == 403
    assert await nudges() == []

    r = as_caller(seed["clerk"], org_id=org, org_role="org:member").post(url, json={})
    assert r.status_code == 200 and r.json()["status"] == "dry_run"
    assert len(await nudges()) == 1
