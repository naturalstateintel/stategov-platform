"""backfill_agenda_text: calendar discovery for a past date range, then the
past-only text pass. Network calls (calendar scrape, PDF download, text
extraction) are monkeypatched; the script's session_scope is pointed at the
test database."""

from __future__ import annotations

import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta
from zoneinfo import ZoneInfo

import asyncpg
import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.scripts import backfill_agenda_text as bf
from legtrack_platform.workers.arkleg_html_calendar import AgendaDiscovery
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

_AR_TZ = ZoneInfo("America/Chicago")


@pytest_asyncio.fixture
async def test_scope(monkeypatch):
    engine = create_async_engine(TEST_DB_URL, future=True)
    maker = async_sessionmaker(engine, expire_on_commit=False)

    @asynccontextmanager
    async def _scope():
        async with maker() as s:
            yield s

    monkeypatch.setattr(bf, "session_scope", _scope)
    yield
    await engine.dispose()


async def _seed(conn, mid: str, when: datetime, url: str | None = None) -> uuid.UUID:
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, meeting_date, agenda_pdf_url) "
        "VALUES ($1, $2, $3, $4)",
        sid,
        mid,
        when,
        url,
    )
    return sid


@pytest.mark.asyncio
async def test_discovery_then_text_for_past_range(monkeypatch, test_scope):
    run = uuid.uuid4().hex[:6]
    now = datetime.now(_AR_TZ)
    today = now.date()
    past_mid, future_mid, unknown_mid = f"P{run}", f"F{run}", f"U{run}"
    past_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=past-{run}.pdf"
    future_url = f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=future-{run}.pdf"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        past_id = await _seed(conn, past_mid, now - timedelta(days=3))
        future_id = await _seed(conn, future_mid, now + timedelta(days=3))
    finally:
        await conn.close()

    chunks: list[tuple] = []

    async def _fake_discover(start, end):
        chunks.append((start, end))
        out = []
        if start <= (now - timedelta(days=3)).date() <= end:
            out += [
                AgendaDiscovery(arkleg_meeting_id=past_mid, agenda_pdf_url=past_url),
                AgendaDiscovery(arkleg_meeting_id=unknown_mid, agenda_pdf_url="x"),
                AgendaDiscovery(arkleg_meeting_id=f"N{run}", agenda_pdf_url=None),
            ]
        if start <= (now + timedelta(days=3)).date() <= end:
            out.append(AgendaDiscovery(arkleg_meeting_id=future_mid, agenda_pdf_url=future_url))
        return out

    fetched: list[str] = []

    async def _fake_download(url, **_kw):
        fetched.append(url)
        return b"%PDF agenda bytes"

    monkeypatch.setattr(bf, "discover_agendas", _fake_discover)
    monkeypatch.setattr(bf, "download_pdf", _fake_download)
    monkeypatch.setattr(bf, "extract_text", lambda _b: "ALC - PEER agenda text")

    start, end = today - timedelta(days=10), today + timedelta(days=10)
    d = await bf.discover_agenda_urls(start, end, dry_run=False, gap_seconds=0)
    assert d["url_updated"] == 2
    # Week-sized chunks covering the whole range.
    assert chunks[0][0] == start and chunks[-1][1] == end
    assert all((e - s).days <= 6 for s, e in chunks)

    stats = await bf.backfill_agenda_text(
        days=120, limit=None, dry_run=False, start=start, end=end
    )
    # Only the past meeting gets text; the future one is left to the ingester.
    # (Other rows in the shared test DB may also be in range, so check
    # membership rather than equality.)
    assert past_url in fetched
    assert future_url not in fetched
    assert stats["filled"] >= 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        rows = {
            r["id"]: r
            for r in await conn.fetch(
                "SELECT id, agenda_pdf_url, agenda_text, agenda_pdf_content_hash "
                "FROM scheduled_meetings WHERE id = ANY($1::uuid[])",
                [past_id, future_id],
            )
        }
    finally:
        await conn.close()
    assert rows[past_id]["agenda_pdf_url"] == past_url
    assert rows[past_id]["agenda_text"]
    assert rows[past_id]["agenda_pdf_content_hash"]
    assert rows[future_id]["agenda_pdf_url"] == future_url
    assert rows[future_id]["agenda_text"] is None
    assert rows[future_id]["agenda_pdf_content_hash"] is None


@pytest.mark.asyncio
async def test_discovery_dry_run_writes_nothing(monkeypatch, test_scope):
    run = uuid.uuid4().hex[:6]
    now = datetime.now(_AR_TZ)
    mid = f"D{run}"
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sid = await _seed(conn, mid, now - timedelta(days=2))
    finally:
        await conn.close()

    async def _fake_discover(start, end):
        return [AgendaDiscovery(arkleg_meeting_id=mid, agenda_pdf_url="https://x/a.pdf")]

    monkeypatch.setattr(bf, "discover_agendas", _fake_discover)
    d = await bf.discover_agenda_urls(
        now.date() - timedelta(days=3), now.date(), dry_run=True, gap_seconds=0
    )
    assert d["url_updated"] == 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        url = await conn.fetchval(
            "SELECT agenda_pdf_url FROM scheduled_meetings WHERE id = $1", sid
        )
    finally:
        await conn.close()
    assert url is None
