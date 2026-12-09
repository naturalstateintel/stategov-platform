"""Wave 106K-B: close the remaining hide_bill and per-bill mute leaks, move
the default sender off noreply@, and count the speaker-ID gap in the video
SLA alert (gap audit 2026-12-08, critical #6 and #7, half-wired mutes).

Every fixture is generic and every bill number is random, so nothing here
collides with another test's rows. Mail never leaves the process.
"""

from __future__ import annotations

import json
import types
import uuid
from datetime import UTC, date, datetime, timedelta

import asyncpg
from sqlalchemy import text

from legtrack_platform.api import live as live_api
from legtrack_platform.config import Settings, get_settings
from legtrack_platform.org_mail import report_send, snapshots, templates
from legtrack_platform.workers import notifier, video_sla_watch
from tests.conftest import TEST_DB_DSN, TEST_DB_URL
from tests.test_alert_channels_wave_c import _MADE, _user
from tests.test_alert_channels_wave_c import _clean_slate as _wave_c_clean_slate
from tests.test_org_mail import _seed as _org_seed
from tests.test_org_mail_agenda import sub
from tests.test_org_mail_evening import BEFORE, EVE, action, build, event, pref
from tests.test_w106e_p0_fixes import _hide

_clean_slate = _wave_c_clean_slate  # wave C's per-test cleanup of users and events


async def _sql(q: str, *args):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await conn.fetch(q, *args)
    finally:
        await conn.close()


async def _db():
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    engine = create_async_engine(TEST_DB_URL, future=True)
    return engine, async_sessionmaker(engine, expire_on_commit=False)()


def _n() -> int:
    return 7_000_000 + uuid.uuid4().int % 900_000_000


async def _world() -> dict:
    """A session with a bill an operator will hide (HB) and a visible one (SB),
    each with a roll call, an amendment with text, a place on one committee
    meeting's agenda, an action that day and a committee action."""
    run = uuid.uuid4().hex[:6]
    code = f"2027R{run[:3].upper()}"
    sess, hb, sb = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    hb_no, sb_no = _n(), _n()
    hb_id, sb_id = f"HB{hb_no}", f"SB{sb_no}"
    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2027,'regular',$3)",
        sess, code, f"W106K {run}",
    )
    for bid, measure, chamber, kind, num in ((hb, hb_id, "H", "HB", hb_no), (sb, sb_id, "S", "SB", sb_no)):
        await _sql(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, status) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7,'In committee')",
            bid, sess, measure, chamber, kind, num, f"An act concerning {measure}",
        )
    leg = uuid.uuid4()
    await _sql(
        "INSERT INTO legislators (id, arkleg_member_id, full_name, chamber) VALUES ($1,$2,'Pat Example','H')",
        leg, f"w106k-{run}",
    )
    for bid in (hb, sb):
        vote = uuid.uuid4()
        await _sql(
            "INSERT INTO roll_call_votes (id, bill_id, chamber, arkleg_rcs, vote_date, yeas, nays) "
            "VALUES ($1,$2,'H',$3, now(), 60, 30)",
            vote, bid, f"rcs-{uuid.uuid4().hex[:8]}",
        )
        await _sql(
            "INSERT INTO legislator_votes (vote_id, legislator_id, position) VALUES ($1,$2,'Y')",
            vote, leg,
        )
        am = uuid.uuid4()
        await _sql(
            "INSERT INTO amendments (id, bill_id, amendment_number, chamber, status) "
            "VALUES ($1,$2,'1','H','filed')",
            am, bid,
        )
        await _sql(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status, page_count) "
            "VALUES ($1,$2,'Amend page 1, line 2.','ok',1)",
            uuid.uuid4(), am,
        )
    committee, meeting = uuid.uuid4(), uuid.uuid4()
    when = datetime.now(UTC).replace(microsecond=0) + timedelta(days=2)
    await _sql(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
        committee, sess, f"House W106K {run}",
    )
    await _sql(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date, description) "
        "VALUES ($1,$2,$3,$4,'House W106K')",
        meeting, f"w106k-{run}", committee, when,
    )
    for order, bid in enumerate((hb, sb), start=1):
        await _sql(
            "INSERT INTO committee_agendas (id, committee_id, meeting_date, bill_id, item_order) "
            "VALUES ($1,$2,$3,$4,$5)",
            uuid.uuid4(), committee, when, bid, order,
        )
        await _sql(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_description, sequence) "
            "VALUES ($1,$2,$3,'H','Do pass',$4)",
            uuid.uuid4(), bid, when, order,
        )
    for measure in (hb_id, sb_id):
        await _sql(
            "INSERT INTO committee_actions (id, hearing_id, bill_id, session_code, motion_type, outcome) "
            "VALUES ($1,$2,$3,$4,'do_pass','passed')",
            uuid.uuid4(), meeting, measure, code,
        )
    # Agenda snapshots: the newest added both bills; a second meeting added only HB.
    await _sql(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids) VALUES "
        "($1,$2, now() - interval '1 hour', '[]'::jsonb), ($3,$2, now(), $4::jsonb)",
        uuid.uuid4(), meeting, uuid.uuid4(), json.dumps([str(hb), str(sb)]),
    )
    only_hidden = uuid.uuid4()
    await _sql(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date, description) "
        "VALUES ($1,$2,$3,$4,'House W106K second')",
        only_hidden, f"w106k-{run}-2", committee, when + timedelta(days=1),
    )
    await _sql(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids) VALUES "
        "($1,$2, now() - interval '1 hour', '[]'::jsonb), ($3,$2, now(), $4::jsonb)",
        uuid.uuid4(), only_hidden, uuid.uuid4(), json.dumps([str(hb)]),
    )
    return {
        "run": run, "code": code, "session": sess, "hb": hb, "sb": sb, "hb_id": hb_id,
        "sb_id": sb_id, "leg": leg, "committee": committee, "meeting": meeting,
        "only_hidden_meeting": only_hidden,
    }


