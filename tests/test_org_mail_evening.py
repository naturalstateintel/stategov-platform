"""Organization mail, the evening digest (evening_digest) and its API.

Every test runs in dry run. Nothing leaves the process.

Covers: once per reader per Central day at or after their hour; only readers
who turned it on; nothing sent when there is nothing to say; bills in priority
order; the keyword section; the merge of ingester events with the college
build's finds; the window carrying on from the last digest; organization
readers who left or are walled off; the weekly report's priority order; and
the preview endpoint (the setting itself is api/me.py's).
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta

import pytest

from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.org_mail import evening, jobs, send, templates
from tests.test_org_mail import _db, _run, _seed, _settings, _sql
from tests.test_org_mail_agenda import meeting, sub


# Local fixtures (the same as test_org_mail's): imported fixtures read as
# redefinitions to the linter.
@pytest.fixture
def dry(monkeypatch):
    return _settings(monkeypatch, org_mail_mode="dry_run", org_mail_kill=False)


@pytest.fixture
def as_caller(endpoint_client):
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str, **extra):
        who.clear()
        who["sub"] = sub
        who.update(extra)
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


# Wed Jan 20 2027, Central.
BEFORE = datetime(2027, 1, 20, 23, 50, tzinfo=UTC)  # 5:50 PM
EVE = datetime(2027, 1, 21, 0, 10, tzinfo=UTC)  # 6:10 PM
DAY = date(2027, 1, 20)


async def event(
    tk: str, sid: uuid.UUID, bill: uuid.UUID, kind: str, payload: dict, at: datetime
) -> None:
    await _sql(
        "INSERT INTO alert_events (tenant_key, subscription_item_id, bill_id, event_type, payload, created_at) "
        "VALUES ($1,$2,$3,$4,$5::jsonb,$6)",
        tk,
        sid,
        bill,
        kind,
        json.dumps(payload),
        at,
    )


def action(desc: str, aid: str | None = None) -> dict:
    return {
        "action_id": aid or str(uuid.uuid4()),
        "action_date": "2027-01-20",
        "action_description": desc,
        "chamber": "H",
    }


async def pref(tk: str, reader: str, *, enabled: bool = True, hour: int = 18) -> None:
    await _sql(
        "INSERT INTO org_digest_prefs (tenant_key, clerk_user_id, enabled, hour) VALUES ($1,$2,$3,$4) "
        "ON CONFLICT (tenant_key, clerk_user_id) DO UPDATE SET enabled = EXCLUDED.enabled, hour = EXCLUDED.hour",
        tk,
        reader,
        enabled,
        hour,
    )


async def personal(run: str, **kw) -> tuple[dict, str, uuid.UUID]:
    """A personal account with one list bill and the digest turned on. (seed, tenant key, subscription)."""
    seed = await _seed(run, **kw)
    tk = f"user:{seed['clerk']}"
    sid = await sub(tk, seed["list"], seed["bill"])
    await pref(tk, seed["clerk"])
    return seed, tk, sid


async def run_evening(now: datetime, college: dict | None = None) -> dict:
    engine, db = await _db()
    try:
        return await evening.evening_digest(db, now, college)
    finally:
        await db.close()
        await engine.dispose()


async def build(tk: str, reader: str, now: datetime, college: dict | None = None, **kw):
    engine, db = await _db()
    try:
        return await evening.build(db, tk, reader, now, college, **kw)
    finally:
        await db.close()
        await engine.dispose()


async def sends(tk: str):
    return await _sql(
        "SELECT kind, to_email, status, items, subject, dedupe_key, meta FROM org_mail_sends "
        "WHERE owner_key = $1 AND kind = 'evening_digest' ORDER BY created_at",
        tk,
    )


async def extra_bill(seed: dict, number: str, title: str) -> tuple[uuid.UUID, str]:
    """Another bill in the seed's session. (bill id, bill key)."""
    sess = (await _sql("SELECT session_id FROM bills WHERE id = $1", seed["bill"]))[0][0]
    bid = uuid.uuid4()
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,'In committee')",
        bid,
        sess,
        number,
        number[0],
        number[:2],
        int(number[2:]),
        title,
    )
    return bid, f"{seed['code']}:{number}"


