"""important_action emails, vote results, and chamber-aware amendments.

Seeds SB615 (2025R) exactly as ArkLeg recorded it: the action text, times,
roll-call numbers and tallies below are copied from the production
bill_actions and roll_call_votes rows. Each test uses its own bill number so
repeated runs against the shared test DB stay isolated.

Set ALERT_SAMPLE_DIR to write the rendered SB615 emails there for review.
Nothing is sent.
"""

from __future__ import annotations

import datetime
import json
import os
import types
import uuid
from pathlib import Path

import asyncpg
import pytest

from legtrack_platform.config import get_settings
from legtrack_platform.workers import notifier
from legtrack_platform.workers.alert_events import (
    emit_amendment_filed_events,
    emit_amendment_status_changed_events,
    emit_important_action_events,
    emit_vote_recorded_events,
)
from legtrack_platform.workers.arkleg_ingester import _refresh_amendment_status
from tests.conftest import TEST_DB_DSN

UTC = datetime.UTC


def _ts(text: str) -> datetime.datetime:
    return datetime.datetime.fromisoformat(text).replace(tzinfo=UTC)


# (action_date UTC, chamber, code, rcs, text). SB615 2025R, verbatim.
SB615_ACTIONS = [
    ("2025-04-02 22:12:49", "S", "Z1", None, "Filed"),
    ("2025-04-02 22:35:56", "S", "C2", None,
     "Read first time, rules suspended, read second time, referred to INSURANCE & COMMERCE - SENATE"),
    ("2025-04-03 18:29:28", "S", "C6AA", None,
     "Returned by the Committee with the recommendation that it Do Pass as amended, Amendment # 1"),
    ("2025-04-07 13:42:38", "S", "A1", None, "Placed on second reading for purpose of amendment."),
    ("2025-04-07 13:42:47", "S", "A3", None,
     "Amendment # 1 read the first time, rules suspended, read the second time and adopted, ordered engrossed."),
    ("2025-04-07 18:18:55", "S", "A4", None, "REPORTED CORRECTLY ENGROSSED"),
    ("2025-04-08 21:31:39", "S", "V2", "952", "Read the third time and failed."),
    ("2025-04-08 21:34:57", "S", "Z1", None,
     "Motion to Expunge the Vote by which SB615 failed. Motion Carried."),
    ("2025-04-09 19:41:13", "S", "M9", None, "Rules suspended."),
    ("2025-04-09 19:41:21", "S", "A1", None, "Placed on second reading for purpose of amendment."),
    ("2025-04-09 19:41:29", "S", "A3", None,
     "Amendment # 2 read the first time, rules suspended, read the second time and adopted, ordered engrossed."),
    ("2025-04-09 20:25:00", "S", "A4", None, "REPORTED CORRECTLY ENGROSSED"),
    ("2025-04-10 03:07:38", "S", "M9", None, "Rules suspended."),
    ("2025-04-10 03:08:03", "S", "V2", "1110", "Read the third time and failed."),
    ("2025-05-05 20:26:54", "S", "Z8", None, "Died on Senate Calendar at Sine Die adjournment."),
]
SB615_VOTES = [
    ("952", "2025-04-08 21:31:39", 12, 17, 4, 2, 0),
    ("1110", "2025-04-10 03:08:03", 12, 20, 0, 3, 0),
]
SB615_TITLE = "TO AMEND THE LAW CONCERNING ENERGY; AND TO REGULATE NONEXPORT FACILITIES."

# What a follower watching since before the committee hearing is emailed.
SB615_EXPECTED = [
    ("amendment_adopted", "Senate Amendment 1 adopted"),
    ("engrossed", "Engrossed: amended bill text is ready"),
    ("failed", "Failed in the Senate"),
    ("vote_expunged", "Failed vote expunged, so the bill can be voted on again"),
    ("rules_suspended", "Rules suspended in the Senate"),
    ("amendment_adopted", "Senate Amendment 2 adopted"),
    ("engrossed", "Engrossed: amended bill text is ready"),
    ("rules_suspended", "Rules suspended in the Senate"),
    ("failed", "Failed in the Senate"),
]


@pytest.fixture
def important_actions_on(monkeypatch):
    monkeypatch.setenv("IMPORTANT_ACTION_ALERTS_ENABLED", "true")
    # Wide window so the whole April 2025 run is in reach of one emitter call.
    monkeypatch.setenv("IMPORTANT_ACTION_MAX_AGE_HOURS", str(24 * 60))
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


