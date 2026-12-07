"""Unit + FastAPI integration tests for amendment text extraction, backfill CLI,
and the amendment text API endpoint (SG-70 / B-01).
"""

from __future__ import annotations

import importlib.util
import io
import os
import uuid
from datetime import UTC, date, datetime
from pathlib import Path

import asyncpg
import httpx
import pytest
import pytest_asyncio
from pypdf import PdfWriter
from sqlalchemy.dialects import postgresql

from legtrack_platform.workers import amendment_text_ingester as ati
from tests.conftest import TEST_DB_DSN, TEST_DB_URL


def _load_backfill_script():
    script_path = (
        Path(__file__).resolve().parent.parent / "scripts" / "backfill_amendment_text.py"
    )
    spec = importlib.util.spec_from_file_location("backfill_amendment_text", script_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _blank_pdf_bytes(num_pages: int = 2) -> bytes:
    writer = PdfWriter()
    for _ in range(num_pages):
        writer.add_blank_page(width=612, height=792)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


@pytest_asyncio.fixture
async def seeded_sessions():
    ids: list[uuid.UUID] = []
    yield ids
    if not ids:
        return
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM sessions WHERE id = ANY($1::uuid[])", ids)
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# Pure helpers: chamber normalization, URL builder, object key
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("H", "H"),
        ("h", "H"),
        ("house", "H"),
        ("House", "H"),
        ("  HOUSE ", "H"),
        ("S", "S"),
        ("s", "S"),
        ("senate", "S"),
        ("Senate", "S"),
        (None, None),
        ("", None),
        ("X", None),
        ("joint", None),
    ],
)
def test_normalize_chamber(raw: str | None, expected: str | None) -> None:
    assert ati.normalize_chamber(raw) == expected


def test_arkleg_amendment_pdf_url_official_path() -> None:
    url = ati.arkleg_amendment_pdf_url("2025R", "sb615", "senate", "1")
    assert url == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        "?path=%2FAMEND%2F2025R%2FPublic%2FSB615-S1.pdf"
    )
    url_h = ati.arkleg_amendment_pdf_url("2026F", "HB1007", "H", "2")
    assert url_h == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        "?path=%2FAMEND%2F2026F%2FPublic%2FHB1007-H2.pdf"
    )


@pytest.mark.parametrize(
    ("session_code", "bill_id", "chamber", "amendment_number"),
    [
        ("", "HB1001", "H", "1"),
        ("2025R", "", "H", "1"),
        ("2025R", "HB1001", None, "1"),
        ("2025R", "HB1001", "X", "1"),
        ("2025R", "HB1001", "H", ""),
    ],
)
def test_arkleg_amendment_pdf_url_returns_none_when_incomplete(
    session_code: str, bill_id: str, chamber: str | None, amendment_number: str
) -> None:
    assert ati.arkleg_amendment_pdf_url(session_code, bill_id, chamber, amendment_number) is None


def test_resolve_amendment_pdf_url_preserves_explicit_and_scopes_ar() -> None:
    explicit = "https://example.org/custom/amendment-1.pdf"
    assert (
        ati.resolve_amendment_pdf_url(
            explicit,
            session_code="2025R",
            bill_id="HB1001",
            chamber="H",
            amendment_number="1",
            jurisdiction="AR",
        )
        == explicit
    )
    assert (
        ati.resolve_amendment_pdf_url(
            explicit,
            session_code="2025R",
            bill_id="HB1001",
            chamber="H",
            amendment_number="1",
            jurisdiction="MS",
        )
        == explicit
    )
    assert (
        ati.resolve_amendment_pdf_url(
            None,
            session_code="2025R",
            bill_id="HB1001",
            chamber="H",
            amendment_number="1",
            jurisdiction="MS",
        )
        is None
    )


def test_object_key_format() -> None:
    aid = uuid.uuid4()
    assert ati._object_key(aid, "deadbeef") == f"amendments/{aid}/deadbeef.pdf"


