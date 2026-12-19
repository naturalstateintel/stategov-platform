"""A signed-in StateGov One reader's saved state and alert inbox.

- A follow group keeps its own fields (goals, dismissed suggestions, skipped
  words, the app's copy) across devices, even with no follows in it.
- A group that never sent those fields (a Floor client) reads as before.
- Following a committee through /api/follows makes an agenda change on that
  committee reach the person's inbox (GET /api/me/alerts), with the meeting
  and the group it came through, and read state shared across devices.
- A group whose alert setting is Off keeps its alerts out of the inbox.
"""

import datetime
import json
import uuid

import asyncpg
import pytest

from legtrack_platform.api import follows
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.main import app
from legtrack_platform.workers.alert_events import emit_hearing_follow_events
from tests.conftest import TEST_DB_DSN

UTC = datetime.UTC
# The conftest test_user, which endpoint_client signs /api/me/* in as.
TEST_CLERK_ID = "user_test_123"


@pytest.fixture
def as_caller(endpoint_client, monkeypatch):
    who: dict = {}

    async def _claims() -> dict:
        return dict(who)

    async def _no_members(_org):
        return None

    monkeypatch.setattr(follows, "clerk_org_member_ids", _no_members)
    app.dependency_overrides[get_clerk_claims] = _claims

    def set_caller(sub: str):
        who.clear()
        who["sub"] = sub
        return endpoint_client

    yield set_caller
    app.dependency_overrides.pop(get_clerk_claims, None)


def _group(body: dict, gid: str) -> dict | None:
    return next((g for g in body["groups"] if g["id"] == gid), None)


def test_group_fields_round_trip_and_survive_item_writes(as_caller):
    c = as_caller(f"user_sync_{uuid.uuid4().hex[:8]}")
    gid = "my-test1"
    state = {"id": gid, "name": "Corrections", "bills": ["2027R:HB1001"], "at": 1}
    r = c.put(
        f"/api/follows/groups/{gid}",
        json={
            "label": "Corrections",
            "items": [],
            "goals": ["Prison  staffing", "Prison staffing", "Parole reform"],
            "dismissed": ["2027R:HB1002"],
            "muted_terms": ["county"],
            "app_state": state,
        },
    )
    assert r.status_code == 200, r.text
    g = _group(c.get("/api/follows").json(), gid)
    assert g is not None, "an empty group with its own fields is kept"
    assert g["label"] == "Corrections"
    assert g["items"] == []
    assert g["goals"] == ["Prison staffing", "Parole reform"]
    assert g["dismissed"] == ["2027R:HB1002"]
    assert g["muted_terms"] == ["county"]
    assert g["app_state"] == state
    first = g["updated_at"]
    assert first

    # A write that only renames leaves the stored fields alone.
    r = c.put(f"/api/follows/groups/{gid}", json={"label": "Prisons", "items": []})
    assert r.status_code == 200, r.text
    g = _group(c.get("/api/follows").json(), gid)
    assert g["label"] == "Prisons"
    assert g["goals"] == ["Prison staffing", "Parole reform"]
    assert g["app_state"] == state

    r = c.delete(f"/api/follows/groups/{gid}")
    assert r.status_code == 200
    assert _group(c.get("/api/follows").json(), gid) is None


def test_group_without_fields_reads_as_before(as_caller):
    c = as_caller(f"user_sync_{uuid.uuid4().hex[:8]}")
    r = c.put("/api/follows/groups/floor-client", json={"label": "Client", "items": []})
    assert r.status_code == 200
    body = c.get("/api/follows").json()
    assert _group(body, "floor-client") is None


def test_app_state_is_capped(as_caller):
    c = as_caller(f"user_sync_{uuid.uuid4().hex[:8]}")
    r = c.put(
        "/api/follows/groups/my-big",
        json={"items": [], "app_state": {"x": "y" * (follows.MAX_APP_STATE_BYTES + 10)}},
    )
    assert r.status_code == 413


async def _seed_committee_meeting(conn) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    run = uuid.uuid4().hex[:8]
    sess, comm, meet = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
        sess, f"SY{run}", 2026, "regular", "Sync Test Session",
    )
    await conn.execute(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,$4,$5)",
        comm, sess, f"SY{run}", f"Judiciary Sync Test {run}", "H",
    )
    await conn.execute(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date) "
        "VALUES ($1,$2,$3,$4)",
        meet, f"SY{run}", comm,
        datetime.datetime.now(UTC) + datetime.timedelta(days=3),
    )
    return sess, comm, meet


