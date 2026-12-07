"""Deferred-list agenda items (B-07).

ArkLeg committee agenda PDFs end with a DEFERRED BILLS list. Those bills are
stored `is_deferred=True`, stay out of agenda snapshots and alerts, and a bill
moved back onto the live agenda is marked `pulled_from_deferred=True` and
alerts as an addition.

The ingester runs with the network stubbed: download_pdf returns per-URL
agenda text as bytes and extract_text decodes it, so the real
extract_bills_from_text parses the sections. Other meetings in the shared test
DB fail their download and are skipped, so each test touches only its own.
"""

from __future__ import annotations

import datetime
import json
import uuid

import asyncpg
import pytest
from sqlalchemy import text

from legtrack_platform.workers import arkleg_html_calendar, arkleg_ingester
from legtrack_platform.workers.alert_events import (
    emit_agenda_changed_events,
    emit_alert_events,
    emit_hearing_follow_events,
)
from tests.conftest import TEST_DB_DSN

UTC = datetime.UTC


def _now() -> datetime.datetime:
    return datetime.datetime.now(UTC)


async def _session(conn) -> uuid.UUID:
    row = await conn.fetchrow("SELECT id FROM sessions WHERE code='2025R'")
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1, '2025R', 2025, 'regular', '2025 Regular Session')",
        sid,
    )
    return sid


async def _bill(conn, sid: uuid.UUID, measure: str) -> uuid.UUID:
    bid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bills "
        "  (id, session_id, bill_id, chamber, bill_type, bill_number, title, disposition) "
        "VALUES ($1,$2,$3,'H','HB',$4,$5,'pending')",
        bid, sid, measure, int(measure[2:]), f"An act {measure}",
    )
    return bid


async def _committee(conn, sid: uuid.UUID, run: str) -> uuid.UUID:
    cid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
        "VALUES ($1,$2,$3,$4,'H')",
        cid, sid, f"D{run}", f"House Public Health {run}",
    )
    return cid


async def _meeting(
    conn, cid: uuid.UUID, when: datetime.datetime, url: str | None = None
) -> uuid.UUID:
    mid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date, location, agenda_pdf_url, "
        "   is_legislative) "
        "VALUES ($1,$2,$3,$4,'Room 130',$5,true)",
        mid, f"DF{mid.hex[:10]}", cid, when, url,
    )
    return mid


async def _user(conn, run: str, tag: str) -> uuid.UUID:
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id, email) VALUES ($1,$2,$3)",
        uid, f"user_df_{tag}_{run}", f"df_{tag}_{run}@example.com",
    )
    return uid


async def _track(conn, uid: uuid.UUID, bid: uuid.UUID) -> None:
    await conn.execute(
        "INSERT INTO tracked_bills (user_id, bill_id, tag) VALUES ($1,$2,'monitor')",
        uid, bid,
    )


async def _warm(conn, cid: uuid.UUID, source: str) -> None:
    """The ingester was already snapshotting `source` two hours ago, so a
    first snapshot of a meeting reads as a newly posted agenda."""
    other = await _meeting(conn, cid, _now() + datetime.timedelta(days=20))
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1,$2,$3,'[]'::jsonb,$4)",
        uuid.uuid4(), other, _now() - datetime.timedelta(hours=2), source,
    )


def _stub_network(monkeypatch, pdfs: dict[str, str]) -> None:
    async def _discover(*_a, **_k):
        return []

    async def _download(url, **_k):
        if url not in pdfs:
            raise RuntimeError("not this test's agenda")
        return pdfs[url].encode()

    monkeypatch.setattr(arkleg_html_calendar, "discover_agendas", _discover)
    monkeypatch.setattr(arkleg_ingester, "download_pdf", _download)
    monkeypatch.setattr(arkleg_ingester, "extract_text", lambda b: b.decode())


