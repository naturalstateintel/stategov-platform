"""Live hearings: SLIQ parsing, the cached reader and GET /api/live/hearings."""

from __future__ import annotations

import asyncio
import time
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import asyncpg
import httpx
import pytest

from legtrack_platform import live_activity, live_hearings
from legtrack_platform.api.live import _chamber
from legtrack_platform.live_hearings import (
    LiveReader,
    parse_get_new_data,
    parse_status,
    pick_live_stream,
)
from legtrack_platform.workers import arkleg_html_calendar
from legtrack_platform.workers.arkleg_html_calendar import VideoLink, _parse_video_links
from tests.conftest import TEST_DB_DSN

FIXTURE = Path(__file__).parent / "fixtures" / "calendar_2026-05-04_to_05-06.html"


def _feed(status: str, nodes: list[dict[str, Any]], title: str = "PUBLIC HEALTH") -> list[Any]:
    slot0 = {
        "textTags": {
            "MEETINGSTATUS": {"text": status},
            "TITLE": {"text": title},
            "LOCATION": {"text": "Room B, MAC"},
        }
    }
    return [slot0, nodes, [], [], [], [], [], []]


NODES = [
    {
        "key": "1",
        "parentKey": "-1",
        "text": "A. Call to Order",
        "startTime": "2026-10-26T13:01:10.1234567",
    },
    {
        "key": "2",
        "parentKey": "-1",
        "text": "B. HB1050 Tosh TO AMEND [Exhibit B]",
        "startTime": "2026-10-26T13:05:00",
    },
    {
        "key": "3",
        "parentKey": "2",
        "text": "- Jane Doe, Director, DHS",
        "startTime": "2026-10-26T13:09:00",
    },
    {"key": "4", "parentKey": "-1", "text": "C. Adjournment", "startTime": None},
    {"key": "5", "parentKey": "-1", "text": "D. Other business", "startTime": "not a time"},
]


def test_parse_status_never_reads_missing_as_not_started() -> None:
    assert parse_status({"textTags": {"MEETINGSTATUS": {"text": "2"}}}) == "live"
    assert parse_status({"textTags": {"MEETINGSTATUS": {"text": "0"}}}) == "not-started"
    assert parse_status({"textTags": {"MEETINGSTATUS": {"text": "-1"}}}) == "ended"
    assert parse_status({"textTags": {"MEETINGSTATUS": {"text": "-3"}}}) == "cancelled"
    assert parse_status({"textTags": {}}) == "unknown"
    assert parse_status({}) == "unknown"


def test_current_item_is_latest_reached_top_level_item() -> None:
    parsed = parse_get_new_data(_feed("1", NODES))
    assert parsed["status"] == "live"
    assert parsed["title"] == "PUBLIC HEALTH"
    # The witness row is newer but nested, so it is not the item.
    assert parsed["current_item"] == {
        "text": "B. HB1050 Tosh TO AMEND [Exhibit B]",
        "label": "HB1050 Tosh TO AMEND",
        "bill": "HB1050",
        "start_time": "2026-10-26T13:05:00",
    }
    assert [a["label"] for a in parsed["agenda"]] == [
        "Call to Order",
        "HB1050 Tosh TO AMEND",
        "Adjournment",
        "Other business",
    ]
    # An unparseable startTime is "not reached", never "now".
    assert parsed["agenda"][3]["start_time"] is None


def test_bill_parsed_from_item_text() -> None:
    nodes = [{"parentKey": "-1", "text": "SB12 Hester AN ACT", "startTime": "2026-10-26T13:05:00"}]
    assert parse_get_new_data(_feed("1", nodes))["current_item"]["bill"] == "SB12"


def test_no_reached_item_means_no_current_item() -> None:
    nodes = [{"parentKey": "-1", "text": "A. Call to Order", "startTime": None}]
    assert parse_get_new_data(_feed("1", nodes))["current_item"] is None
    assert parse_get_new_data("garbage")["status"] == "unknown"


def test_chamber_is_joint_when_both_chambers_sit() -> None:
    class C:
        chamber = "S"

    assert (
        _chamber(C(), "JUDICIARY COMMITTEE - SENATE AND HOUSE", "House and Senate Judiciary") == "J"
    )
    assert _chamber(C(), "JUDICIARY COMMITTEE - SENATE") == "S"
    assert _chamber(None, "PUBLIC HEALTH - HOUSE HEALTH SERVICES SUBCOMMITTEE") == "H"
    assert _chamber(None, "ALC - JBC PERSONNEL") is None