# ---------------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_once_a_day_at_or_after_the_readers_hour(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await event(
        tk,
        sid,
        seed["bill"],
        "action_added",
        action("Placed on the calendar"),
        BEFORE - timedelta(hours=2),
    )
    await run_evening(BEFORE)
    assert await sends(tk) == []
    await run_evening(EVE)
    await run_evening(EVE + timedelta(minutes=10))
    rows = await sends(tk)
    assert len(rows) == 1
    r = rows[0]
    assert (r["to_email"], r["status"]) == (seed["owner"], "dry_run")
    assert r["dedupe_key"] == f"evening:{tk}:{seed['clerk']}:2027-01-20"
    assert r["items"] == [seed["key"]]
    assert r["subject"] == "Evening digest, Wed, Jan 20: 1 bill on your watch lists moved"
    meta = json.loads(r["meta"]) if isinstance(r["meta"], str) else r["meta"]
    # The first digest starts at Central midnight.
    assert meta["since"] == "2027-01-20T00:00:00-06:00"
    assert meta["until"] == EVE.isoformat()


@pytest.mark.asyncio
async def test_a_personal_digest_is_not_logged_under_the_users_organization(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await event(tk, sid, seed["bill"], "action_added", action("Do pass"), BEFORE)
    await run_evening(EVE)
    assert [
        r["org_id"]
        for r in await _sql("SELECT org_id FROM org_mail_sends WHERE owner_key = $1", tk)
    ] == [None]


@pytest.mark.asyncio
async def test_a_later_hour_waits(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await pref(tk, seed["clerk"], hour=21)
    await event(tk, sid, seed["bill"], "action_added", action("Placed on the calendar"), BEFORE)
    await run_evening(EVE)
    assert await sends(tk) == []
    await run_evening(EVE + timedelta(hours=3))
    assert len(await sends(tk)) == 1


@pytest.mark.asyncio
async def test_off_or_never_turned_on_gets_nothing(dry):
    off, never = _run(), _run()
    s1, tk1, sid1 = await personal(off)
    await pref(tk1, s1["clerk"], enabled=False)
    s2 = await _seed(never)
    tk2 = f"user:{s2['clerk']}"
    sid2 = await sub(tk2, s2["list"], s2["bill"])
    for s, tk, sid in ((s1, tk1, sid1), (s2, tk2, sid2)):
        await event(tk, sid, s["bill"], "action_added", action("Placed on the calendar"), BEFORE)
    await run_evening(EVE)
    assert await sends(tk1) == []
    assert await sends(tk2) == []


@pytest.mark.asyncio
async def test_nothing_to_say_sends_nothing_and_a_later_update_still_goes(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await run_evening(EVE)
    assert await sends(tk) == []
    await event(
        tk,
        sid,
        seed["bill"],
        "action_added",
        action("Placed on the calendar"),
        EVE + timedelta(minutes=5),
    )
    await run_evening(EVE + timedelta(minutes=20))
    assert len(await sends(tk)) == 1


@pytest.mark.asyncio
async def test_the_window_carries_on_from_the_last_digest(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await event(tk, sid, seed["bill"], "action_added", action("Read the first time"), BEFORE)
    await run_evening(EVE)
    # After the first digest: in the next one, not lost between 6 PM and midnight.
    late = EVE + timedelta(hours=3)
    await event(tk, sid, seed["bill"], "action_added", action("Late evening action"), late)
    d = await build(tk, seed["clerk"], EVE + timedelta(days=1))
    assert d.since == EVE
    assert [x.text for x in d.bills[0].lines] == ["Jan 20: Late evening action"]
    await run_evening(EVE + timedelta(days=1))
    rows = await sends(tk)
    assert [r["dedupe_key"][-10:] for r in rows] == ["2027-01-20", "2027-01-21"]


@pytest.mark.asyncio
async def test_a_failed_first_attempt_retries_the_whole_window(monkeypatch):
    run = _run()
    seed, tk, sid = await personal(run)
    await event(
        tk, sid, seed["bill"], "action_added", action("Morning action"), BEFORE - timedelta(hours=8)
    )
    _settings(
        monkeypatch,
        org_mail_mode="live",
        org_mail_kill=False,
        resend_api_key="re_fake",
        org_mail_only_to="",
        org_mail_new_kinds_only_to="*",
    )
    calls: list[dict] = []

    async def flaky(payload, _idem):
        calls.append(payload)
        if len(calls) == 1:
            return False, None, "HTTP 500"
        return True, "re_ok", None

    monkeypatch.setattr(send, "resend_post", flaky)
    await run_evening(EVE)
    retry_at = EVE + timedelta(minutes=10)
    await run_evening(retry_at)
    rows = await sends(tk)
    assert [r["status"] for r in rows] == ["sent"]
    assert len(calls) == 2 and "Morning action" in calls[1]["text"]
    meta = json.loads(rows[0]["meta"]) if isinstance(rows[0]["meta"], str) else rows[0]["meta"]
    assert meta["since"] == "2027-01-20T00:00:00-06:00"
    assert meta["until"] == retry_at.isoformat()


@pytest.mark.asyncio
async def test_after_a_gap_the_window_starts_no_earlier_than_yesterday(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await event(tk, sid, seed["bill"], "action_added", action("First"), BEFORE)
    await run_evening(EVE)
    # Five days without a digest: the next one starts at yesterday's Central midnight.
    later = EVE + timedelta(days=5)
    d = await build(tk, seed["clerk"], later)
    assert d.since == evening.midnight(later) - timedelta(days=1)


@pytest.mark.asyncio
async def test_a_list_set_to_off_is_left_out(dry):
    run = _run()
    seed, tk, sid = await personal(
        run,
        route={"def": "digest", "people": {"me": "off"}, "added": []},
    )
    await event(tk, sid, seed["bill"], "action_added", action("Placed on the calendar"), BEFORE)
    await run_evening(EVE)
    assert await sends(tk) == []


@pytest.mark.asyncio
async def test_reader_level_and_the_list_alert_setting_apply(dry):
    vote = {"vote_id": str(uuid.uuid4()), "chamber": "H", "yeas": 70, "nays": 25}

    def college_of(s: dict) -> dict:
        return {
            "amendments": [[s["key"], "H1", "2027-01-20", "filed"]],
            "found": {f"{s['key']}|H1": (BEFORE - timedelta(hours=1)).isoformat()},
        }

    # Stages: floor votes only. The action and the amendment are left out.
    s1, tk1, sid1 = await personal(_run(), stages=["floor_vote"])
    await event(tk1, sid1, s1["bill"], "action_added", action("Do pass"), BEFORE)
    await event(tk1, sid1, s1["bill"], "vote_recorded", vote, BEFORE)
    d = await build(tk1, s1["clerk"], EVE, college_of(s1))
    assert [x.text for x in d.bills[0].lines] == ["House vote, 70 yeas, 25 nays"]
    # The reader set the list to app only: no email lines at all.
    s2, tk2, sid2 = await personal(
        _run(), route={"def": "digest", "people": {"me": "app"}, "added": []}
    )
    await event(tk2, sid2, s2["bill"], "action_added", action("Do pass"), BEFORE)
    assert (await build(tk2, s2["clerk"], EVE, college_of(s2))).empty
    # The list's mode is off, or its campus names miss the bill's title.
    s3, tk3, sid3 = await personal(_run())
    s4, tk4, sid4 = await personal(_run())
    await _sql(
        "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode) VALUES ($1,$2,'off')",
        tk3,
        s3["list"],
    )
    await _sql(
        "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode, campuses) "
        "VALUES ($1,$2,'all',$3)",
        tk4,
        s4["list"],
        ["Example Tech"],
    )
    for s, tk, sid in ((s3, tk3, sid3), (s4, tk4, sid4)):
        await event(tk, sid, s["bill"], "action_added", action("Do pass"), BEFORE)
        assert (await build(tk, s["clerk"], EVE, college_of(s))).empty
    await run_evening(EVE)
    for tk in (tk1, tk2, tk3, tk4):
        assert len(await sends(tk)) == (1 if tk == tk1 else 0)


# ---------------------------------------------------------------------------
# What is in it
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_events_and_college_finds_are_one_line_each(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    key = seed["key"]
    same = str(uuid.uuid4())  # one action seen twice
    await event(
        tk, sid, seed["bill"], "action_added", action("Do pass", same), BEFORE - timedelta(hours=3)
    )
    await event(
        tk, sid, seed["bill"], "action_added", action("Do pass", same), BEFORE - timedelta(hours=2)
    )
    await event(
        tk,
        sid,
        seed["bill"],
        "amendment_filed",
        {"amendment_number": "1", "chamber": "H", "filed_date": "2027-01-20"},
        BEFORE - timedelta(hours=2),
    )
    await event(
        tk,
        sid,
        seed["bill"],
        "vote_recorded",
        {
            "vote_id": str(uuid.uuid4()),
            "chamber": "H",
            "yeas": 70,
            "nays": 25,
            "result": "passed",
            "source_url": "https://www.arkleg.state.ar.us/vote",
        },
        BEFORE - timedelta(hours=1),
    )
    cid, mid = await meeting(seed, datetime(2027, 1, 21, 15, 0, tzinfo=UTC))
    await _sql(
        "INSERT INTO alert_events (tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at) "
        "VALUES ($1,$2,$3,$4,'agenda_changed',$5::jsonb,$6)",
        tk,
        sid,
        seed["bill"],
        cid,
        json.dumps(
            {
                "change": "added",
                "meeting_id": str(mid),
                "committee_name": "House Education",
                "meeting_date": "2027-01-21T15:00:00+00:00",
                "position_on_agenda": 2,
            }
        ),
        BEFORE - timedelta(hours=1),
    )
    found = (BEFORE - timedelta(hours=1)).isoformat()
    college = {
        "amendments": [
            [key, "H1", "2027-01-20", "filed"],
            [key, "H2", "2027-01-20", "adopted"],
            [key, "H3", "2027-01-19", "filed"],
        ],
        "found": {f"{key}|H1": found, f"{key}|H2": found, f"{key}|H3": "2027-01-19T15:00:00Z"},
    }
    d = await build(tk, seed["clerk"], EVE, college)
    assert [b.bill_key for b in d.bills] == [key]
    assert [x.text for x in d.bills[0].lines] == [
        "House vote, 70 yeas, 25 nays, passed",
        "On the agenda: House Education, Thu, Jan 21, 9:00 AM, Room 151",
        "House amendment 1, filed",
        "House amendment 2, adopted",
        "Jan 20: Do pass",
    ]
    assert d.bills[0].lists == ["Higher education"]
    r = d.render()
    assert "YOUR WATCH LISTS" in r.text
    assert "Amendment PDF: https://www.arkleg.state.ar.us/" in r.text
    assert "Change the digest time or turn it off: https://app.stategov.io/?go=/settings" in r.text
    assert "/api/email/unsubscribe?token=" in r.text
    for s in (r.text, r.html, r.subject):
        assert chr(0x2014) not in s and chr(0x2013) not in s


@pytest.mark.asyncio
async def test_one_line_per_amendment_with_its_latest_status(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    key = seed["key"]
    for i, (num, status) in enumerate((("1", None), ("2", "filed"), ("2", "adopted"), ("3", None))):
        payload = {"amendment_number": num, "chamber": "H"}
        if status:
            payload["amendment_status"] = status
        await event(
            tk, sid, seed["bill"], "amendment_filed", payload, BEFORE - timedelta(hours=4 - i)
        )
    found = (BEFORE - timedelta(hours=1)).isoformat()
    college = {
        # The build knows H1 was withdrawn; it has no status word for H3.
        "amendments": [[key, "H1", "2027-01-20", "withdrawn"], [key, "H3", "2027-01-20", ""]],
        "found": {f"{key}|H1": found, f"{key}|H3": found},
    }
    d = await build(tk, seed["clerk"], EVE, college)
    assert sorted(x.text for x in d.bills[0].lines) == [
        "House amendment 1, withdrawn",
        "House amendment 2, adopted",
        "House amendment 3, filed",
    ]


@pytest.mark.asyncio
async def test_a_same_day_status_change_updates_a_listed_amendment_only(dry):
    # H1 was filed and adopted the same day; a committee recommended H2 the
    # day it was filed. H5 changed status but is not otherwise in the digest,
    # so it gets no line of its own.
    run = _run()
    seed, tk, sid = await personal(run)
    for num in ("1", "2"):
        await event(
            tk,
            sid,
            seed["bill"],
            "amendment_filed",
            {"amendment_number": num, "chamber": "H"},
            BEFORE - timedelta(hours=3),
        )
    for num, new_status in (("1", "adopted"), ("2", "recommended"), ("5", "adopted")):
        await event(
            tk,
            sid,
            seed["bill"],
            "amendment_status_changed",
            {
                "amendment_number": num,
                "chamber": "H",
                "old_status": "filed",
                "new_status": new_status,
            },
            BEFORE - timedelta(hours=1),
        )
    d = await build(tk, seed["clerk"], EVE, None)
    assert sorted(x.text for x in d.bills[0].lines) == [
        "House amendment 1, adopted",
        "House amendment 2, recommended by committee",
    ]


@pytest.mark.asyncio
async def test_many_updates_are_capped_with_a_count(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    for i in range(11):
        await event(
            tk,
            sid,
            seed["bill"],
            "action_added",
            action(f"Step {i}"),
            BEFORE - timedelta(minutes=60 - i),
        )
    d = await build(tk, seed["clerk"], EVE)
    texts = [x.text for x in d.bills[0].lines]
    assert len(texts) == evening.MAX_LINES + 1
    assert texts[0] == "Jan 20: Step 10"  # newest first
    assert texts[-1] == "3 more updates"


@pytest.mark.asyncio
async def test_bills_in_priority_order_and_keyword_matches(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    n = int(seed["measure"][2:])
    b_top, k_top = await extra_bill(seed, f"SB{n}", "An act concerning tuition")
    b_watch, k_watch = await extra_bill(seed, f"HB{n + 1}", "An act concerning dormitories")
    b_hit, _k_hit = await extra_bill(seed, f"SB{n + 1}", "An act concerning student loans")
    await _sql(
        "UPDATE tenant_watch_groups SET app_state = jsonb_set(app_state, '{list,bills}', $2::jsonb) WHERE tenant_key = $1",
        tk,
        json.dumps([seed["key"], k_top, k_watch]),
    )
    for ref, p in ((k_top, "top"), (k_watch, "watch")):
        await _sql(
            "INSERT INTO org_bill_records (tenant_key, bill_ref, priority) VALUES ($1,$2,$3)",
            tk,
            f"bill:{ref}",
            p,
        )
    for b in (b_top, b_watch):
        s2 = await sub(tk, seed["list"], b)
        await event(tk, s2, b, "action_added", action("Do pass"), BEFORE)
    await event(tk, sid, seed["bill"], "action_added", action("Do pass"), BEFORE)
    topic = uuid.uuid4()
    await _sql(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, jurisdiction, topic_terms) "
        "VALUES ($1,$2,$3,'topic','AR',$4::jsonb)",
        topic,
        tk,
        seed["list"],
        json.dumps(["student loans", "tuition"]),
    )
    await event(
        tk,
        topic,
        b_hit,
        "topic_match",
        {"matched_terms": ["student loans"], "watchlist_id": seed["list"]},
        BEFORE,
    )
    d = await build(tk, seed["clerk"], EVE)
    assert [(b.bill_id, b.priority) for b in d.bills] == [
        (f"SB{n}", "top"),
        (f"HB{n + 1}", "watch"),
        (seed["measure"], None),
    ]
    assert [(m.bill_id, m.terms, m.lists) for m in d.matches] == [
        (f"SB{n + 1}", ["student loans"], ["Higher education"])
    ]
    r = d.render()
    assert r.subject == (
        "Evening digest, Wed, Jan 20: 3 bills on your watch lists moved, 1 new filing matches your keywords"
    )
    order = [
        r.text.index(h)
        for h in (
            "TOP PRIORITY",
            "\nWATCH\n",
            "NO PRIORITY SET",
            "NEW FILINGS THAT MATCH YOUR KEYWORDS",
        )
    ]
    assert order == sorted(order)
    assert "Matched student loans for Higher education" in r.text
    assert "HIGH PRIORITY" not in r.text


@pytest.mark.asyncio
async def test_organization_readers_who_left_or_are_walled_off_get_nothing(dry, monkeypatch):
    run = _run()
    seed = await _seed(run)
    tk, lid = f"org:{seed['org']}", f"my-org-{run}"
    await _sql(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state) VALUES ($1,$2,$3,$4::jsonb)",
        tk,
        lid,
        "Health care",
        json.dumps({"v": 1, "list": {"id": lid, "name": "Health care", "bills": [seed["key"]]}}),
    )
    await _sql(
        "INSERT INTO org_alert_levels (tenant_key, list_id, person_key, level) VALUES ($1,$2,$3,'off')",
        tk,
        lid,
        f"u:quiet_{run}",
    )
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1,$2)",
        seed["org"],
        f"walled_{run}",
    )
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1,$2)",
        seed["org"],
        f"byemail-{run}@example.com",
    )

    async def members(org_id):
        if org_id != seed["org"]:
            return [], True
        return [
            {"user_id": f"reader_{run}", "name": "Reader", "email": f"Reader-{run}@example.com"},
            {"user_id": f"quiet_{run}", "name": "Quiet", "email": f"quiet-{run}@example.com"},
            {"user_id": f"walled_{run}", "name": "Walled", "email": f"walled-{run}@example.com"},
            {"user_id": f"other_{run}", "name": "Other", "email": f"byemail-{run}@example.com"},
        ], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    sid = await sub(tk, lid, seed["bill"])
    await event(tk, sid, seed["bill"], "action_added", action("Do pass"), BEFORE)
    for who in ("reader", "quiet", "walled", "other", "gone"):
        await pref(tk, f"{who}_{run}")
    await run_evening(EVE)
    rows = await sends(tk)
    assert [(r["to_email"], r["dedupe_key"]) for r in rows] == [
        (f"reader-{run}@example.com", f"evening:{tk}:reader_{run}:2027-01-20")
    ]


@pytest.mark.asyncio
async def test_a_personal_row_reads_only_its_own_account(dry):
    run = _run()
    seed, tk, sid = await personal(run)
    await pref(tk, f"someone_else_{run}")
    await event(tk, sid, seed["bill"], "action_added", action("Do pass"), BEFORE)
    await run_evening(EVE)
    assert [r["to_email"] for r in await sends(tk)] == [seed["owner"]]


# ---------------------------------------------------------------------------
# The weekly report reads priority too
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_weekly_report_orders_by_priority():
    run = _run()
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    n = int(seed["measure"][2:])
    b_high, k_high = await extra_bill(seed, f"SB{n}", "An act concerning tuition")
    b_none, k_none = await extra_bill(seed, f"HB{n + 2}", "An act concerning parking")
    b_top, k_top = await extra_bill(seed, f"SB{n + 3}", "An act concerning dormitories")
    for ref, p in ((k_high, "high"), (k_top, "top")):
        await _sql(
            "INSERT INTO org_bill_records (tenant_key, bill_ref, priority) VALUES ($1,$2,$3)",
            tk,
            f"bill:{ref}",
            p,
        )
    for b in (seed["bill"], b_high, b_none, b_top):
        await _sql(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES ($1,$2,$3,'H','Do pass',2)",
            uuid.uuid4(),
            b,
            date(2027, 1, 21),
        )
    keys = [k_none, seed["key"], k_high, k_top]
    engine, db = await _db()
    try:
        args = (db, keys, date(2027, 1, 16), date(2027, 1, 22), seed["list"])
        moved, quiet = await jobs.week_of(*args, owner_key=tk)
        plain, _quiet = await jobs.week_of(*args)
    finally:
        await db.close()
        await engine.dispose()
    assert [(b.bill_id, b.priority) for b in moved] == [
        (f"SB{n + 3}", "top"),
        (f"SB{n}", "high"),
        (seed["measure"], None),
        (f"HB{n + 2}", None),
    ] and quiet == 0
    assert all(b.priority is None for b in plain)
    r = templates.weekly_report_email(
        to="a@example.com",
        org_name="Example University System",
        report_name="Higher education",
        week_label="January 22",
        statement=None,
        moved=moved,
        quiet=quiet,
        report_url="https://app.stategov.io/#/reports/r1",
        owner_email=None,
    )
    assert r.text.index("Priority: Top") < r.text.index("Priority: High")


@pytest.mark.asyncio
async def test_priorities_before_the_migration_fall_back_to_unset():
    # The mail service restarted on new code before the web service migrated.
    run = _run()
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    engine, db = await _db()
    await _sql("ALTER TABLE org_bill_records RENAME COLUMN priority TO priority_pending")
    try:
        assert await jobs.priorities(db, tk) == {}
        # The pass's transaction is still usable.
        assert (await db.execute(jobs.text("SELECT 1"))).scalar() == 1
    finally:
        await db.close()
        await engine.dispose()
        await _sql("ALTER TABLE org_bill_records RENAME COLUMN priority_pending TO priority")


# ---------------------------------------------------------------------------
# The setting and the preview
# ---------------------------------------------------------------------------


@pytest.fixture
def no_college(monkeypatch):
    async def none():
        return None

    monkeypatch.setattr(evening, "college_cached", none)


@pytest.mark.asyncio
@pytest.mark.parametrize("caption", [None, "Funds water system repairs in Benton County."])
async def test_preview_shows_the_digest_without_a_signed_link(as_caller, dry, no_college, caption):
    from legtrack_platform.email_links import PURPOSE_UNSUBSCRIBE, verify_email_token

    run = _run()
    seed, tk, sid = await personal(run)
    title = "An act concerning public utilities"
    await _sql("UPDATE bills SET title=$1, plain_caption=$2 WHERE id=$3", title, caption, seed["bill"])
    now = datetime.now(UTC)
    await event(tk, sid, seed["bill"], "action_added", action("Do pass"), now - timedelta(hours=30))
    c = as_caller(seed["clerk"])
    res = c.get("/api/me/digest/preview?days=2")
    assert res.status_code == 200
    body = res.json()
    assert (body["empty"], body["bills"], body["matches"], body["to"]) == (
        False,
        1,
        0,
        seed["owner"],
    )
    assert body["subject"].startswith("Evening digest, ")
    assert "Do pass" in body["text"]
    for part in ("html", "text"):
        assert (caption or title) in body[part]
        if caption:
            assert title not in body[part]
    both = body["html"] + body["text"]
    assert "/api/email/unsubscribe?token=" not in both
    assert templates.PREVIEW_UNSUBSCRIBE in body["text"]
    for token in re.findall(r"token=([A-Za-z0-9_.\-]+)", both):
        assert verify_email_token(token, PURPOSE_UNSUBSCRIBE) is None
    # Without days: since the last digest, or Central midnight, so yesterday's update is out.
    assert c.get("/api/me/digest/preview").json()["bills"] == 0
    assert c.get("/api/me/digest/preview?days=8").status_code == 422
    # Nothing was sent or logged.
    assert await sends(tk) == []


@pytest.mark.asyncio
async def test_preview_for_a_reader_with_no_email_is_404(as_caller, dry, no_college):
    res = as_caller(f"user_nobody_{_run()}").get("/api/me/digest/preview")
    assert res.status_code == 404
    assert res.json()["detail"]["code"] == "no_reader"


@pytest.mark.asyncio
async def test_org_preview_needs_roster_membership(as_caller, dry, no_college, monkeypatch):
    # The caller has a users email (the fallback) but is not on the
    # organization's roster: no preview of the organization's digest.
    run = _run()
    seed = await _seed(run)

    async def members(org_id):
        if org_id != seed["org"]:
            return [], True
        return [{"user_id": f"member_{run}", "name": "Member", "email": ""}], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    gone = as_caller(seed["clerk"], org_id=seed["org"], org_role="org:member")
    res = gone.get("/api/me/digest/preview")
    assert res.status_code == 404 and res.json()["detail"]["code"] == "no_reader"
    # A member whose roster entry has no email gets their users email.
    await _sql(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
        uuid.uuid4(),
        f"member_{run}",
        f"Member-{run}@example.com",
    )
    c = as_caller(f"member_{run}", org_id=seed["org"], org_role="org:member")
    res = c.get("/api/me/digest/preview")
    assert res.status_code == 200, res.text
    assert res.json()["to"] == f"member-{run}@example.com"