async def _rows(conn, cid: uuid.UUID) -> dict[uuid.UUID, tuple[str, bool, bool]]:
    return {
        r["bill_id"]: (r["source"], r["is_deferred"], r["pulled_from_deferred"])
        for r in await conn.fetch(
            "SELECT bill_id, source, is_deferred, pulled_from_deferred "
            "FROM committee_agendas WHERE committee_id=$1 AND bill_id IS NOT NULL",
            cid,
        )
    }


async def _latest_snapshot(conn, mid: uuid.UUID, source: str) -> list[str]:
    raw = await conn.fetchval(
        "SELECT bill_ids FROM agenda_snapshots WHERE meeting_id=$1 AND source=$2 "
        "ORDER BY captured_at DESC, id DESC LIMIT 1",
        mid, source,
    )
    return json.loads(raw) if isinstance(raw, str) else raw


async def _events(conn, uid: uuid.UUID) -> list[tuple[uuid.UUID, str, dict]]:
    out = []
    for r in await conn.fetch(
        "SELECT bill_id, event_type, payload FROM alert_events "
        "WHERE user_id=$1 AND event_type IN ('hearing_scheduled','agenda_changed') "
        "ORDER BY seq",
        uid,
    ):
        p = r["payload"]
        out.append((r["bill_id"], r["event_type"], json.loads(p) if isinstance(p, str) else p))
    return out


def _agenda(active: list[str], deferred: list[str]) -> str:
    lines = ["HOUSE COMMITTEE ON PUBLIC HEALTH, WELFARE AND LABOR", "A. Call to Order"]
    lines += [f"{i}. {m} To amend the law." for i, m in enumerate(active, 1)]
    lines += ["B. Adjournment", "DEFERRED BILLS"]
    lines += [f"{m} To amend the law." for m in deferred]
    return "\n".join(lines) + "\n"


@pytest.mark.asyncio
async def test_deferred_bills_never_alert_and_a_pulled_bill_does(db, monkeypatch):
    """The full path: PDF -> committee_agendas flags -> snapshot -> alerts.

    A deferred bill gets no hearing_scheduled and no agenda_changed. When the
    republished PDF moves it onto the live agenda it is pulled_from_deferred
    and alerts once, with the flag in both payloads.
    """
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    live_m, parked_m = f"HB{n}", f"HB{n + 1}"
    url = f"https://example.test/agendas/{run}.pdf"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        live = await _bill(conn, sid, live_m)
        parked = await _bill(conn, sid, parked_m)
        mid = await _meeting(conn, cid, _now() + datetime.timedelta(hours=30), url)
        await _warm(conn, cid, "html_calendar")
        uid = await _user(conn, run, "w")
        await _track(conn, uid, live)
        await _track(conn, uid, parked)
    finally:
        await conn.close()

    bill_index = {"_by_measure": {live_m: [(None, live)], parked_m: [(None, parked)]}}
    pdfs = {url: _agenda([live_m], [parked_m])}
    _stub_network(monkeypatch, pdfs)
    await arkleg_ingester._ingest_html_agendas(db, bill_index)
    await db.commit()
    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _rows(conn, cid) == {
            live: ("html_pdf", False, False),
            parked: ("html_pdf", True, False),
        }
        assert await _latest_snapshot(conn, mid, "html_calendar") == [str(live)]
        first = await _events(conn, uid)
    finally:
        await conn.close()
    assert {(b, t) for b, t, _p in first} == {
        (live, "hearing_scheduled"),
        (live, "agenda_changed"),
    }
    assert all(p["pulled_from_deferred"] is False for _b, _t, p in first)

    # The chair pulls the parked bill onto the live agenda.
    pdfs[url] = _agenda([live_m, parked_m], [])
    await arkleg_ingester._ingest_html_agendas(db, bill_index)
    await db.commit()
    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _rows(conn, cid) == {
            live: ("html_pdf", False, False),
            parked: ("html_pdf", False, True),
        }
        assert await _latest_snapshot(conn, mid, "html_calendar") == [
            str(live),
            str(parked),
        ]
        second = (await _events(conn, uid))[len(first):]
    finally:
        await conn.close()
    assert {(b, t) for b, t, _p in second} == {
        (parked, "hearing_scheduled"),
        (parked, "agenda_changed"),
    }
    by_type = {t: p for _b, t, p in second}
    assert by_type["agenda_changed"]["change"] == "added"
    assert by_type["agenda_changed"]["pulled_from_deferred"] is True
    assert by_type["hearing_scheduled"]["pulled_from_deferred"] is True

    # A later republish keeps the mark; nothing re-alerts.
    pdfs[url] = _agenda([live_m, parked_m], []) + "Revised\n"
    await arkleg_ingester._ingest_html_agendas(db, bill_index)
    await db.commit()
    await emit_alert_events(db)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert (await _rows(conn, cid))[parked] == ("html_pdf", False, True)
        assert len(await _events(conn, uid)) == len(first) + len(second)
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_bill_on_live_agenda_and_deferred_list_alerts_as_live(db, monkeypatch):
    """A bill listed both on the live agenda and on the deferred list is one
    active item: it alerts as a normal hearing."""
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    m = f"HB{n}"
    url = f"https://example.test/agendas/{run}.pdf"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        bid = await _bill(conn, sid, m)
        await _meeting(conn, cid, _now() + datetime.timedelta(hours=30), url)
        uid = await _user(conn, run, "b")
        await _track(conn, uid, bid)
    finally:
        await conn.close()

    _stub_network(monkeypatch, {url: _agenda([m], [m])})
    await arkleg_ingester._ingest_html_agendas(db, {"_by_measure": {m: [(None, bid)]}})
    await db.commit()
    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        assert await _rows(conn, cid) == {bid: ("html_pdf", False, False)}
        assert (bid, "hearing_scheduled") in {(b, t) for b, t, _p in await _events(conn, uid)}
    finally:
        await conn.close()


