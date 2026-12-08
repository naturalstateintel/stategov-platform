"""Organization mail, the agenda alert (agenda_now) and the pilot gate on the newer kinds.

Every test runs in dry run or against a fake Resend. Nothing leaves the process.

Covers: a list bill newly on a committee agenda reaches the list's Right away
readers once, whichever agenda event announced it; digest, app only and off
readers get no agenda email; the list's own alert setting and campus names;
organization routing and the restricted-user wall; old events, past and
cancelled meetings; the rendered email; and ORG_MAIL_NEW_KINDS_ONLY_TO unset,
"*" and a list, on top of the kill switch, dry run, ORG_MAIL_ONLY_TO,
suppression and the dedupe.
"""

from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime, timedelta

import pytest

from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.org_mail import agenda, evening, jobs, send, templates
from tests.test_org_mail import (
    CENTRAL,
    FakeResend,
    _db,
    _log,
    _run,
    _seed,
    _settings,
    _sql,
)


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


@pytest.fixture
def resend(monkeypatch) -> FakeResend:
    fake = FakeResend()
    monkeypatch.setattr(send, "resend_post", fake)
    return fake


NOW = datetime(2027, 1, 20, 15, 0, tzinfo=UTC)  # 9:00 AM Central, Wed Jan 20
MEETING = datetime(2027, 1, 21, 15, 0, tzinfo=UTC)  # 9:00 AM Central, Thu Jan 21


async def sub(tk: str, lid: str, bill: uuid.UUID) -> uuid.UUID:
    """The list's bill subscription (what the app's sync writes)."""
    sid = uuid.uuid4()
    await _sql(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, bill_id, jurisdiction) "
        "VALUES ($1,$2,$3,'bill',$4,'AR')",
        sid,
        tk,
        lid,
        bill,
    )
    return sid


async def meeting(
    seed: dict, when: datetime = MEETING, *, name: str = "House Education", cancelled: bool = False
) -> tuple[uuid.UUID, uuid.UUID]:
    """A committee and one scheduled meeting of it. (committee id, meeting id)."""
    cid, mid = uuid.uuid4(), uuid.uuid4()
    sess = (await _sql("SELECT session_id FROM bills WHERE id = $1", seed["bill"]))[0][0]
    await _sql(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
        cid,
        sess,
        name,
    )
    await _sql(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date, location, "
        "agenda_pdf_url, is_cancelled) VALUES ($1,$2,$3,$4,'Room 151',$5,$6)",
        mid,
        f"OM-{mid.hex[:12]}",
        cid,
        when,
        "https://www.arkleg.state.ar.us/agenda.pdf",
        cancelled,
    )
    return cid, mid


async def agenda_event(
    tk: str,
    sid: uuid.UUID,
    bill: uuid.UUID,
    cid: uuid.UUID,
    mid: uuid.UUID,
    *,
    kind: str = "agenda_changed",
    when: datetime = MEETING,
    at: datetime = NOW - timedelta(minutes=20),
    change: str = "added",
) -> None:
    """One agenda event as the ingester writes it today (no meeting_id on hearing_scheduled)."""
    if kind == "agenda_changed":
        payload = {
            "change": change,
            "meeting_id": str(mid),
            "committee_name": "House Education",
            "meeting_date": when.isoformat(),
            "position_on_agenda": 4,
            "detected_at": at.isoformat(),
        }
        committee = cid
    else:
        payload = {
            "committee_id": str(cid),
            "meeting_date": when.isoformat(),
            "item_order": 4,
            "bill_subtitle": None,
        }
        committee = None
    await _sql(
        "INSERT INTO alert_events (tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at) "
        "VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7)",
        tk,
        sid,
        bill,
        committee,
        kind,
        json.dumps(payload),
        at,
    )


async def on_agenda(seed: dict, **kw) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """The seed's list bill placed on a new meeting's agenda. (subscription, committee, meeting)."""
    tk = f"user:{seed['clerk']}"
    sid = await sub(tk, seed["list"], seed["bill"])
    cid, mid = await meeting(seed)
    await agenda_event(tk, sid, seed["bill"], cid, mid, **kw)
    return sid, cid, mid


