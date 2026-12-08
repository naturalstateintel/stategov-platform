"""Semantic search (bills) — indexer sync + pgvector query endpoint.

Covers:
  1. Token gates on /api/internal/embeddings* (503 unconfigured, 403 wrong).
  2. Pending: title items (case-normalized content), version-text chunking
     with whole-doc atomicity, disappearance after push, doc replacement
     pruning stale chunks.
  3. Push validation (non-finite vectors, wrong kind) + upsert idempotency.
  4. GET /api/search/semantic — cosine ranking, per-bill dedup,
     jurisdiction scoping, 503 degrade when the embedder is unavailable.

The suite DB persists across test files, so every assertion filters to this
file's own bill UUIDs and each test uses a unique embed model name — the
model column scopes pending/query exactly like prod.
"""

import random
import types
import uuid
from collections.abc import Iterator

import asyncpg
import pytest
from sqlalchemy import text

from legtrack_platform.api import embeddings_sync, semantic_search
from legtrack_platform.semsearch import spec
from legtrack_platform.semsearch.client import EmbedUnavailableError
from tests.conftest import TEST_DB_DSN, purge_embedding_model

IDX_TOKEN = "idx-test-token"
DIMS = spec.EMBED_DIMS


def _settings(model: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        embed_model=model,
        embed_indexer_token=IDX_TOKEN,
        embed_endpoint_url="http://embed.test",
        embed_endpoint_token="tok",
        embed_query_timeout_s=1.0,
        embed_requeue_before=None,
    )


@pytest.fixture
def model(monkeypatch) -> Iterator[str]:
    """Unique per-test model name + patched settings in both modules."""
    m = f"test-model-{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(embeddings_sync, "get_settings", lambda: _settings(m))
    monkeypatch.setattr(semantic_search, "get_settings", lambda: _settings(m))
    monkeypatch.setattr(embeddings_sync, "CHANGE_SWEEP_S", 0.0)
    monkeypatch.setattr(embeddings_sync, "_last_sweep", {})
    yield m
    purge_embedding_model(m)


HEADERS = {"x-stateleg-indexer-token": IDX_TOKEN}


def vec(hot: int, value: float = 1.0) -> list[float]:
    v = [0.0] * DIMS
    v[hot] = value
    return v


# ── Seed helpers (asyncpg, loop-safe) ──────────────────────────────────────


async def _seed_session(conn, code="2025R", jurisdiction="AR") -> uuid.UUID:
    row = await conn.fetchrow(
        "SELECT id FROM sessions WHERE code=$1 AND jurisdiction=$2", code, jurisdiction
    )
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, $2, $3, 'regular', $4, $5)",
        sid,
        code,
        int(code[:4]),
        f"{code} Session",
        jurisdiction,
    )
    return sid


async def _seed_bill(conn, title: str, jurisdiction="AR") -> tuple[uuid.UUID, str]:
    """Returns (bill uuid, measure id). Measure numbers are randomized so the
    persistent test DB tolerates repeated suite runs (wide range: one test seeds
    72 bills)."""
    sid = await _seed_session(conn, jurisdiction=jurisdiction)
    bid = uuid.uuid4()
    number = 100_000 + uuid.uuid4().int % 2_000_000_000
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
        " title, disposition, last_action_date) "
        "VALUES ($1, $2, $3, 'H', 'B', $4, $5, 'pending', now())",
        bid,
        sid,
        f"HB{number}",
        number,
        title,
    )
    return bid, f"HB{number}"


def _rand_doc_id() -> int:
    return 1_000_000 + uuid.uuid4().int % 1_000_000_000


async def _seed_version_text(conn, bill_uuid, doc_id: int, body: str) -> None:
    vid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date) "
        "VALUES ($1, $2, $3, 'Introduced', now())",
        vid,
        bill_uuid,
        doc_id,
    )
    await conn.execute(
        "INSERT INTO bill_version_texts (id, bill_version_id, text_content, "
        " char_count, extract_status) VALUES ($1, $2, $3, $4, 'ok')",
        uuid.uuid4(),
        vid,
        body,
        len(body),
    )