# ---------------------------------------------------------------------------
# Fetch & extract unit tests (stubbed HTTP / storage / pypdf)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_fetch_and_extract_ok_path(monkeypatch) -> None:
    pdf_bytes = _blank_pdf_bytes(num_pages=2)

    class _Resp:
        content = pdf_bytes

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(
        ati, "_parse_pdf", lambda _b: ("SECTION 1.\x00 Amend HB1001 as follows: 1\n", 2)
    )

    archived: list[tuple[str, bytes]] = []

    async def _store(key, data, **k):
        archived.append((key, data))
        return key

    monkeypatch.setattr(ati.storage, "put_bytes", _store)

    aid = uuid.uuid4()
    before = datetime.now(UTC)
    async with httpx.AsyncClient() as client:
        row = await ati._fetch_and_extract(client, aid, "https://www.arkleg.state.ar.us/x.pdf")
    after = datetime.now(UTC)

    assert row["amendment_id"] == aid
    assert row["extract_status"] == "ok"
    assert row["error_message"] is None
    assert "\x00" not in row["text_content"]
    assert "Amend HB1001" in row["text_content"]
    assert row["page_count"] == 2
    assert row["source_sha256"] is not None
    assert row["object_key"] == f"amendments/{aid}/{row['source_sha256']}.pdf"
    assert len(archived) == 1
    assert row["extracted_at"] is not None
    assert before <= row["extracted_at"] <= after


@pytest.mark.asyncio
async def test_fetch_and_extract_empty_path(monkeypatch) -> None:
    pdf_bytes = _blank_pdf_bytes(num_pages=1)

    class _Resp:
        content = pdf_bytes

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(ati, "_parse_pdf", lambda _b: ("   \n ", 1))

    async def _no_store(*a, **k):
        return None

    monkeypatch.setattr(ati.storage, "put_bytes", _no_store)

    aid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await ati._fetch_and_extract(client, aid, "https://www.arkleg.state.ar.us/x.pdf")

    assert row["extract_status"] == "empty"
    assert row["error_message"] is None
    assert row["source_sha256"] is not None
    assert row["object_key"] is None
    assert row["page_count"] == 1
    assert row["extracted_at"] is not None


@pytest.mark.asyncio
async def test_fetch_and_extract_error_on_http_failure(monkeypatch) -> None:
    async def _boom(self, url):
        raise httpx.ConnectError("connection refused")

    monkeypatch.setattr(httpx.AsyncClient, "get", _boom)

    aid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await ati._fetch_and_extract(client, aid, "https://www.arkleg.state.ar.us/x.pdf")

    assert row["extract_status"] == "error"
    assert "ConnectError" in (row["error_message"] or "")
    assert row["source_sha256"] is None
    assert row["object_key"] is None
    assert row["text_content"] == ""
    assert row["page_count"] is None
    assert row["extracted_at"] is None


@pytest.mark.asyncio
async def test_fetch_and_extract_error_on_arkleg_gif_stub(monkeypatch) -> None:
    class _Resp:
        content = b"GIF89a\x01\x00\x01\x00" + b"\x00" * 32

        def raise_for_status(self) -> None:
            return None

    async def _gif(self, url):
        return _Resp()

    monkeypatch.setattr(httpx.AsyncClient, "get", _gif)

    aid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await ati._fetch_and_extract(client, aid, "https://www.arkleg.state.ar.us/x.pdf")

    assert row["extract_status"] == "error"
    assert "not a PDF" in (row["error_message"] or "")
    assert row["object_key"] is None
    assert row["extracted_at"] is None


@pytest.mark.asyncio
async def test_fetch_and_extract_error_when_url_missing() -> None:
    aid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await ati._fetch_and_extract(client, aid, None)
    assert row["extract_status"] == "error"
    assert "Unable to resolve" in (row["error_message"] or "")


# ---------------------------------------------------------------------------
# Idempotent upsert (SQL compilation + live test-DB round-trip)
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_upsert_compiles_idempotent_conflict_clause() -> None:
    captured: list[str] = []

    class _FakeDb:
        async def execute(self, stmt):
            captured.append(str(stmt.compile(dialect=postgresql.dialect())))

    await ati._upsert_texts(
        _FakeDb(),
        [
            {
                "amendment_id": uuid.uuid4(),
                "pdf_url": "https://www.arkleg.state.ar.us/x.pdf",
                "source_sha256": "abc",
                "object_key": "amendments/1/abc.pdf",
                "text_content": "SECTION 1.",
                "page_count": 1,
                "extract_status": "ok",
                "error_message": None,
                "extracted_at": datetime.now(UTC),
            }
        ],
    )
    sql = captured[0]
    assert "ON CONFLICT (amendment_id) DO UPDATE" in sql
    assert "updated_at = now()" in sql
    assert "extract_status = excluded.extract_status" in sql
    assert "WHERE amendment_texts.extract_status !=" in sql