async def run_agenda(now: datetime = NOW) -> dict:
    engine, db = await _db()
    try:
        return await agenda.agenda_alerts(db, now)
    finally:
        await db.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# Who hears, and once
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_right_away_readers_hear_once_whichever_event_announced_it(dry):
    run = _run()
    seed = await _seed(run)
    sid, cid, mid = await on_agenda(seed)
    await run_agenda()
    await run_agenda(NOW + timedelta(minutes=10))
    # The meeting enters the 72 hour window: hearing_scheduled for the same bill and meeting.
    await agenda_event(
        f"user:{seed['clerk']}", sid, seed["bill"], cid, mid, kind="hearing_scheduled", at=NOW
    )
    await run_agenda(NOW + timedelta(minutes=20))
    rows = await _log(seed["clerk"])
    # The owner is at Right away; the campus lead takes the list default, the digest.
    assert [(r["kind"], r["to_email"], r["status"]) for r in rows] == [
        ("agenda_now", seed["owner"], "dry_run")
    ]
    assert rows[0]["items"] == [f"{seed['key']}@{mid}"]
    assert (
        rows[0]["subject"]
        == f"On the agenda: {seed['measure']}, House Education, Thu, Jan 21, 9:00 AM"
    )


@pytest.mark.asyncio
async def test_hearing_scheduled_alone_is_enough(dry):
    run = _run()
    seed = await _seed(run)
    await on_agenda(seed, kind="hearing_scheduled")
    await run_agenda()
    rows = await _log(seed["clerk"])
    assert [(r["kind"], r["to_email"]) for r in rows] == [("agenda_now", seed["owner"])]


@pytest.mark.asyncio
async def test_the_richer_payload_with_a_meeting_id_is_the_same_item(dry):
    """hearing_scheduled carrying meeting_id, location and agenda_url (the ingester's next shape)."""
    run = _run()
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    sid, cid, mid = await on_agenda(seed)
    await _sql(
        "INSERT INTO alert_events (tenant_key, subscription_item_id, bill_id, event_type, payload, created_at) "
        "VALUES ($1,$2,$3,'hearing_scheduled',$4::jsonb,$5)",
        tk,
        sid,
        seed["bill"],
        json.dumps(
            {
                "committee_id": str(cid),
                "meeting_id": str(mid),
                "meeting_date": MEETING.isoformat(),
                "item_order": 4,
                "committee_name": "House Education",
                "location": "Room 151",
                "agenda_url": "https://www.arkleg.state.ar.us/agenda.pdf",
            }
        ),
        NOW - timedelta(minutes=5),
    )
    out = await run_agenda()
    assert out.get("agenda_now:dry_run", 0) >= 1
    rows = await _log(seed["clerk"])
    assert [(r["kind"], r["items"]) for r in rows] == [("agenda_now", [f"{seed['key']}@{mid}"])]


@pytest.mark.asyncio
async def test_removed_old_past_and_cancelled_do_not_alert(dry):
    run = _run()
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    sid = await sub(tk, seed["list"], seed["bill"])
    cid, mid = await meeting(seed)
    await agenda_event(tk, sid, seed["bill"], cid, mid, change="removed")
    await agenda_event(tk, sid, seed["bill"], cid, mid, at=NOW - timedelta(hours=5))
    pcid, pmid = await meeting(seed, NOW - timedelta(days=2))
    await agenda_event(tk, sid, seed["bill"], pcid, pmid, when=NOW - timedelta(days=2))
    ccid, cmid = await meeting(seed, cancelled=True)
    await agenda_event(tk, sid, seed["bill"], ccid, cmid)
    await run_agenda()
    assert await _log(seed["clerk"]) == []


@pytest.mark.asyncio
async def test_removed_since_started_or_placeholder_meetings_do_not_alert(dry):
    # Added, then pulled before the mail pass: not announced.
    s1 = await _seed(_run())
    tk1 = f"user:{s1['clerk']}"
    sid, cid, mid = await on_agenda(s1)
    await agenda_event(
        tk1, sid, s1["bill"], cid, mid, change="removed", at=NOW - timedelta(minutes=5)
    )
    # A meeting that already started this morning (8:00 AM Central), and an
    # ArkLeg placeholder years out.
    s2 = await _seed(_run())
    tk2 = f"user:{s2['clerk']}"
    sid2 = await sub(tk2, s2["list"], s2["bill"])
    for when in (NOW - timedelta(hours=1), datetime(2030, 12, 25, 6, 0, tzinfo=UTC)):
        c, m = await meeting(s2, when)
        await agenda_event(tk2, sid2, s2["bill"], c, m, when=when)
    # A meeting today with no time (Central midnight) still counts.
    s3 = await _seed(_run())
    tk3 = f"user:{s3['clerk']}"
    today = datetime(2027, 1, 20, 0, 0, tzinfo=CENTRAL)
    c3, m3 = await meeting(s3, today)
    await agenda_event(tk3, await sub(tk3, s3["list"], s3["bill"]), s3["bill"], c3, m3, when=today)
    await run_agenda()
    assert await _log(s1["clerk"]) == []
    assert await _log(s2["clerk"]) == []
    assert [r["kind"] for r in await _log(s3["clerk"])] == ["agenda_now"]