def test_pick_live_stream_only_takes_the_live_video_stream() -> None:
    page = (
        "var x = 1; var availableStreams = ["
        '{"Url":"https://sg002-live.sliq.net/00315-live/a/audio.m3u8","IsLive":true,"AudioOnly":true},'
        '{"Url":"https://sg001-vod.sliq.net/vod/archive.m3u8","IsLive":false},'
        '{"Url":"https://sg002-live.sliq.net/00315-live/smil:RoomB/playlist.m3u8","IsLive":true,"Enabled":true}'
        "];"
    )
    assert (
        pick_live_stream(page) == "https://sg002-live.sliq.net/00315-live/smil:RoomB/playlist.m3u8"
    )
    archive_only = 'availableStreams = [{"Url":"https://x.sliq.net/vod/a.m3u8","IsLive":false}];'
    assert pick_live_stream(archive_only) is None
    assert pick_live_stream("<html>https://x.sliq.net/live/a.m3u8</html>") is None


def test_calendar_video_links_map_to_meeting_ids() -> None:
    links = {v.arkleg_meeting_id: v for v in _parse_video_links(FIXTURE.read_text())}
    # videoURL57438450 carries committee code 450: meeting 57438.
    assert links["57438"].sliq_content_id == "31396"
    assert links["57438"].page_url.startswith(
        "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20260504/-1/31396"
    )
    assert links["57442"].sliq_content_id == "31398"


def test_calendar_video_links_current_markup() -> None:
    # October 2026 markup: the anchor's label names the meeting, and some
    # rows carry only the hidden input (embedded URL with a session token).
    pbv2 = "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20261026/-1"
    html = f"""
    <div role="row">
      <a href="/Committees/Detail?code=420">JUDICIARY</a>
      <a aria-label="Play Video of the JUDICIARY COMMITTEE - SENATE AND HOUSE meeting on 10/26/2026"
         href="{pbv2}/34524?viewMode=1" target="_blank"></a>
      <input type="hidden" id="videoURL57919420" value="{pbv2}/34524?embedded=true&amp;viewMode=3&amp;g=x">
    </div>
    <div role="row">
      <a href="/Committees/Detail?code=832">PUBLIC HEALTH</a>
      <input type="hidden" id="videoURL57956832" value="{pbv2}/34525?embedded=true&amp;viewMode=3&amp;g=x">
    </div>
    <div role="row"><a href="/Committees/Detail?code=005">NO VIDEO</a></div>
    """
    links = {v.arkleg_meeting_id: v for v in _parse_video_links(html)}
    assert set(links) == {"57919", "57956"}
    assert links["57919"].sliq_content_id == "34524"
    # The page URL is rebuilt without the embed token.
    assert links["57956"].page_url == f"{pbv2}/34525?viewMode=1"


class _Resp:
    def __init__(self, body: Any = None, text: str = "") -> None:
        self._body, self.text = body, text

    def json(self) -> Any:
        return self._body


def _reader(
    monkeypatch: pytest.MonkeyPatch, feeds: dict[str, Any], page: str = ""
) -> tuple[LiveReader, list[str]]:
    calls: list[str] = []
    reader = LiveReader()

    async def fake_get(self: LiveReader, client: httpx.AsyncClient, url: str) -> _Resp:
        calls.append(url)
        if "GetNewData" in url:
            cid = url.split("id=")[1].split("&")[0]
            feed = feeds[cid]
            if isinstance(feed, Exception):
                raise feed
            return _Resp(feed)
        return _Resp(text=page)

    monkeypatch.setattr(LiveReader, "_get", fake_get)
    return reader, calls


LINKS = [
    VideoLink(
        "57956",
        "31800",
        "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20261026/-1/31800?viewMode=1",
    ),
    VideoLink(
        "57957",
        "31801",
        "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20261026/-1/31801?viewMode=1",
    ),
]
PAGE = 'availableStreams = [{"Url":"https://sg002-live.sliq.net/00315-live/smil:RoomB/playlist.m3u8","IsLive":true}];'