@pytest.mark.asyncio
async def test_upsert_is_idempotent_and_preserves_ok_text(db, seeded_sessions) -> None:
    run = uuid.uuid4().hex[:8]
    sess, bill, amd_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    pdf_url = (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        f"?path=%2FAMEND%2FT{run}%2FPublic%2FHB1001-H1.pdf"
    )

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, f"T{run}", 2025, "regular", "Upsert Test",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            bill, sess, "HB1001", "H", "HB", 1001,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,$3,$4,$5)",
            amd_id, bill, "H", "1", "filed",
        )
    finally:
        await conn.close()

    # 1. First write: error
    await ati._upsert_texts(
        db,
        [
            {
                "amendment_id": amd_id,
                "pdf_url": pdf_url,
                "source_sha256": None,
                "object_key": None,
                "text_content": "",
                "page_count": None,
                "extract_status": "error",
                "error_message": "timeout",
                "extracted_at": None,
            }
        ],
    )
    await db.commit()

    # 2. Retry succeeds: replaces error with ok and backfills amendments.pdf_url
    now = datetime.now(UTC)
    await ati._upsert_texts(
        db,
        [
            {
                "amendment_id": amd_id,
                "pdf_url": pdf_url,
                "source_sha256": "a" * 64,
                "object_key": f"amendments/{amd_id}/{'a' * 64}.pdf",
                "text_content": "Amend HB1001 as follows: 1",
                "page_count": 2,
                "extract_status": "ok",
                "error_message": None,
                "extracted_at": now,
            }
        ],
    )
    await db.commit()

    # 3. Subsequent transient error must NOT clobber the good ok text
    await ati._upsert_texts(
        db,
        [
            {
                "amendment_id": amd_id,
                "pdf_url": pdf_url,
                "source_sha256": None,
                "object_key": None,
                "text_content": "",
                "page_count": None,
                "extract_status": "error",
                "error_message": "transient 503",
                "extracted_at": None,
            }
        ],
    )
    await db.commit()

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT extract_status, text_content, page_count, source_sha256 "
            "FROM amendment_texts WHERE amendment_id = $1",
            amd_id,
        )
        am_url = await conn.fetchval(
            "SELECT pdf_url FROM amendments WHERE id = $1", amd_id
        )
    finally:
        await conn.close()

    assert row is not None
    assert row["extract_status"] == "ok"
    assert row["text_content"] == "Amend HB1001 as follows: 1"
    assert row["page_count"] == 2
    assert row["source_sha256"] == "a" * 64
    assert am_url == pdf_url


# ---------------------------------------------------------------------------
# Backfill CLI tests (dry-run default, flags, RESEND guard)
# ---------------------------------------------------------------------------


def test_backfill_cli_defaults_to_dry_run_and_clears_resend() -> None:
    mod = _load_backfill_script()
    assert os.environ["RESEND_API_KEY"] == ""

    args = mod.parse_args([])
    assert args.apply is False
    assert args.session_list == ["2025R", "2026F", "2026S1", "2027R"]
    assert args.limit == 250
    assert args.retry_errors is False

    custom = mod.parse_args(
        ["--sessions", "2025R, 2026F, 2025R", "--limit", "15", "--apply", "--retry-errors"]
    )
    assert custom.apply is True
    assert custom.session_list == ["2025R", "2026F"]
    assert custom.limit == 15
    assert custom.retry_errors is True

    with pytest.raises(SystemExit):
        mod.parse_args(["--limit", "0"])


@pytest.mark.asyncio
async def test_backfill_cli_dry_run_makes_no_writes_or_fetches(
    monkeypatch, seeded_sessions
) -> None:
    mod = _load_backfill_script()
    run_id = uuid.uuid4().hex[:8]
    sess, bill, amd_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    sess_code = f"D{run_id}"
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, sess_code, 2025, "regular", "Dry Run Test",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            bill, sess, "SB615", "S", "SB", 615,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,$3,$4,$5)",
            amd_id, bill, "S", "1", "filed",
        )
    finally:
        await conn.close()

    async def _forbid_http(*args, **kwargs):
        raise AssertionError("HTTP should never be called in dry-run mode")

    monkeypatch.setattr(httpx.AsyncClient, "get", _forbid_http)

    stats = await mod.run(
        apply=False,
        sessions=[sess_code],
        limit=10,
        database_url=TEST_DB_URL,
    )
    assert stats["pending"] == 1
    assert stats["resolvable"] == 1
    assert stats["unresolvable"] == 0
    assert stats["processed"] == 0

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        count = await conn.fetchval(
            "SELECT count(*) FROM amendment_texts WHERE amendment_id = $1", amd_id
        )
    finally:
        await conn.close()
    assert count == 0