async def _seed_embedding(
    conn,
    bill_uuid,
    model: str,
    embedding: list[float],
    source="title",
    chunk_idx=0,
    doc_id=None,
    content="seeded",
) -> None:
    await conn.execute(
        "INSERT INTO bill_embeddings (bill_id, source, doc_id, chunk_idx, "
        " chunk_total, content, content_sha256, model, embedding) "
        "VALUES ($1, $2, $3, $4, 1, $5, 'sha', $6, CAST($7 AS vector))",
        bill_uuid,
        source,
        doc_id,
        chunk_idx,
        content,
        model,
        spec.to_vector_literal(embedding),
    )


def _pending(client, limit=512):
    return client.get(f"/api/internal/embeddings/pending?limit={limit}", headers=HEADERS)


def _push(client, model, items):
    return client.post(
        "/api/internal/embeddings",
        json={"model": model, "items": items},
        headers=HEADERS,
    )


# ── Auth ───────────────────────────────────────────────────────────────────


def test_unconfigured_token_503(endpoint_client, monkeypatch):
    monkeypatch.setattr(
        embeddings_sync,
        "get_settings",
        lambda: types.SimpleNamespace(embed_indexer_token=""),
    )
    r = _pending(endpoint_client)
    assert r.status_code == 503


def test_wrong_token_403(endpoint_client, model):
    r = endpoint_client.get(
        "/api/internal/embeddings/pending",
        headers={"x-stateleg-indexer-token": "wrong"},
    )
    assert r.status_code == 403


# ── Pending + push: titles ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_title_pending_push_roundtrip(endpoint_client, model):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, measure = await _seed_bill(conn, "TO PROTECT PUBLIC QYZLIK RESERVOIR SOURCES.")
    finally:
        await conn.close()

    r = _pending(endpoint_client)
    assert r.status_code == 200
    body = r.json()
    assert body["model"] == model
    mine = [it for it in body["items"] if it["bill_id"] == str(bid)]
    assert len(mine) == 1
    item = mine[0]
    assert item["kind"] == "bill_title"
    # Case-normalized, measure-prefixed content (the proof lesson).
    assert item["content"] == f"{measure}: To protect public qyzlik reservoir sources."
    assert item["content_sha256"] == spec.content_sha(item["content"])

    r = _push(endpoint_client, model, [{**item, "embedding": vec(0)}])
    assert r.status_code == 200 and r.json()["written"] == 1

    # Embedded → no longer pending.
    again = [it for it in _pending(endpoint_client).json()["items"] if it["bill_id"] == str(bid)]
    assert again == []

    # Re-push is an idempotent upsert, not a duplicate row.
    r = _push(endpoint_client, model, [{**item, "embedding": vec(1)}])
    assert r.status_code == 200
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        n = await conn.fetchval(
            "SELECT count(*) FROM bill_embeddings WHERE bill_id=$1 AND model=$2",
            bid,
            model,
        )
    finally:
        await conn.close()
    assert n == 1


@pytest.mark.asyncio
async def test_title_change_reoffers(endpoint_client, model):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, _ = await _seed_bill(conn, "ORIGINAL TITLE.")
    finally:
        await conn.close()

    item = next(it for it in _pending(endpoint_client).json()["items"] if it["bill_id"] == str(bid))
    _push(endpoint_client, model, [{**item, "embedding": vec(0)}])

    # An ingester reconciliation bumps updated_at → the bill re-offers.
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await conn.execute(
            "UPDATE bills SET title='AMENDED TITLE.', "
            "updated_at=now() + interval '1 second' WHERE id=$1",
            bid,
        )
    finally:
        await conn.close()
    reoffered = [
        it for it in _pending(endpoint_client).json()["items"] if it["bill_id"] == str(bid)
    ]
    assert len(reoffered) == 1
    assert "Amended title." in reoffered[0]["content"]


