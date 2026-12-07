"""Every collector step through the job queue gives what the serial loop gives
(statewide WS4 acceptance).

One fake web serves every collector's fixtures at once: the sites from the
collector tests (Garland County, Hot Springs, the two Diligent districts,
Little Rock, Pulaski County, Blytheville, Osceola, Armorel, the Pope County
journals) plus Russellville's AgendaCenter, roster pages, BoardBook listing and
City Corporation packet folder. Nothing leaves the machine.

The test runs every step in ``ingest.STEP_BODY`` twice on an empty database:
once with ``run_once`` (the serial loop) and once by draining the job queue
with 16 workers. The two databases must hold the same rows, compared by
natural keys with ids and timestamps left out. The queue run must also keep
one request at a time per politeness bucket while different buckets run at
once, and write one ``local_source_checks`` row per step.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import json
import uuid
from datetime import datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import (
    garland,
    geo_spine,
    ingest,
    ingest_diligent,
    ingest_littlerock,
    jobs,
    mscouncils,
    polite,
    store,
)
from legtrack_platform.docket.collectors import apptegy, pulaski

from . import (
    test_docket_apptegy as t_apptegy,
)
from . import (
    test_docket_diligent as t_diligent,
)
from . import (
    test_docket_garland as t_garland,
)
from . import (
    test_docket_littlerock as t_littlerock,
)
from . import (
    test_docket_mscouncils as t_mscouncils,
)
from . import (
    test_docket_pope_journals as t_pope,
)
from . import (
    test_docket_pulaski as t_pulaski,
)
from .conftest import TEST_DB_URL

FIX = Path(__file__).parent / "fixtures" / "docket"
# Every table the collectors write. Registry tables are rewritten from the YAML
# on every start, the same in both runs.
_TRUNCATE = (
    "local_jobs, local_source_checks, local_roll_call_votes, local_outcomes,"
    " local_agenda_items, local_meetings, local_members, local_zip_coverage,"
    " local_boundaries, local_bodies, local_jurisdictions, local_change_log,"
    " local_source_documents, local_photo_copies, local_heartbeats, local_crawl_hosts"
)
# Compared after each run. Left out: the queue's own tables, the polite
# layer's host state and the registry copies (identical by construction).
_COMPARE = (
    "local_bodies",
    "local_members",
    "local_meetings",
    "local_agenda_items",
    "local_outcomes",
    "local_roll_call_votes",
    "local_source_documents",
    "local_change_log",
    "local_heartbeats",
)


def _gz(name: str) -> bytes:
    return gzip.decompress((FIX / name).read_bytes())


async def _no_sleep(_seconds: float) -> None:
    return None


async def _yield(_seconds: float = 0) -> None:
    await asyncio.sleep(0)


def _host(url: str) -> str:
    return (urlparse(url).hostname or "").lower()


class Web:
    """Routes each request to the fixture site for its host and counts how
    many requests are in flight, per host and in all."""

    def __init__(self, sites: dict[str, object]) -> None:
        self.sites = sites
        self.in_flight: dict[str, int] = {}
        self.max_in_flight: dict[str, int] = {}
        self.total = 0
        self.max_total = 0
        self.requests = 0

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        host = (request.url.host or "").lower()
        self.requests += 1
        self.in_flight[host] = self.in_flight.get(host, 0) + 1
        self.max_in_flight[host] = max(self.max_in_flight.get(host, 0), self.in_flight[host])
        self.total += 1
        self.max_total = max(self.max_total, self.total)
        try:
            # Let other workers run while this request is "on the wire".
            await asyncio.sleep(0)
            await asyncio.sleep(0)
            if request.url.path == "/robots.txt":
                return httpx.Response(404)
            if "geocod" in host:
                return httpx.Response(503, text="offline in tests")
            handler = self.sites.get(host)
            if handler is None:
                return httpx.Response(404, text="not found")
            resp = handler(request)
            if asyncio.iscoroutine(resp):
                resp = await resp
            return resp
        finally:
            self.in_flight[host] -= 1
            self.total -= 1


def _russellville() -> dict[str, object]:
    """Russellville's sites from the parser fixtures: the AgendaCenter (this
    year's page and the 2025 council list), the council and commission pages,
    BoardBook's listing and the City Corporation packet folder."""
    pages = {
        ingest.AGENDA_CENTER: ("agenda_center.html.gz", "text/html"),
        ingest.COUNCIL_ROSTER: ("council_roster.html.gz", "text/html"),
        ingest.COUNCIL_MEMBERS: ("council_members_446.html.gz", "text/html"),
        ingest.PC_PAGE: ("pc_page_214.html.gz", "text/html"),
        ingest.BOARDBOOK_ORG: ("boardbook_org.html.gz", "text/html"),
        ingest.CITYCORP_ROSTER: ("citycorp_administration.html.gz", "text/html"),
    }
    root = {
        "Files": [],
        "Folders": [{"Name": "2026", "ServerRelativeUrl": f"{ingest.CITYCORP_ROOT}/2026"}],
    }
    packets = {"October Board Packet.pdf": "citycorp_packet_2026-10.txt.gz"}

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url == f"{ingest.AGENDA_CENTER}/UpdateCategoryList":
            form = dict(p.split("=", 1) for p in request.content.decode().split("&"))
            if form.get("catID") == str(ingest.COUNCIL_CAT) and form.get("year") == "2025":
                return httpx.Response(200, content=_gz("agendacenter_council_2025.html.gz"))
            return httpx.Response(200, text="<div></div>")
        if url in pages:
            name, ctype = pages[url]
            return httpx.Response(200, content=_gz(name), headers={"content-type": ctype})
        if url == ingest.CITYCORP_PACKETS:
            return httpx.Response(200, text="<html></html>")
        path = unquote(url)
        if "GetFolderByServerRelativeUrl" in path:
            if f"('{ingest.CITYCORP_ROOT}')" in path:
                return httpx.Response(200, json=root)
            if f"('{ingest.CITYCORP_ROOT}/2026')" in path:
                return httpx.Response(200, content=_gz("citycorp_folder_2026.json.gz"))
            return httpx.Response(200, json={"Files": [], "Folders": []})
        if "GetFileByServerRelativeUrl" in path:
            for name, fixture in packets.items():
                if name in path:
                    return httpx.Response(
                        200, content=_gz(fixture), headers={"content-type": "application/pdf"}
                    )
        return httpx.Response(404, text="not found")

    hosts = {_host(u) for u in (*pages, ingest.CITYCORP_PACKETS)}
    return dict.fromkeys(hosts, handler)