@pytest.mark.asyncio
async def test_a_rescheduled_meeting_uses_its_current_time(dry):
    # The events say Thursday 9:00 AM. One meeting has since moved to this
    # morning and already started; the other moved to Friday.
    s1 = await _seed(_run())
    tk1 = f"user:{s1['clerk']}"
    c1, m1 = await meeting(s1, NOW - timedelta(hours=1))
    await agenda_event(tk1, await sub(tk1, s1["list"], s1["bill"]), s1["bill"], c1, m1)
    s2 = await _seed(_run())
    tk2 = f"user:{s2['clerk']}"
    c2, m2 = await meeting(s2, MEETING + timedelta(days=1))
    await agenda_event(tk2, await sub(tk2, s2["list"], s2["bill"]), s2["bill"], c2, m2)
    await run_agenda()
    assert await _log(s1["clerk"]) == []
    rows = await _log(s2["clerk"])
    assert [r["subject"] for r in rows] == [
        f"On the agenda: {s2['measure']}, House Education, Fri, Jan 22, 9:00 AM"
    ]


@pytest.mark.asyncio
async def test_levels_digest_app_and_off_get_no_agenda_email(dry):
    run = _run()
    seed = await _seed(
        run,
        route={
            "def": "now",
            "people": {"me": "app", "p1": "off", "p2": "digest"},
            "added": [
                {"id": "p1", "name": "A", "email": f"a-{run}@example.com"},
                {"id": "p2", "name": "B", "email": f"b-{run}@example.com"},
                {"id": "p3", "name": "C", "email": f"c-{run}@example.com"},
            ],
        },
    )
    await on_agenda(seed)
    await run_agenda()
    assert [(r["kind"], r["to_email"]) for r in await _log(seed["clerk"])] == [
        ("agenda_now", f"c-{run}@example.com")
    ]


@pytest.mark.asyncio
async def test_the_list_alert_setting_applies(dry):
    quiet, heard, off = _run(), _run(), _run()
    s1 = await _seed(quiet, stages=["amended", "floor_vote"])
    s2 = await _seed(heard, stages=["hearing"])
    s3 = await _seed(off)
    await _sql(
        "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode) VALUES ($1,$2,'off')",
        f"user:{s3['clerk']}",
        s3["list"],
    )
    s4 = await _seed(_run())
    await _sql(
        "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode, campuses) VALUES ($1,$2,'all',$3)",
        f"user:{s4['clerk']}",
        s4["list"],
        ["Example Tech"],
    )
    for s in (s1, s2, s3, s4):
        await on_agenda(s)
    await run_agenda()
    assert await _log(s1["clerk"]) == []
    assert [r["kind"] for r in await _log(s2["clerk"])] == ["agenda_now"]
    assert await _log(s3["clerk"]) == []
    assert await _log(s4["clerk"]) == []  # the title names no listed campus


@pytest.mark.asyncio
async def test_a_bill_no_longer_on_the_list_does_not_alert(dry):
    run = _run()
    seed = await _seed(run)
    await _sql(
        "UPDATE tenant_watch_groups SET app_state = jsonb_set(app_state, '{list,bills}', '[]'::jsonb) "
        "WHERE tenant_key = $1",
        f"user:{seed['clerk']}",
    )
    await on_agenda(seed)
    await run_agenda()
    assert await _log(seed["clerk"]) == []


