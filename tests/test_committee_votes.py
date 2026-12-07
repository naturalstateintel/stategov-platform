"""Committee votes and motion outcomes (B-08, StateGov F-123).

Storage: `save_committee_actions` replaces a hearing's actions as a set
(re-runs never duplicate), refuses uncited or malformed actions, defaults
committee name / date / session from the meeting, and never lets an action
land on a same-numbered bill from another session.

Read side: bill detail and hearing detail both carry `committee_actions` in
the exact F-123 shape, `[]` when there are none.
"""

from __future__ import annotations

import random
import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.committee_votes import clean_action, save_committee_actions
from legtrack_platform.models import CommitteeAction
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

F123_KEYS = {
    "hearing_id", "bill_id", "committee_name", "date", "motion_type", "outcome",
    "vote_type", "yeas", "nays", "named_nays", "start_ms", "cited_segs",
}


async def _seed(*, sessions: int = 1, committee: str = "House Revenue & Taxation") -> dict:
    """One committee meeting on 2027-02-10 (AR local) and the same bill number
    in `sessions` sessions (the first is the 2027 one)."""
    run = uuid.uuid4().hex[:8]
    # A jurisdiction of its own keeps these rows out of every AR-scoped test
    # that shares the database; session codes keep the real "2027R" form
    # because other tests read any session's code as a year.
    juris = f"Z{run[:6]}"
    number = random.randint(1000, 9999)
    measure = f"HB{number}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sess_ids, codes, bill_ids = [], [], []
        for i in range(sessions):
            year = 2027 - i * 2
            sid, code = uuid.uuid4(), f"{year}R"
            await conn.execute(
                "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name, start_date) "
                "VALUES ($1,$2,$3,$4,'regular',$5,$6)",
                sid, juris, code, year, f"{year} Regular Session", date(year, 1, 11),
            )
            bid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
                "VALUES ($1,$2,$3,'H','HB',$4,$5,'pending')",
                bid, sid, measure, number, f"An act {run}",
            )
            sess_ids.append(sid)
            codes.append(code)
            bill_ids.append(bid)
        cid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,'H')",
            cid, sess_ids[0], f"CV{run}", committee,
        )
        mid = uuid.uuid4()
        # 03:30 UTC on Feb 11 is 21:30 Chicago on Feb 10: the AR-local day wins.
        await conn.execute(
            "INSERT INTO scheduled_meetings (id, jurisdiction, arkleg_meeting_id, committee_id, meeting_date, is_legislative) "
            "VALUES ($1,$2,$3,$4,$5,true)",
            mid, juris, f"CV{run}", cid, datetime(2027, 2, 11, 3, 30, tzinfo=UTC),
        )
    finally:
        await conn.close()
    return {"meeting": mid, "measure": measure, "codes": codes, "bills": bill_ids, "committee": committee}


def _action(measure: str, **over) -> dict:
    a = {
        "hearing_id": None,
        "bill_id": measure,
        "committee_name": None,
        "date": None,
        "motion_type": "do_pass",
        "outcome": "passed",
        "vote_type": "roll_call",
        "yeas": 8,
        "nays": 2,
        "named_nays": ["Rep. Pat Example"],
        "start_ms": 142000,
        "cited_segs": [12, 13],
    }
    a.update(over)
    return a


async def _save(meeting, actions, **kw):
    engine = create_async_engine(TEST_DB_URL, future=True)
    try:
        async with async_sessionmaker(engine, expire_on_commit=False)() as s:
            return await save_committee_actions(s, meeting, actions, **kw)
    finally:
        await engine.dispose()


async def _count(meeting) -> int:
    engine = create_async_engine(TEST_DB_URL, future=True)
    try:
        async with async_sessionmaker(engine)() as s:
            return (
                await s.execute(
                    select(func.count()).select_from(CommitteeAction).where(CommitteeAction.hearing_id == meeting)
                )
            ).scalar_one()
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# clean_action: the second line of defense
# ---------------------------------------------------------------------------


def test_clean_action_refuses_uncited_and_unknown_motion() -> None:
    assert clean_action(_action("HB1001", cited_segs=[])) is None
    assert clean_action(_action("HB1001", cited_segs=None)) is None
    assert clean_action(_action("HB1001", cited_segs=[1, "x"])) is None
    assert clean_action(_action("HB1001", cited_segs=[-1])) is None
    assert clean_action(_action("HB1001", cited_segs=[2**40])) is None
    assert clean_action(_action("HB1001", motion_type="filibuster")) is None
    assert clean_action(_action("not a bill")) is None


def test_clean_action_normalizes_fields() -> None:
    c = clean_action(_action("hb 01001", outcome="??", vote_type="shout", yeas=-1, nays=2.5,
                             named_nays=["Rep.  Pat   Example", "Rep. Pat Example", 7, ""],
                             cited_segs=[13, 12, 12], start_ms=-5, date="2027-02-10"))
    assert c is not None
    assert c["bill_id"] == "HB1001"
    assert c["outcome"] == "other"
    assert c["vote_type"] is None
    assert c["yeas"] is None and c["nays"] is None
    assert c["named_nays"] == ["Rep. Pat Example"]
    assert c["cited_segs"] == [12, 13]
    assert c["start_ms"] is None
    assert c["action_date"] == date(2027, 2, 10)


# ---------------------------------------------------------------------------
# save_committee_actions
# ---------------------------------------------------------------------------


