"""Core AI content: cited bill summaries, search summary, weekly budgets.

specs/core-ai-content.md. No test calls a model: `chat` is replaced by a fake.
The guarantees under test are the trust rules: cited or not shown, numbers and
quotes must be in the cited source, the earlier version's summary shows
labelled when the newest text has none, and every feature stops cleanly at
its weekly budget.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from datetime import UTC, date, datetime

import asyncpg
import pytest
import pytest_asyncio

from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.ai import bill_summary, budget, search_summary
from legtrack_platform.ai.citecheck import check_sentences, numbers_in
from legtrack_platform.ai.openrouter import ChatResult
from legtrack_platform.config import get_settings
from legtrack_platform.models import Bill, Committee
from legtrack_platform.subject_backfill import backfill
from tests.conftest import TEST_DB_DSN


BILL_TEXT = (
    "Stricken language would be deleted from and underlined language added to present law.\n"
    "A Bill\nFor An Act To Be Entitled\nAN ACT TO RAISE THE FISHING LICENSE FEE; AND FOR OTHER PURPOSES.\n"
    "SECTION 1. Arkansas Code Sec. 15-42-101 is amended to read as follows: "
    "The resident fishing license fee is twenty-five dollars ($25.00).\n"
    "SECTION 2. EMERGENCY CLAUSE. This act takes effect July 1, 2027.\n"
)


@pytest.fixture
def keys(monkeypatch):
    monkeypatch.setenv("OPENROUTER_BILL_SUMMARIES_API_KEY", "test-bill-key")
    monkeypatch.setenv("OPENROUTER_SEARCH_SUMMARY_API_KEY", "test-search-key")
    get_settings.cache_clear()
    budget._season_cache = None
    budget._stopped_weeks.clear()
    budget._reserved.clear()
    yield
    get_settings.cache_clear()
    budget._season_cache = None


@pytest_asyncio.fixture
async def clean_ledger():
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute("DELETE FROM ai_spend")
        await conn.execute("DELETE FROM search_summaries")
    finally:
        await conn.close()


@pytest_asyncio.fixture
async def seeded_sessions():
    ids: list[uuid.UUID] = []
    yield ids
    if ids:
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute("DELETE FROM sessions WHERE id = ANY($1::uuid[])", ids)
        finally:
            await conn.close()


async def _seed_bill(seeded_sessions, *, code: str, year: int = 2027, bill_text: str = BILL_TEXT) -> dict:
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        sess, bill = uuid.uuid4(), uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name) VALUES ($1,$2,$3,$4,$5)",
            sess, code, year, "regular", "AI test session",
        )
        seeded_sessions.append(sess)
        measure = f"HB{uuid.uuid4().int % 90000 + 1000}"
        await conn.execute(
            "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, title) "
            "VALUES ($1,$2,$3,'H','HB',$4,$5)",
            bill, sess, measure, int(measure[2:]), "To raise the fishing license fee",
        )
        versions = []
        for i, (label, filed) in enumerate((("Draft", date(2027, 1, 12)), ("Engrossed", date(2027, 2, 3)))):
            vid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, pdf_url, filed_date) "
                "VALUES ($1,$2,$3,$4,$5,$6)",
                vid, bill, uuid.uuid4().int % 10**9, label, f"https://example.test/{i}.pdf", filed,
            )
            versions.append(vid)
        # Only the first (Draft) version has text so far.
        await conn.execute(
            "INSERT INTO bill_version_texts (id, bill_version_id, text_content, char_count, extract_status) "
            "VALUES ($1,$2,$3,$4,'ok')",
            uuid.uuid4(), versions[0], bill_text, len(bill_text),
        )
        return {"session": sess, "session_code": code, "bill": bill, "measure": measure, "versions": versions}
    finally:
        await conn.close()


def _fake_chat(gen: dict, unsupported: list[int] | None = None, cost: float = 0.001):
    calls: list[str] = []

    async def fake(client, *, api_key, model, system, user, max_tokens, json_mode=True, timeout_s=90.0):
        calls.append(system)
        body = {"unsupported": unsupported or []} if system == bill_summary.VERIFY_PROMPT else gen
        return ChatResult(content=json.dumps(body), cost_usd=cost, prompt_tokens=100, completion_tokens=20)

    fake.calls = calls  # type: ignore[attr-defined]
    return fake


# ── citecheck ───────────────────────────────────────────────────────────────


def test_numbers_normalize():
    assert numbers_in("$25.00 and 1,000 on July 1") == {"25", "1000", "1"}


def test_check_sentences_trust_rules():
    sources = {"s1": "The fee is twenty-five dollars ($25.00).", "s2": 'The board "may set rules" for licenses.'}
    raw = [
        {"text": "It sets the fee at $25.", "cites": ["s1"]},
        {"text": "It sets the fee at $30.", "cites": ["s1"]},  # number not in source
        {"text": "It does something.", "cites": ["s9"]},  # invented source
        {"text": "No citation here.", "cites": []},
        {"text": 'The board "must set rules".', "cites": ["s2"]},  # ghost quote
        {"text": 'The board "may set rules" — broadly.', "cites": ["[s2]"]},
    ]
    kept = check_sentences(raw, sources)
    assert [k["text"] for k in kept] == [
        "It sets the fee at $25.",
        'The board "may set rules", broadly.',
    ]
    assert kept[1]["cites"] == ["s2"]


def test_check_sentences_rejects_non_list():
    assert check_sentences("NO_SUMMARY", {"s1": "x"}) == []


# ── grounding ───────────────────────────────────────────────────────────────


def test_grounding_cites_sections_of_the_version():
    g = bill_summary.build_grounding(
        bill_id="HB1001", session_code="2027R", title="To raise the fee",
        version_label="Engrossed", doc_id=42, pdf_url="https://x/42.pdf", version_text=BILL_TEXT,
    )
    assert {"p", "s1", "s2"} <= set(g.sources)
    assert g.citations["s1"] == {
        "id": "s1", "kind": "bill_text", "label": "Section 1", "section": 1,
        "doc_id": 42, "version_label": "Engrossed", "url": "https://x/42.pdf",
    }
    assert "[s1] SECTION 1:" in g.record
    assert {"1001", "2027"} <= g.always_numbers


def test_version_note_labels_an_older_version():
    v = type("V", (), {"version_label": "Draft", "filed_date": date(2027, 1, 12)})()
    assert bill_summary.version_note(v, True) == "Describes the bill as filed (Draft text, Jan 12, 2027)."
    assert bill_summary.version_note(v, False).endswith("A newer version of the bill has been posted since.")


def test_week_starts_monday_central():
    ws = budget.week_start(datetime(2026, 10, 28, 3, 0, tzinfo=UTC))  # Tue night Central
    assert ws.isoformat() == "2026-10-26T00:00:00-05:00"


# ── bill summaries ──────────────────────────────────────────────────────────


@pytest.mark.parametrize(("raw", "expected"), [
    (None, None),
    ({"text": "not a string"}, None),
    ("  \n ", None),
    ("AN ACT CONCERNING; AND FOR OTHER PURPOSES.", None),
    ("**“An act to fund\n  county clinics; and for other purposes.”**", "Fund county clinics"),
    ("```text\n> #1: Fund _county_ clinics\n```", "#1: Fund county clinics"),
    ("- Fund [clinics](https://example.test) in the city's parks.", "Fund clinics in the city's parks."),
    ("x" * 140, "x" * 140),
    ("x" * 141, None),
    ("x" * 140 + " more", "x" * 140),
    ("Fund " + "services " * 18, "Fund " + " ".join(["services"] * 15)),
])
def test_clean_plain_caption(raw, expected):
    assert bill_summary.clean_plain_caption(raw) == expected


@pytest.mark.parametrize(("caption", "unsupported"), [
    ("Raises the fee to $999.", []),
    ("Transfers the fees to county clinics.", [2]),
])
async def test_unsupported_caption_clears_previous_caption(
    db, seeded_sessions, keys, clean_ledger, monkeypatch, caption, unsupported
):
    seed = await _seed_bill(seeded_sessions, code=f"C{uuid.uuid4().hex[:6]}")
    bill = await db.get(Bill, seed["bill"])
    bill.plain_caption = "Earlier caption."
    await db.commit()
    fake = _fake_chat({
        "sentences": [{"text": "The resident fishing license costs $25.", "cites": ["s1"]}],
        "plain_caption": caption,
    }, unsupported=unsupported)
    monkeypatch.setattr(bill_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))
    out = await bill_summary.generate_one(
        db, None, None, bill.id, seed["versions"][0], bill_summary.text_sha(BILL_TEXT)
    )
    assert out.status == "ok"
    assert len(fake.calls) == 2
    await db.refresh(bill)
    assert bill.plain_caption is None


@pytest.mark.asyncio
async def test_bill_summary_generates_and_serves_with_version_label(db, seeded_sessions, keys, clean_ledger, monkeypatch, endpoint_client):
    s = await _seed_bill(seeded_sessions, code=f"Y{uuid.uuid4().hex[:6]}")
    def assert_api_caption(expected):
        page = endpoint_client.get("/api/bills", params={"session_code": s["session_code"]})
        detail = endpoint_client.get(f"/api/bills/{s['bill']}")
        assert page.status_code == detail.status_code == 200
        assert [b["plain_caption"] for b in page.json()["bills"]] == [expected]
        assert detail.json()["plain_caption"] == expected
        assert detail.json()["title"] == "To raise the fishing license fee"

    assert_api_caption(None)
    caption = "Raises the resident fishing license fee to $25."
    fake = _fake_chat(
        {
            "plain_caption": f"**{caption}**",
            "subjects": ["Environment & Natural Resources", "taxation", "unknown", "environment"],
            "sentences": [
                {"text": "It raises the resident fishing license fee to $25.", "cites": ["s1"]},
                {"text": "It takes effect July 1, 2027.", "cites": ["s2"]},
                {"text": "It will surely pass.", "cites": ["s1"]},
            ]
        },
        unsupported=[3],
    )
    monkeypatch.setattr(bill_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))

    work = await bill_summary.work_list(db, 100000)
    mine = [w for w in work if w[0] == s["bill"]]
    assert mine and mine[0][1] == s["versions"][0]  # newest version WITH text

    out = await bill_summary.generate_one(db, None, None, *mine[0])
    assert out.status == "ok"
    assert [x["text"] for x in out.sentences] == [
        "It raises the resident fishing license fee to $25.",
        "It takes effect July 1, 2027.",
    ]
    assert len(fake.calls) == 2  # generate + verify
    assert "plain_caption" in fake.calls[0] and "140" in fake.calls[0]
    assert out.plain_caption == caption
    assert_api_caption(caption)
    assert (await db.get(Bill, s["bill"])).subjects == ["taxation", "environment"]
    assert all(slug in fake.calls[0] for slug in bill_summary.SUBJECT_CATALOG)

    payload = await bill_summary.summary_for_bill(db, await db.get(Bill, s["bill"]))
    assert payload is not None
    assert payload["label"] == "AI summary"
    # The Engrossed text is newer but has no summary: the Draft one shows, labelled.
    assert payload["describes_current_version"] is False
    assert payload["version"]["version_label"] == "Draft"
    assert payload["current_version"]["version_label"] == "Engrossed"
    assert "newer version" in payload["version_note"]
    assert {c["id"] for c in payload["citations"]} == {"s1", "s2"}

    # The same text is not paid for twice.
    again = await bill_summary.work_list(db, 100000)
    assert all(w[0] != s["bill"] for w in again)
    spent = await budget.spent_this_week(db, budget.BILL_SUMMARIES)
    assert spent == pytest.approx(0.002)


@pytest.mark.parametrize("supplied", [{}, {"subjects": ["unknown"]}])
async def test_summary_fallback_and_backfill(db, seeded_sessions, keys, clean_ledger, monkeypatch, supplied):
    text = BILL_TEXT.replace("SECTION 2.", "The fee supports public schools.\nSECTION 2.")
    s = await _seed_bill(seeded_sessions, code=f"T{uuid.uuid4().hex[:6]}", bill_text=text)
    bill = await db.get(Bill, s["bill"])
    committee = Committee(session_id=s["session"], name="Joint Budget")
    db.add(committee)
    await db.flush()
    bill.title, bill.subtitle = "Quorum Court", "Tenant rights"
    bill.current_committee_id = committee.id
    await db.commit()
    fake = _fake_chat({**supplied, "sentences": [{"text": "The fee supports public schools.", "cites": ["s1"]}]})
    monkeypatch.setattr(bill_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))
    out = await bill_summary.generate_one(
        db, None, None, bill.id, s["versions"][0], bill_summary.text_sha(text)
    )
    expected = ["appropriations", "counties", "k-12-education", "real-estate"]
    assert out.status == "ok"
    await db.refresh(bill)
    assert bill.subjects == expected
    assert bill.plain_caption is None
    # Contain the CLI's batch commits, including changes to other test fixtures.
    async with db.bind.connect() as connection:
        tx = await connection.begin()
        async with AsyncSession(connection, join_transaction_mode="create_savepoint") as batch_db:
            old_bill = await batch_db.get(Bill, s["bill"])
            old_bill.subjects = []
            await batch_db.commit()
            assert await backfill(batch_db) >= 1
            await batch_db.refresh(old_bill)
            assert old_bill.subjects == expected
            old_bill.subjects = ["agriculture"]
            await batch_db.commit()
            assert await backfill(batch_db) == 0
            await batch_db.refresh(old_bill)
            assert old_bill.subjects == ["agriculture"]
        await tx.rollback()
    assert len(fake.calls) == 2


@pytest.mark.asyncio
async def test_bill_summary_uncited_output_shows_nothing(db, seeded_sessions, keys, clean_ledger, monkeypatch):
    s = await _seed_bill(seeded_sessions, code=f"X{uuid.uuid4().hex[:6]}")
    monkeypatch.setattr(bill_summary, "chat", _fake_chat({"sentences": [{"text": "Uncited.", "cites": []}]}))
    monkeypatch.setattr(budget, "in_session", _const(False))
    work = [w for w in await bill_summary.work_list(db, 100000) if w[0] == s["bill"]]
    out = await bill_summary.generate_one(db, None, None, *work[0])
    assert out.status == "none"
    assert await bill_summary.summary_for_bill(db, await db.get(Bill, s["bill"])) is None


@pytest.mark.asyncio
async def test_bill_summary_stops_cleanly_at_budget(db, seeded_sessions, keys, clean_ledger, monkeypatch):
    s = await _seed_bill(seeded_sessions, code=f"W{uuid.uuid4().hex[:6]}")
    fake = _fake_chat({"sentences": []})
    monkeypatch.setattr(bill_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))
    monkeypatch.setattr(budget, "weekly_limit", lambda feature, meeting: 0.0)
    work = [w for w in await bill_summary.work_list(db, 100000) if w[0] == s["bill"]]
    with pytest.raises(bill_summary.BudgetSpentError):
        await bill_summary.generate_one(db, None, None, *work[0])
    assert fake.calls == []  # no paid call was made
    st = await budget.status(db)
    assert st["features"]["bill_summaries"]["reached"] is True
    # Nothing was stored, so the bill stays on the work list for next week.
    assert any(w[0] == s["bill"] for w in await bill_summary.work_list(db, 100000))


@pytest.mark.asyncio
async def test_bill_summary_route_null_when_none(endpoint_client, seeded_sessions):
    s = await _seed_bill(seeded_sessions, code=f"V{uuid.uuid4().hex[:6]}")
    r = endpoint_client.get(f"/api/bills/{s['bill']}/summary")
    assert r.status_code == 200
    body = r.json()
    assert body["summary"] is None
    assert body["bill_id"] == s["measure"]


def test_ai_status_route(endpoint_client):
    r = endpoint_client.get("/api/ai/status")
    assert r.status_code == 200
    body = r.json()
    assert set(body["features"]) == {"bill_summaries", "search_summary"}
    assert "cost" not in json.dumps(body)


# ── search summary ──────────────────────────────────────────────────────────

HITS = [
    {"type": "bill", "id": "bill:1", "title": "HB1001: To raise the fishing license fee", "snippet": None,
     "date": "2027-01-12", "cite": {"bill_id": "HB1001", "session_code": "2027R"}},
    {"type": "transcript", "id": "transcript:9:4", "title": "House Agriculture", "snippet": "the fee goes to $25 for residents",
     "date": "2027-02-01", "cite": {"hearing_id": 9, "start_ms": 1000}},
]


@pytest.mark.asyncio
async def test_search_summary_cites_results_and_caches(db, keys, clean_ledger, monkeypatch):
    fake = _fake_chat({"sentences": [
        {"text": "HB1001 would raise the fishing license fee.", "cites": ["r1"]},
        {"text": "In committee the fee was described as going to $25 for residents.", "cites": ["r2"]},
        {"text": "It raises the fee to $40.", "cites": ["r2"]},
    ]})
    monkeypatch.setattr(search_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))
    searches = []

    async def run_search():
        searches.append(1)
        return HITS

    key = search_summary.cache_key("fishing fee", None, None, None, None, None)
    payload, reason = await search_summary.summary_for_search(db, key=key, q="fishing fee", run_search=run_search)
    assert reason is None and payload is not None
    assert len(payload["sentences"]) == 2
    assert [c["hit_id"] for c in payload["citations"]] == ["bill:1", "transcript:9:4"]

    again, reason = await search_summary.summary_for_search(
        db, key=search_summary.cache_key("  Fishing   FEE ", None, None, None, None, None), q="fishing fee", run_search=run_search
    )
    assert reason == "cached" and again == payload
    assert len(fake.calls) == 1 and len(searches) == 1


@pytest.mark.asyncio
async def test_search_summary_thin_and_budget(db, keys, clean_ledger, monkeypatch):
    fake = _fake_chat({"sentences": []})
    monkeypatch.setattr(search_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))

    async def one_hit():
        return HITS[:1]

    payload, reason = await search_summary.summary_for_search(db, key="k-thin", q="x", run_search=one_hit)
    assert payload is None and reason == "thin"

    monkeypatch.setattr(budget, "weekly_limit", lambda feature, meeting: 0.0)

    async def two_hits():
        return HITS

    payload, reason = await search_summary.summary_for_search(db, key="k-budget", q="y", run_search=two_hits)
    assert payload is None and reason == "budget"
    assert fake.calls == []


@pytest.mark.asyncio
async def test_search_summary_holds_no_connection_while_it_waits(
    db, keys, clean_ledger, monkeypatch
):
    pool = db.bind.sync_engine.pool
    seen: list[int] = []
    inner = _fake_chat(
        {"sentences": [{"text": "HB1001 would raise the fishing license fee.", "cites": ["r1"]}]}
    )

    async def fake(client, **kw):
        seen.append(pool.checkedout())
        return await inner(client, **kw)

    monkeypatch.setattr(search_summary, "chat", fake)
    monkeypatch.setattr(budget, "in_session", _const(False))

    async def run_search():
        return HITS

    # A twin request holds the per-key lock; the waiting request must not keep
    # a pooled connection checked out while it waits.
    key = "k-pool"
    held = asyncio.Lock()
    await held.acquire()
    search_summary._inflight[key] = held
    follower = asyncio.create_task(
        search_summary.summary_for_search(db, key=key, q="fishing fee", run_search=run_search)
    )
    try:
        for _ in range(50):
            await asyncio.sleep(0.01)
            if held._waiters:
                break
        assert held._waiters, "follower never reached the lock"
        assert pool.checkedout() == 0
    finally:
        held.release()
    payload, reason = await follower
    assert reason is None and payload is not None
    # Nor across the model call.
    assert seen == [0]


def _const(value):
    async def f(db):
        return value

    return f


def test_search_summary_route_is_null_without_its_key(endpoint_client, monkeypatch):
    monkeypatch.delenv("OPENROUTER_SEARCH_SUMMARY_API_KEY", raising=False)
    get_settings.cache_clear()
    r = endpoint_client.get("/api/search/global/summary", params={"q": "fishing license"})
    get_settings.cache_clear()
    assert r.status_code == 200
    assert r.json() == {"query": "fishing license", "summary": None}


def test_parse_unsupported_tolerates_model_variants():
    p = bill_summary.parse_unsupported
    assert p('{"unsupported": []}') == set()
    assert p('{"unsupported": [3]}\n\nSentence 3 overstates the threshold.') == {3}
    assert p('{"unsupported": [{"sentence": 2, "reason": "adds a date"}]}') == {2}
    assert p('{"unsupported": ["1", 4]}') == {1, 4}
    assert p('Sentence 2 is wrong. "unsupported": [2, 5') is None
    assert p('Here: "unsupported": [2, 5] done') == {2, 5}
    assert p("All fine.") is None
    assert p('{"ok": true}') is None
