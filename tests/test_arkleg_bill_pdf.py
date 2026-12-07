"""ArkLeg PDF fallback for bill versions (workers/arkleg_bill_pdf).

Pure helpers need no database. The DB tests seed their own session and bills
on the shared `db` fixture session (rolled back after each test) and scope
every read to the ids they created, since the test database is shared.
"""

from __future__ import annotations

import uuid
from datetime import date

import httpx
import pytest
from sqlalchemy import text

from legtrack_platform.workers import arkleg_bill_pdf as fb
from legtrack_platform.workers import version_text_ingester as vti

PDF = b"%PDF-1.7\n" + b"0" * 4096
# What ArkLeg serves for a missing PDF: HTTP 200, image/gif, 42 bytes.
GIF = b"GIF89a" + b"\x00" * 36


def test_bill_pdf_url_matches_arkleg_form() -> None:
    assert fb.bill_pdf_url("2027R", "HB1001") == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        "?path=%2FBills%2F2027R%2FPublic%2FHB1001.pdf"
    )


def test_synthetic_doc_id_is_stable_and_out_of_legiscan_range() -> None:
    a = fb.synthetic_doc_id("2027R", "HB1001")
    assert a == fb.synthetic_doc_id("2027R", "HB1001")
    assert a != fb.synthetic_doc_id("2027R", "HB1002")
    assert a != fb.synthetic_doc_id("2025R", "HB1001")
    assert fb.ARKLEG_DOC_ID_BASE <= a < fb.ARKLEG_DOC_ID_BASE + fb.ARKLEG_DOC_ID_SPAN
    # The Floor rejects a docId that is not a safe JavaScript integer.
    assert a < 2**53 - 1


@pytest.mark.parametrize(
    ("content_type", "body", "ok"),
    [
        ("application/pdf", PDF, True),
        ("application/octet-stream", PDF, True),
        (None, PDF, True),
        ("image/gif", GIF, False),
        ("application/pdf", GIF, False),  # mislabelled GIF
        ("image/gif", PDF, False),  # wrong type wins
        ("text/html; charset=utf-8", b"<html>" + b" " * 4096, False),
        ("application/pdf", b"%PDF-1.4 tiny", False),  # under MIN_PDF_BYTES
    ],
)
def test_is_real_pdf(content_type, body, ok) -> None:
    assert fb.is_real_pdf(content_type, body) is ok


def _client(routes: dict[str, httpx.Response], seen: list[str] | None = None) -> httpx.AsyncClient:
    def handler(request: httpx.Request) -> httpx.Response:
        if seen is not None:
            seen.append(str(request.url))
        return routes.get(str(request.url), httpx.Response(200, headers={"content-type": "image/gif"}, content=GIF))

    return httpx.AsyncClient(transport=httpx.MockTransport(handler))


@pytest.mark.asyncio
async def test_probe_rejects_the_42_byte_gif_and_accepts_a_pdf() -> None:
    good = fb.bill_pdf_url("2027R", "HB1001")
    async with _client({good: httpx.Response(200, headers={"content-type": "application/pdf"}, content=PDF)}) as c:
        assert await fb.probe_pdf(c, good) is True
        assert await fb.probe_pdf(c, fb.bill_pdf_url("2027R", "HB9999")) is False