async def test_save_is_idempotent_and_replaces_as_a_set() -> None:
    s = await _seed()
    actions = [
        _action(s["measure"]),
        _action(s["measure"], motion_type="amend", outcome="passed", vote_type="voice",
                yeas=None, nays=None, named_nays=[], start_ms=90000, cited_segs=[9]),
    ]
    saved = await _save(s["meeting"], actions)
    assert len(saved) == 2
    await _save(s["meeting"], actions)
    await _save(s["meeting"], actions)
    assert await _count(s["meeting"]) == 2

    # A re-run with fewer actions replaces, never appends.
    await _save(s["meeting"], actions[:1])
    assert await _count(s["meeting"]) == 1

    # Duplicates inside one batch collapse.
    await _save(s["meeting"], [actions[0], dict(actions[0])])
    assert await _count(s["meeting"]) == 1

    await _save(s["meeting"], [])
    assert await _count(s["meeting"]) == 0


async def test_save_defaults_from_meeting_and_resolves_session() -> None:
    s = await _seed(sessions=2)
    saved = await _save(s["meeting"], [_action(s["measure"])])
    row = saved[0]
    assert row.committee_name == s["committee"]
    # AR-local meeting day, not the UTC day.
    assert row.action_date == date(2027, 2, 10)
    # The 2027 session, not the 2025 one that has the same bill number.
    assert row.session_code == s["codes"][0]


async def test_save_keeps_explicit_fields() -> None:
    s = await _seed()
    saved = await _save(
        s["meeting"],
        [_action(s["measure"], committee_name="Senate Judiciary", date="2027-02-09", session_code=s["codes"][0])],
    )
    assert saved[0].committee_name == "Senate Judiciary"
    assert saved[0].action_date == date(2027, 2, 9)


async def test_save_unknown_bill_gets_no_session() -> None:
    s = await _seed()
    saved = await _save(s["meeting"], [_action("SB9")])
    assert saved[0].session_code is None


async def test_save_unknown_hearing_raises() -> None:
    with pytest.raises(LookupError):
        await _save(uuid.uuid4(), [_action("HB1001")])


async def test_failed_swap_keeps_prior_actions() -> None:
    s = await _seed()
    await _save(s["meeting"], [_action(s["measure"])])
    # A session code longer than the column makes the insert fail after the
    # delete; the delete must roll back with it.
    with pytest.raises(DBAPIError):
        await _save(s["meeting"], [_action(s["measure"], session_code="x" * 40)])
    assert await _count(s["meeting"]) == 1


async def test_meeting_delete_cascades() -> None:
    s = await _seed()
    await _save(s["meeting"], [_action(s["measure"])])
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM scheduled_meetings WHERE id=$1", s["meeting"])
    finally:
        await conn.close()
    assert await _count(s["meeting"]) == 0


# ---------------------------------------------------------------------------
# API exposure
# ---------------------------------------------------------------------------


async def test_bill_detail_exposes_committee_actions(endpoint_client) -> None:
    s = await _seed(sessions=2)
    await _save(s["meeting"], [
        _action(s["measure"]),
        _action(s["measure"], motion_type="amend", vote_type="voice", yeas=None, nays=None,
                named_nays=[], start_ms=90000, cited_segs=[9]),
    ])

    r = endpoint_client.get(f"/api/bills/{s['bills'][0]}")
    assert r.status_code == 200, r.text
    got = r.json()["committee_actions"]
    assert [a["motion_type"] for a in got] == ["amend", "do_pass"]
    assert all(set(a) == F123_KEYS for a in got)
    assert got[1] == {
        "hearing_id": str(s["meeting"]),
        "bill_id": s["measure"],
        "committee_name": s["committee"],
        "date": "2027-02-10",
        "motion_type": "do_pass",
        "outcome": "passed",
        "vote_type": "roll_call",
        "yeas": 8,
        "nays": 2,
        "named_nays": ["Rep. Pat Example"],
        "start_ms": 142000,
        "cited_segs": [12, 13],
    }

    # Same measure number in the older session: none of these actions.
    r = endpoint_client.get(f"/api/bills/{s['bills'][1]}")
    assert r.status_code == 200, r.text
    assert r.json()["committee_actions"] == []


async def test_bill_detail_empty_committee_actions(endpoint_client) -> None:
    s = await _seed()
    r = endpoint_client.get(f"/api/bills/{s['bills'][0]}")
    assert r.status_code == 200, r.text
    assert r.json()["committee_actions"] == []


async def test_hearing_detail_exposes_committee_actions(endpoint_client) -> None:
    s = await _seed()
    r = endpoint_client.get(f"/api/hearings/{s['meeting']}")
    assert r.status_code == 200, r.text
    assert r.json()["committee_actions"] == []

    await _save(s["meeting"], [
        _action(s["measure"], start_ms=300000, cited_segs=[30]),
        _action(s["measure"], motion_type="amend", start_ms=90000, cited_segs=[9]),
    ])
    r = endpoint_client.get(f"/api/hearings/{s['meeting']}")
    assert r.status_code == 200, r.text
    got = r.json()["committee_actions"]
    assert [a["start_ms"] for a in got] == [90000, 300000]
    assert all(set(a) == F123_KEYS for a in got)
    assert all(a["hearing_id"] == str(s["meeting"]) for a in got)