async def test_reader_failures_are_unknown_not_quiet(monkeypatch: pytest.MonkeyPatch) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        return LINKS

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    reader, _ = _reader(
        monkeypatch, {"31800": httpx.ConnectError("x"), "31801": httpx.ConnectError("x")}
    )
    out, ok = await reader.read(datetime(2026, 10, 26).date(), set())
    assert (out, ok) == ([], False)


async def test_reader_calendar_failure_is_unknown(monkeypatch: pytest.MonkeyPatch) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        raise httpx.ConnectError("down")

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    reader, _ = _reader(monkeypatch, {})
    assert await reader.read(datetime(2026, 10, 26).date(), set()) == ([], False)


async def test_reader_reads_stream_once_and_stops_polling_ended(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        return LINKS

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    feeds: dict[str, Any] = {"31800": _feed("1", NODES), "31801": _feed("-1", [])}
    reader, calls = _reader(monkeypatch, feeds, PAGE)
    day = datetime(2026, 10, 26).date()
    out, ok = await reader.read(day, set())
    assert ok
    assert {link.sliq_content_id: p["status"] for link, p in out} == {
        "31800": "live",
        "31801": "ended",
    }
    assert (
        reader.stream_url("31800")
        == "https://sg002-live.sliq.net/00315-live/smil:RoomB/playlist.m3u8"
    )
    assert sum("PowerBrowserV2" in c for c in calls) == 1

    # Past the status TTL: the live one is re-read, the ended one is not, and
    # the page is not fetched again.
    for s in reader.status.values():
        s.at -= live_hearings.STATUS_TTL_S
    calls.clear()
    await reader.read(day, set())
    assert [c for c in calls if "GetNewData" in c] == [live_hearings.get_new_data_url("31800")]
    assert not any("PowerBrowserV2" in c for c in calls)

    reader.streams["31800"] = (time.monotonic() - live_hearings.STREAM_RETRY_S, "old")
    async with httpx.AsyncClient() as client:
        await reader._streams_for(client, [LINKS[0]])
    assert reader.stream_url("31800").endswith("/playlist.m3u8")


async def test_reader_skips_meetings_it_is_told_to(monkeypatch: pytest.MonkeyPatch) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        return LINKS

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    reader, calls = _reader(monkeypatch, {"31800": _feed("1", NODES)}, PAGE)
    out, ok = await reader.read(datetime(2026, 10, 26).date(), {"57957"})
    assert ok and [link.sliq_content_id for link, _ in out] == ["31800"]
    assert not any("31801" in c for c in calls)


DAY = datetime(2026, 10, 26).date()


def _age(reader: LiveReader, seconds: float) -> None:
    for s in reader.status.values():
        s.at -= seconds


async def test_slow_upstream_is_answered_from_cache(monkeypatch: pytest.MonkeyPatch) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        return LINKS

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    reader, calls = _reader(monkeypatch, {"31800": _feed("1", NODES)}, PAGE)
    rows, ok, _ = await reader.snapshot(DAY, {"57957"})
    assert ok and [link.sliq_content_id for link, _ in rows] == ["31800"]

    # Past the TTL, SLIQ hangs: the cached answer comes back at once and one
    # refresh runs in the background.
    _age(reader, live_hearings.STATUS_TTL_S)
    gate = asyncio.Event()

    async def slow_get(self: LiveReader, client: httpx.AsyncClient, url: str) -> _Resp:
        calls.append(url)
        await gate.wait()
        return _Resp(_feed("1", NODES))

    monkeypatch.setattr(LiveReader, "_get", slow_get)
    calls.clear()
    t0 = time.monotonic()
    for _ in range(3):
        rows, ok, at = await reader.snapshot(DAY, {"57957"})
        assert ok and [link.sliq_content_id for link, _ in rows] == ["31800"]
    assert time.monotonic() - t0 < 0.5
    await asyncio.sleep(0.05)
    assert at is not None and time.monotonic() - at >= live_hearings.STATUS_TTL_S
    # Three requests, one refresh in flight.
    assert calls == [live_hearings.get_new_data_url("31800")]

    gate.set()
    assert reader.task is not None
    await reader.task
    _, ok, at = await reader.snapshot(DAY, {"57957"})
    assert ok and at is not None and time.monotonic() - at < 1.0


async def test_cold_read_is_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        return LINKS

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    monkeypatch.setattr(live_hearings, "COLD_WAIT_S", 0.2)
    reader, _ = _reader(monkeypatch, {})
    gate = asyncio.Event()

    async def hung_get(self: LiveReader, client: httpx.AsyncClient, url: str) -> _Resp:
        await gate.wait()
        return _Resp(_feed("1", NODES))

    monkeypatch.setattr(LiveReader, "_get", hung_get)
    t0 = time.monotonic()
    assert await reader.snapshot(DAY, set()) == ([], False, None)
    assert time.monotonic() - t0 < 1.0
    gate.set()
    assert reader.task is not None
    await reader.task


async def test_failing_upstream_is_negative_cached_and_unknown(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def links(day: Any, **_: Any) -> list[VideoLink]:
        return LINKS

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    feeds: dict[str, Any] = {"31800": _feed("1", NODES), "31801": _feed("1", NODES)}
    reader, calls = _reader(monkeypatch, feeds, PAGE)
    _, ok, _ = await reader.snapshot(DAY, set())
    assert ok

    # SLIQ goes down. The last good read is served until it is MAX_AGE_S old,
    # then the answer is "unknown", never "nothing live".
    feeds["31800"] = feeds["31801"] = httpx.ConnectError("down")
    _age(reader, live_hearings.STATUS_TTL_S)
    rows, ok, _ = await reader.snapshot(DAY, set())
    assert ok and len(rows) == 2
    assert reader.task is not None
    await reader.task
    assert reader.failed_at

    _age(reader, live_hearings.MAX_AGE_S)
    calls.clear()
    for _ in range(3):
        assert await reader.snapshot(DAY, set()) == ([], False, None)
    # Negative cache: no request re-reads the dead upstream inside the window.
    assert calls == []

    reader.failed_at -= live_hearings.FAIL_RETRY_S
    await reader.snapshot(DAY, set())
    assert reader.task is not None
    await reader.task
    assert sum("GetNewData" in c for c in calls) == 2


async def test_failing_calendar_is_negative_cached(monkeypatch: pytest.MonkeyPatch) -> None:
    attempts = 0

    async def links(day: Any, **_: Any) -> list[VideoLink]:
        nonlocal attempts
        attempts += 1
        raise httpx.ConnectError("down")

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", links)
    reader, _ = _reader(monkeypatch, {})
    for _ in range(3):
        assert await reader.snapshot(DAY, set()) == ([], False, None)
    assert attempts == 1


@pytest.mark.asyncio
async def test_endpoint_lists_live_hearing_with_its_meeting(
    endpoint_client, monkeypatch: pytest.MonkeyPatch
) -> None:
    run = uuid.uuid4().hex[:6]
    mid_live, mid_off, mid_next = f"91{run}", f"92{run}", f"93{run}"
    now = datetime.now(UTC)
    ct_midnight = (
        now.astimezone(ZoneInfo("America/Chicago"))
        .replace(hour=0, minute=0, second=0, microsecond=0)
        .astimezone(UTC)
    )
    meet_live_at = max(now - timedelta(minutes=30), ct_midnight)
    sess, comm = uuid.uuid4(), uuid.uuid4()
    meet_live, meet_next = uuid.uuid4(), uuid.uuid4()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess,
            f"L{run}",
            2026,
            "regular",
            "Test Session",
        )
        await conn.execute(
            "INSERT INTO committees (id, session_id, arkleg_committee_id, name, chamber) "
            "VALUES ($1,$2,$3,$4,$5)",
            comm,
            sess,
            f"C{run}",
            "PUBLIC HEALTH- HOUSE HEALTH SERVICES SUBCOMMITTEE",
            "H",
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, location, description, is_legislative) "
            "VALUES ($1,$2,$3,$4,$5,$6,$7)",
            meet_live,
            mid_live,
            comm,
            meet_live_at,
            "Room B, MAC",
            "PUBLIC HEALTH - HOUSE HEALTH SERVICES SUBCOMMITTEE",
            True,
        )
        await conn.execute(
            "INSERT INTO scheduled_meetings "
            "(id, arkleg_meeting_id, committee_id, meeting_date, description, is_legislative) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            meet_next,
            mid_next,
            comm,
            now + timedelta(minutes=1),
            "NEXT MEETING",
            True,
        )
    finally:
        await conn.close()

    links = [
        VideoLink(
            mid_live,
            "41800",
            "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20261026/-1/41800?viewMode=1",
        ),
        VideoLink(
            mid_off,
            "41801",
            "https://sg001-harmony.sliq.net/00284/Harmony/en/PowerBrowser/PowerBrowserV2/20261026/-1/41801?viewMode=1",
        ),
    ]

    async def fake_links(day: Any, **_: Any) -> list[VideoLink]:
        return links

    monkeypatch.setattr(arkleg_html_calendar, "discover_video_links", fake_links)
    reader, _ = _reader(
        monkeypatch,
        {"41800": _feed("1", NODES), "41801": _feed("1", NODES, title="BOYS STATE SENATE")},
        PAGE,
    )
    monkeypatch.setattr(live_hearings, "reader", reader)

    async def observations():
        return {"41800": evidence(now.timestamp(), speech_at=now.timestamp())}

    monkeypatch.setattr(live_activity, "observations", observations)
    resp = endpoint_client.get("/api/live/hearings")
    assert resp.status_code == 200
    body = resp.json()
    assert body["source_ok"] is True
    # The mock legislature is live on SLIQ but never listed.
    assert [h["sliq_content_id"] for h in body["live"]] == ["41800"]
    hearing = body["live"][0]
    assert hearing["scheduled_meeting_id"] == str(meet_live)
    assert hearing["chamber"] == "H"
    assert hearing["current_item"]["label"] == "HB1050 Tosh TO AMEND"
    assert hearing["stream"]["hls_url"].endswith("smil:RoomB/playlist.m3u8")
    assert hearing["stream"]["page_url"].endswith("41800?viewMode=1")
    assert any(n["scheduled_meeting_id"] == str(meet_next) for n in body["next"])

    async def blank():
        return {"41800": evidence(now.timestamp())}

    monkeypatch.setattr(live_activity, "observations", blank)
    body = endpoint_client.get("/api/live/hearings").json()
    assert body["live"] == []
    assert body["pending"][0]["status"] == "likely_ended"
    assert body["pending"][0]["provider_status"] == "live"
    assert body["pending"][0]["stream"]["page_url"].endswith("41800?viewMode=1")
    assert body["ended_ids"] == []

    reader.status["41800"].parsed["status"] = "unknown"
    body = endpoint_client.get("/api/live/hearings").json()
    assert body["unavailable_ids"] == [str(meet_live)]
    assert body["ended_ids"] == []
    reader.status["41800"].parsed["status"] = "ended"
    body = endpoint_client.get("/api/live/hearings").json()
    assert body["live"] == body["pending"] == []
    assert body["ended_ids"] == [str(meet_live)]