# ---------------------------------------------------------------------------
# FastAPI endpoint tests: GET /api/bills/{id} & GET .../amendments/.../text
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_bill_detail_amendment_has_text_and_pdf_url(
    endpoint_client, seeded_sessions
) -> None:
    run = uuid.uuid4().hex[:8]
    sess_ar, sess_ms = uuid.uuid4(), uuid.uuid4()
    bill_ar, bill_ms = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.extend([sess_ar, sess_ms])

    am_ok = uuid.uuid4()
    am_err = uuid.uuid4()
    am_blank = uuid.uuid4()
    am_none = uuid.uuid4()
    am_ms = uuid.uuid4()
    explicit_url = "https://www.arkleg.state.ar.us/custom/explicit-h1.pdf"

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES ($1,'AR',$2,2025,'regular','AR Test')",
            sess_ar, f"A{run}",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,'SB615','S','SB',615,'Amendment Detail Test')",
            bill_ar, sess_ar,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date, pdf_url) "
            "VALUES ($1,$2,'H','1','adopted',$3,$4)",
            am_ok, bill_ar, date(2025, 3, 1), explicit_url,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
            "VALUES ($1,$2,'S','1','filed',$3)",
            am_err, bill_ar, date(2025, 3, 2),
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
            "VALUES ($1,$2,'S','2','filed',$3)",
            am_blank, bill_ar, date(2025, 3, 3),
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
            "VALUES ($1,$2,'H','2','withdrawn',$3)",
            am_none, bill_ar, date(2025, 3, 4),
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, pdf_url, text_content, page_count, extract_status, extracted_at) "
            "VALUES ($1,$2,$3,$4,2,'ok',$5)",
            uuid.uuid4(), am_ok, explicit_url, "SECTION 1. Real amendment text. 1", datetime.now(UTC),
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status, error_message) "
            "VALUES ($1,$2,'','error','404')",
            uuid.uuid4(), am_err,
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status) "
            "VALUES ($1,$2,'   \n  ','ok')",
            uuid.uuid4(), am_blank,
        )

        # Non-AR bill without explicit pdf_url should keep pdf_url=None
        await conn.execute(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES ($1,'MS',$2,2025,'regular','MS Test')",
            sess_ms, f"M{run}",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,'HB10','H','HB',10,'MS Bill')",
            bill_ms, sess_ms,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,'H','1','filed')",
            am_ms, bill_ms,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(f"/api/bills/{bill_ar}")
    assert resp.status_code == 200, resp.text
    by_des = {a["designation"]: a for a in resp.json()["amendments"]}
    assert by_des["H1"]["has_text"] is True
    assert by_des["H1"]["pdf_url"] == explicit_url
    assert by_des["S1"]["has_text"] is False
    assert by_des["S1"]["pdf_url"] == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        f"?path=%2FAMEND%2FA{run}%2FPublic%2FSB615-S1.pdf"
    )
    assert by_des["S2"]["has_text"] is False
    assert by_des["H2"]["has_text"] is False

    resp_ms = endpoint_client.get(f"/api/bills/{bill_ms}")
    assert resp_ms.status_code == 200, resp_ms.text
    ms_am = resp_ms.json()["amendments"][0]
    assert ms_am["pdf_url"] is None
    assert ms_am["has_text"] is False


