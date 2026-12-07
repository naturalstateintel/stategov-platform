"""GET /api/bills/{bill_id}/diff — version-to-version redline + availability.

Seeding is done with a direct asyncpg connection (separate from the TestClient's
own event loop), then the read goes through the shared ``endpoint_client``
fixture — same pattern as test_bill_versions.py.

Two guarantees are under test. A real diff carries BOTH source documents so a
human can verify what was compared. And every "we cannot diff this" case is an
explicit ``available: false`` with a machine-readable reason and NO diff
payload — an empty diff never stands in for an unchanged bill.
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest
import pytest_asyncio

from tests.conftest import TEST_DB_DSN

INTRO_TEXT = "SECTION 1. The rate shall be 5 percent.\nSECTION 2. Effective July 1."
ENGROSSED_TEXT = (
    "SECTION 1. The rate shall be 7 percent.\n"
    "SECTION 2. Effective July 1.\n"
    "SECTION 3. Emergency clause."
)


@pytest_asyncio.fixture
async def seeded_sessions():
    """Collects the session ids a test seeds and deletes them afterwards.

    The seeds here are committed on their own connection, so nothing rolls them
    back. Deleting the session cascades to bills -> bill_versions ->
    bill_version_texts. Without this the shared test DB grows a little every
    run, which is how the /api/hearings pagination flake was born.
    """
    ids: list[uuid.UUID] = []
    yield ids
    if not ids:
        return
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM sessions WHERE id = ANY($1::uuid[])", ids)
    finally:
        await conn.close()


async def _seed_session(conn, *, sess, run) -> None:
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name) "
        "VALUES ($1,$2,$3,$4,$5)",
        sess, f"D{run}", 2025, "regular", "Diff Test Session",
    )


async def _seed_bill(conn, *, sess, bill, measure, number=1717) -> None:
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7)",
        bill, sess, measure, "H", "HB", number, "An act concerning diffs",
    )


async def _seed_version(
    conn, *, bill, doc_id, label, pdf_url=None, filed_date=None
) -> uuid.UUID:
    vid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bill_versions "
        "(id, bill_id, doc_id, version_label, pdf_url, filed_date) "
        "VALUES ($1,$2,$3,$4,$5,$6)",
        vid, bill, doc_id, label, pdf_url, filed_date,
    )
    return vid


async def _seed_version_text(
    conn, *, version_id, source_url, retrieved_at, status="ok", text="SECTION 1."
) -> None:
    await conn.execute(
        "INSERT INTO bill_version_texts (id, bill_version_id, source_url, "
        "text_content, char_count, extract_status, extractor, retrieved_at) "
        "VALUES ($1,$2,$3,$4,$5,$6,$7,$8)",
        uuid.uuid4(), version_id, source_url, text, len(text), status,
        "pypdf", retrieved_at,
    )


def _assert_unavailable(body: dict, reason: str) -> None:
    """Every unavailable response carries the same no-payload guarantee: null
    summary, null segments and no provenance — never an empty list, and never
    a half-populated side that a consumer could render as a real diff."""
    assert body["available"] is False
    assert body["reason"] == reason
    assert body["message"]
    assert body["summary"] is None
    assert body["segments"] is None
    assert body["from_version"] is None
    assert body["to_version"] is None


# `bill_versions.doc_id` is globally unique, and tests/test_bill_versions.py
# derives its ids as `int(run[:6], 16) * 10` (max ~1.7e8). Offsetting this
# module past that keeps the two files' id spaces disjoint in the shared test
# DB, and using all 8 hex digits widens the per-file space to 2^32.
_DOC_BASE_OFFSET = 10**12

# The same disjointness argument applies to the bill measure (`bills.bill_id`,
# unique per session). This module's sessions are per-run and cleaned up by the
# `seeded_sessions` fixture, but other modules reuse a shared, never-cleaned
# session, so a bare `HB<4 hex digits>` sits uncomfortably close to their id
# space. `_measure` stamps every bill here with a module tag plus all 8 hex
# digits of the per-test run, which no other test module can produce and which
# cannot repeat across runs. 12 chars, well inside `bill_id varchar(32)`.
_MEASURE_NS = "DF"


def _measure(chamber: str, run: str) -> str:
    """Namespaced bill_id, e.g. HBDF1a2b3c4d — chamber prefix preserved."""
    return f"{chamber}{_MEASURE_NS}{run}"

PDF_INTRO = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1717/HB1717_031020251200.pdf"
PDF_ENG = "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1717-E1.pdf"


@pytest.mark.asyncio
async def test_diff_two_texted_versions_carries_both_source_documents(
    endpoint_client, seeded_sessions
) -> None:
    """Both sides have 'ok' text: a typed diff comes back, and each side of
    the response carries its version identifier AND its stored source
    document (verbatim columns, never constructed from the doc_id)."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2
    fetched_a = datetime(2026, 6, 5, 14, 2, 11, tzinfo=UTC)
    fetched_b = datetime(2026, 6, 9, 8, 15, 0, tzinfo=UTC)

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced",
            pdf_url=PDF_INTRO, filed_date=date(2025, 3, 10),
        )
        eng = await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed",
            pdf_url=PDF_ENG, filed_date=date(2025, 3, 25),
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=fetched_a, text=INTRO_TEXT,
        )
        await _seed_version_text(
            conn, version_id=eng, source_url=PDF_ENG,
            retrieved_at=fetched_b, text=ENGROSSED_TEXT,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["available"] is True
    assert body["reason"] is None
    assert body["message"] is None

    # AC1: each side carries its identifier and its stored source document.
    frm = body["from_version"]
    assert frm["doc_id"] == from_doc
    assert frm["version_label"] == "Introduced"
    assert frm["filed_date"] == "2025-03-10"
    assert frm["pdf_url"] == PDF_INTRO
    assert frm["source_url"] == PDF_INTRO
    assert frm["char_count"] == len(INTRO_TEXT)
    assert frm["retrieved_at"].startswith("2026-06-05T14:02:11")

    to = body["to_version"]
    assert to["doc_id"] == to_doc
    assert to["version_label"] == "Engrossed"
    assert to["filed_date"] == "2025-03-25"
    assert to["pdf_url"] == PDF_ENG
    assert to["source_url"] == PDF_ENG
    assert to["char_count"] == len(ENGROSSED_TEXT)
    assert to["retrieved_at"].startswith("2026-06-09T08:15:00")

    summary = body["summary"]
    assert set(summary) == {"added", "removed", "changed", "unchanged", "changed_pct"}
    # Exact, not just > 0: 2 changed lines of 3 total -> 66.7. Pins the
    # percentage math rather than only its sign.
    assert summary["changed_pct"] == 66.7
    assert summary["removed"] == 0
    assert summary["changed"] == 1
    assert summary["added"] == 1
    assert summary["unchanged"] == 1

    segments = body["segments"]
    assert [s["op"] for s in segments] == ["replace", "equal", "insert"]
    # The replace block is a clean 1:1 edit, so it carries inline word tokens.
    inline = segments[0]["inline"]
    assert inline is not None
    marked = {t["text"] for t in inline[0] if t["op"] != "equal"}
    assert marked == {"5", "7"}
    assert segments[1]["inline"] is None
    assert segments[2]["new_lines"] == ["SECTION 3. Emergency clause."]


@pytest.mark.asyncio
async def test_diff_identical_text_is_an_honest_zero_change(
    endpoint_client, seeded_sessions
) -> None:
    """Byte-identical versions produce available: true with changed_pct 0.0 and
    a single equal segment — provably distinct from an unavailable diff."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        for doc_id, label in ((from_doc, "Introduced"), (to_doc, "Engrossed")):
            vid = await _seed_version(
                conn, bill=bill, doc_id=doc_id, label=label, pdf_url=PDF_INTRO,
                filed_date=date(2025, 3, 10),
            )
            await _seed_version_text(
                conn, version_id=vid, source_url=PDF_INTRO,
                retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
                text=INTRO_TEXT,
            )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["available"] is True
    assert body["summary"]["changed_pct"] == 0.0
    assert body["summary"]["unchanged"] == 2
    assert [s["op"] for s in body["segments"]] == ["equal"]
    # "Nothing changed" still carries full provenance.
    assert body["from_version"]["source_url"] == PDF_INTRO
    assert body["to_version"]["source_url"] == PDF_INTRO


@pytest.mark.asyncio
async def test_diff_unknown_from_doc_is_version_not_found(
    endpoint_client, seeded_sessions
) -> None:
    """A from_doc matching no stored version: available false, not a 404 and
    not an empty diff."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    to_doc, missing = doc_base + 2, doc_base + 9

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        vid = await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
        await _seed_version_text(
            conn, version_id=vid, source_url=PDF_ENG,
            retrieved_at=datetime(2026, 6, 9, 8, 0, 0, tzinfo=UTC),
            text=ENGROSSED_TEXT,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": missing, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "version_not_found")
    assert str(missing) in body["message"]


@pytest.mark.asyncio
async def test_diff_unknown_to_doc_is_version_not_found(
    endpoint_client, seeded_sessions
) -> None:
    """Same for the to side: the reason names the to_doc, not the from_doc."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, missing = doc_base + 1, doc_base + 9

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        vid = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=vid, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text=INTRO_TEXT,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": missing}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "version_not_found")
    assert str(missing) in body["message"]


@pytest.mark.asyncio
async def test_diff_doc_belonging_to_another_bill_is_version_not_found(
    endpoint_client, seeded_sessions
) -> None:
    """A real doc_id that belongs to a DIFFERENT bill is not this bill's
    version — treated exactly like unknown, never diffed across bills."""
    run = uuid.uuid4().hex[:8]
    sess = uuid.uuid4()
    bill_a, bill_b = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    doc_a, doc_b = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill_a, measure=_measure("HB", run))
        await _seed_bill(
            conn, sess=sess, bill=bill_b, measure=_measure("SB", run), number=1818
        )
        for bill, doc_id in ((bill_a, doc_a), (bill_b, doc_b)):
            vid = await _seed_version(
                conn, bill=bill, doc_id=doc_id, label="Introduced", pdf_url=PDF_INTRO,
            )
            await _seed_version_text(
                conn, version_id=vid, source_url=PDF_INTRO,
                retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
                text=INTRO_TEXT,
            )
    finally:
        await conn.close()

    # doc_b exists, but on bill_b — asking bill_a for it must not resolve.
    resp = endpoint_client.get(
        f"/api/bills/{bill_a}/diff", params={"from_doc": doc_a, "to_doc": doc_b}
    )
    assert resp.status_code == 200, resp.text
    _assert_unavailable(resp.json(), "version_not_found")


@pytest.mark.asyncio
async def test_diff_version_without_text_row_is_text_not_extracted(
    endpoint_client, seeded_sessions
) -> None:
    """The version exists but we never pulled its text: a different fact from
    "the version does not exist"."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text=INTRO_TEXT,
        )
        # No bill_version_texts row at all for the to side.
        await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "text_not_extracted")
    assert str(to_doc) in body["message"]