def evidence(t, **changes):
    return dict({"source_at": t - 1, "speech_at": t - 23400, "agenda_at": 0,
                 "closing": True, "health": "blank", "media_at": t - 5, "samples": 11,
                 "picture_at": 0, "sound_at": 0, "blank_since": t - 310}, **changes)


def test_december_14_activity_decisions():
    now = datetime.fromisoformat("2026-12-14T22:21:19-06:00")
    t = now.timestamp()
    current = {"start_time": "2026-12-14T15:50:48.483"}

    def decision(**changes):
        return live_activity.decide(evidence(t, **changes), current, now)

    assert decision().status == "likely_ended"
    assert decision().last_speech_at == datetime.fromisoformat("2026-12-14T15:51:19-06:00")
    assert decision(speech_at=t - 1).status == "live"
    assert decision(sound_at=t - 2).status == "live"
    assert decision(agenda_at=t - 3).status == "live"
    assert decision(health="active", picture_at=t - 5, closing=False).status == "live"
    assert decision(health="stalled").status == "uncertain"
    assert decision(health="unavailable").status == "uncertain"
    assert decision(source_at=t - 45).status == "uncertain"
    assert decision(media_at=t - 80).status == "uncertain"
    assert decision(samples=1).status == "uncertain"
    assert decision(blank_since=t - 302).status == "uncertain"
    assert decision(closing=False).status == "uncertain"
    assert live_activity.decide(None, current, now).status == "uncertain"
    assert live_activity.decide({}, current, now).status == "uncertain"
    current["start_time"] = "2026-12-14T22:21:17"
    assert decision().status == "live"