async def _session(conn, code: str = "2025R", jurisdiction: str = "AR") -> uuid.UUID:
    row = await conn.fetchrow(
        "SELECT id FROM sessions WHERE code = $1 AND jurisdiction = $2", code, jurisdiction
    )
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, $2, 2025, 'regular', $2, $3)",
        sid, code, jurisdiction,
    )
    return sid


async def _seed_sb615(
    conn,
    *,
    watcher_since: str = "2025-04-01 00:00:00",
    jurisdiction: str = "AR",
    actions=SB615_ACTIONS,
    votes=SB615_VOTES,
) -> tuple[uuid.UUID, uuid.UUID, str, dict[str, uuid.UUID]]:
    """A uniquely numbered copy of SB615 with its actions and votes, tracked by
    a fresh user since `watcher_since`. Returns (bill, user, bill number,
    {action text + time: action id})."""
    run = uuid.uuid4().hex[:6]
    code = "2025R" if jurisdiction == "AR" else f"MS{run}"
    sid = await _session(conn, code, jurisdiction)
    number = f"SB9{int(run, 16) % 100000:05d}"
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1, $2, $3, 'S', 'SB', $4, $5, 'pending')",
        bid, sid, number, int(number[2:]), SB615_TITLE,
    )
    action_ids: dict[str, uuid.UUID] = {}
    for seq, (when, chamber, code_, rcs, desc) in enumerate(actions):
        aid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_code, "
            "action_description, sequence, arkleg_rcs) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
            aid, bid, _ts(when), chamber, code_, desc, seq, rcs,
        )
        action_ids[f"{when} {desc}"] = aid
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1, $2, $3)",
        uid, f"user_ia_{run}", f"ia_{run}@example.com",
    )
    await conn.execute(
        "INSERT INTO tracked_bills (user_id, bill_id, tag, created_at) VALUES ($1, $2, 'monitor', $3)",
        uid, bid, _ts(watcher_since),
    )
    for rcs, when, yeas, nays, present, nv, excused in votes:
        await conn.execute(
            "INSERT INTO roll_call_votes (id, bill_id, chamber, arkleg_rcs, vote_date, "
            "yeas, nays, present, non_voting, excused) VALUES ($1,$2,'S',$3,$4,$5,$6,$7,$8,$9)",
            uuid.uuid4(), bid, rcs, _ts(when), yeas, nays, present, nv, excused,
        )
    return bid, uid, number, action_ids


async def _events(conn, bill_id, event_type):
    rows = await conn.fetch(
        "SELECT payload FROM alert_events WHERE bill_id = $1 AND event_type = $2 ORDER BY seq",
        bill_id, event_type,
    )
    return [json.loads(r["payload"]) for r in rows]


def _row(event_type: str, payload: dict, bill_number: str):
    """An alert row as the notifier sees it, with the bill join."""
    return types.SimpleNamespace(
        event_type=event_type,
        payload=payload,
        bill_number=bill_number,
        chamber="S",
        title=SB615_TITLE,
        status="Died on Senate Calendar at Sine Die adjournment.",
        last_action_date=_ts("2025-05-05 20:26:54"),
        session_code="2025R",
    )


def _save_sample(name: str, subject: str, html: str, text_body: str) -> None:
    out = os.environ.get("ALERT_SAMPLE_DIR")
    if not out:
        return
    path = Path(out)
    path.mkdir(parents=True, exist_ok=True)
    (path / f"{name}.txt").write_text(f"Subject: {subject}\n\n{text_body}\n")
    (path / f"{name}.html").write_text(html)


# ---------------------------------------------------------------------------
# Emitter
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_flag_off_emits_nothing(db, monkeypatch):
    monkeypatch.delenv("IMPORTANT_ACTION_ALERTS_ENABLED", raising=False)
    get_settings.cache_clear()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn)
    finally:
        await conn.close()
    assert await emit_important_action_events(db, now=_ts("2025-04-11 00:00:00")) == 0
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _events(conn, bid, "important_action") == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_sb615_emails_each_important_action_once(db, important_actions_on):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn)
    finally:
        await conn.close()

    # The test DB is shared, so count this bill's rows, not the return value.
    now = _ts("2025-04-11 00:00:00")
    await emit_important_action_events(db, now=now)
    await db.commit()
    # Idempotent: the next poll adds nothing.
    await emit_important_action_events(db, now=now)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        events = await _events(conn, bid, "important_action")
    finally:
        await conn.close()
    assert [(e["kind"], e["label"]) for e in events] == SB615_EXPECTED
    expunge = events[3]
    assert expunge["action_description"] == (
        "Motion to Expunge the Vote by which SB615 failed. Motion Carried."
    )
    assert expunge["chamber"] == "S"
    assert expunge["action_code"] == "Z1"
    assert _ts("2025-04-08 21:34:57") == datetime.datetime.fromisoformat(expunge["action_date"])