@pytest.mark.asyncio
async def test_organization_routing_and_the_restricted_wall(dry, monkeypatch):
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
    added = [{"id": "p9", "name": "Campus Nurse", "email": f"nurse-{run}@example.com"}]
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
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, clerk_user_id) VALUES ($1,$2)",
        seed["org"],
        f"walled_{run}",
    )
    await _sql(
        "INSERT INTO org_restricted_users (clerk_org_id, email) VALUES ($1,$2)",
        seed["org"],
        f"Byemail-{run}@example.com",
    )

    async def members(org_id):
        if org_id != seed["org"]:
            return [], True
        return [
            {"user_id": f"lead_{run}", "name": "Liaison", "email": f"liaison-{run}@example.com"},
            {"user_id": f"quiet_{run}", "name": "Quiet", "email": f"quiet-{run}@example.com"},
            {"user_id": f"walled_{run}", "name": "Walled", "email": f"walled-{run}@example.com"},
            {"user_id": f"other_{run}", "name": "Other", "email": f"byemail-{run}@example.com"},
        ], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    sid = await sub(tk, lid, seed["bill"])
    cid, mid = await meeting(seed)
    await agenda_event(tk, sid, seed["bill"], cid, mid)
    await run_agenda()
    rows = await _sql(
        "SELECT kind, to_email, meta FROM org_mail_sends WHERE owner_key = $1 ORDER BY to_email", tk
    )
    assert [(r["kind"], r["to_email"]) for r in rows] == [
        ("agenda_now", f"liaison-{run}@example.com"),
        ("agenda_now", f"nurse-{run}@example.com"),
    ]
    assert {
        r["org_id"]
        for r in await _sql("SELECT org_id FROM org_mail_sends WHERE owner_key = $1", tk)
    } == {seed["org"]}


@pytest.mark.asyncio
async def test_personal_agenda_mail_is_not_logged_under_the_users_organization(dry):
    # The seed's owner belongs to an organization (users.tenant_id); their own
    # list's mail must not show in that organization's send log or export.
    run = _run()
    seed = await _seed(run)
    await on_agenda(seed)
    await run_agenda()
    rows = await _sql(
        "SELECT org_id FROM org_mail_sends WHERE owner_key = $1", f"user:{seed['clerk']}"
    )
    assert [r["org_id"] for r in rows] == [None]
    assert await _sql("SELECT 1 FROM org_mail_sends WHERE org_id = $1", seed["org"]) == []


@pytest.mark.asyncio
async def test_two_bills_in_one_pass_are_one_email(dry):
    run = _run()
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    sess = (await _sql("SELECT session_id FROM bills WHERE id = $1", seed["bill"]))[0][0]
    other = uuid.uuid4()
    num = f"SB{int(seed['measure'][2:])}"
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
        "VALUES ($1,$2,$3,'S','SB',$4,'An act concerning tuition','In committee')",
        other,
        sess,
        num,
        int(num[2:]),
    )
    await _sql(
        "UPDATE tenant_watch_groups SET app_state = jsonb_set(app_state, '{list,bills}', $2::jsonb) "
        "WHERE tenant_key = $1",
        tk,
        json.dumps([seed["key"], f"{seed['code']}:{num}"]),
    )
    cid, mid = await meeting(seed)
    for b in (seed["bill"], other):
        await agenda_event(tk, await sub(tk, seed["list"], b), b, cid, mid)
    await run_agenda()
    rows = await _log(seed["clerk"])
    assert len(rows) == 1
    assert rows[0]["subject"] == "2 bills on your watch lists are on committee agendas"
    assert len(rows[0]["items"]) == 2


async def _second_bill(seed: dict) -> tuple[uuid.UUID, str]:
    """Another bill on the seed's list. (bill id, bill key)."""
    tk = f"user:{seed['clerk']}"
    sess = (await _sql("SELECT session_id FROM bills WHERE id = $1", seed["bill"]))[0][0]
    other = uuid.uuid4()
    num = f"SB{int(seed['measure'][2:])}"
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
        "VALUES ($1,$2,$3,'S','SB',$4,'An act concerning tuition','In committee')",
        other,
        sess,
        num,
        int(num[2:]),
    )
    await _sql(
        "UPDATE tenant_watch_groups SET app_state = jsonb_set(app_state, '{list,bills}', $2::jsonb) "
        "WHERE tenant_key = $1",
        tk,
        json.dumps([seed["key"], f"{seed['code']}:{num}"]),
    )
    return other, f"{seed['code']}:{num}"