# ── Pending + push: version text ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_version_text_chunks_and_replacement(endpoint_client, model):
    body_v1 = ("Section 1. Qyzlik utilities shall file annual reports. " * 200).strip()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        bid, _ = await _seed_bill(conn, "A QYZLIK BILL WITH TEXT.")
        doc1, doc2 = _rand_doc_id(), _rand_doc_id()
        await _seed_version_text(conn, bid, doc_id=doc1, body=body_v1)
    finally:
        await conn.close()

    items = [it for it in _pending(endpoint_client).json()["items"] if it["bill_id"] == str(bid)]
    text_items = [it for it in items if it["kind"] == "bill_text"]
    expected_chunks = spec.chunk_bill_text(body_v1)
    assert len(text_items) == len(expected_chunks) >= 2
    assert {it["chunk_idx"] for it in text_items} == set(range(len(expected_chunks)))
    assert all(it["chunk_total"] == len(expected_chunks) for it in text_items)
    assert all(it["doc_id"] == doc1 for it in text_items)

    # Push the whole doc (+ the title row so the bill fully drains).
    push_items = [{**it, "embedding": vec(i % DIMS)} for i, it in enumerate(items)]
    r = _push(endpoint_client, model, push_items)
    assert r.status_code == 200 and r.json()["written"] == len(items)
    assert [
        it for it in _pending(endpoint_client).json()["items"] if it["bill_id"] == str(bid)
    ] == []

    # A NEWER version lands → its doc re-offers, push prunes the stale chunks.
    body_v2 = ("Section 1. Completely rewritten. Qyzlik fees are capped. " * 8).strip()
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        await _seed_version_text(conn, bid, doc_id=doc2, body=body_v2)
        await conn.execute(
            "UPDATE bill_versions SET filed_date=now() + interval '1 day' WHERE doc_id=$1",
            doc2,
        )
    finally:
        await conn.close()
    offered = [
        it
        for it in _pending(endpoint_client).json()["items"]
        if it["bill_id"] == str(bid) and it["kind"] == "bill_text"
    ]
    assert offered and all(it["doc_id"] == doc2 for it in offered)
    _push(
        endpoint_client,
        model,
        [{**it, "embedding": vec(2)} for it in offered],
    )
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        docs = await conn.fetch(
            "SELECT DISTINCT doc_id FROM bill_embeddings "
            "WHERE bill_id=$1 AND model=$2 AND source='version_text'",
            bid,
            model,
        )
    finally:
        await conn.close()
    assert [r["doc_id"] for r in docs] == [doc2]


# ── Push validation ────────────────────────────────────────────────────────


def test_push_rejects_nonfinite(endpoint_client, model):
    # httpx's json= encoder refuses NaN, so post the raw body (json.loads on
    # the server side accepts the NaN token — exactly the hole the endpoint's
    # isfinite guard closes).
    import json as _json

    bad = vec(0)
    bad[5] = float("nan")
    body = _json.dumps(
        {
            "model": model,
            "items": [
                {
                    "kind": "bill_title",
                    "bill_id": str(uuid.uuid4()),
                    "content": "x",
                    "content_sha256": "s",
                    "embedding": bad,
                }
            ],
        },
        allow_nan=True,
    )
    r = endpoint_client.post(
        "/api/internal/embeddings",
        content=body,
        headers={**HEADERS, "content-type": "application/json"},
    )
    assert r.status_code == 422


def test_push_rejects_wrong_dims(endpoint_client, model):
    r = _push(
        endpoint_client,
        model,
        [
            {
                "kind": "bill_title",
                "bill_id": str(uuid.uuid4()),
                "content": "x",
                "content_sha256": "s",
                "embedding": [0.1] * 3,
            }
        ],
    )
    assert r.status_code == 422


def test_push_rejects_unknown_kind(endpoint_client, model):
    r = _push(
        endpoint_client,
        model,
        [
            {
                "kind": "mystery",
                "bill_id": str(uuid.uuid4()),
                "content": "x",
                "content_sha256": "s",
                "embedding": vec(0),
            }
        ],
    )
    assert r.status_code == 422