@pytest.mark.asyncio
async def test_actions_older_than_the_window_never_fire(db, monkeypatch):
    """Turning the flag on must not replay a session's history."""
    monkeypatch.setenv("IMPORTANT_ACTION_ALERTS_ENABLED", "true")
    get_settings.cache_clear()  # default 72-hour window
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn)
    finally:
        await conn.close()
    try:
        # A month after the votes, nothing is in reach.
        await emit_important_action_events(db, now=_ts("2025-05-10 12:00:00"))
        await db.commit()
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            assert await _events(conn, bid, "important_action") == []
        finally:
            await conn.close()
        # 72h before 2025-04-10 12:00 reaches back to 04-07 12:00: the adoption
        # of Amendment 1 (04-07 13:42) is in, the committee report is not.
        await emit_important_action_events(db, now=_ts("2025-04-10 12:00:00"))
        await db.commit()
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            events = await _events(conn, bid, "important_action")
        finally:
            await conn.close()
        assert [(e["kind"], e["label"]) for e in events] == SB615_EXPECTED
    finally:
        get_settings.cache_clear()


@pytest.mark.asyncio
async def test_only_actions_after_the_watcher_started(db, important_actions_on):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn, watcher_since="2025-04-09 00:00:00")
    finally:
        await conn.close()
    await emit_important_action_events(db, now=_ts("2025-04-11 00:00:00"))
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        events = await _events(conn, bid, "important_action")
    finally:
        await conn.close()
    assert [(e["kind"], e["label"]) for e in events] == SB615_EXPECTED[4:]


@pytest.mark.asyncio
async def test_archive_imported_actions_never_fire(db, important_actions_on):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, _, _, action_ids = await _seed_sb615(conn)
        for aid in action_ids.values():
            await conn.execute(
                "INSERT INTO bill_action_import_baselines (action_id, source_sha256, source_uri) "
                "VALUES ($1, $2, 'test://archive')",
                aid, "0" * 64,
            )
    finally:
        await conn.close()
    await emit_important_action_events(db, now=_ts("2025-04-11 00:00:00"))
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _events(conn, bid, "important_action") == []
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_other_states_are_skipped(db, important_actions_on):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_sb615(conn, jurisdiction="MS")
    finally:
        await conn.close()
    # Rolled back by the session; the AR bills seeded by other tests may still
    # be in reach, so count this bill's events rather than the return value.
    await emit_important_action_events(db, now=_ts("2025-04-11 00:00:00"))
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        n = await conn.fetchval(
            "SELECT count(*) FROM alert_events e JOIN bills b ON b.id = e.bill_id "
            "JOIN sessions s ON s.id = b.session_id "
            "WHERE e.event_type = 'important_action' AND s.jurisdiction = 'MS'"
        )
    finally:
        await conn.close()
    assert n == 0


@pytest.mark.asyncio
async def test_vote_recorded_carries_the_result_from_the_action(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn)
    finally:
        await conn.close()
    await emit_vote_recorded_events(db)
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        events = await _events(conn, bid, "vote_recorded")
    finally:
        await conn.close()
    by_rcs = {e["arkleg_rcs"]: e for e in events}
    assert by_rcs["952"]["result"] == "failed"
    assert (by_rcs["952"]["yeas"], by_rcs["952"]["nays"]) == (12, 17)
    assert by_rcs["952"]["action_description"] == "Read the third time and failed."
    assert by_rcs["1110"]["result"] == "failed"


@pytest.mark.asyncio
async def test_vote_on_an_expunge_motion_gets_no_result(db):
    """'The vote by which X Failed to Pass was expunged' is the expunge
    motion's own roll call. Its outcome is not 'failed', so say nothing."""
    actions = [
        ("2025-04-08 21:31:39", "S", "V2", "952",
         "The vote by which SB443 Failed to Pass was expunged."),
    ]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn, actions=actions)
    finally:
        await conn.close()
    await emit_vote_recorded_events(db)
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        events = await _events(conn, bid, "vote_recorded")
    finally:
        await conn.close()
    by_rcs = {e["arkleg_rcs"]: e for e in events}
    assert by_rcs["952"]["result"] is None
    assert by_rcs["1110"]["result"] is None  # no action carries RCS 1110 here