# ---------------------------------------------------------------------------
# 1. Sender
# ---------------------------------------------------------------------------


def test_default_sender_is_updates_not_noreply(monkeypatch):
    default = Settings.model_fields["resend_from_email"].default
    assert default == "updates@notifications.stategov.io"
    assert not default.startswith("noreply@")
    monkeypatch.setenv("RESEND_FROM_EMAIL", "alerts@stategov.io")
    assert Settings().resend_from_email == "alerts@stategov.io"


# ---------------------------------------------------------------------------
# 2. Hidden bills on public reads
# ---------------------------------------------------------------------------


async def test_hidden_bill_leaves_amendments_votes_hearing_and_agenda_changes(endpoint_client):
    w = await _world()
    c = endpoint_client
    hb_text = f"/api/bills/{w['code']}/{w['hb_id']}/amendments/H/1/text"
    sb_text = f"/api/bills/{w['code']}/{w['sb_id']}/amendments/H/1/text"
    # Before the hide everything is there.
    assert c.get(hb_text).status_code == 200
    assert len(c.get(f"/api/legislators/{w['leg']}/votes").json()["votes"]) == 2
    before = c.get(f"/api/hearings/{w['meeting']}").json()
    assert {a["bill"]["bill_id"] for a in before["agenda"]} == {w["hb_id"], w["sb_id"]}
    assert {x["bill_id"] for x in before["committee_actions"]} == {w["hb_id"], w["sb_id"]}

    await _hide(w["hb"])

    assert c.get(hb_text).status_code == 404
    assert c.get(sb_text).status_code == 200
    votes = c.get(f"/api/legislators/{w['leg']}/votes").json()["votes"]
    assert [v["bill_id"] for v in votes] == [w["sb_id"]]

    after = c.get(f"/api/hearings/{w['meeting']}").json()
    assert [a["bill"]["bill_id"] for a in after["agenda"]] == [w["sb_id"]]
    assert [x["bill_id"] for x in after["committee_actions"]] == [w["sb_id"]]
    assert w["hb_id"] not in json.dumps(after)

    changes = c.get(f"/api/committees/{w['committee']}/agenda-changes").json()["changes"]
    # The meeting that only added the hidden bill shows no change at all.
    assert [str(ch["meeting_id"]) for ch in changes] == [str(w["meeting"])]
    assert [b["bill_id"] for b in changes[0]["added"]] == [w["sb_id"]]


async def test_hidden_bill_leaves_session_counts(endpoint_client):
    w = await _world()
    row = lambda: next(  # noqa: E731
        s for s in endpoint_client.get("/api/sessions").json() if s["code"] == w["code"]
    )
    assert row()["bill_count"] == 2
    await _hide(w["hb"])
    assert row()["bill_count"] == 1