# ── Query endpoint ─────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_semantic_query_ranks_and_scopes(endpoint_client, model, monkeypatch):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        water, water_measure = await _seed_bill(conn, "PUBLIC QYZLIK SYSTEMS.")
        other, _ = await _seed_bill(conn, "MOTOR VEHICLE QYZLIK FEES.")
        ms, _ = await _seed_bill(conn, "MS QYZLIK BILL.", jurisdiction="MS")
        await _seed_embedding(conn, water, model, vec(0))
        await _seed_embedding(conn, other, model, vec(1))
        await _seed_embedding(conn, ms, model, vec(0))
        # A second, weaker match for the water bill — dedup keeps the best.
        # Off-axis on purpose: vec(0, 0.4) points the same way as vec(0), so
        # its cosine distance ties the title at 0 and index order picks the
        # winner. This one sits at cosine ~0.93.
        weaker = vec(0)
        weaker[2] = 0.4
        await _seed_embedding(
            conn,
            water,
            model,
            weaker,
            source="version_text",
            doc_id=_rand_doc_id(),
            chunk_idx=0,
            content="the qyzlik chunk text",
        )
    finally:
        await conn.close()

    async def fake_embed(q: str) -> list[float]:
        return vec(0)

    monkeypatch.setattr(semantic_search, "embed_query", fake_embed)

    r = endpoint_client.get("/api/search/semantic?q=water%20issues&limit=10")
    assert r.status_code == 200
    out = r.json()
    assert out["model"] == model
    ids = [h["id"] for h in out["hits"]]
    # Default jurisdiction AR: the MS bill must NOT appear.
    assert str(ms) not in ids
    # One hit per bill (dedup), best first, scores descending.
    assert ids.count(str(water)) == 1
    top = out["hits"][0]
    assert top["id"] == str(water)
    assert top["bill_id"] == water_measure
    assert top["session_code"] == "2025R"
    assert top["matched_on"] == "title"
    scores = [h["score"] for h in out["hits"]]
    assert scores == sorted(scores, reverse=True)
    assert top["score"] == pytest.approx(1.0, abs=1e-6)

    # ALL spans states — now the MS bill shows.
    r = endpoint_client.get("/api/search/semantic?q=water&jurisdiction=ALL&limit=10")
    assert str(ms) in [h["id"] for h in r.json()["hits"]]


@pytest.mark.asyncio
async def test_filtered_query_returns_full_page(endpoint_client, model, monkeypatch):
    """Regression (2026-10-20): "school vouchers" in AR returned 1 hit because
    the HNSW index handed back only ef_search=40 candidates, mostly MS, before
    the jurisdiction filter ran. 60 MS rows sit close to the query and 12 AR
    rows further off; the AR page must still be full. Vectors are dense and
    distinct (HNSW folds identical vectors into one graph element, and one-hot
    vectors make a degenerate graph). The planner is pushed onto the HNSW index
    (tiny tables would otherwise seq-scan, which is exact and hides the bug),
    and a control run without the widened scan proves the setup starves."""
    rng = random.Random(20261020)

    def around(center: list[float], noise: float) -> list[float]:
        return [c + rng.gauss(0, noise) for c in center]

    query = [rng.gauss(0, 1) for _ in range(DIMS)]
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        for i in range(80):
            ms, _ = await _seed_bill(conn, f"MS QYZLIK NEIGHBOR {i}.", jurisdiction="MS")
            await _seed_embedding(conn, ms, model, around(query, 0.05))
        for i in range(12):
            ar, _ = await _seed_bill(conn, f"AR QYZLIK MATCH {i}.")
            await _seed_embedding(conn, ar, model, around(query, 0.8))
    finally:
        await conn.close()

    async def fake_embed(q: str) -> list[float]:
        return query

    monkeypatch.setattr(semantic_search, "embed_query", fake_embed)
    real_widen = semantic_search.widen_vector_scan

    async def force_index(db):
        await db.execute(text("SET LOCAL enable_seqscan = off"))
        await db.execute(text("SET LOCAL enable_sort = off"))
        await db.execute(text("SET LOCAL hnsw.ef_search = 40"))
        await db.execute(text("SET LOCAL hnsw.iterative_scan = off"))

    async def force_index_widened(db):
        await force_index(db)
        await real_widen(db)

    monkeypatch.setattr(semantic_search, "widen_vector_scan", force_index)
    starved = endpoint_client.get("/api/search/semantic?q=qyzlik&limit=10").json()
    assert len(starved["hits"]) < 10  # the bug, reproduced

    monkeypatch.setattr(semantic_search, "widen_vector_scan", force_index_widened)
    full = endpoint_client.get("/api/search/semantic?q=qyzlik&limit=10").json()
    assert len(full["hits"]) == 10