@pytest.mark.asyncio
async def test_get_amendment_text_200_case_insensitive_and_404_states(
    endpoint_client, seeded_sessions
) -> None:
    run = uuid.uuid4().hex[:8]
    sess_code = f"R{run}"
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)

    am_h1 = uuid.uuid4()
    am_s1 = uuid.uuid4()
    am_err = uuid.uuid4()
    am_empty = uuid.uuid4()
    am_no_row = uuid.uuid4()
    extracted_at = datetime(2026, 12, 3, 18, 30, 0, tzinfo=UTC)

    raw_text = (
        "*JAR101* 04/01/2026 2:34:56 PM JAR101\n"
        "Hall of the House of Representatives\n"
        "Stricken language would be deleted from and underlined language would be added.\n"
        "SECTION 1. Amend House Bill 1001 as follows:\n"
        "Delete page 1, line 22, and substitute the following:\n"
        "\"(a) The department shall publish guidance.\"\n"
    )

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, jurisdiction, code, year, session_type, name) "
            "VALUES ($1,'AR',$2,2025,'regular','Reader Test')",
            sess, sess_code,
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,'HB1001','H','HB',1001,'Reader Bill')",
            bill, sess,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
            "VALUES ($1,$2,'H','1','adopted',$3)",
            am_h1, bill, date(2025, 3, 15),
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status, filed_date) "
            "VALUES ($1,$2,'S','1','recommended',$3)",
            am_s1, bill, date(2025, 3, 18),
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,'H','2','filed')",
            am_err, bill,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,'H','3','filed')",
            am_empty, bill,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,'H','4','filed')",
            am_no_row, bill,
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, page_count, extract_status, extracted_at) "
            "VALUES ($1,$2,$3,2,'ok',$4)",
            uuid.uuid4(), am_h1, raw_text, extracted_at,
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, page_count, extract_status, extracted_at) "
            "VALUES ($1,$2,'Senate amendment body 1',1,'ok',$3)",
            uuid.uuid4(), am_s1, extracted_at,
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status, error_message) "
            "VALUES ($1,$2,'','error','failed')",
            uuid.uuid4(), am_err,
        )
        await conn.execute(
            "INSERT INTO amendment_texts (id, amendment_id, text_content, extract_status) "
            "VALUES ($1,$2,'','empty')",
            uuid.uuid4(), am_empty,
        )
    finally:
        await conn.close()

    # Case-insensitive chamber variants for H1
    for chamber_param in ("H", "h", "house", "House"):
        resp = endpoint_client.get(
            f"/api/bills/{sess_code}/HB1001/amendments/{chamber_param}/1/text"
        )
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["amendment_id"] == str(am_h1)
        assert body["bill_id"] == "HB1001"
        assert body["session_code"] == sess_code
        assert body["chamber"] == "H"
        assert body["amendment_number"] == "1"
        assert body["status"] == "adopted"
        assert body["filed_date"] == "2025-03-15"
        assert body["pdf_url"] == (
            "https://www.arkleg.state.ar.us/Home/FTPDocument"
            f"?path=%2FAMEND%2F{sess_code}%2FPublic%2FHB1001-H1.pdf"
        )
        assert body["page_count"] == 2
        assert body["text"] == raw_text
        assert body["extracted_at"].startswith("2026-12-03T18:30:00")
        # review_text.amendment_lines drops drafting stamp + strike/underline legend
        # and preserves amendment prose verbatim with p=None, n=None
        line_texts = [ln["t"] for ln in body["lines"]]
        assert not any("JAR101" in t for t in line_texts)
        assert not any("Stricken language" in t for t in line_texts)
        assert body["lines"] == [
            {
                "p": None,
                "n": None,
                "t": "Hall of the House of Representatives",
                "s": None,
            },
            {
                "p": None,
                "n": None,
                "t": "SECTION 1. Amend House Bill 1001 as follows:",
                "s": "1",
            },
            {
                "p": None,
                "n": None,
                "t": "Delete page 1, line 22, and substitute the following:",
                "s": None,
            },
            {
                "p": None,
                "n": None,
                "t": '"(a) The department shall publish guidance."',
                "s": None,
            },
        ]

    # Senate S1 stays distinct from House H1 on the same bill
    for chamber_param in ("S", "senate"):
        resp = endpoint_client.get(
            f"/api/bills/{sess_code}/hb1001/amendments/{chamber_param}/1/text"
        )
        assert resp.status_code == 200, resp.text
        assert resp.json()["amendment_id"] == str(am_s1)
        assert resp.json()["chamber"] == "S"
        assert resp.json()["status"] == "recommended"

    # 404 cases: error, empty, no text row, nonexistent amendment, bad chamber
    for path in (
        f"/api/bills/{sess_code}/HB1001/amendments/H/2/text",
        f"/api/bills/{sess_code}/HB1001/amendments/H/3/text",
        f"/api/bills/{sess_code}/HB1001/amendments/H/4/text",
        f"/api/bills/{sess_code}/HB1001/amendments/H/99/text",
        f"/api/bills/{sess_code}/HB1001/amendments/X/1/text",
        f"/api/bills/{sess_code}/HB9999/amendments/H/1/text",
    ):
        resp = endpoint_client.get(path)
        assert resp.status_code == 404, f"expected 404 for {path}, got {resp.status_code}"