@pytest.mark.asyncio
async def test_diff_failed_extract_is_text_extract_failed(
    endpoint_client, seeded_sessions
) -> None:
    """extract_status='error' — we tried and the pull/parse failed."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text=INTRO_TEXT,
        )
        eng = await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
        await _seed_version_text(
            conn, version_id=eng, source_url=PDF_ENG,
            retrieved_at=datetime(2026, 6, 9, 8, 0, 0, tzinfo=UTC),
            status="error", text="",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "text_extract_failed")
    assert str(to_doc) in body["message"]


@pytest.mark.asyncio
async def test_diff_empty_extract_is_text_empty(
    endpoint_client, seeded_sessions
) -> None:
    """extract_status='empty' — parsed fine, but the document is a scan with
    no extractable text. Distinct from an outright failure."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text=INTRO_TEXT,
        )
        eng = await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
        await _seed_version_text(
            conn, version_id=eng, source_url=PDF_ENG,
            retrieved_at=datetime(2026, 6, 9, 8, 0, 0, tzinfo=UTC),
            status="empty", text="",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "text_empty")
    assert str(to_doc) in body["message"]


@pytest.mark.asyncio
async def test_diff_both_sides_unavailable_reports_the_from_side(
    endpoint_client, seeded_sessions
) -> None:
    """Neither side is usable: one reason is returned, the from side's, and the
    message names that side — no compound or ambiguous reason."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            status="error", text="",
        )
        # to side is a different failure — the from side must win.
        await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "text_extract_failed")
    assert str(from_doc) in body["message"]
    assert str(to_doc) not in body["message"]


@pytest.mark.asyncio
async def test_diff_same_doc_twice_is_same_version(
    endpoint_client, seeded_sessions
) -> None:
    """A version compared to itself is not a version pair — refuse rather than
    return a zero-change diff that would read as "the amendment changed
    nothing"."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_id = _DOC_BASE_OFFSET + int(run, 16) * 10 + 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        vid = await _seed_version(
            conn, bill=bill, doc_id=doc_id, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=vid, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text=INTRO_TEXT,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": doc_id, "to_doc": doc_id}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "same_version")
    assert str(doc_id) in body["message"]
    assert body["from_version"] is None
    assert body["to_version"] is None


@pytest.mark.asyncio
async def test_diff_same_doc_twice_that_does_not_exist_is_version_not_found(
    endpoint_client, seeded_sessions
) -> None:
    """same_version is only claimed about a version we actually hold. For a
    doc_id we do not have, saying "these are the same version" would assert a
    fact about data we lack — version_not_found is the honest answer."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    missing = _DOC_BASE_OFFSET + int(run, 16) * 10 + 9

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": missing, "to_doc": missing}
    )
    assert resp.status_code == 200, resp.text
    _assert_unavailable(resp.json(), "version_not_found")


@pytest.mark.asyncio
async def test_diff_ok_status_with_blank_text_is_text_empty(
    endpoint_client, seeded_sessions
) -> None:
    """`text_content` is NOT NULL DEFAULT '', so an 'ok' row can still hold
    nothing. Diffing it would render the other version as a 100% rewrite —
    extract_status alone is not enough to call the text usable."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        eng = await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
        # 'ok' by status, but whitespace-only in body.
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text="   \n  ",
        )
        await _seed_version_text(
            conn, version_id=eng, source_url=PDF_ENG,
            retrieved_at=datetime(2026, 6, 9, 8, 0, 0, tzinfo=UTC),
            text=ENGROSSED_TEXT,
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "text_empty")
    assert str(from_doc) in body["message"]


