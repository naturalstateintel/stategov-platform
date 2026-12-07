"""/api/docket/* endpoints against a test DB seeded only from real source fixtures.

The seed runs the same writers the ingester uses, fed with pages saved from
the live sources (see test_docket_parsers.py), the real boundary features
for 72801, and real Arkansas legislators and roll calls copied from the
production API. Nothing here is invented.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import httpx
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.api import docket as docket_api
from legtrack_platform.api import docket_health
from legtrack_platform.api.docket import reset_rate_limits
from legtrack_platform.docket import ingest, participation, photos
from legtrack_platform.docket.boundaries import compute_zip_coverage
from legtrack_platform.docket.collectors import boardbook, civicplus, youtube
from legtrack_platform.docket.models import LocalAgendaItem, LocalBoundary, LocalMeeting
from legtrack_platform.docket.ocr import Line, OcrResult, Word, parse_pgm
from legtrack_platform.docket.registry import AR_GIS_PUBLISHER
from legtrack_platform.docket.store import upsert, upsert_source

from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
COUNCIL_AGENDA_URL = "https://www.russellvillear.gov/AgendaCenter/ViewFile/Agenda/_08202026-1172"
COUNCIL_MINUTES_URL = "https://www.russellvillear.gov/AgendaCenter/ViewFile/Minutes/_08202026-1172"
COUNCIL_ROSTER_URL = "https://www.russellvillearkansas.org/307/City-Council"
DAVIS = "648f52df-449d-4331-9561-1aacbc571f4b"
DUFFIELD = "381d9cdb-05c7-4445-ba80-be5ed2192b4d"


def _gz(name: str) -> bytes:
    return gzip.decompress((FIX / name).read_bytes())


def _council_ocr() -> OcrResult:
    raw = json.loads(_gz("council_minutes_2026-08-20_lines.json.gz"))
    lines = [
        Line(
            page=r["page"],
            top=r["top"],
            bottom=r["bottom"],
            words=[Word(**w) for w in r["words"]],
            anchor_top=r["anchor_top"],
            anchor_bottom=r["anchor_bottom"],
        )
        for r in raw
    ]
    pages = {n: parse_pgm(_gz(f"council_minutes_2026-08-20_p{n}.pgm.gz")) for n in (8, 9)}
    return OcrResult(lines=lines, pages=pages)


async def _seed_state(db) -> dict[str, list]:
    """Real legislators and votes, as copied from the production API.

    Returns the ids this seed created so teardown removes them again; the
    test DB is shared with the rest of the suite.
    """
    created: dict[str, list] = {"legislators": [], "sessions": [], "bills": [], "votes": []}
    legs = json.loads((FIX / "state_legislators.json").read_text())
    votes = json.loads((FIX / "state_votes.json").read_text())
    for leg in legs:
        new = await db.scalar(
            text(
                "insert into legislators (id, jurisdiction, arkleg_member_id, full_name,"
                " chamber, party, district) values (:id, :j, :m, :n, :c, :p, :d)"
                " on conflict (id) do nothing returning id"
            ),
            {
                "id": uuid.UUID(leg["id"]),
                "j": leg["jurisdiction"],
                "m": leg["arkleg_member_id"],
                "n": leg["full_name"],
                "c": leg["chamber"],
                "p": leg["party"],
                "d": leg["district"],
            },
        )
        if new is not None:
            created["legislators"].append(new)
    for leg_id, vs in votes.items():
        for v in vs:
            code = v["session_code"]
            sid = await db.scalar(text("select id from sessions where code = :c"), {"c": code})
            if sid is None:
                sid = uuid.uuid4()
                await db.execute(
                    text(
                        "insert into sessions (id, code, year, session_type, name)"
                        " values (:id, :c, :y, 'special', :c)"
                    ),
                    {"id": sid, "c": code, "y": int(code[:4])},
                )
                created["sessions"].append(sid)
            bid = await db.scalar(
                text("select id from bills where session_id = :s and bill_id = :b"),
                {"s": sid, "b": v["bill_id"]},
            )
            if bid is None:
                bid = uuid.uuid4()
                m = re.match(r"([A-Z]+)(\d+)", v["bill_id"])
                await db.execute(
                    text(
                        "insert into bills (id, session_id, bill_id, chamber, bill_type,"
                        " bill_number, title) values (:id, :s, :b, :c, :t, :n, :title)"
                    ),
                    {
                        "id": bid,
                        "s": sid,
                        "b": v["bill_id"],
                        "c": m.group(1)[0],
                        "t": m.group(1),
                        "n": int(m.group(2)),
                        "title": v["bill_title"],
                    },
                )
                created["bills"].append(bid)
            rid = uuid.UUID(v["vote_id"])
            new_vote = await db.scalar(
                text(
                    "insert into roll_call_votes (id, bill_id, chamber, arkleg_rcs, vote_date,"
                    " yeas, nays, present, non_voting, excused, source_url) values"
                    " (:id, :b, :c, :r, :d, :y, :n, :p, :nv, :e, :u) on conflict (id) do nothing"
                    " returning id"
                ),
                {
                    "id": rid,
                    "b": bid,
                    "c": v["chamber"],
                    "r": v["arkleg_rcs"],
                    "d": datetime.fromisoformat(v["vote_date"].replace("Z", "+00:00")),
                    "y": v["yeas"],
                    "n": v["nays"],
                    "p": v["present"],
                    "nv": v["non_voting"],
                    "e": v["excused"],
                    "u": v["source_url"],
                },
            )
            if new_vote is not None:
                created["votes"].append(new_vote)
            await db.execute(
                text(
                    "insert into legislator_votes (vote_id, legislator_id, position)"
                    " values (:v, :l, :p) on conflict do nothing"
                ),
                {"v": rid, "l": uuid.UUID(leg_id), "p": v["position"]},
            )
    return created


async def _seed_boundaries(db) -> None:
    rows = json.loads(_gz("boundaries_72801.json.gz"))
    sources: dict[str, object] = {}
    for r in rows:
        if r["source_url"] not in sources:
            sources[r["source_url"]] = await upsert_source(
                db,
                url=r["source_url"],
                kind="boundary",
                title=r["source_title"],
                publisher=r["publisher"],
            )
        src = sources[r["source_url"]]
        await upsert(
            db,
            LocalBoundary,
            {"layer": r["layer"], "key": r["key"]},
            {
                "number": r["number"],
                "label": r["label"],
                "geometry": r["geometry"],
                "bbox": r["bbox"],
                "properties": r["properties"],
                "source_id": src.id,
            },
            source_id=src.id,
            audit=False,
        )
    zcta = (
        await db.execute(select(LocalBoundary).where(LocalBoundary.layer == "zcta"))
    ).scalar_one()
    await compute_zip_coverage(db, "72801", zcta.geometry)


async def _seed_council(ctx: ingest.Ctx) -> None:
    body = ctx.bodies["russellville-city-council"]
    roster_html = _gz("council_roster.html.gz")
    roster_src = await upsert_source(
        ctx.db,
        url=COUNCIL_ROSTER_URL,
        kind="roster",
        title="City Council",
        publisher=ingest.CITY_PUBLISHER,
        content=roster_html,
    )
    members_html = _gz("council_members_446.html.gz")
    members_src = await upsert_source(
        ctx.db,
        url=ingest.COUNCIL_MEMBERS,
        kind="roster",
        title="City Council Members",
        publisher=ingest.CITY_PUBLISHER,
        content=members_html,
    )
    await ingest.store_council_roster(
        ctx, body, roster_html.decode(), roster_src.id, members_html.decode(), members_src.id
    )
    rules = participation.council_rules(
        gzip.decompress((FIX / "council_rules_15th_text.txt.gz").read_bytes()).decode()
    )

    async def facts() -> list[dict]:
        return rules + participation.council_page(members_html.decode(), ingest.COUNCIL_MEMBERS)

    await ingest.refresh_participation(ctx, body, facts)
    agenda_text = (FIX / "council_agenda_2026-08-20.txt").read_text()
    agenda_src = await upsert_source(
        ctx.db,
        url=COUNCIL_AGENDA_URL,
        kind="agenda",
        title="City Council Meeting August 20, 2026",
        publisher=ingest.CITY_PUBLISHER,
        text=agenda_text,
        text_method="pdf_text",
    )
    ocr_result = _council_ocr()
    minutes_src = await upsert_source(
        ctx.db,
        url=COUNCIL_MINUTES_URL,
        kind="minutes",
        title="City Council Meeting August 20, 2026 minutes",
        publisher=ingest.CITY_PUBLISHER,
        text=ocr_result.text,
        text_method="ocr",
    )
    videos = youtube.parse_feed((FIX / "city_youtube_feed.xml").read_text())
    v = youtube.match_video(videos, date(2026, 8, 20), r"City Council Meeting", r"Committee")
    video_src = await upsert_source(
        ctx.db, url=v.url, kind="video", title=v.title, publisher=ingest.CITY_PUBLISHER
    )
    parsed = civicplus.parse_council_agenda(agenda_text)
    meeting = await ingest.store_meeting(
        ctx,
        body,
        external_key="08202026-1172",
        title="City Council Meeting August 20, 2026",
        meeting_date=date(2026, 8, 20),
        start=parsed.start_time,
        status="held",
        location=None,
        agenda_source_id=agenda_src.id,
        minutes_source_id=minutes_src.id,
        video=(ingest._video(v.video_id, v.url, v.title, v.published_at), video_src.id),
    )
    rows = await ingest.store_items(ctx, meeting, parsed.items, agenda_src.id)
    minutes_doc = ingest.Doc(
        source=minutes_src, content=b"", changed=True, text=ocr_result.text, ocr_result=ocr_result
    )
    await ingest.apply_city_minutes(
        ctx, body, True, minutes_doc, parsed.items, rows, date(2026, 8, 20)
    )


async def _seed_schools(ctx: ingest.Ctx) -> None:
    body = ctx.bodies["rsd-school-board"]
    org = {m.meeting_id: m for m in boardbook.parse_org_page(_gz("boardbook_org.html.gz").decode())}
    # Upcoming meeting: agenda only.
    up = org["750937"]
    agenda_html = _gz("boardbook_agenda_750937.html.gz")
    agenda_src = await upsert_source(
        ctx.db,
        url=up.agenda_url,
        kind="agenda",
        title=f"{up.title} agenda",
        publisher=ingest.SCHOOLS_PUBLISHER,
        content=agenda_html,
    )
    parsed = boardbook.parse_agenda_page(agenda_html.decode())
    meeting = await ingest.store_meeting(
        ctx,
        body,
        external_key=up.meeting_id,
        title=up.title,
        meeting_date=up.meeting_date,
        start=up.start_time,
        status=None,
        location=None,
        agenda_source_id=agenda_src.id,
        minutes_source_id=None,
        video=None,
    )
    await ingest.store_items(ctx, meeting, parsed.items, agenda_src.id)
    # Past meeting: items and named votes from the minutes.
    past = org["750933"]
    minutes_text = (FIX / "boardbook_minutes_2026-08-11.txt").read_text()
    pdf_url = boardbook.minutes_pdf_url(_gz("boardbook_minutes_page_750933.html.gz").decode())
    minutes_src = await upsert_source(
        ctx.db,
        url=pdf_url,
        kind="minutes",
        title=f"{past.title} minutes",
        publisher=ingest.SCHOOLS_PUBLISHER,
        text=minutes_text,
        text_method="ocr",
    )
    minutes = boardbook.parse_board_minutes(minutes_text)
    await ingest.store_members(
        ctx,
        body,
        [
            {
                "full_name": n,
                "role": None,
                "seat_kind": None,
                "seat_number": None,
                "seat_label": None,
            }
            for n, _ in minutes.attendance
        ],
        minutes_src.id,
    )
    items = boardbook.minutes_items_as_agenda(minutes)
    meeting = await ingest.store_meeting(
        ctx,
        body,
        external_key=past.meeting_id,
        title=past.title,
        meeting_date=past.meeting_date,
        start=past.start_time,
        status="held",
        location=None,
        agenda_source_id=None,
        minutes_source_id=minutes_src.id,
        video=None,
    )
    rows = await ingest.store_items(ctx, meeting, items, minutes_src.id)
    members = await ingest.members_by_key(ctx.db, body)
    for key, oc in boardbook.match_board_items(items, minutes).items():
        await ingest.store_outcome(
            ctx,
            rows[key],
            oc,
            source_kind="minutes",
            source_id=minutes_src.id,
            decided_on=past.meeting_date,
            members=members,
        )


def _no_network(request: httpx.Request) -> httpx.Response:
    # The geocoder is the only outbound call the writers make; answer it as
    # unavailable so addresses are stored without a pin.
    return httpx.Response(503, text="offline in tests")


async def _pope_unreachable() -> None:
    # What the county site did to our collector on 2026-10-16: refused the connection.
    req = httpx.Request("GET", "https://www.popecountyar.gov/justices-of-peace")
    raise httpx.ConnectError("connection refused", request=req)


_LOCAL_TABLES = (
    "local_roll_call_votes, local_outcomes, local_agenda_items, local_meetings,"
    " local_members, local_zip_coverage, local_boundaries, local_bodies,"
    " local_jurisdictions, local_change_log, local_source_documents, local_photo_copies"
)


async def _seed() -> dict[str, list]:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        await db.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
        await db.commit()
        async with httpx.AsyncClient(transport=httpx.MockTransport(_no_network)) as client:
            bodies = await ingest.ensure_registry(db)
            ctx = ingest.Ctx(db=db, client=client, use_ocr=False, bodies=bodies)
            await _seed_boundaries(db)
            await ingest.checked(ctx, "council", lambda: _seed_council(ctx))
            await _seed_schools(ctx)
            created = await _seed_state(db)
            await db.commit()
            await ingest.checked(ctx, "pope", _pope_unreachable)
    await engine.dispose()
    return created


async def _unseed(created: dict[str, list]) -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_LOCAL_TABLES} cascade"))
        for table, col, key in (
            ("legislator_votes", "vote_id", "votes"),
            ("roll_call_votes", "id", "votes"),
            ("bills", "id", "bills"),
            ("sessions", "id", "sessions"),
            ("legislators", "id", "legislators"),
        ):
            if created[key]:
                await conn.execute(
                    text(f"delete from {table} where {col} = any(:ids)"), {"ids": created[key]}
                )
    await engine.dispose()


@pytest.fixture(scope="module")
def seeded():
    created = asyncio.run(_seed())
    yield
    asyncio.run(_unseed(created))


@pytest.fixture(autouse=True)
def _fresh_limits():
    reset_rate_limits()
    yield
    reset_rate_limits()


@pytest.fixture
def api(seeded, endpoint_client):
    return endpoint_client


def _source_refs(o):
    if isinstance(o, dict):
        for k, v in o.items():
            if k.endswith("source_id") and v:
                yield v
            yield from _source_refs(v)
    elif isinstance(o, list):
        for x in o:
            yield from _source_refs(x)


def _assert_sources_complete(body: dict) -> None:
    """Every source_id in the payload must resolve in the sources list."""
    ids = {s["id"] for s in body["sources"]}
    refs = set(_source_refs({k: v for k, v in body.items() if k != "sources"}))
    assert refs <= ids, refs - ids
    for s in body["sources"]:
        assert s["url"].startswith("http")


async def _item_id(key: str, meeting_key: str) -> str:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        got = await db.scalar(
            select(LocalAgendaItem.id)
            .join(LocalMeeting, LocalMeeting.id == LocalAgendaItem.meeting_id)
            .where(LocalAgendaItem.item_key == key, LocalMeeting.external_key == meeting_key)
        )
    await engine.dispose()
    return str(got)


# ---------------------------------------------------------------------------
# Errors
# ---------------------------------------------------------------------------


def test_uncovered_zip_is_404(api):
    for path in ("/api/docket/week?zip=72802", "/api/docket/places/72802"):
        r = api.get(path)
        assert r.status_code == 404
        detail = r.json()["detail"]
        assert detail["code"] == "zip_not_covered"
        assert "72801" in detail["covered_zips"]
        assert "71901" in detail["covered_zips"]
        assert "Russellville, Hot Springs" in detail["message"]


def test_places_list(api):
    r = api.get("/api/docket/places")
    assert r.status_code == 200
    places = r.json()["places"]
    assert {"zip": "72801", "name": "Russellville", "county": "Pope County"} in places
    assert {"zip": "71901", "name": "Hot Springs", "county": "Garland County"} in places
    assert {"zip": "72315", "name": "Blytheville", "county": "Mississippi County"} in places
    assert len({p["zip"] for p in places}) == len(places)


def test_covered_zip_without_map_data_says_so(api):
    # 71901 is covered, but the test DB holds only 72801's shapes.
    r = api.get("/api/docket/places/71901")
    assert r.status_code == 404
    assert r.json()["detail"]["message"] == "Map data for this zip is not loaded yet."


def test_bad_ids_and_missing_rows(api):
    r = api.get("/api/docket/items/not-a-uuid")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_request"
    r = api.get(f"/api/docket/meetings/{uuid.UUID(int=0)}")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "not_found"


def test_locate_needs_address_or_point(api):
    r = api.get("/api/docket/locate")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_request"


def test_rate_limit_returns_429_with_retry_after(api):
    for _ in range(20):
        assert api.get("/api/docket/locate?lat=35.2775&lng=-93.1355").status_code == 200
    r = api.get("/api/docket/locate?lat=35.2775&lng=-93.1355")
    assert r.status_code == 429
    assert r.json()["detail"]["code"] == "rate_limited"
    assert int(r.headers["retry-after"]) > 0


# ---------------------------------------------------------------------------
# Places, locate, boundaries
# ---------------------------------------------------------------------------


def test_places(api):
    r = api.get("/api/docket/places/72801")
    assert r.status_code == 200
    body = r.json()
    assert body["name"] == "Russellville"
    names = [j["name"] for j in body["jurisdictions"]]
    assert names[:4] == [
        "City of Russellville",
        "Pope County",
        "Russellville School District",
        "State of Arkansas",
    ]
    # House 44 touches the zip's extent but covers none of it.
    assert "State House District 53" in names
    assert "State House District 44" not in names
    assert "State Senate District 25" in names
    assert set(body["split_by"]) == {"city_ward", "jp_district", "school_zone"}
    # Only governments that cover part of the zip, never another area's bodies.
    jurisdictions = {b["jurisdiction_name"] for b in body["bodies"]}
    assert jurisdictions == {
        "City of Russellville",
        "Pope County",
        "Russellville School District",
        "State of Arkansas",
    }
    _assert_sources_complete(body)


def test_locate_point(api):
    r = api.get("/api/docket/locate?lat=35.2775&lng=-93.1355")
    assert r.status_code == 200
    assert r.headers["cache-control"] == "no-store"
    d = r.json()
    assert d["zip"] == "72801"
    got = {k: (v or {}).get("label") for k, v in d["districts"].items()}
    assert got == {
        "city_ward": "Ward 2",
        "jp_district": "District 11",
        "school_zone": "Zone 4",
        "state_house": "House District 53",
        "state_senate": "Senate District 25",
    }
    assert d["unavailable"] == []
    _assert_sources_complete(d)


def test_point_in_a_post_body_matches_the_query_string(api):
    q = "lat=35.2775&lng=-93.1355"
    pt = {"lat": 35.2775, "lng": -93.1355}
    got = api.post("/api/docket/locate", json=pt)
    assert got.status_code == 200
    assert got.headers["cache-control"] == "no-store"
    assert got.json() == api.get(f"/api/docket/locate?{q}").json()

    got = api.post("/api/docket/reps", json={"zip": "72801", **pt})
    assert got.status_code == 200
    assert got.headers["cache-control"] == "no-store"
    assert got.json() == api.get(f"/api/docket/reps?zip=72801&{q}").json()
    # No point: still cacheable, same as GET.
    assert "max-age" in api.get("/api/docket/reps?zip=72801").headers["cache-control"]

    council = _body_ids(api)["City Council"]
    got = api.post(f"/api/docket/bodies/{council}?zip=72801", json=pt)
    assert got.status_code == 200
    assert got.headers["cache-control"] == "no-store"
    mine = [m["name"] for m in got.json()["members"] if m["represents_you"]]
    assert "Fred Teague" in mine and len(mine) == 3

    assert api.post("/api/docket/locate", content=b"not json").status_code == 400
    assert api.post("/api/docket/locate", json=[1, 2]).status_code == 400
    r = api.post("/api/docket/locate", json={"lat": True, "lng": 1})
    assert r.status_code == 400
    assert api.post("/api/docket/locate", json={}).json()["detail"]["code"] == "bad_request"


def test_access_log_never_carries_an_address_or_point():
    import logging

    from legtrack_platform.api.docket import redact_url

    assert redact_url("/api/docket/reps?zip=72801&lat=35.2&lng=-93.1") == (
        "/api/docket/reps?zip=72801"
    )
    assert redact_url("/api/docket/locate?address=1+Main+St") == "/api/docket/locate"
    assert redact_url("/api/docket/week?zip=72801") == "/api/docket/week?zip=72801"

    access = logging.getLogger("uvicorn.access")
    rec = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.7:5555", "GET", "/api/docket/locate?address=1+Main+St&lat=1", "1.1", 200),
        None,
    )
    for f in access.filters:
        f.filter(rec)
    line = rec.getMessage()
    assert "Main" not in line and "10.0.0.7" not in line and "lat" not in line
    other = logging.LogRecord(
        "uvicorn.access",
        logging.INFO,
        __file__,
        1,
        '%s - "%s %s HTTP/%s" %d',
        ("10.0.0.7:5555", "GET", "/api/bills?q=x", "1.1", 200),
        None,
    )
    for f in access.filters:
        f.filter(other)
    assert other.getMessage().startswith("10.0.0.7")

    geo = logging.LogRecord(
        "httpx",
        logging.INFO,
        __file__,
        1,
        'HTTP Request: %s %s "%s"',
        (
            "GET",
            "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress?address=1+Main",
            "200",
        ),
        None,
    )
    for f in logging.getLogger("httpx").filters:
        f.filter(geo)
    assert "Main" not in geo.getMessage()


def test_locate_point_outside_coverage(api):
    # Fayetteville, outside every covered zip.
    r = api.get("/api/docket/locate?lat=36.0626&lng=-94.1574")
    assert r.status_code == 422
    assert r.json()["detail"]["code"] == "outside_coverage"


def test_boundaries(api):
    r = api.get("/api/docket/boundaries?zip=72801&layer=city_ward")
    assert r.status_code == 200
    d = r.json()
    assert d["type"] == "FeatureCollection"
    assert [f["properties"]["label"] for f in d["features"]] == [
        "Ward 1",
        "Ward 2",
        "Ward 3",
        "Ward 4",
    ]
    assert d["sources"][0]["publisher"] == AR_GIS_PUBLISHER
    _assert_sources_complete(d)


# ---------------------------------------------------------------------------
# Week, item, meeting
# ---------------------------------------------------------------------------


def test_week_on_council_night(api):
    r = api.get("/api/docket/week?zip=72801&date=2026-08-20")
    assert r.status_code == 200
    d = r.json()
    assert d["today"] == "2026-08-20"
    council = next(m for m in d["upcoming"] if m["body"]["short_name"] == "City Council")
    assert council["date"] == "2026-08-20"
    assert council["item_count"] == 24
    assert council["video"]["url"].startswith("https://www.youtube.com/watch?v=")
    assert d["headline"]["tonight"]["body_short_name"] == "City Council"
    _assert_sources_complete(d)


def test_week_includes_upcoming_school_board(api):
    d = api.get("/api/docket/week?zip=72801&date=2026-10-16").json()
    board = [m for m in d["upcoming"] if m["body"]["short_name"] == "School Board"]
    assert [m["date"] for m in board] == ["2026-10-20"]
    _assert_sources_complete(d)


def test_week_next_reaches_past_the_week(api):
    # Sep 1: nothing this week, but the school board's Oct 20 meeting is on file.
    d = api.get("/api/docket/week?zip=72801&date=2026-09-01").json()
    assert d["quiet"] is True
    board = [m for m in d["next"] if m["body"]["short_name"] == "School Board"]
    assert [m["date"] for m in board] == ["2026-10-20"]
    assert board[0]["items"] == [] and board[0]["item_count"] > 0
    assert all(m["status"] != "cancelled" for m in d["next"])
    _assert_sources_complete(d)


@pytest.mark.asyncio
async def test_item_with_named_roll_call(api):
    item_id = await _item_id("old-business:2", "08202026-1172")
    r = api.get(f"/api/docket/items/{item_id}")
    assert r.status_code == 200
    d = r.json()
    assert d["section"] == "Old Business"
    assert d["title_as_posted"].startswith(
        "Consideration of an Ordinance Approving the Private Club Permit for Morelos"
    )
    assert d["outcome"]["status"] == "passed"
    assert (d["outcome"]["yes"], d["outcome"]["no"]) == (8, 0)
    roll = d["roll_call"]["votes"]
    assert len(roll) == 8
    assert all(v["position"] == "yes" for v in roll)
    assert all(v["member_id"] for v in roll)
    minutes = next(s for s in d["sources"] if s["id"] == d["outcome"]["source_id"])
    assert d["outcome"]["source_kind"] == "minutes"
    assert d["outcome"]["source_url"] == minutes["url"]
    _assert_sources_complete(d)


def test_items_without_a_parsed_outcome_point_at_posted_minutes(api, oct18):
    # Aug 11 school board: the minutes are posted, so no item there may say
    # "Outcome not posted yet"; unmatched items point at the minutes instead.
    bid = _body_ids(api)["School Board"]
    d = api.get(f"/api/docket/bodies/{bid}?zip=72801").json()
    aug = [m for m in d["recent"] if m["date"] == "2026-08-11"]
    assert aug
    meeting = api.get(f"/api/docket/meetings/{aug[0]['id']}").json()
    outcomes = [i["outcome"] for i in meeting["all_items"]]
    assert all(o["status"] != "not_posted" for o in outcomes)
    unmatched = [o for o in outcomes if o["status"] == "see_source" and o["as_written"] is None]
    assert unmatched
    assert all(o["source_kind"] == "minutes" and o["source_url"] for o in unmatched)


def test_cancelled_meeting_items_never_say_not_posted():
    # No source has listed a cancelled meeting yet, so this checks the read
    # path on an unsaved row instead of a stored one.
    m = docket_api.LocalMeeting(
        meeting_date=date(2026, 9, 1), status="cancelled", agenda_source_id=uuid.UUID(int=1)
    )
    o = docket_api.outcome_obj(None, m, date(2026, 10, 18), docket_api.Sources())
    assert (o["status"], o["label"], o["source_kind"]) == ("no_vote", "Meeting cancelled", "agenda")
    assert docket_api._meeting_status(m, date(2026, 10, 18)) == "cancelled"


@pytest.mark.asyncio
async def test_meeting_lists_all_items(api):
    item_id = await _item_id("old-business:1", "08202026-1172")
    meeting_id = api.get(f"/api/docket/items/{item_id}").json()["meeting"]["id"]
    d = api.get(f"/api/docket/meetings/{meeting_id}").json()
    assert d["status"] == "held"
    assert len(d["all_items"]) == 33
    _assert_sources_complete(d)


@pytest.mark.asyncio
async def test_meeting_video_recap_hides_pipeline(api):
    item_id = await _item_id("old-business:1", "08202026-1172")
    meeting_id = api.get(f"/api/docket/items/{item_id}").json()["meeting"]["id"]
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine)() as db:
        m = await db.get(LocalMeeting, uuid.UUID(meeting_id))
        before = dict(m.video)
        # The recap shape docket/video.py stores; the text here is a test value.
        m.video = {
            **before,
            "transcript_status": "transcribed",
            "recap": {
                "text": "[PLACEHOLDER] recap",
                "label": "From the meeting video",
                "generated_at": "x",
            },
            "pipeline": {"hearing_id": "h", "recap_rejected": None},
        }
        await db.commit()
        try:
            v = api.get(f"/api/docket/meetings/{meeting_id}").json()["video"]
        finally:
            m.video = before
            await db.commit()
    await engine.dispose()
    assert v["transcript_status"] == "transcribed"
    assert v["recap"]["label"] == "From the meeting video"
    assert "pipeline" not in v


# ---------------------------------------------------------------------------
# Reps and members
# ---------------------------------------------------------------------------


def test_reps_for_a_point(api):
    r = api.get("/api/docket/reps?zip=72801&lat=35.2775&lng=-93.1355")
    assert r.status_code == 200
    d = r.json()
    groups = {g["body"]["short_name"]: g for g in d["groups"]}
    council = groups["City Council"]
    mine = sorted(m["name"] for m in council["members"] if m["represents_you"])
    ward2 = sorted(m["name"] for m in council["members"] if m["seat"]["number"] == "2")
    # A point inside the city: its ward's two members plus the mayor.
    assert mine == sorted([*ward2, "Fred Teague"])
    assert len(ward2) == 2
    house = groups["State House"]["members"]
    assert [(m["name"], m["represents_you"]) for m in house] == [("Matt Duffield", True)]
    senate = groups["State Senate"]["members"][0]
    assert senate["name"] == "Breanne Davis"
    assert senate["recent_votes"]
    v = senate["recent_votes"][0]
    assert re.fullmatch(r"Yeas \d+, Nays \d+", v["outcome_label"])
    _assert_sources_complete(d)


def test_state_member_votes(api):
    d = api.get(f"/api/docket/members/{DAVIS}").json()
    assert d["name"] == "Breanne Davis"
    assert d["seat"]["label"] == "Senate District 25"
    assert len(d["recent_votes"]) == 5
    assert {v["position"] for v in d["recent_votes"]} <= {
        "yes",
        "no",
        "present",
        "not_voting",
        "excused",
    }
    _assert_sources_complete(d)
    publishers = {s["publisher"] for s in d["sources"]}
    assert "LegiScan" in publishers


@pytest.mark.asyncio
async def test_local_member_votes(api):
    item_id = await _item_id("old-business:1", "08202026-1172")
    item = api.get(f"/api/docket/items/{item_id}").json()
    member_id = item["roll_call"]["votes"][0]["member_id"]
    d = api.get(f"/api/docket/members/{member_id}").json()
    assert d["body_id"] == item["body"]["id"]
    titles = {v["item_id"]: v for v in d["recent_votes"]}
    assert titles[item_id]["position"] == "no"
    _assert_sources_complete(d)


PHOTOS = {"X-Square-Capabilities": "photos-v1"}


def _without_photo(o):
    if isinstance(o, dict):
        return {k: _without_photo(v) for k, v in o.items() if k != "photo"}
    if isinstance(o, list):
        return [_without_photo(v) for v in o]
    return o


async def _set_photo(member_id: str, url: str | None) -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "update local_members set photo_url = :url, photo_source_id = case when"
                " cast(:url as text) is null then null else (select id from"
                " local_source_documents where url = :roster) end where id = :id"
            ),
            {"url": url, "roster": COUNCIL_ROSTER_URL, "id": uuid.UUID(member_id)},
        )
    await engine.dispose()


def test_state_member_photo_needs_the_capability(api):
    legacy = api.get(f"/api/docket/members/{DAVIS}")
    assert "photo" not in legacy.json()
    assert legacy.headers["vary"] == "X-Square-Capabilities"
    got = api.get(f"/api/docket/members/{DAVIS}", headers=PHOTOS)
    assert got.headers["vary"] == "X-Square-Capabilities"
    d = got.json()
    assert re.fullmatch(
        r"https://arkleg\.state\.ar\.us/Content/photos/2025/Senate/\d+_sm\.jpg", d["photo"]["url"]
    )
    # The ArkLeg roster lists the member and is the photo's source.
    assert d["photo"]["source_id"] == d["source_id"]
    assert _without_photo(d) == legacy.json()
    _assert_sources_complete(d)


# A stand-in for an approved portrait's bytes, as in test_docket_photos.py.
PHOTO_BYTES = b"x" * 5000
PHOTO_SHA = hashlib.sha256(PHOTO_BYTES).hexdigest()
PHOTO_ORIGIN = "https://www.russellvillearkansas.org/ImageRepository/Document?documentID=test"


async def _put_copy(member_id: str, sha: str | None) -> None:
    """Our copy of PHOTO_BYTES, and the member pointed at ``sha`` (or not)."""
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "insert into local_photo_copies (sha256, content_type, data, size, origin_url,"
                " fetched_at) values (:sha, 'image/jpeg', :data, :size, :url, now())"
                " on conflict do nothing"
            ),
            {"sha": PHOTO_SHA, "data": PHOTO_BYTES, "size": len(PHOTO_BYTES), "url": PHOTO_ORIGIN},
        )
        await conn.execute(
            text("update local_members set photo_sha256 = :sha where id = :id"),
            {"sha": sha, "id": uuid.UUID(member_id)},
        )
    await engine.dispose()


async def _drop_copies() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text("update local_members set photo_sha256 = null"))
        await conn.execute(text("delete from local_photo_copies"))
    await engine.dispose()


def _council_member(api) -> str:
    d = api.get("/api/docket/reps?zip=72801", headers=PHOTOS).json()
    council = next(g for g in d["groups"] if g["body"]["short_name"] == "City Council")
    assert all(m["photo"] is None for m in council["members"])
    return council["members"][0]["id"]


@pytest.mark.asyncio
async def test_local_member_photo_only_once_approved_and_copied(api):
    member_id = _council_member(api)
    await _set_photo(member_id, PHOTO_ORIGIN)
    try:
        # Approved, but no copy yet: no photo, so the app shows initials and
        # never loads the county's server.
        d = api.get(f"/api/docket/members/{member_id}", headers=PHOTOS).json()
        assert d["photo"] is None
        await _put_copy(member_id, PHOTO_SHA)
        legacy = api.get(f"/api/docket/members/{member_id}").json()
        assert "photo" not in legacy
        d = api.get(f"/api/docket/members/{member_id}", headers=PHOTOS).json()
        assert d["photo"]["url"] == (
            f"https://api.example.org/api/docket/photos/{PHOTO_SHA}.jpg"
        )
        # The source is still the roster page the person approved it from.
        roster = next(s for s in d["sources"] if s["id"] == d["photo"]["source_id"])
        assert roster["url"] == COUNCIL_ROSTER_URL
        assert _without_photo({k: v for k, v in d.items() if k != "sources"}) == {
            k: v for k, v in legacy.items() if k != "sources"
        }
        _assert_sources_complete(d)
    finally:
        await _drop_copies()
        await _set_photo(member_id, None)


@pytest.mark.asyncio
async def test_photo_route_serves_only_a_copy_in_use(api):
    member_id = _council_member(api)
    path = f"/api/docket/photos/{PHOTO_SHA}.jpg"
    await _set_photo(member_id, PHOTO_ORIGIN)
    await _put_copy(member_id, None)
    try:
        # A copy no member points at is not served.
        assert api.get(path).status_code == 404
        await _put_copy(member_id, PHOTO_SHA)
        r = api.get(path, headers={"Origin": "https://square.stategov.io"})
        assert r.status_code == 200 and r.content == PHOTO_BYTES
        assert r.headers["content-type"] == "image/jpeg"
        assert r.headers["cache-control"] == "public, max-age=31536000, immutable"
        assert r.headers["etag"] == f'"{PHOTO_SHA}"'
        assert r.headers["cross-origin-resource-policy"] == "cross-origin"
        assert r.headers["access-control-allow-origin"] == "https://square.stategov.io"
        again = api.get(path, headers={"If-None-Match": f'"{PHOTO_SHA}"'})
        assert again.status_code == 304 and not again.content
        # The wrong extension, an unknown digest and a malformed name are 404.
        assert api.get(f"/api/docket/photos/{PHOTO_SHA}.png").status_code == 404
        assert api.get(f"/api/docket/photos/{'0' * 64}.jpg").status_code == 404
        assert api.get("/api/docket/photos/not-a-digest.jpg").status_code == 404
        assert api.get(f"/api/docket/photos/{PHOTO_SHA}").status_code == 404
        # A page of faces does not use the default bucket.
        for _ in range(130):
            assert api.get(path, headers={"If-None-Match": f'"{PHOTO_SHA}"'}).status_code == 304
        assert api.get("/api/docket/places").status_code == 200
    finally:
        await _drop_copies()
        await _set_photo(member_id, None)


@pytest.mark.asyncio
async def test_photo_route_refuses_bytes_that_do_not_match_their_name(api):
    member_id = _council_member(api)
    await _set_photo(member_id, PHOTO_ORIGIN)
    await _put_copy(member_id, PHOTO_SHA)
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(
            text("update local_photo_copies set data = :d where sha256 = :sha"),
            {"d": b"y" * 5000, "sha": PHOTO_SHA},
        )
    await engine.dispose()
    try:
        assert api.get(f"/api/docket/photos/{PHOTO_SHA}.jpg").status_code == 404
    finally:
        await _drop_copies()
        await _set_photo(member_id, None)


def _origin(content: bytes, status: int = 200, ctype: str = "image/jpeg"):
    seen: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(str(req.url))
        return httpx.Response(status, headers={"content-type": ctype}, content=content)

    return httpx.AsyncClient(transport=httpx.MockTransport(handler)), seen


def _review(member_id: str, sha: str) -> dict:
    return {
        "body_slug": "russellville-city-council",
        "entries": [
            {
                "member_id": member_id,
                "member_name": "test",
                "photo_url": PHOTO_ORIGIN,
                "image": {"content_type": "image/jpeg", "bytes": 5000, "sha256": sha},
                "status": "candidate",
                "approved": True,
                "reviewed_by": "test",
                "reviewed_at": "2026-10-27",
            }
        ],
    }


@pytest.mark.asyncio
async def test_mirror_copies_only_the_reviewed_bytes(api):
    member_id = _council_member(api)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=UTC)
    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        # Not applied yet: nothing fetched, nothing copied.
        client, seen = _origin(PHOTO_BYTES)
        async with client, maker() as db:
            out = await photos.mirror_review(db, client, _review(member_id, PHOTO_SHA), now)
            assert out["counts"] == {"not_applied": 1} and not seen
        await _set_photo(member_id, PHOTO_ORIGIN)
        # The origin now serves other bytes: reported, not stored, not pointed.
        client, seen = _origin(b"y" * 5000)
        async with client, maker() as db:
            out = await photos.mirror_review(db, client, _review(member_id, PHOTO_SHA), now)
            assert out["counts"] == {"changed": 1}
            assert "review it again" in out["problems"][0]
            await db.commit()
        assert api.get(f"/api/docket/members/{member_id}", headers=PHOTOS).json()["photo"] is None
        # The reviewed bytes: copied and pointed, once.
        client, seen = _origin(PHOTO_BYTES)
        async with client, maker() as db:
            out = await photos.mirror_review(db, client, _review(member_id, PHOTO_SHA), now)
            assert out["counts"] == {"copied": 1, "pointed": 1}
            await db.commit()
            out = await photos.mirror_review(db, client, _review(member_id, PHOTO_SHA), now)
            assert out["counts"] == {"unchanged": 1} and len(seen) == 1
        d = api.get(f"/api/docket/members/{member_id}", headers=PHOTOS).json()
        assert d["photo"]["url"].endswith(f"/api/docket/photos/{PHOTO_SHA}.jpg")
        r = api.get(f"/api/docket/photos/{PHOTO_SHA}.jpg")
        assert r.status_code == 200 and r.content == PHOTO_BYTES
        # Withdrawn: apply clears the pointer and prune deletes the copy.
        await _set_photo(member_id, None)
        async with maker() as db:
            await db.execute(text("update local_members set photo_sha256 = null"))
            assert await photos.prune_copies(db) == 1
            await db.commit()
        assert api.get(f"/api/docket/photos/{PHOTO_SHA}.jpg").status_code == 404
    finally:
        await engine.dispose()
        await _drop_copies()
        await _set_photo(member_id, None)


@pytest.mark.asyncio
async def test_recheck_flags_a_changed_origin_and_keeps_the_copy(api):
    member_id = _council_member(api)
    now = datetime(2026, 10, 27, 15, 0, tzinfo=UTC)
    await _set_photo(member_id, PHOTO_ORIGIN)
    await _put_copy(member_id, PHOTO_SHA)
    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    async def recheck(client, at):
        async with client, maker() as db:
            out = await photos.recheck_copies(db, client, at)
            await db.commit()
            h = await docket_health.photos_view(db)
            checks = (await docket_health.build_health(db, at))["checks"]
        return out, h, checks

    try:
        client, seen = _origin(PHOTO_BYTES)
        out, h, checks = await recheck(client, now)
        assert out == {"same": 1} and len(seen) == 1
        assert h["approved"] == h["copied"] == 1 and h["missing"] == 0 and not h["changed"]
        assert checks["photos_copied"] and checks["photos_unchanged"]
        # Checked within the day: not fetched again.
        client, seen = _origin(PHOTO_BYTES)
        out, _, _ = await recheck(client, now + timedelta(hours=6))
        assert out == {} and not seen
        # A refusal (Cloudflare's 429) is a failed check, not a change.
        client, _ = _origin(b"", status=429, ctype="text/html")
        out, h, checks = await recheck(client, now + timedelta(days=1))
        assert out == {"failed": 1} and h["check_failed"] == 1 and checks["photos_unchanged"]
        # Different bytes at the origin: flagged, and our copy is still served.
        client, _ = _origin(b"y" * 5000)
        out, h, checks = await recheck(client, now + timedelta(days=2))
        assert out == {"changed": 1} and checks["photos_unchanged"] is False
        assert h["changed"][0]["body"] == "russellville-city-council"
        r = api.get(f"/api/docket/photos/{PHOTO_SHA}.jpg")
        assert r.status_code == 200 and r.content == PHOTO_BYTES
        # The origin serves the approved bytes again: the flag clears.
        client, _ = _origin(PHOTO_BYTES)
        out, h, checks = await recheck(client, now + timedelta(days=3))
        assert out == {"same": 1} and checks["photos_unchanged"] and not h["changed"]
        # Approved without a copy: the members show initials, and health says so.
        await _put_copy(member_id, None)
        async with maker() as db:
            checks = (await docket_health.build_health(db, now))["checks"]
        assert checks["photos_copied"] is False
    finally:
        await engine.dispose()
        await _drop_copies()
        await _set_photo(member_id, None)


def test_school_board_named_votes_from_minutes(api):
    d = api.get("/api/docket/reps?zip=72801").json()
    board = next(g for g in d["groups"] if g["body"]["short_name"] == "School Board")
    assert len(board["members"]) == 7
    voted = [m for m in board["members"] if m["recent_votes"]]
    assert len(voted) == 7


# ---------------------------------------------------------------------------
# Week filters and body pages
# ---------------------------------------------------------------------------


def _body_ids(api) -> dict[str, str]:
    bodies = api.get("/api/docket/places/72801").json()["bodies"]
    return {b["short_name"]: b["id"] for b in bodies}


@pytest.fixture
def oct18(monkeypatch):
    monkeypatch.setattr(docket_api, "_today", lambda: date(2026, 10, 18))


def test_week_filters_by_level_and_body(api):
    ids = _body_ids(api)
    d = api.get("/api/docket/week?zip=72801&date=2026-10-16&level=schools").json()
    assert d["filter"] == {"body_id": None, "level": "schools"}
    assert {m["body"]["level"] for m in d["upcoming"]} == {"schools"}
    assert [m["date"] for m in d["upcoming"]] == ["2026-10-20"]
    d = api.get("/api/docket/week?zip=72801&date=2026-10-16&level=city").json()
    assert all(m["body"]["level"] == "city" for m in d["upcoming"] + d["recent"])
    assert "2026-10-20" not in [m["date"] for m in d["upcoming"]]
    council = ids["City Council"]
    d = api.get(f"/api/docket/week?zip=72801&date=2026-08-20&body_id={council}").json()
    assert [(m["body"]["id"], m["date"]) for m in d["upcoming"]] == [(council, "2026-08-20")]
    d = api.get(f"/api/docket/week?zip=72801&date=2026-08-20&body_id={ids['School Board']}")
    assert all(m["body"]["id"] == ids["School Board"] for m in d.json()["upcoming"])


def test_week_filter_errors(api):
    r = api.get("/api/docket/week?zip=72801&level=township")
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_request"
    r = api.get("/api/docket/week?zip=72801&body_id=nope")
    assert r.status_code == 400
    r = api.get(f"/api/docket/week?zip=72801&body_id={uuid.UUID(int=0)}")
    assert r.status_code == 404
    assert r.json()["detail"]["code"] == "not_found"


def test_body_page_council(api, oct18):
    council = _body_ids(api)["City Council"]
    r = api.get(f"/api/docket/bodies/{council}?zip=72801")
    assert r.status_code == 200
    d = r.json()
    assert d["body"]["id"] == council
    assert d["today"] == "2026-10-18"
    # Eight council members plus the mayor, who is listed with the council.
    assert len(d["members"]) == 9
    mayor = d["members"][0]
    assert (mayor["name"], mayor["role"], mayor["seat"]["kind"]) == (
        "Fred Teague",
        "Mayor",
        "mayor",
    )
    assert all(m["selection"] is None for m in d["members"])
    assert d["body"]["seat_count"] == 8
    assert (d["body"]["appointed"], d["body"]["appointed_how"]) == (False, None)

    part = d["body"]["participation"]
    assert [p["topic"] for p in part] == [
        "sign_up",
        "speaking_time",
        "agenda_meeting",
        "where",
        "watch",
    ]
    assert all(p["source_url"].startswith("https://www.russellvillearkansas.org/") for p in part)
    assert d["upcoming"] == []
    assert [m["date"] for m in d["recent"]] == ["2026-08-20"]
    meeting = d["recent"][0]
    assert meeting["item_count"] == 24
    decided = [i for i in meeting["items"] if i["outcome"]["status"] == "passed"]
    assert decided
    assert d["next_before"] is None
    _assert_sources_complete(d)


def test_body_page_pages_backward(api, oct18):
    board = _body_ids(api)["School Board"]
    d = api.get(f"/api/docket/bodies/{board}?zip=72801").json()
    assert [m["date"] for m in d["upcoming"]] == ["2026-10-20"]
    assert d["next"]["date"] == "2026-10-20"
    assert [m["date"] for m in d["recent"]] == ["2026-08-11"]
    assert len(d["members"]) == 7
    assert all(m["recent_votes"] for m in d["members"])
    d = api.get(f"/api/docket/bodies/{board}?zip=72801&before=2026-10-21&limit=1").json()
    assert [m["date"] for m in d["recent"]] == ["2026-10-20"]
    assert d["next_before"] == "2026-10-20"
    d = api.get(f"/api/docket/bodies/{board}?zip=72801&before=2026-10-20&limit=1").json()
    assert [m["date"] for m in d["recent"]] == ["2026-08-11"]
    assert d["next_before"] is None
    _assert_sources_complete(d)


def test_body_page_state_chamber(api, oct18):
    house = _body_ids(api)["State House"]
    d = api.get(f"/api/docket/bodies/{house}?zip=72801&lat=35.2775&lng=-93.1355").json()
    assert [(m["name"], m["represents_you"]) for m in d["members"]] == [("Matt Duffield", True)]
    assert d["members"][0]["recent_votes"]
    assert d["upcoming"] == [] and d["recent"] == []
    assert d["next_before"] is None
    _assert_sources_complete(d)


def test_body_page_errors(api):
    council = _body_ids(api)["City Council"]
    for path, status in (
        ("/api/docket/bodies/nope?zip=72801", 400),
        (f"/api/docket/bodies/{uuid.UUID(int=0)}?zip=72801", 404),
        (f"/api/docket/bodies/{council}", 400),
        (f"/api/docket/bodies/{council}?zip=72801&limit=0", 400),
        (f"/api/docket/bodies/{council}?zip=72801&limit=51", 400),
        (f"/api/docket/bodies/{council}?zip=72801&before=Aug", 400),
    ):
        assert api.get(path).status_code == status, path


def test_body_freshness(api, oct18):
    ids = _body_ids(api)
    council = api.get(f"/api/docket/bodies/{ids['City Council']}?zip=72801").json()
    f = council["body"]["freshness"]
    assert f["last_check"] == "ok"
    assert f["last_check_note"] is None
    assert f["last_checked_at"]
    # One meeting with minutes is too few to say how long minutes usually take.
    assert f["minutes_lag"] is None
    assert f["next_minutes"] is None
    assert all("changed_at" in s for s in council["sources"])
    cov = council["body"]["coverage"]
    assert cov["status"] == "live"
    assert cov["meetings_on_file"] == 1
    assert cov["last_meeting_on"] == "2026-08-20"

    quorum = api.get(f"/api/docket/bodies/{ids['Quorum Court']}?zip=72801").json()
    f = quorum["body"]["freshness"]
    assert f["last_check"] == "failed"
    assert f["last_check_note"] == "www.popecountyar.gov could not be reached."
    cov = quorum["body"]["coverage"]
    assert cov["status"] == "blocked"
    assert cov["reason"].startswith("www.popecountyar.gov could not be reached.")
    assert "Journals of Proceedings provided by the Pope County Clerk" in cov["reason"]
    assert "Nothing from the Quorum Court is on file yet." in cov["reason"]

    board = api.get(f"/api/docket/bodies/{ids['School Board']}?zip=72801").json()
    assert board["body"]["freshness"]["last_checked_at"] is None


# ---------------------------------------------------------------------------
# Push devices and alerts (app product state, docket_app schema)
# ---------------------------------------------------------------------------

# Test-only token shape; nothing is sent to Expo from these tests.
TOKEN = "ExponentPushToken[docket-test-token-0001]"


async def _sql(stmt: str, **params):
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        res = await conn.execute(text(stmt), params)
        rows = res.fetchall() if res.returns_rows else None
    await engine.dispose()
    return rows


async def _clear_devices():
    await _sql("truncate docket_app.sent_alerts, docket_app.follows, docket_app.devices")


@pytest.mark.asyncio
async def test_device_registration(api):
    await _clear_devices()
    decided = await _item_id("old-business:2", "08202026-1172")
    council = _body_ids(api)["City Council"]

    assert api.post("/api/docket/devices", json={"expo_token": "nope"}).status_code == 400
    r = api.post("/api/docket/devices", json={"expo_token": TOKEN, "platform": "web"})
    assert r.status_code == 400
    assert r.json()["detail"]["code"] == "bad_request"

    r = api.post(
        "/api/docket/devices",
        json={"expo_token": TOKEN, "platform": "ios", "zip": "72801", "item_ids": [decided]},
    )
    assert r.status_code == 201
    d = r.json()
    assert "expo_token" not in d
    assert d["item_ids"] == [decided]
    assert d["prefs"] == {
        "tonight": False,
        "decided": True,
        "big_items": False,
        "big_item_min_cents": None,
    }
    device = d["id"]
    # The same token again (a reinstall) reuses the device.
    again = api.post("/api/docket/devices", json={"expo_token": TOKEN})
    assert again.status_code == 200
    assert again.json()["id"] == device

    unknown = str(uuid.uuid4())
    # An unknown id is skipped and named; the known ones still save.
    r = api.put(
        f"/api/docket/devices/{device}/follows",
        json={"item_ids": [decided, unknown], "body_ids": [council]},
    )
    assert r.status_code == 200
    assert r.json()["item_ids"] == [decided]
    assert r.json()["ignored_ids"] == [unknown]
    r = api.put(f"/api/docket/devices/{device}/follows", json={"item_ids": ["not-a-uuid"]})
    assert r.status_code == 400
    r = api.put(
        f"/api/docket/devices/{device}/follows", json={"item_ids": [decided], "body_ids": [council]}
    )
    assert r.json()["body_ids"] == [council]
    assert r.json()["ignored_ids"] == []
    r = api.patch(
        f"/api/docket/devices/{device}",
        json={"prefs": {"big_items": True, "big_item_min_cents": 5_000_000}},
    )
    assert r.json()["prefs"]["big_items"] is True
    assert r.json()["prefs"]["tonight"] is False
    assert api.patch(f"/api/docket/devices/{device}", json={"prefs": {"x": 1}}).status_code == 400

    assert api.delete(f"/api/docket/devices/{device}").status_code == 204
    assert api.get(f"/api/docket/devices/{device}").status_code == 404
    await _clear_devices()


@pytest.mark.asyncio
async def test_alerts_tonight_decided_and_big(api, monkeypatch):
    from legtrack_platform.docket import alerts
    from legtrack_platform.docket.parsing import CHICAGO

    await _clear_devices()
    decided = await _item_id("old-business:2", "08202026-1172")
    school = (
        await _sql(
            "select i.id from local_agenda_items i join local_meetings m on m.id = i.meeting_id"
            " where m.external_key = '750937' and i.kind != 'procedural' order by i.ordinal limit 1"
        )
    )[0][0]
    council = _body_ids(api)["City Council"]
    device = api.post(
        "/api/docket/devices",
        json={
            "expo_token": TOKEN,
            "zip": "72801",
            "item_ids": [decided, str(school)],
            "body_ids": [council],
            "prefs": {"tonight": True, "big_items": True, "big_item_min_cents": 1_000_000},
        },
    ).json()["id"]
    # The device and its follows started before the August council meeting.
    await _sql(
        "update docket_app.devices set created_at = '2026-08-01T12:00:00-05:00' where id = :d",
        d=uuid.UUID(device),
    )
    await _sql(
        "update docket_app.follows set created_at = '2026-08-01T12:00:00-05:00'"
        " where device_id = :d",
        d=uuid.UUID(device),
    )

    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        # Morning of the school board's October 20 meeting (5 p.m.).
        async with maker() as db:
            due = await alerts.collect(db, datetime(2026, 10, 20, 9, 0, tzinfo=CHICAGO))
        # The followed council's other outcomes come as one meeting alert; its
        # cases are in test_alerts_for_followed_bodies.
        assert sorted(a.key.split(":")[0] for a in due) == ["decided", "decided-meeting", "tonight"]
        due = [a for a in due if not a.key.startswith("decided-meeting:")]
        kinds = {a.kind: a for a in due}
        assert set(kinds) == {"tonight", "decided"}
        assert kinds["tonight"].title == "Tonight: School Board at 5 p.m."
        assert kinds["decided"].title == "City Council: Passed 8-0"
        # Before 8 a.m. nothing about tonight goes out.
        async with maker() as db:
            early = await alerts.collect(db, datetime(2026, 10, 20, 7, 0, tzinfo=CHICAGO))
        assert {a.kind for a in early} == {"decided"}

        # Big items: council items posted August 17 for the August 20 meeting.
        await _sql(
            "update local_agenda_items set created_at = '2026-08-17T12:00:00-05:00'"
            " where meeting_id = (select id from local_meetings where external_key = '08202026-1172')"
        )
        async with maker() as db:
            due_aug = await alerts.collect(db, datetime(2026, 8, 19, 12, 0, tzinfo=CHICAGO))
        big = [a for a in due_aug if a.kind == "big"]
        assert big
        assert all(a.title == "New on the City Council agenda" for a in big)
        assert all(a.body.endswith(")") and "$" in a.body for a in big)
        assert len(due_aug) <= alerts.MAX_PER_DEVICE

        # Send the October batch: Expo accepts one, says the other token is gone.
        posted = []

        def expo(request: httpx.Request) -> httpx.Response:
            msgs = json.loads(request.content)
            posted.append(msgs)
            data = [{"status": "ok", "id": "ticket-1"}] + [
                {
                    "status": "error",
                    "message": "not registered",
                    "details": {"error": "DeviceNotRegistered"},
                }
                for _ in msgs[1:]
            ]
            return httpx.Response(200, json={"data": data})

        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(expo)) as c:
            stats = await alerts.send(db, c, due)
        assert stats == {"due": 2, "sent": 1, "errors": 1, "disabled": 1}
        assert all(m["to"] == TOKEN and m["data"]["item_id"] for m in posted[0])
        rows = await _sql("select status from docket_app.sent_alerts order by status")
        assert [r[0] for r in rows] == ["error", "ok"]
        # Already sent, and the device is now disabled: nothing more is due.
        async with maker() as db:
            assert await alerts.collect(db, datetime(2026, 10, 20, 9, 0, tzinfo=CHICAGO)) == []

        # A network failure releases the claims so the next run retries.
        await _sql("update docket_app.devices set disabled_at = null")
        await _sql("truncate docket_app.sent_alerts")

        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline", request=request)

        monkeypatch.setattr(alerts, "_sleep", _no_sleep)
        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(down)) as c:
            stats = await alerts.send(db, c, due)
        assert stats["errors"] == 2
        assert await _sql("select count(*) from docket_app.sent_alerts") == [(0,)]
    finally:
        await engine.dispose()
        await _clear_devices()


async def _no_sleep(_seconds: float) -> None:
    return None


@pytest.mark.asyncio
async def test_alerts_for_followed_bodies(api, monkeypatch):
    """A followed board: one decided alert per meeting, and tonight on its meeting day."""
    from legtrack_platform.docket import alerts
    from legtrack_platform.docket.parsing import CHICAGO

    await _clear_devices()
    ids = _body_ids(api)
    council, school = ids["City Council"], ids["School Board"]
    council_meeting, school_meeting = (
        r[0]
        for r in await _sql(
            "select id from local_meetings where external_key in ('08202026-1172', '750937')"
            " order by external_key = '750937'"
        )
    )
    # The council meeting's decided items that are not procedural, in agenda order.
    decided = await _sql(
        "select i.id, o.label from local_agenda_items i join local_outcomes o on o.item_id = i.id"
        " where i.meeting_id = :m and i.kind != 'procedural' and o.status = any(:s)"
        " order by i.ordinal",
        m=council_meeting,
        s=list(alerts.DECIDED_STATUSES),
    )
    assert len(decided) >= 3
    device = api.post(
        "/api/docket/devices",
        json={"expo_token": TOKEN, "zip": "72801", "body_ids": [council, school]},
    ).json()["id"]

    async def follows_since(when: datetime) -> None:
        await _sql(
            "update docket_app.follows set created_at = :t where device_id = :d",
            t=when,
            d=uuid.UUID(device),
        )

    async def due_at(hour: int = 9) -> dict[str, alerts.Alert]:
        async with maker() as db:
            due = await alerts.collect(db, datetime(2026, 10, 20, hour, 0, tzinfo=CHICAGO))
        return {a.key: a for a in due}

    aug1 = datetime(2026, 8, 1, 12, 0, tzinfo=CHICAGO)
    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        await follows_since(aug1)
        # Registered with no prefs: no server tonight alert, the app sends its own.
        due = await due_at()
        assert f"decided-meeting:{council_meeting}" in due
        assert not any(k.startswith("tonight") for k in due)
        r = api.patch(f"/api/docket/devices/{device}", json={"prefs": {"tonight": True}})
        assert r.status_code == 200
        due = await due_at()
        # Grouped: every decided council item in one alert that opens the meeting.
        grouped = due[f"decided-meeting:{council_meeting}"]
        assert grouped.title == f"City Council decided {len(decided)} items"
        assert grouped.item_id is None and grouped.meeting_id == council_meeting
        assert grouped.kind == "decided" and grouped.body
        # Tonight for the board's meeting day, with no item behind it.
        tonight = due[f"tonight-body:{school_meeting}:2026-10-20"]
        assert tonight.title == "Tonight: School Board at 5 p.m."
        assert tonight.item_id is None and tonight.body
        # Other meetings of the two boards may have outcomes of their own.
        assert {k for k in due if not k.startswith("decided-meeting:")} == {tonight.key}
        early = await due_at(hour=7)
        assert grouped.key in early and tonight.key not in early

        # Procedural items never count.
        (kind,) = (
            await _sql("select kind from local_agenda_items where id = :i", i=decided[0][0])
        )[0]
        await _sql(
            "update local_agenda_items set kind = 'procedural' where id = :i", i=decided[0][0]
        )
        assert (await due_at())[grouped.key].title == (
            f"City Council decided {len(decided) - 1} items"
        )
        await _sql("update local_agenda_items set kind = :k where id = :i", k=kind, i=decided[0][0])

        # Overlap: items followed directly keep their own alerts and leave the
        # group; with one item left the alert reads like an item alert.
        school_item = (
            await _sql(
                "select id from local_agenda_items where meeting_id = :m"
                " and kind != 'procedural' order by ordinal limit 1",
                m=school_meeting,
            )
        )[0][0]
        direct = [str(i) for i, _ in decided[1:]] + [str(school_item)]
        r = api.put(
            f"/api/docket/devices/{device}/follows",
            json={"item_ids": direct, "body_ids": [council, school]},
        )
        assert r.status_code == 200
        await follows_since(aug1)
        # Every item alert is wanted here, not the first MAX_PER_DEVICE.
        monkeypatch.setattr(alerts, "MAX_PER_DEVICE", 100)
        due = await due_at()
        single = due[f"decided-meeting:{council_meeting}"]
        assert single.title == f"City Council: {decided[0][1]}"
        assert single.item_id == decided[0][0]
        assert sum(k.startswith("decided:") for k in due) == len(decided) - 1
        # The school item's own tonight alert covers the board's meeting.
        assert f"tonight:{school_item}:2026-10-20" in due
        assert not any(k.startswith("tonight-body:") for k in due)
        api.put(
            f"/api/docket/devices/{device}/follows",
            json={"item_ids": [], "body_ids": [council, school]},
        )

        # A board followed after its outcomes came in sends no decided alert.
        await follows_since(datetime(2099, 1, 1, tzinfo=CHICAGO))
        assert not any(k.startswith("decided") for k in await due_at())

        # A cancelled meeting sends neither alert.
        await follows_since(aug1)
        statuses = await _sql(
            "select id, status from local_meetings where id in (:a, :b)",
            a=council_meeting,
            b=school_meeting,
        )
        await _sql(
            "update local_meetings set status = 'cancelled' where id in (:a, :b)",
            a=council_meeting,
            b=school_meeting,
        )
        try:
            due = await due_at()
            assert grouped.key not in due and tonight.key not in due
        finally:
            for mid, status in statuses:
                await _sql("update local_meetings set status = :s where id = :i", s=status, i=mid)

        # A meeting alert goes out without an item id, so the app opens the meeting.
        posted = []

        def expo(request: httpx.Request) -> httpx.Response:
            msgs = json.loads(request.content)
            posted.extend(msgs)
            return httpx.Response(200, json={"data": [{"status": "ok", "id": "t"} for _ in msgs]})

        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(expo)) as c:
            stats = await alerts.send(db, c, [grouped])
        assert stats["sent"] == 1
        assert posted[0]["data"] == {"alert": "decided", "meeting_id": str(council_meeting)}
        due = await due_at()
        assert grouped.key not in due and tonight.key in due
    finally:
        await engine.dispose()
        await _clear_devices()


async def test_alert_job_expires_quiet_devices_and_old_history(api):
    from legtrack_platform.docket import alerts
    from legtrack_platform.docket.parsing import CHICAGO

    await _clear_devices()
    stale = api.post("/api/docket/devices", json={"expo_token": TOKEN}).json()["id"]
    fresh = api.post(
        "/api/docket/devices", json={"expo_token": "ExponentPushToken[fresh-device-0001]"}
    ).json()["id"]
    now = datetime(2026, 10, 18, 12, 0, tzinfo=CHICAGO)
    await _sql(
        "update docket_app.devices set last_seen_at = :t where id = :d",
        t=now - alerts.DEVICE_TTL - timedelta(days=1),
        d=uuid.UUID(stale),
    )
    for key, age in (("old", alerts.SENT_TTL + timedelta(days=1)), ("new", timedelta(days=1))):
        for dev in (stale, fresh):
            await _sql(
                "insert into docket_app.sent_alerts (id, device_id, alert_key, kind, title, body,"
                " status, created_at) values (gen_random_uuid(), :d, :k, 'tonight', 't', 'b',"
                " 'ok', :c)",
                d=uuid.UUID(dev),
                k=key,
                c=now - age,
            )
    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            assert await alerts.expire(db, now) == {"expired_devices": 1, "expired_sent": 1}
        assert await _sql("select id from docket_app.devices") == [(uuid.UUID(fresh),)]
        assert await _sql("select alert_key from docket_app.sent_alerts") == [("new",)]
        # Any device call is a check-in.
        before = (await _sql("select last_seen_at from docket_app.devices"))[0][0]
        assert api.get(f"/api/docket/devices/{fresh}").json()["last_seen_at"]
        after = (await _sql("select last_seen_at from docket_app.devices"))[0][0]
        assert after > before
    finally:
        await engine.dispose()
        await _clear_devices()


@pytest.mark.asyncio
async def test_push_receipts_record_failures_and_disable_gone_devices(api, monkeypatch):
    """Receipts: delivered, failed with the APNs detail, gone device disabled,
    too young to ask, still pending, and unconfirmed after a day."""
    from legtrack_platform.docket import alerts
    from legtrack_platform.docket.parsing import CHICAGO

    await _clear_devices()
    kept = api.post("/api/docket/devices", json={"expo_token": TOKEN}).json()["id"]
    gone = api.post(
        "/api/docket/devices", json={"expo_token": "ExponentPushToken[gone-device-0001]"}
    ).json()["id"]
    now = datetime.now(CHICAGO)
    rows = {
        # ticket: (device, age)
        "t-ok": (kept, timedelta(minutes=20)),
        "t-gone": (gone, timedelta(minutes=20)),
        "t-creds": (kept, timedelta(minutes=30)),
        "t-young": (kept, timedelta(minutes=5)),
        "t-pending": (kept, timedelta(minutes=40)),
        "t-lost": (kept, timedelta(hours=25)),
    }
    for ticket, (dev, age) in rows.items():
        await _sql(
            "insert into docket_app.sent_alerts (id, device_id, alert_key, kind, title, body,"
            " status, ticket_id, created_at) values (gen_random_uuid(), :d, :k, 'decided', 't',"
            " 'b', 'ok', :k, :c)",
            d=uuid.UUID(dev),
            k=ticket,
            c=now - age,
        )
    asked = []

    def expo(request: httpx.Request) -> httpx.Response:
        assert str(request.url) == alerts.EXPO_RECEIPTS_URL
        ids = json.loads(request.content)["ids"]
        asked.append(set(ids))
        answers = {
            "t-ok": {"status": "ok"},
            "t-gone": {
                "status": "error",
                "message": "not a registered push notification recipient",
                "details": {"error": "DeviceNotRegistered"},
            },
            "t-creds": {
                "status": "error",
                "message": "could not find APNs credentials",
                "details": {
                    "error": "InvalidCredentials",
                    "apns": {"reason": "InvalidProviderToken"},
                },
            },
        }
        return httpx.Response(200, json={"data": {i: answers[i] for i in ids if i in answers}})

    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(expo)) as c:
            stats = await alerts.check_receipts(db, c, now)
        assert stats == {
            "receipts_delivered": 1,
            "receipts_failed": 2,
            "receipts_unconfirmed": 1,
            "receipts_disabled": 1,
        }
        # Only tickets at least RECEIPT_DELAY old are asked about.
        assert asked == [{"t-ok", "t-gone", "t-creds", "t-pending", "t-lost"}]
        status = dict(await _sql("select ticket_id, status from docket_app.sent_alerts"))
        assert status == {
            "t-ok": "delivered",
            "t-gone": "failed",
            "t-creds": "failed",
            "t-young": "ok",
            "t-pending": "ok",
            "t-lost": "unconfirmed",
        }
        errors = dict(
            await _sql(
                "select ticket_id, error from docket_app.sent_alerts where status = 'failed'"
            )
        )
        assert errors["t-gone"].startswith("DeviceNotRegistered: not a registered")
        assert errors["t-creds"] == (
            "InvalidCredentials: could not find APNs credentials"
            ' {"apns": {"reason": "InvalidProviderToken"}}'
        )
        disabled = dict(await _sql("select id, disabled_reason from docket_app.devices"))
        assert disabled == {uuid.UUID(kept): None, uuid.UUID(gone): "Expo: DeviceNotRegistered"}

        async with maker() as db:
            pushes = await docket_health.pushes_view(db, now)
            checks = (await docket_health.build_health(db, now))["checks"]
        assert pushes == {
            "window_hours": 24,
            "sent_24h": 5,
            "delivered_24h": 1,
            "awaiting_receipt": 2,
            "failed_24h": 2,
            "failed_uninstalled_24h": 1,
            "failed_by_error_24h": {"InvalidCredentials": 1},
            "unconfirmed_24h": 0,
        }
        assert checks["pushes_ok"] is False
        # An uninstalled app alone is churn, not an alarm.
        await _sql("delete from docket_app.sent_alerts where ticket_id = 't-creds'")
        async with maker() as db:
            assert (await docket_health.build_health(db, now))["checks"]["pushes_ok"] is True

        # A failed read changes nothing; the next run asks again.
        def down(request: httpx.Request) -> httpx.Response:
            raise httpx.ConnectError("offline", request=request)

        monkeypatch.setattr(alerts, "_sleep", _no_sleep)
        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(down)) as c:
            assert (await alerts.check_receipts(db, c, now))["receipts_delivered"] == 0
        assert await _sql("select count(*) from docket_app.sent_alerts where status = 'ok'") == [
            (2,)
        ]
        # No accepted tickets old enough: no call to Expo at all.
        await _sql("delete from docket_app.sent_alerts where ticket_id = 't-pending'")

        def never(request: httpx.Request) -> httpx.Response:
            raise AssertionError("asked Expo with nothing to ask")

        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(never)) as c:
            assert sum((await alerts.check_receipts(db, c, now)).values()) == 0
    finally:
        await engine.dispose()
        await _clear_devices()


def test_appointed_bodies_cite_the_council_rules(api):
    bodies = {b["short_name"]: b for b in api.get("/api/docket/places/72801").json()["bodies"]}
    pc = bodies["Planning Commission"]
    assert pc["appointed"] is True
    assert pc["appointed_how"] == "Appointed by the Mayor, confirmed by the City Council"
    assert pc["appointed_source_url"].endswith(
        "City-Council-Rules-of-Procedure-15th-Edition-1-13-2026"
    )
    assert bodies["City Corporation"]["appointed"] is True
    assert not any(bodies[n]["appointed"] for n in ("City Council", "School Board"))


@pytest.mark.asyncio
async def test_item_cards_count_the_history_the_detail_links(api):
    item_id = await _item_id("old-business:1", "08202026-1172")
    meeting_id = api.get(f"/api/docket/items/{item_id}").json()["meeting"]["id"]
    d = api.get(f"/api/docket/meetings/{meeting_id}").json()
    cards = d["items"] + d["all_items"]
    assert cards and all(isinstance(c["history_count"], int) for c in cards)
    for c in d["items"]:
        detail = api.get(f"/api/docket/items/{c['id']}").json()
        assert c["history_count"] == len(detail["history"])
    week = api.get("/api/docket/week?zip=72801&date=2026-08-20").json()
    assert all("history_count" in i for m in week["upcoming"] + week["recent"] for i in m["items"])


@pytest.mark.asyncio
async def test_alerts_page_devices_and_skip_a_failed_page(api, monkeypatch):
    """Anonymous registration means the enabled-device count is unbounded. The
    run reads devices a page at a time, so no IN-list grows with that count
    (asyncpg stops at 32767 arguments), and one failing page does not stop the
    other devices' alerts."""
    from sqlalchemy import event

    from legtrack_platform.docket import alerts
    from legtrack_platform.docket.parsing import CHICAGO

    await _clear_devices()
    decided = await _item_id("old-business:2", "08202026-1172")
    ids = {
        uuid.UUID(
            api.post(
                "/api/docket/devices",
                json={"expo_token": f"ExponentPushToken[page-test-{n:04d}]", "item_ids": [decided]},
            ).json()["id"]
        )
        for n in range(5)
    }
    await _sql("update docket_app.follows set created_at = '2026-08-01T12:00:00-05:00'")
    monkeypatch.setattr(alerts, "DEVICE_PAGE", 2, raising=False)
    now = datetime(2026, 10, 20, 9, 0, tzinfo=CHICAGO)

    engine = create_async_engine(TEST_DB_URL, future=True)
    widest: list[int] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def _count_args(conn, cursor, statement, parameters, context, executemany):
        if "FROM docket_app.follows" in statement or "FROM docket_app.sent_alerts" in statement:
            widest.append(len(parameters or ()))

    maker = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with maker() as db:
            due = await alerts.collect(db, now)
        assert {a.device_id for a in due if a.kind == "decided"} == ids
        assert widest and max(widest) <= 2

        real_page = alerts.collect_page
        calls = 0

        async def first_page_fails(db, now, devices):
            nonlocal calls
            calls += 1
            if calls == 1:
                raise RuntimeError("bad page")
            return await real_page(db, now, devices)

        monkeypatch.setattr(alerts, "collect_page", first_page_fails)

        def expo(request: httpx.Request) -> httpx.Response:
            msgs = json.loads(request.content)
            return httpx.Response(200, json={"data": [{"status": "ok", "id": "t"} for _ in msgs]})

        async with maker() as db, httpx.AsyncClient(transport=httpx.MockTransport(expo)) as c:
            stats = await alerts.collect_and_send(db, c, now)
        # Pages of 2, 2 and 1: the first fails, the other three devices still get theirs.
        assert stats["failed_pages"] == 1
        assert stats["sent"] == 3
    finally:
        await engine.dispose()
        await _clear_devices()