async def test_hidden_bill_leaves_anomalies(endpoint_client):
    w = await _world()
    rule = f"w106k_{w['run']}"
    await _sql(
        "INSERT INTO anomalies (jurisdiction, rule, payload) VALUES "
        "('AR',$1,$2::jsonb), ('AR',$1,$3::jsonb), ('AR',$1,$4::jsonb), ('AR',$1,$5::jsonb)",
        rule,
        json.dumps({"bill_id": w["hb_id"], "position": "N"}),
        json.dumps({"bill_ids": [w["hb_id"], w["sb_id"]], "count": 2}),
        json.dumps({"bill_uuid": str(w["hb"]), "bill_id": w["hb_id"]}),
        json.dumps({"bill_ids": [w["sb_id"]], "count": 1}),
    )
    assert len(endpoint_client.get("/api/anomalies", params={"rule": rule}).json()) == 4
    await _hide(w["hb"])
    out = endpoint_client.get("/api/anomalies", params={"rule": rule}).json()
    assert len(out) == 2
    for a in out:
        assert w["hb_id"] not in json.dumps(a)
        assert [b["bill_id"] for b in a["bills"]] == [w["sb_id"]]


def test_live_hearing_agenda_drops_a_hidden_bill():
    hidden = live_api._hidden_by_session(["2027R:SB1", "2026F:HB2", "junk"])
    assert hidden == {"2027R": {"SB1"}, "2026F": {"HB2"}}
    current = {"text": "SB1 by Senator Example", "label": "SB1", "bill": "SB1", "start_time": "1"}
    agenda = [
        {"label": "SB1", "bill": "SB1", "start_time": "1"},
        {"label": "SB2", "bill": "SB2", "start_time": "2"},
        {"label": "Call to order", "bill": None, "start_time": None},
    ]
    cur, ag = live_api._without_hidden(current, agenda, hidden["2027R"])
    assert cur is None
    assert [a["label"] for a in ag] == ["SB2", "Call to order"]
    # A hidden bill of another session leaves this live agenda alone.
    cur, ag = live_api._without_hidden(current, agenda, hidden["2026F"])
    assert cur == current and len(ag) == 3


# ---------------------------------------------------------------------------
# 3. Reports: client-supplied sends and frozen public snapshots
# ---------------------------------------------------------------------------


async def test_public_snapshot_drops_a_bill_hidden_after_it_froze():
    w = await _world()
    data = snapshots.payload(
        [{"bill_id": w["hb_id"], "session": w["code"], "title": "Hidden"}],
        [{"bill_id": w["sb_id"], "session": w["code"], "title": "Visible"}],
    )
    engine, db = await _db()
    try:
        token, _url, _exp = await snapshots.create(
            db, tenant_key=f"org:org_{w['run']}", report_id=f"r-{w['run']}", title="Weekly", data=data
        )
        assert len((await snapshots.read_public(db, token))["moved"]) == 1
        await _hide(w["hb"])
        out = await snapshots.read_public(db, token)
        assert out["moved"] == [] and [q["bill_id"] for q in out["quiet"]] == [w["sb_id"]]
        # A snapshot frozen after the hide never stores the bill at all.
        token2, _u, _e = await snapshots.create(
            db, tenant_key=f"org:org_{w['run']}", report_id=f"r2-{w['run']}", title="Weekly", data=data
        )
        stored = (
            await db.execute(
                text("SELECT payload_json FROM report_public_snapshots WHERE token_hash = :h"),
                {"h": snapshots.token_hash(token2)},
            )
        ).scalar_one()
        assert w["hb_id"] not in json.dumps(stored)
    finally:
        await db.close()
        await engine.dispose()


async def test_client_supplied_report_send_drops_hidden_bills():
    w = await _world()
    await _hide(w["hb"])

    def row(bill_id: str, session: str | None):
        rb, out, moved = report_send._bill(report_send.BillIn(bill_id=bill_id, session=session))
        assert isinstance(rb, templates.ReportBill)
        return rb, out, moved

    rows = [row(w["hb_id"], w["code"]), row(w["sb_id"], w["code"]), row(w["hb_id"], None)]
    engine, db = await _db()
    try:
        kept = await report_send._drop_hidden(rows, db)
    finally:
        await db.close()
        await engine.dispose()
    assert [r[0].bill_id for r in kept] == [w["sb_id"]]


# ---------------------------------------------------------------------------
# 4. Evening digest: alert-event lines honor hidden bills and per-bill mutes
# ---------------------------------------------------------------------------


async def _personal_digest_world():
    run = uuid.uuid4().hex[:8]
    seed = await _org_seed(run)
    tk = f"user:{seed['clerk']}"
    sid = await sub(tk, seed["list"], seed["bill"])
    await pref(tk, seed["clerk"])
    await event(tk, sid, seed["bill"], "action_added", action("Placed on the calendar"), BEFORE)
    return seed, tk