@pytest.mark.asyncio
async def test_pdf_sets_flags_on_ftp_rows_and_ftp_refresh_keeps_them(db, monkeypatch):
    """FTP rows win over the PDF, but only the PDF knows the deferred list:
    the PDF pass flags the FTP row, the FTP snapshot leaves it out, and the
    next FTP refresh (a fast poll, no PDF pass) carries the flags over.

    Nothing is committed: the FTP refresh deletes every FTP row, so the test
    reads inside its own transaction and rolls back.
    """
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    m = f"HB{n}"
    url = f"https://example.test/agendas/{run}.pdf"
    when = (_now() + datetime.timedelta(hours=30)).replace(microsecond=0)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        bid = await _bill(conn, sid, m)
        mid = await _meeting(conn, cid, when, url)
    finally:
        await conn.close()

    central = when.astimezone(arkleg_ingester._AR_TZ).replace(tzinfo=None)
    ftp_text = f"x|D{run}|x|{central:%Y-%m-%d %H:%M:%S}|x|x|x|1|{m}|1|An act|x|x|x|x\n"
    bill_index = {"_by_measure": {m: [(None, bid)]}}

    def link(code, _dt):
        return cid if code == f"D{run}" else None

    async def flags() -> tuple[bool, bool]:
        r = (
            await db.execute(
                text(
                    "SELECT is_deferred, pulled_from_deferred FROM committee_agendas "
                    "WHERE committee_id = :c AND bill_id = :b AND source = 'ftp'"
                ),
                {"c": cid, "b": bid},
            )
        ).one()
        return r.is_deferred, r.pulled_from_deferred

    async def snapshot_sources() -> set[str]:
        """Sources with a snapshot of the meeting that lists the bill. Every
        snapshot in one transaction shares captured_at, so "latest" is not
        well-defined here; whether any snapshot lists the bill is."""
        return set(
            (
                await db.execute(
                    text(
                        "SELECT source FROM agenda_snapshots "
                        "WHERE meeting_id = :m AND bill_ids @> CAST(:ids AS jsonb)"
                    ),
                    {"m": mid, "ids": json.dumps([str(bid)])},
                )
            ).scalars()
        )

    pdfs = {url: _agenda([], [m])}
    _stub_network(monkeypatch, pdfs)
    try:
        await arkleg_ingester._ingest_committee_agendas(
            db, ftp_text, link, bill_index, write_snapshots=False
        )
        assert await flags() == (False, False)
        await arkleg_ingester._ingest_html_agendas(db, bill_index)
        assert await flags() == (True, False)
        # FTP wins: no html_pdf row for the bill.
        assert (
            await db.execute(
                text(
                    "SELECT count(*) FROM committee_agendas "
                    "WHERE committee_id = :c AND source = 'html_pdf'"
                ),
                {"c": cid},
            )
        ).scalar_one() == 0
        await arkleg_ingester._write_agenda_snapshots_for_current_meetings(db)
        assert await snapshot_sources() == set()

        # Fast poll: FTP refresh alone keeps the deferred flag.
        await arkleg_ingester._ingest_committee_agendas(db, ftp_text, link, bill_index)
        assert await flags() == (True, False)
        assert await snapshot_sources() == set()

        # The PDF moves the bill onto the live agenda.
        pdfs[url] = _agenda([m], [])
        await arkleg_ingester._ingest_html_agendas(db, bill_index)
        assert await flags() == (False, True)
        await arkleg_ingester._ingest_committee_agendas(db, ftp_text, link, bill_index)
        assert await flags() == (False, True)
        assert await snapshot_sources() == {"ftp"}
    finally:
        await db.rollback()