def _garland() -> dict[str, object]:
    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        url = url if url in t_garland.FILES else url.split("?")[0]
        if url == "https://www.youtube.com/oembed":
            return httpx.Response(200, json={"title": "Board of Directors Meeting"})
        if url in t_garland.FILES:
            name = t_garland.FILES[url]
            ctype = "text/html" if name.endswith(".html.gz") else "application/pdf"
            return httpx.Response(200, content=_gz(name), headers={"content-type": ctype})
        return httpx.Response(503, text="offline in tests")

    hosts = {_host(u) for u in t_garland.FILES} | {"www.youtube.com"}
    return dict.fromkeys(hosts, handler)


def _web(tmp_path: Path) -> Web:
    seen: list[str] = []
    sites: dict[str, object] = {}
    sites.update(_russellville())
    sites.update(_garland())
    sites["hssd.community.diligentoneplatform.com"] = t_diligent._portal(
        "hssd", {105, 106}, seen
    ).handler
    sites["lrsd.community.diligentoneplatform.com"] = t_diligent._portal(
        "lrsd", {146, 229}, seen
    ).handler
    sites[_host(t_littlerock.littlerock.LISTING)] = t_littlerock._site(seen).handler
    pulaski_handler = t_pulaski._portal(seen).handler
    for u in (
        ingest_littlerock.PULASKI_QC_PAGE,
        pulaski.PORTAL,
        pulaski.file_url(t_pulaski.DOCS[0]),
    ):
        sites[_host(u)] = pulaski_handler
    for pages in (t_mscouncils.BLY_SITE, t_mscouncils.OSC_SITE):
        handler = t_mscouncils._site(pages, seen).handler
        for u in pages:
            sites[_host(u)] = handler
    apptegy_handler = t_apptegy._site(pdfs=True)[0].handler
    for h in (
        "thrillshare-cmsv2.services.thrillshare.com",
        "files-backend.assets.thrillshare.com",
        "armorelar.sites.thrillshare.com",
    ):
        sites[h] = apptegy_handler
    sites[_host(ingest.POPE_ROSTER)] = t_pope._county(True).handler
    return Web(sites)