async def test_evening_digest_line_respects_a_per_bill_mute():
    seed, tk = await _personal_digest_world()
    d = await build(tk, seed["clerk"], EVE)
    assert [b.bill_key for b in d.bills] == [seed["key"]]
    await _sql(
        "INSERT INTO org_bill_alert_mutes (tenant_key, user_id, bill_key) VALUES ($1,$2,$3)",
        tk, seed["clerk"], seed["key"],
    )
    d = await build(tk, seed["clerk"], EVE)
    assert d.bills == [] and d.matches == []


async def test_evening_digest_line_drops_a_hidden_bill():
    seed, tk = await _personal_digest_world()
    assert (await build(tk, seed["clerk"], EVE)).bills
    await _hide(seed["bill"])
    d = await build(tk, seed["clerk"], EVE)
    assert d.bills == [] and d.matches == []


# ---------------------------------------------------------------------------
# 5. Per-user notifier: hidden bills never send, muted bills retire unsent
# ---------------------------------------------------------------------------


async def _notifier_bill(code: str, sess: uuid.UUID) -> tuple[uuid.UUID, str]:
    bid, n = uuid.uuid4(), _n()
    await _sql(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,'H','HB',$4,'Broadband access')",
        bid, sess, f"HB{n}", n,
    )
    _MADE["bills"].append(bid)
    return bid, f"{code}:HB{n}"


async def _user_event(uid: uuid.UUID, bill: uuid.UUID) -> uuid.UUID:
    rows = await _sql(
        "INSERT INTO alert_events (user_id, bill_id, event_type, payload) "
        "VALUES ($1,$2,'amendment_filed',$3::jsonb) RETURNING id",
        uid, bill, json.dumps({"amendment_number": "2", "chamber": "H"}),
    )
    _MADE["events"].append(rows[0]["id"])
    return rows[0]["id"]


async def _dispatched(eid) -> bool:
    (row,) = await _sql("SELECT dispatched_at IS NOT NULL AS d FROM alert_events WHERE id = $1", eid)
    return row["d"]


async def test_notifier_skips_hidden_bills_and_honors_per_bill_mutes(monkeypatch):
    sent: list[tuple] = []

    async def fake_send(*a, **_k):
        sent.append(a)
        return True

    async def fake_sleep(_s):
        return None

    monkeypatch.setattr(notifier.asyncio, "sleep", fake_sleep)
    monkeypatch.setattr(notifier, "_send_via_resend", fake_send)
    monkeypatch.setattr(
        notifier,
        "get_settings",
        lambda: types.SimpleNamespace(
            resend_api_key="re_test",
            resend_from_email="updates@example.org",
            resend_from_name="StateGov",
            alert_dispatch_floor_hours=48,
            email_link_secret="test-email-link-secret-do-not-ship",
            web_base_url="https://app.stategov.io",
        ),
    )
    run = uuid.uuid4().hex[:6]
    code, sess = f"2027R{run[:3].upper()}", uuid.uuid4()
    await _sql(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,2027,'regular',$3)",
        sess, code, f"W106K notifier {run}",
    )
    uid, clerk = await _user()
    await _sql(
        "UPDATE users SET email_event_cadences = '{\"amendment_filed\": \"immediate\"}'::jsonb WHERE id = $1",
        uid,
    )
    (plain, _pk), (hidden, _hk), (muted, muted_key) = [
        await _notifier_bill(code, sess) for _ in range(3)
    ]
    await _hide(hidden)
    await _sql(
        "INSERT INTO org_bill_alert_mutes (tenant_key, user_id, bill_key) VALUES ($1,$2,$3)",
        f"user:{clerk}", clerk, muted_key,
    )
    e_plain, e_hidden, e_muted = [await _user_event(uid, b) for b in (plain, hidden, muted)]

    engine, db = await _db()
    try:
        await notifier.dispatch_immediate_digests(db)
        await db.commit()
    finally:
        await db.close()
        await engine.dispose()

    to_me = [a for a in sent if a[3] == f"{clerk}@example.com"]
    assert len(to_me) == 1
    body = " ".join(str(x) for x in to_me[0])
    hidden_no = (await _sql("SELECT bill_id FROM bills WHERE id = $1", hidden))[0][0]
    muted_no = (await _sql("SELECT bill_id FROM bills WHERE id = $1", muted))[0][0]
    assert hidden_no not in body and muted_no not in body
    assert await _dispatched(e_plain)
    assert await _dispatched(e_muted)  # retired unsent
    assert not await _dispatched(e_hidden)  # never selected while hidden