@pytest.mark.asyncio
async def test_an_unfinished_batch_is_retried_as_the_same_item_set(monkeypatch, resend):
    # Item A went to the provider but the answer was lost (its row is still
    # pending). Next pass, B is new: A is retried alone under its own key and B
    # goes separately, so A is never sent again inside an A+B batch.
    run = _run()
    _live(monkeypatch)
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    other, _k = await _second_bill(seed)
    cid, mid = await meeting(seed)
    for b in (seed["bill"], other):
        await agenda_event(tk, await sub(tk, seed["list"], b), b, cid, mid)
    a_id, b_id = f"{seed['key']}@{mid}", f"{seed['code']}:SB{int(seed['measure'][2:])}@{mid}"
    a_dk = (
        f"agenda_now:{tk}:{seed['owner']}:" + agenda.hashlib.sha256(a_id.encode()).hexdigest()[:24]
    )
    await _sql(
        "INSERT INTO org_mail_sends (id, kind, dedupe_key, owner_key, to_email, subject, items, meta, "
        "attempts, status, updated_at) VALUES ($1,'agenda_now',$2,$3,$4,'s',$5,'{}'::jsonb,1,'pending',"
        "now() - interval '20 minutes')",
        uuid.uuid4(),
        a_dk,
        tk,
        seed["owner"],
        [a_id],
    )
    await run_agenda()
    rows = await _log(seed["clerk"])
    assert sorted((r["items"], r["status"]) for r in rows) == [([a_id], "sent"), ([b_id], "sent")]
    a_row = next(r for r in rows if r["items"] == [a_id])
    assert a_row["dedupe_key"] == a_dk
    assert sorted(x["idem"] for x in resend.sent) == sorted(
        [
            send.idempotency_key(a_dk),
            send.idempotency_key(next(r for r in rows if r["items"] == [b_id])["dedupe_key"]),
        ]
    )


async def _unfinished(seed: dict, items: list[str], *, attempts: int, age: timedelta) -> str:
    """An earlier agenda_now send to the owner that failed, claimed `age` ago. Its dedupe key."""
    tk = f"user:{seed['clerk']}"
    dk = (
        f"agenda_now:{tk}:{seed['owner']}:"
        + agenda.hashlib.sha256("|".join(items).encode()).hexdigest()[:24]
    )
    await _sql(
        "INSERT INTO org_mail_sends (id, kind, dedupe_key, owner_key, to_email, subject, items, meta, "
        "attempts, status, created_at, updated_at) VALUES ($1,'agenda_now',$2,$3,$4,'s',$5,'{}'::jsonb,"
        "$6,'failed',now() - $7::interval,now() - $7::interval)",
        uuid.uuid4(),
        dk,
        tk,
        seed["owner"],
        items,
        attempts,
        age,
    )
    return dk


@pytest.mark.asyncio
async def test_a_batch_whose_items_no_longer_all_qualify_is_superseded(monkeypatch, resend):
    # A failed send held A and an item that no longer qualifies (its meeting
    # started, or it left the window). It can never be retried as that set, so
    # it is closed and A goes out on its own.
    run = _run()
    _live(monkeypatch)
    seed = await _seed(run)
    _sid, _cid, mid = await on_agenda(seed)
    a_id = f"{seed['key']}@{mid}"
    old_dk = await _unfinished(
        seed, sorted([a_id, "gone@elsewhere"]), attempts=1, age=timedelta(minutes=30)
    )
    await run_agenda()
    await run_agenda(NOW + timedelta(minutes=10))
    rows = await _log(seed["clerk"])
    assert sorted((r["items"], r["status"]) for r in rows) == sorted(
        [(sorted([a_id, "gone@elsewhere"]), "failed"), ([a_id], "sent")]
    )
    assert len(resend.sent) == 1
    old = (await _sql("SELECT attempts, meta FROM org_mail_sends WHERE dedupe_key = $1", old_dk))[0]
    assert old["attempts"] == send.MAX_ATTEMPTS
    assert json.loads(old["meta"])["superseded"] is True