def _pope_manifest(tmp_path: Path) -> Path:
    """The Pope County journal manifest and files, as the journals test lays them out."""
    entries = []
    for day, kind, name in t_pope.JOURNALS:
        content = _gz(f"pope_journal_{day}.txt.gz")
        (tmp_path / name).write_bytes(content)
        entry = {
            "meeting_date": day[:10],
            "meeting_kind": kind,
            "url": f"{t_pope.PUBLIC}/{name}",
            "sha256": hashlib.sha256(content).hexdigest(),
            "received_on": "2026-10-19",
            "provided_by": "Pope County Clerk",
        }
        if day.endswith("original"):
            entry["superseded_by"] = f"{t_pope.PUBLIC}/2026-01-08-journal.pdf"
        entries.append(entry)
    manifest = tmp_path / "manifest.json"
    manifest.write_text(json.dumps({"journals": entries}))
    return manifest


def _config() -> polite.PoliteConfig:
    """The production rules (buckets, exemptions) with no waits between requests."""
    return polite.PoliteConfig(
        interval=0.0,
        rules={k: {**v, "interval": 0.0} for k, v in polite.DEFAULT_RULES.items()},
    )


def _client(web: Web) -> httpx.AsyncClient:
    return store.crawler_client(
        httpx.MockTransport(web),
        config=_config(),
        hosts=polite.MemoryHostStore(),
        cache=None,
        sleep=_yield,
    )


@pytest.fixture
def fake_web(tmp_path, monkeypatch):
    """Every collector's fixtures, no waits, no OCR, and the geography spine off."""
    monkeypatch.setitem(
        apptegy.BOARDS,
        "armorel-school-board",
        apptegy.Board(
            section=34139,
            publisher="Armorel School District",
            agenda_folders=(t_apptegy.AGENDA_ROOT,),
            minutes_folders=(t_apptegy.MINUTES_ROOT,),
            roster_url="https://armorelar.sites.thrillshare.com/page/board-of-education",
        ),
    )
    real_rows = ingest.agenda_center_rows

    async def garland_rows(ctx, cat, base, from_year):
        keep = {
            (garland.HS_AGENDA_CENTER, garland.HS_BOARD_CAT): t_garland.HS_ROWS,
            (garland.HS_AGENDA_CENTER, garland.HS_PC_CAT): t_garland.PC_ROWS,
            (garland.GC_AGENDA_CENTER, garland.GC_QC_CAT): t_garland.QC_ROWS,
        }[(base, cat)]
        return [r for r in await real_rows(ctx, cat, base, from_year) if r.file_key in keep]

    monkeypatch.setattr(garland, "agenda_center_rows", garland_rows)
    monkeypatch.setattr(garland, "GARLAND_FROM_YEAR", 2026)
    manifest = _pope_manifest(tmp_path)
    monkeypatch.setattr(ingest, "POPE_JOURNALS_MANIFEST", f"file://{manifest}")
    monkeypatch.setattr(ingest, "POPE_JOURNALS_FETCH_BASE", str(tmp_path))
    for module, name in (
        (garland, "GARLAND_DELAY_SECONDS"),
        (ingest_diligent, "DILIGENT_DELAY_SECONDS"),
        (ingest_littlerock, "LR_DELAY_SECONDS"),
        (ingest_littlerock, "PULASKI_DELAY_SECONDS"),
        (mscouncils, "MSCO_DELAY_SECONDS"),
        (ingest, "APPTEGY_DELAY_SECONDS"),
        (ingest, "POPE_DELAY_SECONDS"),
        (ingest, "CITY_BACKFILL_DELAY_SECONDS"),
        (ingest, "CITYCORP_DELAY_SECONDS"),
    ):
        monkeypatch.setattr(module, name, 0)
    monkeypatch.setattr(store, "_sleep", _no_sleep)
    monkeypatch.setattr(ingest.ocr, "pdf_text", lambda content, last_page=None: content.decode())
    monkeypatch.setattr(ingest.ocr, "has_text_layer", lambda t: bool(t))
    monkeypatch.setattr(ingest.ocr, "pdf_created_at", lambda content: None)

    async def no_spine(db):
        return {"skipped": True}

    monkeypatch.setattr(geo_spine, "ensure_loaded", no_spine)
    asyncio.run(_truncate())
    yield tmp_path
    asyncio.run(_truncate())


def _maker():
    engine = create_async_engine(TEST_DB_URL, future=True, pool_size=24, max_overflow=8)
    return engine, async_sessionmaker(engine, expire_on_commit=False)


async def _truncate() -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with engine.begin() as conn:
        await conn.execute(text(f"truncate {_TRUNCATE} cascade"))
    await engine.dispose()