async def test_mute_gate_drops_only_the_muting_member_from_a_workspace_send():
    run = uuid.uuid4().hex[:6]
    _uid_a, a = await _user()
    _uid_b, b = await _user()
    tk = f"org:org_mute_{run}"
    await _sql(
        "INSERT INTO org_bill_alert_mutes (tenant_key, user_id, bill_key) VALUES ($1,$2,'2027R:HB77')",
        tk, a,
    )
    row = types.SimpleNamespace(session_code="2027R", bill_number="HB77")
    other = types.SimpleNamespace(session_code="2027R", bill_number="HB78")
    gate = notifier._BillMuteGate()
    engine, db = await _db()
    try:
        recips = [f"{a}@example.com", f"{b}@example.com", "outside@example.org"]
        assert await gate.drop_muted(db, tk, row, recips) == recips[1:]
        assert await gate.drop_muted(db, tk, other, recips) == recips
        assert await gate.drop_muted(db, "org:org_elsewhere", row, recips) == recips
        assert await gate.user_muted(db, a, row) is False  # muted in the org, not personally
    finally:
        await db.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 6. Video SLA watch: a counted speaker-ID gap, not a fixed sentence
# ---------------------------------------------------------------------------


def test_speaker_gap_counts_unnamed_voices_and_segments():
    gap = video_sla_watch.speaker_gap({
        "segments": [
            {"diarization_label": "A", "speaker": {"name": "Pat Example"}},
            {"diarization_label": "A", "speaker": None},
            {"diarization_label": "B", "speaker": None},
            {"diarization_label": "C", "speaker": None},
            {"diarization_label": None, "speaker": None},
        ]
    })
    assert gap == video_sla_watch.SpeakerGap(voices=3, unnamed_voices=2, segments=5, unnamed_segments=4)
    assert gap.label() == "2 of 3 voices"
    provisional = video_sla_watch.speaker_gap({"segments": [{"text": "x"}, {"text": "y"}]})
    assert provisional.label() == "2 of 2 segments"


async def test_sla_alert_reports_the_counted_gap():
    from sqlalchemy.ext.asyncio import create_async_engine

    now = datetime.now(UTC)
    hid = f"h-{uuid.uuid4().hex[:8]}"
    stuck = [{
        "hearing_id": hid, "has_transcript": True, "has_video": False, "ingest_status": "provisional",
        "ingest_status_at": (now - timedelta(hours=5)).isoformat(),
        "date": (now - timedelta(hours=5)).date().isoformat(), "title": "Example Committee",
        "sliq_content_id": "123",
    }]
    sent: list = []
    asked: list = []

    async def post(payload, _idem, _s):
        sent.append(payload)
        return True, "re_1", None

    async def fetch(_s):
        return stuck

    async def gaps(_s, ids):
        asked.extend(ids)
        return {hid: video_sla_watch.SpeakerGap(voices=4, unnamed_voices=3, segments=120, unnamed_segments=90)}

    s = get_settings().model_copy(update={
        "video_sla_alert_enabled": True, "video_sla_alert_to": "ops@example.org",
        "resend_api_key": "re_test", "org_mail_kill": False, "video_sla_hours": 2.0,
        "video_sla_repeat_hours": 24.0, "video_sla_lookback_days": 14,
    })
    eng = create_async_engine(TEST_DB_URL)
    try:
        async with eng.connect() as conn:
            out = await video_sla_watch.run_watch(conn, s, now, fetch=fetch, post=post, fetch_gaps=gaps)
            await conn.execute(text("DELETE FROM video_sla_alerts WHERE hearing_id = :h"), {"h": hid})
            await conn.commit()
    finally:
        await eng.dispose()
    assert out["status"] == "sent" and asked == [hid]
    body = sent[0]["text"]
    assert "3 of 4 voices and 90 of 120 transcript segments have no speaker names" in body
    assert "unnamed speakers 3 of 4 voices" in body
    assert "3 of 4 voices" in sent[0]["html"]
    for dash in ("\u2013", "\u2014"):
        assert dash not in body and dash not in sent[0]["subject"]


def test_sla_alert_says_unknown_when_no_transcript_could_be_read():
    now = datetime.now(UTC)
    rows = [{"hearing_id": "h1", "title": "T", "date": date.today().isoformat(),
             "_since": now - timedelta(hours=3), "_gap": None}]
    r = video_sla_watch.render(rows, now, get_settings())
    assert "gap is unknown" in r.text and "unnamed speakers unknown" in r.text