@pytest.mark.asyncio
async def test_probe_never_raises_on_network_error() -> None:
    def boom(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("down")

    async with httpx.AsyncClient(transport=httpx.MockTransport(boom)) as c:
        assert await fb.probe_pdf(c, fb.bill_pdf_url("2027R", "HB1001")) is False


@pytest.mark.asyncio
async def test_fetch_verified_remembers_misses() -> None:
    fb._recent_misses.clear()
    hit = fb.Candidate(uuid.uuid4(), "2027R", "HB1001", date(2026, 11, 16))
    miss = fb.Candidate(uuid.uuid4(), "2027R", "SB1", date(2027, 1, 1))
    seen: list[str] = []
    routes = {fb.bill_pdf_url("2027R", "HB1001"): httpx.Response(200, headers={"content-type": "application/pdf"}, content=PDF)}
    async with _client(routes, seen) as c:
        assert await fb.fetch_verified(c, [hit, miss], now=1000.0) == [hit]
        assert len(seen) == 2
        # Within the retry window the miss is not fetched again.
        await fb.fetch_verified(c, [miss], now=1000.0 + 60)
        assert len(seen) == 2
        await fb.fetch_verified(c, [miss], now=1000.0 + fb.MISS_RETRY_SECONDS)
        assert len(seen) == 3
    fb._recent_misses.clear()


@pytest.mark.asyncio
async def test_text_ingester_refuses_the_gif(monkeypatch) -> None:
    stored: list[bytes] = []

    async def _store(key, data):
        stored.append(data)
        return key

    monkeypatch.setattr(vti.storage, "put_bytes", _store)
    async with _client({}) as c:
        row = await vti._fetch_and_extract(c, uuid.uuid4(), None, fb.bill_pdf_url("2027R", "HB9999"))
    assert row["extract_status"] == "error"
    assert row["object_key"] is None
    assert stored == []


# --- database ---------------------------------------------------------------


async def _seed(db, code: str, bills: list[tuple[str, date | None]]) -> dict[str, uuid.UUID]:
    sid = uuid.uuid4()
    await db.execute(
        text(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES (:id, 'AR', :code, 2027, 'regular', 'Fallback Test Session')"
        ),
        {"id": sid, "code": code},
    )
    ids: dict[str, uuid.UUID] = {}
    for n, (measure, intro) in enumerate(bills, start=1):
        bid = uuid.uuid4()
        await db.execute(
            text(
                "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title, introduced_date) "
                "VALUES (:id, :sid, :measure, 'H', 'B', :n, 'Test bill', :intro)"
            ),
            {"id": bid, "sid": sid, "measure": measure, "n": n, "intro": intro},
        )
        ids[measure] = bid
    return ids


async def _versions(db, bill: uuid.UUID) -> list[tuple]:
    return (
        await db.execute(
            text("SELECT doc_id, version_label, pdf_url, filed_date FROM bill_versions WHERE bill_id = :b ORDER BY doc_id"),
            {"b": bill},
        )
    ).all()


def _code() -> str:
    # sessions.code is unique per jurisdiction; keep each test's code its own.
    return "Z" + uuid.uuid4().hex[:7]


@pytest.mark.asyncio
async def test_candidates_are_bills_without_any_version(db) -> None:
    code = _code()
    ids = await _seed(db, code, [("HB1001", date(2026, 11, 16)), ("HB1002", date(2026, 11, 16))])
    await db.execute(
        text("INSERT INTO bill_versions (id, bill_id, doc_id, version_label) VALUES (gen_random_uuid(), :b, :d, 'Introduced')"),
        {"b": ids["HB1002"], "d": int(uuid.uuid4().int % 10**9)},
    )
    got = await fb.select_candidates(db, [code], 50)
    assert [c.bill_id for c in got] == ["HB1001"]
    assert await fb.select_candidates(db, [], 50) == []
    assert await fb.select_candidates(db, ["NOPE1"], 50) == []


@pytest.mark.asyncio
async def test_insert_is_idempotent_and_yields_to_legiscan(db) -> None:
    code = _code()
    ids = await _seed(db, code, [("HB1001", date(2026, 11, 16)), ("HB1003", None)])
    [c1] = [c for c in await fb.select_candidates(db, [code], 50) if c.bill_id == "HB1001"]
    assert await fb.insert_fallback_versions(db, [fb.fallback_row(c1)]) == 1
    assert await fb.insert_fallback_versions(db, [fb.fallback_row(c1)]) == 0
    [row] = await _versions(db, ids["HB1001"])
    assert row == (fb.synthetic_doc_id(code, "HB1001"), "Filed", fb.bill_pdf_url(code, "HB1001"), date(2026, 11, 16))

    # A LegiScan row that lands first wins: no fallback row is added.
    await db.execute(
        text("INSERT INTO bill_versions (id, bill_id, doc_id, version_label) VALUES (gen_random_uuid(), :b, :d, 'Introduced')"),
        {"b": ids["HB1003"], "d": int(uuid.uuid4().int % 10**9)},
    )
    c3 = fb.Candidate(ids["HB1003"], code, "HB1003", None)
    assert await fb.insert_fallback_versions(db, [fb.fallback_row(c3)]) == 0
    assert [r[1] for r in await _versions(db, ids["HB1003"])] == ["Introduced"]


@pytest.mark.asyncio
async def test_retire_drops_fallback_once_legiscan_arrives(db) -> None:
    code = _code()
    ids = await _seed(db, code, [("HB1001", date(2026, 11, 16)), ("HB1002", date(2026, 11, 17))])
    for measure in ("HB1001", "HB1002"):
        c = fb.Candidate(ids[measure], code, measure, None)
        assert await fb.insert_fallback_versions(db, [fb.fallback_row(c)]) == 1
    legiscan_doc = int(uuid.uuid4().int % 10**9)
    await db.execute(
        text("INSERT INTO bill_versions (id, bill_id, doc_id, version_label) VALUES (gen_random_uuid(), :b, :d, 'Introduced')"),
        {"b": ids["HB1001"], "d": legiscan_doc},
    )
    await fb.retire_superseded(db)
    assert [r[0] for r in await _versions(db, ids["HB1001"])] == [legiscan_doc]
    # HB1002 has no LegiScan row yet, so its fallback stays.
    assert [r[1] for r in await _versions(db, ids["HB1002"])] == ["Filed"]


@pytest.mark.asyncio
async def test_run_pass_is_off_by_default(monkeypatch) -> None:
    from legtrack_platform.config import get_settings

    assert get_settings().arkleg_pdf_fallback_enabled is False
    calls: list[str] = []

    async def _no_candidates(*a, **k):
        calls.append("select")
        return []

    async def _retire(db):
        calls.append("retire")
        return 0

    from contextlib import asynccontextmanager

    @asynccontextmanager
    async def _no_db():
        yield None

    monkeypatch.setattr(fb, "session_scope", _no_db)
    monkeypatch.setattr(fb, "select_candidates", _no_candidates)
    monkeypatch.setattr(fb, "retire_superseded", _retire)
    stats = await fb.run_pass()
    assert calls == ["retire"]
    assert stats["candidates"] == 0