@pytest.mark.asyncio
async def test_a_superseded_item_set_that_qualifies_again_goes_out_under_a_new_key(
    monkeypatch, resend
):
    # {A,B} fails, then {A,C} supersedes it and fails, then {A,B} qualifies
    # again and supersedes {A,C}. The {A,B} key belongs to a closed row, so
    # the set goes out under the next generation of that key.
    run = _run()
    _live(monkeypatch)
    seed = await _seed(run)
    tk = f"user:{seed['clerk']}"
    b_bill, b_key = await _second_bill(seed)
    sess = (await _sql("SELECT session_id FROM bills WHERE id = $1", seed["bill"]))[0][0]
    c_bill, c_num = uuid.uuid4(), int(seed["measure"][2:]) + 1
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
        "VALUES ($1,$2,$3,'S','SB',$4,'An act concerning dormitories','In committee')",
        c_bill,
        sess,
        f"SB{c_num}",
        c_num,
    )
    c_key = f"{seed['code']}:SB{c_num}"
    cid, mid = await meeting(seed)
    for b in (seed["bill"], b_bill, c_bill):
        await agenda_event(tk, await sub(tk, seed["list"], b), b, cid, mid)
    a_id, b_id = f"{seed['key']}@{mid}", f"{b_key}@{mid}"

    async def on_list(*keys: str) -> None:
        await _sql(
            "UPDATE tenant_watch_groups SET app_state = jsonb_set(app_state, '{list,bills}', $2::jsonb) "
            "WHERE tenant_key = $1",
            tk,
            json.dumps(list(keys)),
        )

    async def fail(payload, idem):
        return False, None, "provider down"

    monkeypatch.setattr(send, "resend_post", fail)
    await on_list(seed["key"], b_key)
    await run_agenda()
    await on_list(seed["key"], c_key)
    await run_agenda(NOW + timedelta(minutes=5))
    monkeypatch.setattr(send, "resend_post", resend)
    await on_list(seed["key"], b_key)
    out = await run_agenda(NOW + timedelta(minutes=10))
    assert out.get("agenda_now:sent") == 1
    ab = sorted([a_id, b_id])
    base = (
        f"agenda_now:{tk}:{seed['owner']}:"
        + agenda.hashlib.sha256("|".join(ab).encode()).hexdigest()[:24]
    )
    rows = await _log(seed["clerk"])
    sent = [r for r in rows if r["status"] == "sent"]
    assert [(r["items"], r["dedupe_key"]) for r in sent] == [(ab, f"{base}:g2")]
    assert [x["idem"] for x in resend.sent] == [send.idempotency_key(f"{base}:g2")]
    # The live row keeps its key: a later pass is a duplicate, not a third send.
    await run_agenda(NOW + timedelta(minutes=15))
    assert len(resend.sent) == 1


@pytest.mark.asyncio
async def test_items_of_a_batch_out_of_attempts_stay_reserved(monkeypatch, resend):
    # The provider may have taken one of its three attempts. Its items never
    # go out again under another key.
    run = _run()
    _live(monkeypatch)
    seed = await _seed(run)
    _sid, _cid, mid = await on_agenda(seed)
    a_id = f"{seed['key']}@{mid}"
    await _unfinished(
        seed,
        sorted([a_id, "gone@elsewhere"]),
        attempts=send.MAX_ATTEMPTS,
        age=timedelta(minutes=30),
    )
    await run_agenda()
    assert resend.sent == []
    assert len(await _log(seed["clerk"])) == 1


@pytest.mark.asyncio
async def test_a_batch_older_than_the_retry_window_is_not_retried(monkeypatch, resend):
    # Past the provider's idempotency window a retry could send it twice.
    run = _run()
    _live(monkeypatch)
    seed = await _seed(run)
    _sid, _cid, mid = await on_agenda(seed)
    a_id = f"{seed['key']}@{mid}"
    dk = await _unfinished(seed, [a_id], attempts=1, age=timedelta(hours=21))
    await run_agenda()
    assert resend.sent == []
    row = (await _sql("SELECT attempts, status FROM org_mail_sends WHERE dedupe_key = $1", dk))[0]
    assert (row["attempts"], row["status"]) == (1, "failed")
    assert len(await _log(seed["clerk"])) == 1


@pytest.mark.asyncio
async def test_one_workspaces_send_does_not_stand_in_for_anothers(dry, monkeypatch):
    # The same address hears about the same bill and meeting from its own
    # list and from the organization's list: one email from each workspace.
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

    async def members(org_id):
        if org_id != seed["org"]:
            return [], True
        return [{"user_id": seed["clerk"], "name": "Owner", "email": seed["owner"]}], True

    monkeypatch.setattr(jobs.sources, "clerk_org_members", members)
    _sid, cid, mid = await on_agenda(seed)
    await agenda_event(tk, await sub(tk, lid, seed["bill"]), seed["bill"], cid, mid)
    await run_agenda()
    rows = await _sql(
        "SELECT owner_key FROM org_mail_sends WHERE to_email = $1 AND kind = 'agenda_now' ORDER BY owner_key",
        seed["owner"],
    )
    assert [r["owner_key"] for r in rows] == [tk, f"user:{seed['clerk']}"]