# ---------------------------------------------------------------------------
# Rendered emails
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sb615_expunge_and_failed_vote_emails(db, important_actions_on):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, _, number, _ = await _seed_sb615(conn)
    finally:
        await conn.close()
    await emit_important_action_events(db, now=_ts("2025-04-11 00:00:00"))
    await emit_vote_recorded_events(db)
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        important = await _events(conn, bid, "important_action")
        votes = await _events(conn, bid, "vote_recorded")
    finally:
        await conn.close()

    expunge = next(e for e in important if e["kind"] == "vote_expunged")
    subject, html, text_body = notifier._render_email(
        _row("important_action", expunge, number), "reader@example.com"
    )
    assert subject.startswith(f"{number}: Failed vote expunged, so the bill can be voted on again")
    assert f"{number}: Failed vote expunged, so the bill can be voted on again" in text_body
    assert "What happened:" in text_body
    assert "Motion to Expunge the Vote by which SB615 failed. Motion Carried." in text_body
    # 21:34:57 UTC on Apr 8, 2025 is 4:34 PM Central (CDT).
    assert "Apr 8, 2025 4:34 PM CT" in text_body
    assert "Latest action" not in text_body
    assert "—" not in subject + text_body
    _save_sample("sb615-expunge", subject, html, text_body)

    first_vote = next(v for v in votes if v["arkleg_rcs"] == "952")
    subject, html, text_body = notifier._render_email(
        _row("vote_recorded", first_vote, number), "reader@example.com"
    )
    assert subject.startswith(f"{number}: Senate vote failed 12-17")
    assert f"{number}: Senate vote failed 12-17" in text_body
    assert "Read the third time and failed." in text_body
    assert "Apr 8, 2025 4:31 PM CT" in text_body
    assert "—" not in subject + text_body
    _save_sample("sb615-failed-vote", subject, html, text_body)

    # The failed vote as an important action reads the same way.
    failed = next(e for e in important if e["kind"] == "failed")
    subject, _, text_body = notifier._render_email(
        _row("important_action", failed, number), "reader@example.com"
    )
    assert f"{number}: Failed in the Senate" in text_body


def test_digest_item_shows_the_triggering_action():
    payload = {
        "action_id": str(uuid.uuid4()),
        "action_date": "2025-04-08T21:34:57+00:00",
        "action_description": "Motion to Expunge the Vote by which SB615 failed. Motion Carried.",
        "chamber": "S",
        "kind": "vote_expunged",
        "label": "Failed vote expunged, so the bill can be voted on again",
    }
    item = notifier._digest_item(_row("important_action", payload, "SB615"))
    _, _, per_event_text = notifier._render_email(
        _row("important_action", payload, "SB615"), "to@example.com"
    )
    assert item["headline"] in per_event_text
    assert item["group"] == "Floor and committee actions"


def test_headline_html_is_escaped():
    payload = {"label": "Re-referred to Budget & Finance", "action_description": "x"}
    _, html, _ = notifier._render_email(_row("important_action", payload, "SB1"), "to@example.com")
    assert "SB1: Re-referred to Budget &amp; Finance" in html


# ---------------------------------------------------------------------------
# Amendments: chamber-aware identity, URLs, recommended vs adopted
# ---------------------------------------------------------------------------


async def _amendment(conn, bill_id, chamber, number, status="filed", filed="2025-04-03"):
    aid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO amendments (id, bill_id, chamber, amendment_number, filed_date, status) "
        "VALUES ($1, $2, $3, $4, $5, $6)",
        aid, bill_id, chamber, number, datetime.date.fromisoformat(filed), status,
    )
    return aid


@pytest.mark.asyncio
async def test_house_and_senate_amendment_1_coexist(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn)
        await _amendment(conn, bid, "S", "1")
        await _amendment(conn, bid, "H", "1")
        with pytest.raises(asyncpg.UniqueViolationError):
            await _amendment(conn, bid, "S", "1")
    finally:
        await conn.close()

    await emit_amendment_filed_events(db)
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        events = await _events(conn, bid, "amendment_filed")
    finally:
        await conn.close()
    assert sorted((e["chamber"], e["amendment_number"]) for e in events) == [("H", "1"), ("S", "1")]