async def _agenda_row(conn, cid, bid, when, *, deferred=False, pulled=False) -> None:
    await conn.execute(
        "INSERT INTO committee_agendas "
        "  (id, committee_id, meeting_date, bill_id, item_order, source, "
        "   is_deferred, pulled_from_deferred) "
        "VALUES ($1,$2,$3,$4,$5,'html_pdf',$6,$7)",
        uuid.uuid4(), cid, when, bid, 10_000 + (1 if deferred else 0), deferred, pulled,
    )


async def _snap(conn, mid, bills, at, source="html_calendar") -> None:
    await conn.execute(
        "INSERT INTO agenda_snapshots (id, meeting_id, captured_at, bill_ids, source) "
        "VALUES ($1,$2,$3,$4::jsonb,$5)",
        uuid.uuid4(), mid, at, json.dumps([str(b) for b in bills]), source,
    )


@pytest.mark.asyncio
async def test_hearing_scheduled_skips_deferred_rows(db):
    """hearing_scheduled reads committee_agendas directly: a deferred row in
    the 72h window does not fire it, an active one does."""
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    when = (_now() + datetime.timedelta(hours=20)).replace(microsecond=0)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        live = await _bill(conn, sid, f"HB{n}")
        parked = await _bill(conn, sid, f"HB{n + 1}")
        await _meeting(conn, cid, when)
        await _agenda_row(conn, cid, live, when)
        await _agenda_row(conn, cid, parked, when, deferred=True)
        uid = await _user(conn, run, "h")
        await _track(conn, uid, live)
        await _track(conn, uid, parked)
    finally:
        await conn.close()

    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        got = await _events(conn, uid)
    finally:
        await conn.close()
    assert [(b, t) for b, t, _p in got] == [(live, "hearing_scheduled")]