async def _agenda_change(conn, sess: uuid.UUID, meet: uuid.UUID, n: int) -> uuid.UUID:
    """An agenda that gains one bill, both captures after the follow."""
    bill = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,'H','HB',$4,'Inbox test bill')",
        bill, sess, f"HB{n}", n,
    )
    now = datetime.datetime.now(UTC)
    await conn.execute(
        "INSERT INTO agenda_snapshots (meeting_id, bill_ids, captured_at) VALUES ($1, '[]'::jsonb, $2)",
        meet, now + datetime.timedelta(seconds=1),
    )
    await conn.execute(
        "INSERT INTO agenda_snapshots (meeting_id, bill_ids, captured_at) VALUES ($1, $2::jsonb, $3)",
        meet, json.dumps([str(bill)]), now + datetime.timedelta(seconds=2),
    )
    return bill


@pytest.mark.asyncio
async def test_followed_committee_agenda_change_reaches_inbox(as_caller, db):
    c = as_caller(TEST_CLERK_ID)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sess, comm, meet = await _seed_committee_meeting(conn)
        r = c.put(
            "/api/follows/groups/sg1-follows",
            json={"label": "Following", "items": [{"type": "committee", "committee_id": str(comm)}]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["accepted"] == 1
        bill = await _agenda_change(conn, sess, meet, 9101)

        await emit_hearing_follow_events(db)
        await db.commit()

        alerts = c.get("/api/me/alerts?limit=200").json()
        mine = [
            a for a in alerts
            if a["event_type"] == "agenda_changed" and a["committee_id"] == str(comm)
        ]
        assert len(mine) == 1, alerts
        a = mine[0]
        assert a["payload"]["change"] == "added"
        assert a["bill_id"] == "HB9101"
        assert a["meeting_id"] == str(meet)
        assert a["arkleg_meeting_id"].startswith("SY")
        assert a["group_id"] == "sg1-follows"
        assert a["group_label"] == "Following"
        assert a["read"] is False
        stored = await conn.fetchval(
            "SELECT tenant_key FROM alert_events WHERE id = $1", uuid.UUID(a["id"])
        )
        assert stored == f"user:{TEST_CLERK_ID}"
        assert bill

        # Read on one device is read on every device.
        r = c.post("/api/me/alerts/seen", json={})
        assert r.status_code == 200 and r.json()["seen_at"]
        again = [x for x in c.get("/api/me/alerts?limit=200").json() if x["id"] == a["id"]]
        assert again and again[0]["read"] is True
        # Never moves backward.
        r = c.post("/api/me/alerts/seen", json={"at": "2020-01-01T00:00:00Z"})
        assert r.json()["seen_at"] >= "2026"
    finally:
        await conn.close()
        c.delete("/api/follows/groups/sg1-follows")


@pytest.mark.asyncio
async def test_group_alerts_off_keeps_inbox_quiet(as_caller, db):
    c = as_caller(TEST_CLERK_ID)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sess, comm, meet = await _seed_committee_meeting(conn)
        gid = "my-quiet-" + uuid.uuid4().hex
        r = c.put(
            f"/api/follows/groups/{gid}",
            json={"label": "Quiet", "items": [{"type": "committee", "committee_id": str(comm)}]},
        )
        assert r.status_code == 200, r.text
        r = c.put(f"/api/follows/groups/{gid}/alerts", json={"mode": "off"})
        assert r.status_code == 200, r.text
        await _agenda_change(conn, sess, meet, 9102)

        await emit_hearing_follow_events(db)
        await db.commit()

        raised = await conn.fetchval(
            "SELECT count(*) FROM alert_events WHERE tenant_key = $1 AND committee_id = $2",
            f"user:{TEST_CLERK_ID}", comm,
        )
        assert raised == 1, "the event is raised; the group setting decides who sees it"
        alerts = c.get("/api/me/alerts?limit=200").json()
        assert not [a for a in alerts if a["committee_id"] == str(comm)]

        r = c.put(f"/api/follows/groups/{gid}/alerts", json={"mode": "all"})
        assert r.status_code == 200
        alerts = c.get("/api/me/alerts?limit=200").json()
        assert [a for a in alerts if a["committee_id"] == str(comm)]
    finally:
        await conn.close()
        c.delete(f"/api/follows/groups/{gid}")