@pytest.mark.asyncio
async def test_committee_do_pass_as_amended_is_not_adoption(db):
    """SB615: the committee reported Amendment 1 on Apr 3 and the Senate
    adopted it on Apr 7. A House Amendment 1 on the same bill is untouched."""
    first_three = SB615_ACTIONS[:3]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn, actions=first_three)
        s1 = await _amendment(conn, bid, "S", "1")
        h1 = await _amendment(conn, bid, "H", "1")
    finally:
        await conn.close()

    derived = await _refresh_amendment_status(db, [bid])
    assert derived == {s1: "recommended"}
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        when, chamber, code, _, desc = SB615_ACTIONS[4]
        await conn.execute(
            "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_code, "
            "action_description, sequence) VALUES ($1,$2,$3,$4,$5,$6,4)",
            uuid.uuid4(), bid, _ts(when), chamber, code, desc,
        )
    finally:
        await conn.close()
    derived = await _refresh_amendment_status(db, [bid])
    assert derived == {s1: "adopted"}
    await db.commit()
    assert h1 not in derived


@pytest.mark.asyncio
async def test_status_change_is_tracked_per_chamber(db):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, *_ = await _seed_sb615(conn, actions=[])
        await _amendment(conn, bid, "S", "1")
        await _amendment(conn, bid, "H", "1")
    finally:
        await conn.close()
    await emit_amendment_status_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "UPDATE amendments SET status = 'adopted' WHERE bill_id = $1 AND chamber = 'S'", bid
        )
    finally:
        await conn.close()
    await emit_amendment_status_changed_events(db)
    await db.commit()
    await emit_amendment_status_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        events = await _events(conn, bid, "amendment_status_changed")
    finally:
        await conn.close()
    assert [(e["chamber"], e["new_status"]) for e in events if not e.get("baseline")] == [
        ("S", "adopted")
    ]


def test_amendment_filed_email_links_the_chamber_pdf():
    payload = {"amendment_number": "2", "chamber": "S", "filed_date": "2025-04-09"}
    subject, html, text_body = notifier._render_email(
        _row("amendment_filed", payload, "SB615"), "to@example.com"
    )
    assert "SB615: Amendment 2 filed" in text_body
    assert subject.startswith("SB615: Amendment 2 filed")
    url = (
        "https://www.arkleg.state.ar.us/Home/FTPDocument?path="
        "%2FAMEND%2F2025R%2FPublic%2FSB615-S2.pdf"
    )
    assert f"Read the amendment: {url}" in text_body
    assert "Read the amendment" in html


# ---------------------------------------------------------------------------
# SB615 replay: one poll per action, in ArkLeg's order
# ---------------------------------------------------------------------------

# Amendment rows appear on the poll that first sees their filing date.
SB615_AMENDMENTS = [("S", "1", "2025-04-03"), ("S", "2", "2025-04-09")]

# Every alert row the replay produces, as (event type, first line of the
# rendered email), in order. amendment_status_changed is a feed event and is
# never emailed, so it renders with the fallback headline. Before this change
# the list differed in four ways: no failed / expunged / rules-suspended /
# engrossed emails, "SB615: amendment_filed" as a headline, Amendment 1 set to
# adopted on Apr 3 by the committee report, and vote emails without "failed".
SB615_REPLAY = [
    ("amendment_filed", "{n}: Amendment 1 filed (pending adoption)"),
    ("amendment_status_changed", "{n}: Amendment status changed"),
    ("amendment_status_changed", "{n}: Amendment status changed"),
    ("important_action", "{n}: Senate Amendment 1 adopted"),
    ("important_action", "{n}: Engrossed: amended bill text is ready"),
    ("important_action", "{n}: Failed in the Senate"),
    ("vote_recorded", "{n}: Senate vote failed 12-17"),
    ("important_action", "{n}: Failed vote expunged, so the bill can be voted on again"),
    ("amendment_filed", "{n}: Amendment 2 filed (pending adoption)"),
    ("important_action", "{n}: Rules suspended in the Senate"),
    ("amendment_status_changed", "{n}: Amendment status changed"),
    ("important_action", "{n}: Senate Amendment 2 adopted"),
    ("important_action", "{n}: Engrossed: amended bill text is ready"),
    ("important_action", "{n}: Rules suspended in the Senate"),
    ("important_action", "{n}: Failed in the Senate"),
    ("vote_recorded", "{n}: Senate vote failed 12-20"),
]