@pytest.mark.asyncio
async def test_diff_blank_text_on_the_to_side_is_text_empty(
    endpoint_client, seeded_sessions
) -> None:
    """The same blank-'ok' guard on the OTHER side. The from-side test
    short-circuits before `to` is ever resolved, so without this the `to`
    branch of the guard is never executed."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_base = _DOC_BASE_OFFSET + int(run, 16) * 10
    from_doc, to_doc = doc_base + 1, doc_base + 2

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        intro = await _seed_version(
            conn, bill=bill, doc_id=from_doc, label="Introduced", pdf_url=PDF_INTRO,
        )
        eng = await _seed_version(
            conn, bill=bill, doc_id=to_doc, label="Engrossed", pdf_url=PDF_ENG,
        )
        await _seed_version_text(
            conn, version_id=intro, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text=INTRO_TEXT,
        )
        # 'ok' by status, but whitespace-only in body.
        await _seed_version_text(
            conn, version_id=eng, source_url=PDF_ENG,
            retrieved_at=datetime(2026, 6, 9, 8, 0, 0, tzinfo=UTC),
            text="\t\n   ",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": from_doc, "to_doc": to_doc}
    )
    assert resp.status_code == 200, resp.text
    body = resp.json()
    _assert_unavailable(body, "text_empty")
    assert str(to_doc) in body["message"]


@pytest.mark.asyncio
async def test_diff_same_doc_twice_with_unusable_text_reports_that_text(
    endpoint_client, seeded_sessions
) -> None:
    """`same_version` is decided AFTER the `from` side resolves, so a doc
    compared to itself whose extract failed answers `text_extract_failed`.
    Pinned because "the from side is evaluated first" is the ordering the
    whole unavailable path is built on, and it decides this case."""
    run = uuid.uuid4().hex[:8]
    sess, bill = uuid.uuid4(), uuid.uuid4()
    seeded_sessions.append(sess)
    doc_id = _DOC_BASE_OFFSET + int(run, 16) * 10 + 1

    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_session(conn, sess=sess, run=run)
        await _seed_bill(conn, sess=sess, bill=bill, measure=_measure("HB", run))
        vid = await _seed_version(
            conn, bill=bill, doc_id=doc_id, label="Introduced", pdf_url=PDF_INTRO,
        )
        await _seed_version_text(
            conn, version_id=vid, source_url=PDF_INTRO,
            retrieved_at=datetime(2026, 6, 5, 14, 0, 0, tzinfo=UTC),
            text="", status="error",
        )
    finally:
        await conn.close()

    resp = endpoint_client.get(
        f"/api/bills/{bill}/diff", params={"from_doc": doc_id, "to_doc": doc_id}
    )
    assert resp.status_code == 200, resp.text
    _assert_unavailable(resp.json(), "text_extract_failed")


@pytest.mark.asyncio
async def test_diff_out_of_range_doc_id_is_422_not_500(endpoint_client) -> None:
    """A doc_id beyond int8 must be rejected at the boundary rather than
    reaching asyncpg and surfacing as a 500."""
    resp = endpoint_client.get(
        f"/api/bills/{uuid.uuid4()}/diff",
        params={"from_doc": 2**63, "to_doc": 1},
    )
    assert resp.status_code == 422, resp.text


@pytest.mark.asyncio
async def test_diff_unknown_bill_is_404(endpoint_client) -> None:
    """An unknown BILL is a routing fact, not a data fact — it keeps the
    shared _resolve_bill 404, unlike an unknown version."""
    missing = uuid.uuid4()
    resp = endpoint_client.get(
        f"/api/bills/{missing}/diff", params={"from_doc": 1, "to_doc": 2}
    )
    assert resp.status_code == 404, resp.text
    assert resp.json()["detail"] == f"Bill {missing} not found"