def test_rendered_agenda_email():
    it = templates.AgendaItem(
        id="2027R:HB1001@m1",
        bill_key="2027R:HB1001",
        bill_id="HB1001",
        title="An act <b>concerning</b> campuses",
        committee="House Education",
        when=MEETING,
        url=agenda.bill_url("2027R:HB1001"),
        location="Room 151",
        position=4,
        agenda_url="https://www.arkleg.state.ar.us/agenda.pdf",
    )
    r = templates.agenda_email(
        [templates.AgendaGroup("my-a", "Higher education", [it])],
        to="a@example.com",
        org_name="Example University System",
        change_url="https://app.stategov.io/#/amendment-alerts?list=my-a",
        change_note=None,
    )
    assert r.subject == "On the agenda: HB1001, House Education, Thu, Jan 21, 9:00 AM"
    assert "Thu, Jan 21, 9:00 AM. Room 151. Item 4 on the agenda." in r.text
    assert "Open in StateGov: https://app.stategov.io/?go=/bill/2027R:HB1001" in r.text
    assert "Agenda: https://www.arkleg.state.ar.us/agenda.pdf" in r.text
    assert "Why you got this: Higher education: right away for you." in r.text
    assert "/api/email/unsubscribe?token=" in r.text
    assert "&lt;b&gt;concerning" in r.html and "<b>concerning" not in r.html
    assert "StateGov on behalf of Example University System · On the agenda" in r.html
    for s in (r.text, r.html):
        assert chr(0x2014) not in s and chr(0x2013) not in s


def test_when_label_leaves_out_a_midnight_time():
    assert templates.when_label(datetime(2027, 1, 21, 0, 0, tzinfo=CENTRAL)) == "Thu, Jan 21"
    assert (
        templates.when_label(datetime(2027, 1, 21, 13, 30, tzinfo=CENTRAL))
        == "Thu, Jan 21, 1:30 PM"
    )


# ---------------------------------------------------------------------------
# The pilot gate (ORG_MAIL_NEW_KINDS_ONLY_TO) and every guard before it
# ---------------------------------------------------------------------------


def _live(monkeypatch, **kw):
    base = {
        "org_mail_mode": "live",
        "org_mail_kill": False,
        "resend_api_key": "re_fake",
        "org_mail_only_to": "",
        "org_mail_new_kinds_only_to": "*",
    }
    return _settings(monkeypatch, **{**base, **kw})


def _msg(run: str, to: str, kind: str) -> send.Message:
    return send.Message(
        kind=kind,
        dedupe_key=f"test:{kind}:{run}:{to.lower()}",
        to=to,
        subject="Subject",
        html="<p>x</p>",
        text="x",
        owner_key=f"user:test_{run}",
        org_name="Example University System",
    )


async def _deliver(*msgs: send.Message) -> list[str]:
    engine, db = await _db()
    try:
        return [await send.deliver(db, m) for m in msgs]
    finally:
        await db.close()
        await engine.dispose()


