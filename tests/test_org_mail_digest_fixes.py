"""Exercise the event outbox and the mail readers against PostgreSQL."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from sqlalchemy import text

from legtrack_platform.org_mail import agenda, jobs, templates
from legtrack_platform.workers import alert_events, notifier
from tests.test_org_mail import _run, _sql
from tests.test_org_mail_agenda import MEETING, meeting
from tests.test_org_mail_evening import BEFORE, EVE, build, event, personal

pytestmark = pytest.mark.asyncio


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({}, None),
        ({"yeas": None, "nays": None}, None),
        ({"yeas": 0, "nays": 0, "result": "unknown"}, None),
        ({"yeas": 0, "nays": 0, "result": None}, None),
        ({"yeas": True, "nays": 1}, None),
        ({"yeas": "74", "nays": 18}, None),
        ({"yeas": -1, "nays": 8}, None),
        ({"yeas": 0, "nays": 0, "result": "passed"}, "House vote, passed"),
        ({"yeas": None, "nays": 1, "result": "failed"}, "House vote, failed"),
        ({"yeas": 74, "nays": 18, "result": "passed"}, "House vote, 74 yeas, 18 nays, passed"),
        ({"yeas": 0, "nays": 18}, "House vote, 0 yeas, 18 nays"),
        ({"yeas": 74, "nays": 18, "baseline": True}, None),
    ],
)
async def test_floor_vote_digest(payload, expected):
    seed, owner, subscription = await personal(_run())
    payload["chamber"] = "H"
    await event(owner, subscription, seed["bill"], "vote_recorded", payload, BEFORE)
    digest = await build(owner, seed["clerk"], EVE)
    assert [line.text for bill in digest.bills for line in bill.lines] == (
        [expected] if expected else []
    )
    parts = notifier._bill_event_parts(SimpleNamespace(payload=payload), "vote_recorded")
    assert all("0-0" not in part for part in parts)


async def test_import_baseline_excluded_from_evening_and_weekly(db):
    seed, owner, subscription = await personal(_run())
    aid = uuid4()
    await _sql(
        "INSERT INTO bill_actions (id,bill_id,action_date,action_description,sequence) "
        "VALUES ($1,$2,$3,'Historical action',1)",
        aid,
        seed["bill"],
        BEFORE,
    )
    await _sql(
        "INSERT INTO bill_action_import_baselines(action_id,source_sha256,source_uri) "
        "VALUES ($1,repeat('0',64),'fixture')",
        aid,
    )
    await event(
        owner,
        subscription,
        seed["bill"],
        "action_added",
        {"action_id": str(aid), "action_description": "Historical action"},
        BEFORE,
    )
    assert (await build(owner, seed["clerk"], EVE)).empty
    assert await jobs.week_of(db, [seed["key"]], BEFORE.date(), EVE.date(), None) == ([], 1)


async def hits(db, owner):
    return await agenda.agenda_hits(db, [owner], BEFORE - timedelta(hours=1), EVE, BEFORE)


@pytest.mark.parametrize(
    ("kind", "payload", "count", "position"),
    [
        ("hearing_scheduled", {"item_order": 10003}, 1, 3),
        ("hearing_scheduled", {"item_order": 0}, 1, None),
        ("agenda_changed", {"position_on_agenda": 10003}, 1, 3),
        ("agenda_changed", {"baseline": True}, 0, None),
        ("hearing_scheduled", {"baseline": True}, 0, None),
        ("agenda_changed", {"is_deferred": True}, 0, None),
        ("agenda_changed", {"is_deferred": True, "pulled_from_deferred": True}, 1, None),
    ],
)
async def test_historical_agenda_payload(db, kind, payload, count, position):
    seed, owner, subscription = await personal(_run())
    cid, mid = await meeting(seed)
    payload.update(committee_id=str(cid), meeting_id=str(mid), change="added")
    await event(owner, subscription, seed["bill"], kind, payload, BEFORE)
    found = await hits(db, owner)
    assert [h.item.position for h in found] == [position] * count
    if found:
        meta = templates._agenda_meta(found[0].item)
        assert [s for s in meta if s.startswith("Item ")] == (
            [f"Item {position} on the agenda"] if position else []
        )


async def test_live_rank_overrides_payload_and_baseline_removal(db):
    seed, owner, subscription = await personal(_run())
    cid, mid = await meeting(seed)
    payload = {
        "committee_id": str(cid),
        "meeting_id": str(mid),
        "change": "added",
        "position_on_agenda": 999,
        "pulled_from_deferred": True,
    }
    await event(owner, subscription, seed["bill"], "agenda_changed", payload, BEFORE)
    await event(
        owner,
        subscription,
        seed["bill"],
        "agenda_changed",
        {**payload, "baseline": True, "change": "removed"},
        BEFORE,
    )
    await _sql(
        "INSERT INTO committee_agendas(id,committee_id,meeting_date,item_order,bill_id,is_deferred) "
        "VALUES (gen_random_uuid(),$1,$2,0,NULL,false),(gen_random_uuid(),$1,$2,1,NULL,true),(gen_random_uuid(),$1,$2,10003,$3,false)",
        cid,
        MEETING,
        seed["bill"],
    )
    [hit] = await hits(db, owner)
    assert hit.item.position == 2
    rendered = templates.agenda_email(
        [templates.AgendaGroup("list", "Example", [hit.item])],
        to="reader@example.com",
        org_name=None,
        change_url=None,
        change_note=None,
    )
    for body in (rendered.text, rendered.html):
        assert "Item 2 on the agenda" in body
    await _sql("UPDATE committee_agendas SET is_deferred=true WHERE bill_id=$1", seed["bill"])
    assert await hits(db, owner) == []


@pytest.mark.parametrize(
    ("day", "location", "description"),
    [(25, "IT Training Room", "Committee meeting"), (26, "Room A", "KIRTI TESTING")],
)
async def test_december_placeholder_agenda_is_hidden(db, day, location, description):
    seed, owner, subscription = await personal(_run())
    cid, mid = await meeting(seed, when=MEETING.replace(month=12, day=day))
    await _sql(
        "UPDATE scheduled_meetings SET location=$2, description=$3 WHERE id=$1",
        mid,
        location,
        description,
    )
    await event(
        owner,
        subscription,
        seed["bill"],
        "hearing_scheduled",
        {"meeting_id": str(mid), "committee_id": str(cid)},
        BEFORE,
    )
    assert await hits(db, owner) == []


async def test_emitters_use_live_rank_and_skip_empty_roll_calls(db):
    seed, owner, _ = await personal(_run())
    when = datetime.now(UTC) + timedelta(days=1)
    cid, mid = await meeting(seed, when=when)
    bid = seed["bill"]
    await _sql(
        "INSERT INTO committee_agendas(id,committee_id,meeting_date,item_order,bill_id,is_deferred) "
        "VALUES (gen_random_uuid(),$1,$2,0,NULL,true),(gen_random_uuid(),$1,$2,1,NULL,false),(gen_random_uuid(),$1,$2,10003,$3,false)",
        cid,
        when,
        bid,
    )
    await _sql(
        "INSERT INTO agenda_snapshots(id,meeting_id,source,bill_ids,captured_at) "
        "VALUES (gen_random_uuid(),$1,'ftp','[]',now()-interval '2 minutes'),(gen_random_uuid(),$1,'ftp',$2::jsonb,now())",
        mid,
        json.dumps([str(bid)]),
    )
    await _sql(
        "INSERT INTO roll_call_votes(id,bill_id,chamber,arkleg_rcs,yeas,nays,present,non_voting,excused) "
        "VALUES (gen_random_uuid(),$1,'H','1',0,0,0,0,0),(gen_random_uuid(),$1,'H','2',0,7,0,0,0),(gen_random_uuid(),$1,'H','3',0,0,0,0,0)",
        bid,
    )
    await _sql(
        "INSERT INTO bill_actions(id,bill_id,action_date,sequence,chamber,arkleg_rcs,action_description) "
        "VALUES (gen_random_uuid(),$1,now(),1,'H','3','Passed')",
        bid,
    )

    await _sql(
        "INSERT INTO roll_call_votes(id,bill_id,chamber,arkleg_rcs,yeas,nays,present,non_voting,excused) "
        "VALUES (gen_random_uuid(),$1,'H','4',70,12,0,0,0)",
        bid,
    )
    archive_id = uuid4()
    await _sql(
        "INSERT INTO bill_actions(id,bill_id,action_date,sequence,chamber,arkleg_rcs,action_description) "
        "VALUES ($1,$2,now(),2,'H','4','Passed')",
        archive_id,
        bid,
    )
    await _sql(
        "INSERT INTO bill_action_import_baselines(action_id,source_sha256,source_uri) "
        "VALUES ($1,repeat('0',64),'fixture')",
        archive_id,
    )

    await alert_events.emit_alert_events(db)
    await alert_events.emit_vote_recorded_events(db)
    rows = (
        await db.execute(
            text(
                "SELECT event_type,payload FROM alert_events "
                "WHERE tenant_key=:owner AND bill_id=:bid"
            ),
            {"owner": owner, "bid": bid},
        )
    ).all()
    assert sorted(p["arkleg_rcs"] for kind, p in rows if kind == "vote_recorded") == ["2", "3"]
    assert [
        (p["item_order"], p["position_on_agenda"])
        for kind, p in rows
        if kind == "hearing_scheduled"
    ] == [(2, 2)]
    assert [p["position_on_agenda"] for kind, p in rows if kind == "agenda_changed"] == [2]