def _plain(v, labels: dict[str, str]):
    """A JSON value with every id in it (a source_id in a location, say)
    replaced by its label."""
    if isinstance(v, uuid.UUID):
        return labels.get(str(v), "unlabelled")
    if isinstance(v, str) and v in labels:
        return labels[v]
    if isinstance(v, dict):
        return {k: _plain(x, labels) for k, x in sorted(v.items())}
    if isinstance(v, list):
        return [_plain(x, labels) for x in v]
    return v


async def _dump() -> dict[str, list]:
    """Every compared table as sorted rows: ids replaced by natural labels,
    timestamps left out."""
    engine = create_async_engine(TEST_DB_URL, future=True)
    labels: dict[str, str] = {}
    out: dict[str, list] = {}
    async with engine.connect() as conn:
        for sql in (
            "SELECT id, 'body:' || slug FROM local_bodies",
            "SELECT m.id, 'meeting:' || b.slug || '/' || m.external_key"
            " FROM local_meetings m JOIN local_bodies b ON b.id = m.body_id",
            "SELECT i.id, 'item:' || b.slug || '/' || m.external_key || '/' || i.item_key"
            " FROM local_agenda_items i JOIN local_meetings m ON m.id = i.meeting_id"
            " JOIN local_bodies b ON b.id = m.body_id",
            "SELECT id, 'doc:' || url FROM local_source_documents",
            "SELECT mb.id, 'member:' || b.slug || '/' || mb.full_name"
            " FROM local_members mb JOIN local_bodies b ON b.id = mb.body_id",
            "SELECT id, 'jurisdiction:' || slug FROM local_jurisdictions",
        ):
            labels.update({str(r[0]): r[1] for r in await conn.execute(text(sql))})
        for table in _COMPARE:
            result = await conn.execute(text(f"SELECT * FROM {table}"))
            keys = list(result.keys())
            rows = []
            for r in result:
                row = {}
                for k, v in zip(keys, r, strict=True):
                    if k == "id" or k.endswith("_at") or isinstance(v, datetime):
                        continue
                    row[k] = _plain(v, labels)
                rows.append(json.dumps(row, sort_keys=True, default=str))
            out[table] = sorted(rows)
    await engine.dispose()
    return out


async def _serial(web: Web, monkeypatch) -> dict[str, int]:
    engine, maker = _maker()
    monkeypatch.setattr(ingest, "sessionmaker", lambda: maker)
    monkeypatch.setattr(ingest, "crawler_client", lambda: _client(web))
    try:
        return await ingest.run_once(list(ingest.STEP_BODY), use_ocr=False, summaries=False)
    finally:
        await engine.dispose()


async def _queue(web: Web) -> tuple[jobs.Queue, dict[str, int], list]:
    engine, maker = _maker()
    async with _client(web) as client:
        q = jobs.Queue(maker, client, use_ocr=False, summaries=False, config=_config())
        await q.prepare()
        await q.tick()
        # The step checks only: boundaries and photos are not part of the
        # serial run compared here.
        async with maker() as db:
            await db.execute(text("DELETE FROM local_jobs WHERE step IN ('boundaries', 'photos')"))
            await db.commit()
        await q.drain(16, plan=False)
        async with maker() as db:
            checks = (
                await db.execute(
                    text(
                        "SELECT step, outcome, failure_class, requests FROM local_source_checks"
                        " ORDER BY step"
                    )
                )
            ).all()
        buckets = {name: b.max_in_flight for name, b in client._transport.buckets.items()}
    await engine.dispose()
    return q, buckets, checks


def test_queue_gives_the_serial_run_output(fake_web, monkeypatch):
    serial_web = _web(fake_web)
    stats = asyncio.run(_serial(serial_web, monkeypatch))
    serial = asyncio.run(_dump())
    # The fake web feeds meetings to 12 bodies; the other steps run against
    # pages the fixtures do not have and end partial, in both runs alike.
    stored = {json.loads(r)["body_id"] for r in serial["local_meetings"]}
    assert len(stored) >= 12, (sorted(stored), stats)

    asyncio.run(_truncate())
    queue_web = _web(fake_web)
    _q, buckets, checks = asyncio.run(_queue(queue_web))
    queued = asyncio.run(_dump())

    for table in _COMPARE:
        assert queued[table] == serial[table], table
    assert queue_web.requests == serial_web.requests

    # One check row per step, each with the requests it sent.
    assert [c.step for c in checks] == sorted(ingest.STEP_BODY)
    assert sum(c.requests for c in checks) > 0

    # One request at a time per bucket, and per host; buckets ran at once.
    assert buckets and max(buckets.values()) == 1, buckets
    assert max(queue_web.max_in_flight.values()) == 1, queue_web.max_in_flight
    assert queue_web.max_total > 1