NEW = ["agenda_now", "evening_digest"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", NEW)
@pytest.mark.parametrize("unset", ["", "  ", " , "])
async def test_gate_unset_or_empty_holds_the_new_kinds_only(monkeypatch, resend, kind, unset):
    run = _run()
    _live(monkeypatch, org_mail_new_kinds_only_to=unset)
    got = await _deliver(
        _msg(run, f"x-{run}@example.com", kind), _msg(run, f"y-{run}@example.com", "amend_now")
    )
    assert got == ["held", "sent"]
    assert [s["payload"]["to"] for s in resend.sent] == [[f"y-{run}@example.com"]]
    row = (
        await _sql(
            "SELECT status, error FROM org_mail_sends WHERE dedupe_key = $1",
            f"test:{kind}:{run}:x-{run}@example.com",
        )
    )[0]
    assert row["status"] == "held" and row["error"] == "ORG_MAIL_NEW_KINDS_ONLY_TO unset"
    assert send.new_kinds_state() == "held"
    # Held is final: opening the gate later does not replay it.
    _live(monkeypatch)
    assert await _deliver(_msg(run, f"x-{run}@example.com", kind)) == ["duplicate"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", NEW)
async def test_gate_star_opens_the_new_kinds(monkeypatch, resend, kind):
    run = _run()
    _live(monkeypatch, org_mail_new_kinds_only_to="*")
    assert await _deliver(_msg(run, f"x-{run}@example.com", kind)) == ["sent"]
    assert send.new_kinds_state() == "open"
    p = resend.sent[0]["payload"]
    assert p["headers"]["List-Unsubscribe-Post"] == "List-Unsubscribe=One-Click"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", NEW)
async def test_gate_list_limits_the_new_kinds(monkeypatch, resend, kind):
    run = _run()
    _live(monkeypatch, org_mail_new_kinds_only_to=f" Pilot-{run}@Example.com , other@example.org")
    got = await _deliver(
        _msg(run, f"pilot-{run}@example.com", kind),
        _msg(run, f"else-{run}@example.com", kind),
        _msg(run, f"else-{run}@example.com", "weekly_report"),
    )
    assert got == ["sent", "held", "sent"]
    assert send.new_kinds_state() == "limited"
    row = (
        await _sql(
            "SELECT error FROM org_mail_sends WHERE dedupe_key = $1",
            f"test:{kind}:{run}:else-{run}@example.com",
        )
    )[0]
    assert row["error"] == "not on ORG_MAIL_NEW_KINDS_ONLY_TO"


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", NEW)
async def test_gate_star_inside_a_list_does_not_open(monkeypatch, resend, kind):
    run = _run()
    _live(monkeypatch, org_mail_new_kinds_only_to=f"pilot-{run}@example.com, *")
    got = await _deliver(
        _msg(run, f"pilot-{run}@example.com", kind), _msg(run, f"else-{run}@example.com", kind)
    )
    assert got == ["sent", "held"]
    assert send.new_kinds_state() == "limited"
    # A list of only "*" entries is not an opening either: it holds.
    _live(monkeypatch, org_mail_new_kinds_only_to="*, *")
    assert send.new_kinds_state() == "held"
    assert await _deliver(_msg(run, f"third-{run}@example.com", kind)) == ["held"]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", NEW)
async def test_open_gate_keeps_every_existing_guard(monkeypatch, resend, kind):
    run = _run()
    _live(monkeypatch, org_mail_kill=True)
    assert await _deliver(_msg(run, f"k-{run}@example.com", kind)) == ["killed"]
    _live(monkeypatch, org_mail_mode="dry_run")
    assert await _deliver(_msg(run, f"d-{run}@example.com", kind)) == ["dry_run"]
    _live(monkeypatch, org_mail_only_to=f"listed-{run}@example.com")
    assert await _deliver(_msg(run, f"unlisted-{run}@example.com", kind)) == ["held"]
    await _sql(
        "INSERT INTO email_suppressions (email, source) VALUES ($1,'link')",
        f"gone-{run}@example.com",
    )
    _live(monkeypatch)
    assert await _deliver(_msg(run, f"gone-{run}@example.com", kind)) == ["suppressed"]
    # Both allowlists must pass.
    _live(
        monkeypatch,
        org_mail_only_to=f"listed-{run}@example.com",
        org_mail_new_kinds_only_to=f"listed-{run}@example.com",
    )
    assert await _deliver(
        _msg(run, f"listed-{run}@example.com", kind), _msg(run, f"listed-{run}@example.com", kind)
    ) == ["sent", "duplicate"]
    assert [s["payload"]["to"] for s in resend.sent] == [[f"listed-{run}@example.com"]]


@pytest.mark.asyncio
async def test_agenda_pass_with_the_gate_unset_sends_nothing(monkeypatch, resend):
    run = _run()
    _live(monkeypatch, org_mail_new_kinds_only_to="")
    seed = await _seed(run)
    await on_agenda(seed)
    out = await run_agenda()
    assert out.get("agenda_now:held", 0) >= 1
    assert [(r["kind"], r["status"]) for r in await _log(seed["clerk"])] == [("agenda_now", "held")]
    assert all(s["payload"]["to"] != [seed["owner"]] for s in resend.sent)


@pytest.mark.asyncio
async def test_status_reports_the_gate(monkeypatch, as_caller):
    c = as_caller(f"user_status_{_run()}")
    for value, state in (("", "held"), ("*", "open"), ("a@example.com", "limited")):
        _live(monkeypatch, org_mail_new_kinds_only_to=value)
        assert c.get("/api/org-mail/status").json()["new_kinds"] == state


@pytest.mark.asyncio
async def test_a_failing_new_job_does_not_stop_the_pass(dry, monkeypatch):
    async def boom(db, now):
        await db.execute(jobs.text("SELECT 1/0"))

    async def nothing(*_a, **_k):
        return {}

    # Only the pass's own shape is under test, not other tests' mail.
    monkeypatch.setattr(jobs, "amendment_alerts", nothing)
    monkeypatch.setattr(jobs, "weekly_reports", nothing)
    monkeypatch.setattr(evening, "evening_digest", nothing)
    monkeypatch.setattr(agenda, "agenda_alerts", boom)
    engine, db = await _db()
    try:
        out = await jobs.run_once(db, NOW, college={"found": {}, "amendments": []})
        # The session is usable after the failure (the worker unlocks on it).
        assert (await db.execute(jobs.text("SELECT 1"))).scalar() == 1
    finally:
        await db.close()
        await engine.dispose()
    assert out == {"agenda_now:error": 1}