@pytest.mark.asyncio
async def test_agenda_posted_ignores_a_deferred_only_agenda(db):
    """A committee tracker is not told an agenda was posted when every bill on
    it is deferred; bill_count counts live bills only."""
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    only_deferred_at = (_now() + datetime.timedelta(days=4)).replace(microsecond=0)
    mixed_at = (_now() + datetime.timedelta(days=5)).replace(microsecond=0)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        a = await _bill(conn, sid, f"HB{n}")
        b = await _bill(conn, sid, f"HB{n + 1}")
        only_deferred = await _meeting(conn, cid, only_deferred_at)
        mixed = await _meeting(conn, cid, mixed_at)
        await _agenda_row(conn, cid, a, only_deferred_at, deferred=True)
        await _agenda_row(conn, cid, a, mixed_at)
        await _agenda_row(conn, cid, b, mixed_at, deferred=True)
        await _snap(conn, only_deferred, [], _now())
        await _snap(conn, mixed, [a], _now())
        uid = await _user(conn, run, "c")
        await conn.execute(
            "INSERT INTO tracked_committees (user_id, committee_id) VALUES ($1,$2)",
            uid, cid,
        )
    finally:
        await conn.close()

    await emit_alert_events(db)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT payload FROM alert_events "
            "WHERE user_id=$1 AND event_type='agenda_posted'",
            uid,
        )
    finally:
        await conn.close()
    payloads = [json.loads(r["payload"]) if isinstance(r["payload"], str) else r["payload"]
                for r in rows]
    assert [p["scheduled_meeting_id"] for p in payloads] == [str(mixed)]
    assert payloads[0]["bill_count"] == 1


@pytest.mark.asyncio
async def test_moved_to_deferred_list_is_removed_only_for_watchers_told_added(db):
    """A bill moved from the agenda to the deferred list leaves the snapshot.
    A watcher told it was added hears `removed` with is_deferred; a watcher
    never told it was on the agenda hears nothing."""
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    when = (_now() + datetime.timedelta(days=4)).replace(microsecond=0)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        bid = await _bill(conn, sid, f"HB{n}")
        mid = await _meeting(conn, cid, when)
        await _agenda_row(conn, cid, bid, when, deferred=True)
        told = await _user(conn, run, "told")
        fresh = await _user(conn, run, "new")
        await _track(conn, told, bid)
        await _track(conn, fresh, bid)
        await conn.execute(
            "INSERT INTO alert_events (user_id, bill_id, event_type, payload) "
            "VALUES ($1,$2,'agenda_changed',$3::jsonb)",
            told, bid, json.dumps({"change": "added", "meeting_id": str(mid)}),
        )
        await _snap(conn, mid, [bid], _now() - datetime.timedelta(hours=2))
        await _snap(conn, mid, [], _now())
    finally:
        await conn.close()

    await emit_agenda_changed_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        told_events = await _events(conn, told)
        fresh_events = await _events(conn, fresh)
    finally:
        await conn.close()
    assert [p["change"] for _b, _t, p in told_events] == ["added", "removed"]
    assert told_events[-1][2]["is_deferred"] is True
    assert fresh_events == []


@pytest.mark.asyncio
async def test_hearing_follower_not_told_of_a_bill_moved_to_deferred(db):
    """Meeting followers diff the two latest snapshots. A bill that left the
    snapshot for the deferred list is not news to a follower never told it
    was added."""
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    when = (_now() + datetime.timedelta(days=4)).replace(microsecond=0)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        parked = await _bill(conn, sid, f"HB{n}")
        dropped = await _bill(conn, sid, f"HB{n + 1}")
        mid = await _meeting(conn, cid, when)
        await _agenda_row(conn, cid, parked, when, deferred=True)
        sub = uuid.uuid4()
        await conn.execute(
            "INSERT INTO tenant_watch_subscriptions "
            "  (id, tenant_key, watchlist_id, item_type, scheduled_meeting_id, "
            "   jurisdiction, created_at) "
            "VALUES ($1,$2,'my-list','hearing',$3,'AR',$4)",
            sub, f"org:org_df_{run}", mid, _now() - datetime.timedelta(days=1),
        )
        await _snap(conn, mid, [parked, dropped], _now() - datetime.timedelta(hours=2))
        await _snap(conn, mid, [], _now())
    finally:
        await conn.close()

    await emit_hearing_follow_events(db)
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = await conn.fetch(
            "SELECT bill_id, payload->>'change' AS change FROM alert_events "
            "WHERE subscription_item_id=$1 AND event_type='agenda_changed'",
            sub,
        )
    finally:
        await conn.close()
    assert [(r["bill_id"], r["change"]) for r in rows] == [(dropped, "removed")]