@pytest.mark.asyncio
async def test_backfill_cli_apply_extracts_and_persists(
    monkeypatch, seeded_sessions
) -> None:
    mod = _load_backfill_script()
    run_id = uuid.uuid4().hex[:8]
    sess, bill, amd_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    sess_code = f"P{run_id}"
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, sess_code, 2025, "regular", "Apply Test",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            bill, sess, "HB2020", "H", "HB", 2020,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,$3,$4,$5)",
            amd_id, bill, "H", "1", "filed",
        )
    finally:
        await conn.close()

    pdf_bytes = _blank_pdf_bytes(num_pages=3)

    class _Resp:
        content = pdf_bytes

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    async def _store(key, data, **k):
        return key

    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(ati, "_parse_pdf", lambda _b: ("SECTION 1. Applied text 1\n", 3))
    monkeypatch.setattr(ati.storage, "put_bytes", _store)

    stats = await mod.run(
        apply=True,
        sessions=[sess_code],
        limit=10,
        database_url=TEST_DB_URL,
    )
    assert stats["processed"] == 1
    assert stats["ok"] == 1
    assert stats["archived"] == 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        row = await conn.fetchrow(
            "SELECT extract_status, page_count, text_content, object_key "
            "FROM amendment_texts WHERE amendment_id = $1",
            amd_id,
        )
        am_url = await conn.fetchval(
            "SELECT pdf_url FROM amendments WHERE id = $1", amd_id
        )
    finally:
        await conn.close()

    assert row is not None
    assert row["extract_status"] == "ok"
    assert row["page_count"] == 3
    assert "Applied text" in row["text_content"]
    assert row["object_key"].startswith(f"amendments/{amd_id}/")
    assert am_url == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument"
        f"?path=%2FAMEND%2F{sess_code}%2FPublic%2FHB2020-H1.pdf"
    )


def test_amendment_lines_preserves_unnumbered_sb615_s2() -> None:
    """S1/S5: Plain amendment text preserves every line verbatim with n unset."""
    from legtrack_platform.review_text import amendment_lines

    sb615_s2 = (
        "*JAR101* 04/01/2025 2:34:56 PM JAR101\n"
        "Hall of the Senate\n"
        "95th General Assembly - Regular Session, 2025\n"
        "Amendment Form\n"
        "Amendment No. 2 to Senate Bill 615\n"
        "Amend Senate Bill 615 as originally introduced:\n"
        "Page 1, delete lines 23 through 30\n"
        "AND\n"
        "Appropriately renumber the sections of the bill.\n"
        "Stricken language would be deleted from and underlined language would be added.\n"
    )
    lines = amendment_lines(sb615_s2)
    texts = [ln["t"] for ln in lines]
    assert "Page 1, delete lines 23 through 30" in texts
    assert "AND" in texts
    assert "Appropriately renumber the sections of the bill." in texts
    assert not any("JAR101" in t for t in texts)
    assert not any("Stricken language" in t for t in texts)
    assert all(ln["n"] is None and ln["p"] is None for ln in lines)

    # S5: Consecutive trailing numbers in amendment prose must never be stripped
    consecutive_targets = (
        "Page 1, delete line 1\n"
        "Page 1, delete line 2\n"
        "Page 1, delete line 3\n"
        "SECTION 2. Appropriately renumber the sections.\n"
    )
    target_lines = amendment_lines(consecutive_targets)
    assert target_lines == [
        {"p": None, "n": None, "t": "Page 1, delete line 1", "s": None},
        {"p": None, "n": None, "t": "Page 1, delete line 2", "s": None},
        {"p": None, "n": None, "t": "Page 1, delete line 3", "s": None},
        {"p": None, "n": None, "t": "SECTION 2. Appropriately renumber the sections.", "s": "2"},
    ]