@pytest.mark.asyncio
async def test_sb615_replay_poll_by_poll(db, important_actions_on):
    """Feed SB615's actions in one at a time, as the 15-minute poll would see
    them, and run the same derivation and emitters the ingester runs. The
    regression test for the Bar demo: amendment identity and status, the
    amendment headline, important-action emails and vote results together."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, _, number, _ = await _seed_sb615(conn, actions=[], votes=[])
    finally:
        await conn.close()

    votes = {rcs: v for rcs, *v in SB615_VOTES}
    pending_amendments = list(SB615_AMENDMENTS)
    timeline: list[tuple[str, str, str]] = []
    last_seq = 0
    for seq, (when, chamber, code, rcs, desc) in enumerate(SB615_ACTIONS):
        at = _ts(when)
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            while pending_amendments and pending_amendments[0][2] <= when[:10]:
                a_chamber, a_number, filed = pending_amendments.pop(0)
                await _amendment(conn, bid, a_chamber, a_number, filed=filed)
            await conn.execute(
                "INSERT INTO bill_actions (id, bill_id, action_date, chamber, action_code, "
                "action_description, sequence, arkleg_rcs) VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
                uuid.uuid4(), bid, at, chamber, code, desc, seq, rcs,
            )
            if rcs:
                v_when, yeas, nays, present, nv, excused = votes[rcs]
                await conn.execute(
                    "INSERT INTO roll_call_votes (id, bill_id, chamber, arkleg_rcs, vote_date, "
                    "yeas, nays, present, non_voting, excused) "
                    "VALUES ($1,$2,'S',$3,$4,$5,$6,$7,$8,$9)",
                    uuid.uuid4(), bid, rcs, _ts(v_when), yeas, nays, present, nv, excused,
                )
        finally:
            await conn.close()

        poll_at = at + datetime.timedelta(minutes=15)
        await _refresh_amendment_status(db, [bid])
        await emit_amendment_filed_events(db)
        await emit_amendment_status_changed_events(db)
        await emit_important_action_events(db, now=poll_at)
        await emit_vote_recorded_events(db)
        await db.commit()

        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            rows = await conn.fetch(
                "SELECT seq, event_type, payload FROM alert_events "
                "WHERE bill_id = $1 AND seq > $2 ORDER BY seq",
                bid, last_seq,
            )
        finally:
            await conn.close()
        for r in rows:
            last_seq = r["seq"]
            _, _, text_body = notifier._render_email(
                _row(r["event_type"], json.loads(r["payload"]), number), "reader@example.com"
            )
            timeline.append((r["event_type"], notifier._digest_item(_row(r["event_type"], json.loads(r["payload"]), number))["headline"], when))

    out = os.environ.get("ALERT_SAMPLE_DIR")
    if out:
        Path(out).mkdir(parents=True, exist_ok=True)
        (Path(out) / "sb615-replay.txt").write_text(
            "\n".join(f"{w} UTC  {t:26} {h}" for t, h, w in timeline) + "\n"
        )
    assert [(t, h) for t, h, _ in timeline] == [
        (t, h.format(n=number)) for t, h in SB615_REPLAY
    ]


@pytest.mark.asyncio
async def test_migration_stamps_chamber_on_old_amendment_events(db):
    """Events emitted before amendments had a chamber key get the chamber of
    the amendment they were about, so the chamber-aware emitters treat them
    as already sent."""
    import importlib.util

    path = Path(__file__).resolve().parents[1] / "alembic" / "versions" / "20261028b_amend_chamber_alerts.py"
    spec = importlib.util.spec_from_file_location("_rev_20261028b", path)
    rev = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(rev)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, uid, _, _ = await _seed_sb615(conn, actions=[], votes=[])
        await _amendment(conn, bid, "S", "1")
        await conn.execute(
            "INSERT INTO alert_events (user_id, bill_id, event_type, payload, dispatched_at) "
            "VALUES ($1, $2, 'amendment_filed', $3::jsonb, now())",
            uid, bid, json.dumps({"amendment_number": "1", "filed_date": "2025-04-03"}),
        )
        await conn.execute(rev.STAMP_AMENDMENT_EVENT_CHAMBER_SQL)
        events = await _events(conn, bid, "amendment_filed")
    finally:
        await conn.close()
    assert [e.get("chamber") for e in events] == ["S"]
    # And the emitter now sees that amendment as already announced.
    await emit_amendment_filed_events(db)
    await db.commit()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert len(await _events(conn, bid, "amendment_filed")) == 1
    finally:
        await conn.close()
