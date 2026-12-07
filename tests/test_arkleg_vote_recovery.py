"""Partial vote joins must remain repairable after the member roster catches up."""
import asyncio
from dataclasses import replace
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import insert, select, update

from legtrack_platform.models import Bill, BillAction, Legislator, LegislatorVote, Session
from legtrack_platform.workers.arkleg_vote_ingester import (
    _build_short_name_index,
    _discover_pending,
    _fetch_pending_vote,
    _persist_vote,
)
from legtrack_platform.workers.arkleg_votes import parse_vote_html


@pytest.mark.parametrize("first_error", [None, RuntimeError("source unavailable")])
@pytest.mark.parametrize(("day", "wait"), [(True, 300), (False, 900)])
async def test_vote_loop_polls_again_on_the_day_or_night_cadence(monkeypatch, first_error, day, wait):
    from legtrack_platform.workers import arkleg_vote_ingester as worker

    monkeypatch.setattr(worker.cadence, "is_day", lambda now=None: day)

    polls = AsyncMock(side_effect=[first_error, None])
    sleeps = []

    async def clock(seconds):
        sleeps.append(seconds)
        if len(sleeps) == 2:
            raise asyncio.CancelledError

    monkeypatch.setattr(worker, "poll_once", polls)
    monkeypatch.setattr(worker.asyncio, "sleep", clock)
    with pytest.raises(asyncio.CancelledError):
        await worker.main()
    assert polls.await_count == 2
    assert sleeps == [wait, wait]


async def seed_vote(db):
    # Official SB615 failure: 12 yeas, 17 nays, 4 present, 2 nonvoting.
    fixture = Path(__file__).resolve().parent / "fixtures/SB615-Senate-952.html"
    parsed = parse_vote_html(fixture.read_text(), source_url="https://www.arkleg.state.ar.us/Bills/Votes?id=SB615&rcs=952&chamber=Senate&ddBienniumSession=2025%2F2025R")
    sid, bid = uuid4(), uuid4()
    await db.execute(insert(Session).values(id=sid, code=f"test-{sid.hex[:8]}", year=2025,
                     name="Isolated replay", session_type="regular", jurisdiction="AR"))
    await db.execute(insert(Bill).values(id=bid, session_id=sid, bill_id="SB615", chamber="S", bill_type="SB", bill_number=615))
    await db.execute(insert(BillAction).values(bill_id=bid, chamber="S", arkleg_rcs="952", action_date=parsed.vote_date,
                     action_description="Read the third time and failed.", sequence=0))
    index = {}
    for member in parsed.members:
        lid = uuid4()
        await db.execute(insert(Legislator).values(id=lid, arkleg_member_id=lid.hex, full_name=member.short_name,
                         sponsor_name=member.short_name, chamber="S"))
        index[member.short_name.strip().lower()] = lid
    return bid, parsed, index


async def test_incomplete_vote_remains_discoverable(db):
    bid, parsed, index = await seed_vote(db)
    del index[parsed.members[0].short_name.strip().lower()]
    assert await _persist_vote(db, bill_uuid=bid, chamber="S", rcs="952", parsed=parsed, legislator_index=index) == (1, 34)
    pending = await _discover_pending(db)
    assert any(p["bill_uuid"] == bid for p in pending)


async def test_retry_repairs_missing_member_without_duplicate_header_or_rows(db):
    bid, parsed, index = await seed_vote(db)
    partial = dict(index)
    del partial[parsed.members[0].short_name.strip().lower()]
    assert await _persist_vote(db, bill_uuid=bid, chamber="S", rcs="952", parsed=parsed, legislator_index=partial) == (1, 34)
    assert await _persist_vote(db, bill_uuid=bid, chamber="S", rcs="952", parsed=parsed, legislator_index=index) == (0, 1)
    assert await _persist_vote(db, bill_uuid=bid, chamber="S", rcs="952", parsed=parsed, legislator_index=index) == (0, 0)
    assert not any(p["bill_uuid"] == bid for p in await _discover_pending(db))
    stored = (await db.execute(select(LegislatorVote.legislator_id))).scalars().all()
    assert set(index.values()) <= set(stored)


async def test_ambiguous_surname_is_not_assigned_to_arbitrary_member(db):
    suffix = uuid4().hex[:8]
    for first in ("A", "B"):
        lid = uuid4()
        await db.execute(insert(Legislator).values(id=lid, arkleg_member_id=lid.hex,
                         full_name=f"{first} {suffix}", last_name=suffix,
                         sponsor_name=f"{first}. {suffix}", chamber="S"))
    index = await _build_short_name_index(db)
    assert suffix not in index
    assert f"a. {suffix}" in index and f"b. {suffix}" in index


async def test_missing_action_chamber_is_resolved_only_from_matching_official_page(db, monkeypatch):
    bid, parsed, _ = await seed_vote(db)
    await db.execute(update(BillAction).where(BillAction.bill_id == bid).values(chamber=None))
    pending = [p for p in await _discover_pending(db) if p["bill_uuid"] == bid]
    assert len(pending) == 1
    # A House page with the same RCS on another date is not this Senate action.
    from datetime import timedelta

    from legtrack_platform.workers import arkleg_votes
    fetch = AsyncMock(side_effect=[replace(parsed, chamber="House", vote_date=parsed.vote_date - timedelta(days=1)), parsed])
    monkeypatch.setattr(arkleg_votes, "fetch_vote", fetch)
    item, found = await _fetch_pending_vote(pending[0], client=None)
    assert found is parsed and item["chamber"] == "S"
    assert fetch.await_count == 2
    # Never silently guess when both pages match the event instant.
    fetch.side_effect = [replace(parsed, chamber="House"), parsed]
    _, found = await _fetch_pending_vote(pending[0], client=None)
    assert found is None


async def test_retry_refuses_changed_source_tally(db):
    bid, parsed, index = await seed_vote(db)
    partial = dict(index)
    del partial[parsed.members[0].short_name.strip().lower()]
    await _persist_vote(db, bill_uuid=bid, chamber="S", rcs="952", parsed=parsed, legislator_index=partial)
    assert await _persist_vote(db, bill_uuid=bid, chamber="S", rcs="952",
                               parsed=replace(parsed, yeas=13), legislator_index=index) == (0, 0)


async def test_short_names_are_scoped_to_chamber_and_jurisdiction(db):
    name = f"Replay{uuid4().hex[:8]}"
    ids = {}
    for jurisdiction, chamber in [("AR", "H"), ("AR", "S"), ("MS", "S")]:
        lid = uuid4()
        ids[(jurisdiction, chamber)] = lid
        await db.execute(insert(Legislator).values(id=lid, arkleg_member_id=lid.hex,
                         full_name=name, sponsor_name=name, chamber=chamber, jurisdiction=jurisdiction))
    assert (await _build_short_name_index(db, "S"))[name.lower()] == ids[("AR", "S")]
    assert (await _build_short_name_index(db, "H"))[name.lower()] == ids[("AR", "H")]