@pytest.mark.asyncio
async def test_fetch_and_extract_corrupt_pdf_marks_error_not_empty(monkeypatch) -> None:
    """S2: A corrupt payload starting with %PDF must become retryable error, not empty."""
    corrupt_bytes = b"%PDF-1.4\n%corrupted truncated garbage payload without xref"

    class _Resp:
        content = corrupt_bytes

        def raise_for_status(self) -> None:
            return None

    async def _ok(self, url):
        return _Resp()

    async def _store(key, data, **k):
        return key

    monkeypatch.setattr(httpx.AsyncClient, "get", _ok)
    monkeypatch.setattr(ati.storage, "put_bytes", _store)

    aid = uuid.uuid4()
    async with httpx.AsyncClient() as client:
        row = await ati._fetch_and_extract(client, aid, "https://www.arkleg.state.ar.us/bad.pdf")

    assert row["extract_status"] == "error"
    assert row["error_message"] is not None
    assert "PDF parse failed" in row["error_message"]
    assert row["page_count"] is None
    assert row["extracted_at"] is None


@pytest.mark.asyncio
async def test_backfill_retry_errors_does_not_reattempt_same_failures(
    monkeypatch, seeded_sessions
) -> None:
    """S3: Multi-batch --retry-errors excludes IDs already attempted in the same run."""
    mod = _load_backfill_script()
    run_id = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    a1, a2 = uuid.uuid4(), uuid.uuid4()
    sess_code = f"R{run_id}"
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, sess_code, 2025, "regular", "Retry Dedup Test",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            bill, sess, "HB3030", "H", "HB", 3030,
        )
        for num, aid in (("1", a1), ("2", a2)):
            await conn.execute(
                "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
                "VALUES ($1,$2,$3,$4,$5)",
                aid, bill, "H", num, "filed",
            )
            await conn.execute(
                "INSERT INTO amendment_texts (amendment_id, extract_status, error_message, text_content) "
                "VALUES ($1, 'error', 'prior failure', '')",
                aid,
            )
    finally:
        await conn.close()

    fetched_urls: list[str] = []

    async def _fail(self, url):
        fetched_urls.append(str(url))
        raise httpx.ConnectError("still down")

    monkeypatch.setattr(httpx.AsyncClient, "get", _fail)
    monkeypatch.setattr(mod, "MAX_PER_PASS", 1)

    stats = await mod.run(
        apply=True,
        sessions=[sess_code],
        limit=5,
        retry_errors=True,
        database_url=TEST_DB_URL,
    )
    assert stats["processed"] == 2
    assert stats["error"] == 2
    assert len(fetched_urls) == 2
    assert len(set(fetched_urls)) == 2


@pytest.mark.asyncio
async def test_backfill_apply_respects_worker_lease(
    monkeypatch, seeded_sessions
) -> None:
    """S4: --apply acquires the amendment-text lease and skips when another process holds it."""
    mod = _load_backfill_script()
    run_id = uuid.uuid4().hex[:8]
    sess, bill, amd_id = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    sess_code = f"L{run_id}"
    seeded_sessions.append(sess)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, sess_code, 2025, "regular", "Lease Test",
        )
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number) "
            "VALUES ($1,$2,$3,$4,$5,$6)",
            bill, sess, "HB4040", "H", "HB", 4040,
        )
        await conn.execute(
            "INSERT INTO amendments (id, bill_id, chamber, amendment_number, status) "
            "VALUES ($1,$2,$3,$4,$5)",
            amd_id, bill, "H", "1", "filed",
        )
        # Hold the lease as another worker
        await conn.execute(
            "INSERT INTO worker_leases (name, owner, expires_at, acquired_at) "
            "VALUES ($1, 'other-worker:999', now() + interval '10 minutes', now()) "
            "ON CONFLICT (name) DO UPDATE SET owner = EXCLUDED.owner, expires_at = EXCLUDED.expires_at",
            ati.AMENDMENT_TEXT_LEASE,
        )
    finally:
        await conn.close()

    called = False

    async def _should_not_run(self, url):
        nonlocal called
        called = True
        raise AssertionError("HTTP fetch must not run while lease is held")

    monkeypatch.setattr(httpx.AsyncClient, "get", _should_not_run)

    try:
        stats = await mod.run(
            apply=True,
            sessions=[sess_code],
            limit=5,
            database_url=TEST_DB_URL,
        )
        assert stats["processed"] == 0
        assert not called
    finally:
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "DELETE FROM worker_leases WHERE name = $1 AND owner = 'other-worker:999'",
                ati.AMENDMENT_TEXT_LEASE,
            )
        finally:
            await conn.close()