@pytest.mark.asyncio
async def test_hearings_api_exposes_deferred_flags(endpoint_client):
    """Hearing detail agenda items and the hearings list's bill chips carry
    is_deferred and pulled_from_deferred."""
    run = uuid.uuid4().hex[:8]
    n = int(run[:5], 16) % 90000 + 10000
    rnd = uuid.uuid4().int
    when = datetime.datetime(2100 + rnd % 800, 1 + (rnd // 800) % 12, 10, 16, 0, tzinfo=UTC)
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _session(conn)
        cid = await _committee(conn, sid, run)
        live = await _bill(conn, sid, f"HB{n}")
        parked = await _bill(conn, sid, f"HB{n + 1}")
        pulled = await _bill(conn, sid, f"HB{n + 2}")
        mid = await _meeting(conn, cid, when)
        arkleg_id = await conn.fetchval(
            "SELECT arkleg_meeting_id FROM scheduled_meetings WHERE id=$1", mid
        )
        await _agenda_row(conn, cid, live, when)
        await _agenda_row(conn, cid, parked, when, deferred=True)
        await conn.execute(
            "INSERT INTO committee_agendas "
            "  (id, committee_id, meeting_date, bill_id, item_order, source, "
            "   pulled_from_deferred) "
            "VALUES ($1,$2,$3,$4,10002,'html_pdf',true)",
            uuid.uuid4(), cid, when, pulled,
        )
    finally:
        await conn.close()

    want = {
        f"HB{n}": (False, False),
        f"HB{n + 1}": (True, False),
        f"HB{n + 2}": (False, True),
    }
    resp = endpoint_client.get(f"/api/hearings/{arkleg_id}")
    assert resp.status_code == 200, resp.text
    items = resp.json()["agenda"]
    assert {
        i["bill"]["bill_id"]: (i["is_deferred"], i["pulled_from_deferred"]) for i in items
    } == want
    assert {
        i["bill"]["bill_id"]: (i["bill"]["is_deferred"], i["bill"]["pulled_from_deferred"])
        for i in items
    } == want

    resp = endpoint_client.get("/api/hearings", params={"on_date": f"{when:%Y-%m-%d}"})
    assert resp.status_code == 200, resp.text
    hearing = next(h for h in resp.json()["hearings"] if h["arkleg_meeting_id"] == arkleg_id)
    assert {
        b["bill_id"]: (b["is_deferred"], b["pulled_from_deferred"]) for b in hearing["bills"]
    } == want


def test_notifier_headlines_name_the_deferred_list():
    from types import SimpleNamespace

    from legtrack_platform.workers.notifier import _bill_event_parts

    def headline(payload: dict) -> str:
        row = SimpleNamespace(
            bill_number="HB1001", chamber="H", event_type="agenda_changed", payload=payload
        )
        return _bill_event_parts(row)[1]

    assert headline({"change": "added"}) == "HB1001: Added to agenda"
    assert headline({"change": "added", "pulled_from_deferred": False}) == (
        "HB1001: Added to agenda"
    )
    assert headline({"change": "added", "pulled_from_deferred": True}) == (
        "HB1001: Pulled from deferred list onto agenda"
    )
    assert headline({"change": "removed"}) == "HB1001: Removed from agenda"
    assert headline({"change": "removed", "is_deferred": True}) == (
        "HB1001: Moved to deferred list"
    )