def test_semantic_query_degrades_503(endpoint_client, model, monkeypatch):
    async def broken(q: str) -> list[float]:
        raise EmbedUnavailableError("samson unreachable")

    monkeypatch.setattr(semantic_search, "embed_query", broken)
    r = endpoint_client.get("/api/search/semantic?q=water")
    assert r.status_code == 503


# ── Spec (pure) ────────────────────────────────────────────────────────────


def test_smart_case_only_touches_all_caps():
    assert spec.smart_case("TO REGULATE WATER.") == "To regulate water."
    assert spec.smart_case("Already Cased Title") == "Already Cased Title"


def test_bill_title_content_includes_distinct_subtitle():
    c = spec.bill_title_content("HB1", "A TITLE.", "A DIFFERENT SUBTITLE.")
    assert c == "HB1: A title.\nA different subtitle."
    same = spec.bill_title_content("HB1", "A TITLE.", "A TITLE.")
    assert same == "HB1: A title."


def test_bill_card_adds_sponsor_and_summary():
    c = spec.bill_title_content(
        "SB4",
        "AN ACT CONCERNING HIGHER EDUCATION.",
        None,
        "Dan Sullivan",
        ["It bars gifts from foreign adversaries.", " ", "Colleges must report."],
    )
    assert c == (
        "SB4: An act concerning higher education.\nSponsor: Dan Sullivan\n"
        "It bars gifts from foreign adversaries. Colleges must report."
    )
    long = spec.bill_title_content("SB4", "T", None, None, ["x" * 5000])
    assert len(long) <= len("SB4: T\n") + spec.CARD_SUMMARY_CHARS


def test_summary_texts_ignores_malformed_rows():
    from legtrack_platform.api.embeddings_sync import summary_texts

    assert summary_texts(None) == []
    assert summary_texts([{"text": "A.", "cites": ["s1"]}, {"cites": []}, "junk"]) == ["A."]


def test_chunk_bill_text_is_section_aligned_and_verbatim():
    text = (
        "AN ACT TO DO THINGS.\n\nBE IT ENACTED BY THE GENERAL ASSEMBLY:\n\n"
        "SECTION 1. A short provision.\n\n"
        "SECTION 2. " + "A long provision sentence here. " * 120 + "\n\n"
        "SECTION 3. Another short one.\n\nSECTION 4. And a last one."
    )
    chunks = spec.chunk_bill_text(text)
    stripped = text.strip()
    assert all(c in stripped for c in chunks)  # verbatim slices
    assert all(len(c) <= spec.BILL_CHUNK_CHARS for c in chunks)
    # The preamble packs with SECTION 1; SECTION 2 is windowed on its own;
    # SECTIONS 3 and 4 pack together.
    assert chunks[0].startswith("AN ACT") and "SECTION 1." in chunks[0]
    assert "SECTION 2." not in chunks[0]
    assert chunks[1].startswith("SECTION 2.")
    assert chunks[-1].startswith("SECTION 3.") and chunks[-1].endswith("a last one.")
    assert chunks == spec.chunk_bill_text(text)
    assert spec.chunk_bill_text("  ") == []
    assert len(spec.chunk_bill_text("SECTION 1. x " * 100000)) == spec.MAX_CHUNKS_PER_DOC


def test_chunk_text_overlap_and_caps():
    text = "All work and no play makes a dull bill. " * 600  # ~24k chars
    chunks = spec.chunk_text(text)
    assert len(chunks) >= 3
    assert all(len(c) <= spec.CHUNK_CHARS for c in chunks)
    assert chunks == spec.chunk_text(text)  # deterministic
    assert spec.chunk_text("short") == ["short"]
    assert spec.chunk_text("   ") == []


def test_to_vector_literal_shape():
    lit = spec.to_vector_literal([0.5, -1.25, 3.0])
    assert lit == "[0.5,-1.25,3]"


@pytest.mark.asyncio
async def test_widen_vector_scan_sets_ssd_random_page_cost():
    seen: list[str] = []

    class _FakeSession:
        async def execute(self, stmt):
            seen.append(str(stmt))

    await semantic_search.widen_vector_scan(_FakeSession())
    assert "SET LOCAL random_page_cost = 1.1" in seen
    assert "SET LOCAL hnsw.ef_search = 200" in seen
    assert "SET LOCAL hnsw.iterative_scan = strict_order" in seen
