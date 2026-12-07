"""Global search — agenda indexing + GET /api/search/global.

Covers:
  1. Pure helpers: measure parsing, query terms, RRF fusion, clip-span
     dedupe, verbatim snippet recovery, length-preserving agenda content.
  2. Agenda pending/push: meeting agendas, meeting documents and Docket items
     are offered with ref_id + source_sha256, disappear once pushed, come back
     when the source text changes, and a shrinking doc prunes stale chunks.
  3. Push validation for agenda kinds.
  4. The endpoint: exact-measure pinning, keyword + semantic fusion, verbatim
     agenda snippets, degrade to keyword when the embedder fails (never 503),
     media-api unavailable / stubbed, LOCAL scoping, unknown types 422.

Same isolation trick as test_semantic_search: each test uses a unique embed
model name, and seeded meetings sit in 2099 so they sort first in pending.
"""

import asyncio
import types
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import asyncpg
import pytest

from legtrack_platform.api import embeddings_sync, global_search
from legtrack_platform.semsearch import spec
from legtrack_platform.semsearch.client import EmbedUnavailableError
from tests.conftest import TEST_DB_DSN, purge_embedding_model

IDX_TOKEN = "idx-test-token"
HEADERS = {"x-stateleg-indexer-token": IDX_TOKEN}
DIMS = spec.EMBED_DIMS
FAR_FUTURE = datetime(2099, 3, 4, 15, 0, tzinfo=UTC)

# Rows seeded by the current test, deleted on teardown. Every seeded meeting
# shares FAR_FUTURE, so leftovers from earlier runs tie on sort_at in pending
# and can push a test's own document out of the pull by UUID order alone.
_SEEDED: dict[str, list[uuid.UUID]] = {"meetings": [], "committees": [], "jurisdictions": []}


@pytest.fixture(autouse=True)
def _drop_seeded_rows() -> Iterator[None]:
    yield

    async def drop() -> None:
        conn = await asyncpg.connect(TEST_DB_DSN)
        try:
            await conn.execute(
                "DELETE FROM scheduled_meetings WHERE id = ANY($1::uuid[])", _SEEDED["meetings"]
            )
            await conn.execute(
                "DELETE FROM committees WHERE id = ANY($1::uuid[])", _SEEDED["committees"]
            )
            await conn.execute(
                "DELETE FROM local_jurisdictions WHERE id = ANY($1::uuid[])",
                _SEEDED["jurisdictions"],
            )
        finally:
            await conn.close()

    try:
        asyncio.run(drop())
    finally:
        for ids in _SEEDED.values():
            ids.clear()


def _settings(model: str) -> types.SimpleNamespace:
    return types.SimpleNamespace(
        embed_model=model,
        embed_indexer_token=IDX_TOKEN,
        embed_endpoint_url="http://embed.test",
        embed_endpoint_token="tok",
        embed_query_timeout_s=1.0,
        global_search_budget_s=5.0,
        embed_requeue_before=None,
        media_api_url="",
        media_api_internal_token="",
    )


@pytest.fixture
def model(monkeypatch) -> Iterator[str]:
    m = f"test-model-{uuid.uuid4().hex[:10]}"
    monkeypatch.setattr(embeddings_sync, "get_settings", lambda: _settings(m))
    monkeypatch.setattr(global_search, "get_settings", lambda: _settings(m))
    monkeypatch.setattr(embeddings_sync, "CHANGE_SWEEP_S", 0.0)
    monkeypatch.setattr(embeddings_sync, "_last_sweep", {})
    yield m
    purge_embedding_model(m)


def vec(hot: int, value: float = 1.0) -> list[float]:
    v = [0.0] * DIMS
    v[hot] = value
    return v


def _embed_as(monkeypatch, v: list[float]) -> None:
    async def fake(q: str) -> list[float]:
        return v

    monkeypatch.setattr(global_search, "embed_query", fake)


def _embed_broken(monkeypatch) -> None:
    async def broken(q: str) -> list[float]:
        raise EmbedUnavailableError("connect refused")

    monkeypatch.setattr(global_search, "embed_query", broken)


def _token() -> str:
    """A nonsense word unique to this test run (keyword isolation)."""
    return "zq" + uuid.uuid4().hex[:8]


# ── Seed helpers ───────────────────────────────────────────────────────────


async def _session(conn, code="2025R") -> uuid.UUID:
    row = await conn.fetchrow("SELECT id FROM sessions WHERE code=$1 AND jurisdiction='AR'", code)
    if row:
        return row["id"]
    sid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
        "VALUES ($1, $2, $3, 'regular', $4, 'AR')",
        sid,
        code,
        int(code[:4]),
        f"{code} Session",
    )
    return sid


async def _bill(conn, title: str, prefix="HB") -> tuple[uuid.UUID, str]:
    sid = await _session(conn)
    bid = uuid.uuid4()
    number = 100_000 + uuid.uuid4().int % 800_000
    await conn.execute(
        "INSERT INTO bills (id, session_id, bill_id, chamber, bill_type, bill_number, "
        " title, disposition, last_action_date) "
        "VALUES ($1, $2, $3, 'H', 'B', $4, $5, 'pending', now())",
        bid,
        sid,
        f"{prefix}{number}",
        number,
        title,
    )
    return bid, f"{prefix}{number}"


async def _bill_embedding(conn, bill_uuid, model: str, embedding) -> None:
    await conn.execute(
        "INSERT INTO bill_embeddings (bill_id, source, doc_id, chunk_idx, "
        " chunk_total, content, content_sha256, model, embedding) "
        "VALUES ($1, 'title', NULL, 0, 1, 'seeded', 'sha', $2, CAST($3 AS vector))",
        bill_uuid,
        model,
        spec.to_vector_literal(embedding),
    )


async def _meeting(conn, agenda_text: str | None, committee: str) -> uuid.UUID:
    sid = await _session(conn)
    cid, mid = uuid.uuid4(), uuid.uuid4()
    _SEEDED["committees"].append(cid)
    _SEEDED["meetings"].append(mid)
    await conn.execute(
        "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
        cid,
        sid,
        committee,
    )
    await conn.execute(
        "INSERT INTO scheduled_meetings "
        "  (id, arkleg_meeting_id, committee_id, meeting_date, agenda_text, agenda_pdf_url) "
        "VALUES ($1,$2,$3,$4,$5,$6)",
        mid,
        f"GS-{mid.hex[:10]}",
        cid,
        FAR_FUTURE,
        agenda_text,
        f"https://arkleg.example/agenda/{mid.hex[:8]}.pdf",
    )
    return mid


async def _document(conn, meeting_id, label: str, body: str) -> uuid.UUID:
    did = uuid.uuid4()
    await conn.execute(
        "INSERT INTO meeting_documents (id, meeting_id, label, url, item_order, "
        " text_content, char_count, extract_status) "
        "VALUES ($1,$2,$3,$4,0,$5,$6,'ok')",
        did,
        meeting_id,
        label,
        f"https://arkleg.example/doc/{did.hex[:8]}.pdf",
        body,
        len(body),
    )
    return did


async def _local_item(conn, title: str, body: str) -> uuid.UUID:
    run = uuid.uuid4().hex[:8]
    jid, bid, mid, iid = (uuid.uuid4() for _ in range(4))
    _SEEDED["jurisdictions"].append(jid)
    await conn.execute(
        "INSERT INTO local_jurisdictions (id, slug, level, name) VALUES ($1, $2, 'city', $3)",
        jid,
        f"gs-city-{run}",
        f"Test City {run}",
    )
    await conn.execute(
        "INSERT INTO local_bodies (id, slug, jurisdiction_id, level, kind, name, "
        " short_name, coverage, typical_lags, participation) "
        "VALUES ($1, $2, $3, 'city', 'council', $4, 'Council', '{}', '{}', '[]')",
        bid,
        f"gs-council-{run}",
        jid,
        f"Test City Council {run}",
    )
    await conn.execute(
        "INSERT INTO local_meetings (id, body_id, external_key, title_as_posted, "
        " meeting_date, time_known) VALUES ($1, $2, $3, 'Regular Meeting', $4, false)",
        mid,
        bid,
        f"gs-{run}",
        FAR_FUTURE.date(),
    )
    await conn.execute(
        "INSERT INTO local_agenda_items (id, meeting_id, item_key, ordinal, kind, "
        " title_as_posted, text_as_posted, case_numbers, money) "
        "VALUES ($1, $2, 'item-1', 1, 'ordinance', $3, $4, '[]', '[]')",
        iid,
        mid,
        title,
        body,
    )
    return iid


async def _with_conn(fn):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await fn(conn)
    finally:
        await conn.close()


def _pending_for(client, ref_id) -> list[dict]:
    r = client.get("/api/internal/embeddings/pending?limit=512", headers=HEADERS)
    assert r.status_code == 200
    return [it for it in r.json()["items"] if it["ref_id"] == str(ref_id)]


def _push(client, model, items, hot=0) -> None:
    r = client.post(
        "/api/internal/embeddings",
        json={"model": model, "items": [{**it, "embedding": vec(hot)} for it in items]},
        headers=HEADERS,
    )
    assert r.status_code == 200, r.text


def _search(client, query: str, **params):
    return client.get("/api/search/global", params={"q": query, **params})


# ── 1. Pure helpers ────────────────────────────────────────────────────────


def test_measure_ids_normalizes_numbers():
    assert global_search.measure_ids("sb 1 and HB1001, hjr-0003, SB1 again") == [
        "SB1",
        "HB1001",
        "HJR3",
    ]
    assert global_search.measure_ids("school vouchers") == []
    # Not a measure: digits glued to a longer word.
    assert global_search.measure_ids("HB1001x") == []


def test_query_terms_dedupes_and_caps():
    assert global_search.query_terms("School vouchers, school") == ["school", "vouchers"]
    assert global_search.query_terms("a b") == []
    assert len(global_search.query_terms(" ".join(f"w{i}x" for i in range(20)))) == 8


def _hit(id_, snippet=None, type_="bill", **cite):
    return {"type": type_, "id": id_, "title": id_, "snippet": snippet, "date": None, "cite": cite}


def test_fuse_rrf_scores_and_matched():
    kw = [_hit("a"), _hit("b")]
    sem = [_hit("b", snippet="from semantic"), _hit("c")]
    out = global_search.fuse([("keyword", kw), ("semantic", sem)])
    by_id = {h["id"]: h for h in out}
    k = global_search.RRF_K
    assert by_id["b"]["score"] == pytest.approx(1 / (k + 2) + 1 / (k + 1))
    assert by_id["a"]["score"] == pytest.approx(1 / (k + 1))
    assert [h["id"] for h in out] == ["b", "a", "c"]
    assert by_id["b"]["matched"] == "both"
    assert by_id["a"]["matched"] == "keyword"
    assert by_id["c"]["matched"] == "semantic"
    # Semantic snippet grafted onto the snippet-less keyword hit.
    assert by_id["b"]["snippet"] == "from semantic"


def test_drop_transcripts_inside_clips():
    hits = [
        _hit("moment:1", type_="moment", hearing_id="h1", seg_start_idx=10, seg_end_idx=20),
        _hit("transcript:h1:15", type_="transcript", hearing_id="h1", segment_idx=15),
        _hit("transcript:h1:25", type_="transcript", hearing_id="h1", segment_idx=25),
        _hit("transcript:h2:15", type_="transcript", hearing_id="h2", segment_idx=15),
    ]
    kept = [h["id"] for h in global_search.drop_transcripts_inside_clips(hits)]
    assert kept == ["moment:1", "transcript:h1:25", "transcript:h2:15"]


def test_agenda_content_is_length_preserving():
    body = "  HOUSE EDUCATION\r\nSome prose here.\n\nAGENDA ITEM ONE  \n"
    out = spec.agenda_content(body)
    assert len(out) == len(body.strip())
    assert out.startswith("House education\r\nSome prose here.")


def test_verbatim_snippet_cuts_source_text():
    body = "CALL TO ORDER\nDISCUSSION OF THE QYZLIK WATER PLAN\nMembers spoke."
    chunk = spec.chunk_text(spec.agenda_content(body))[0]
    assert global_search.verbatim_snippet(body, chunk).startswith("CALL TO ORDER\nDISCUSSION")
    assert global_search.verbatim_snippet(body, "not in there") is None


# ── 2. Agenda pending/push ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_agenda_pending_push_and_reoffer(endpoint_client, model):
    caps = "PUBLIC HEALTH, WELFARE AND LABOR\n" + "Consideration of rules. " * 12
    mid = await _with_conn(lambda c: _meeting(c, caps, f"Public Health {_token()}"))

    items = _pending_for(endpoint_client, mid)
    assert len(items) == 1
    item = items[0]
    assert item["kind"] == "meeting_agenda" and item["bill_id"] is None
    assert item["chunk_total"] == 1
    # Case-normalized per line; the committee name and date lead the content.
    assert "Public health, welfare and labor" in item["content"]
    assert "March 4, 2099" in item["content"]
    assert item["content_sha256"] == spec.content_sha(item["content"])
    sha_before = item["source_sha256"]

    _push(endpoint_client, model, items)
    assert _pending_for(endpoint_client, mid) == []

    # Agenda text changes (BLR re-posts) → offered again under a new source sha.
    await _with_conn(
        lambda c: c.execute(
            "UPDATE scheduled_meetings SET agenda_text = agenda_text || ' Added item.' WHERE id=$1",
            mid,
        )
    )
    again = _pending_for(endpoint_client, mid)
    assert len(again) == 1 and again[0]["source_sha256"] != sha_before


@pytest.mark.asyncio
async def test_edit_waits_for_change_sweep(endpoint_client, model, monkeypatch):
    """Between sweeps an edited source is not re-hashed, but a brand-new one is
    still offered on the next poll."""
    body = "Consideration of rules. " * 12
    mid = await _with_conn(lambda c: _meeting(c, body, f"Sweep {_token()}"))
    _push(endpoint_client, model, _pending_for(endpoint_client, mid))
    monkeypatch.setattr(embeddings_sync, "CHANGE_SWEEP_S", 900.0)
    embeddings_sync.sweep_done("meeting_agenda")

    await _with_conn(
        lambda c: c.execute(
            "UPDATE scheduled_meetings SET agenda_text = agenda_text || ' Added item.' WHERE id=$1",
            mid,
        )
    )
    new = await _with_conn(lambda c: _meeting(c, body, f"Sweep new {_token()}"))
    assert _pending_for(endpoint_client, mid) == []
    assert len(_pending_for(endpoint_client, new)) == 1

    monkeypatch.setattr(embeddings_sync, "_last_sweep", {})  # sweep due again
    assert len(_pending_for(endpoint_client, mid)) == 1


@pytest.mark.asyncio
async def test_short_agenda_skipped(endpoint_client, model):
    mid = await _with_conn(lambda c: _meeting(c, "Too short.", f"Short {_token()}"))
    assert _pending_for(endpoint_client, mid) == []


@pytest.mark.asyncio
async def test_document_shrink_prunes_stale_chunks(endpoint_client, model):
    long_body = ("The committee reviewed the qyzlik grant program in detail. " * 120).strip()

    async def seed(c):
        mid = await _meeting(c, None, f"Joint Budget {_token()}")
        return await _document(c, mid, "Exhibit C", long_body)

    did = await _with_conn(seed)
    items = _pending_for(endpoint_client, did)
    assert len(items) >= 2
    assert {it["kind"] for it in items} == {"meeting_document"}
    assert [it["chunk_idx"] for it in items] == list(range(len(items)))
    _push(endpoint_client, model, items)

    short_body = "The committee reviewed the grant program. " * 8
    await _with_conn(
        lambda c: c.execute(
            "UPDATE meeting_documents SET text_content=$2, char_count=$3 WHERE id=$1",
            did,
            short_body,
            len(short_body),
        )
    )
    shrunk = _pending_for(endpoint_client, did)
    assert len(shrunk) == 1
    _push(endpoint_client, model, shrunk)

    rows = await _with_conn(
        lambda c: c.fetch(
            "SELECT chunk_idx FROM search_embeddings WHERE ref_id=$1 AND model=$2",
            did,
            model,
        )
    )
    assert [r["chunk_idx"] for r in rows] == [0]


@pytest.mark.asyncio
async def test_local_item_pending(endpoint_client, model):
    iid = await _with_conn(
        lambda c: _local_item(c, "Rezone 12 acres on Main St", "An ordinance to rezone.")
    )
    items = _pending_for(endpoint_client, iid)
    assert len(items) == 1 and items[0]["kind"] == "local_agenda_item"
    assert "Rezone 12 acres" in items[0]["content"]


# ── 3. Push validation ─────────────────────────────────────────────────────


@pytest.mark.parametrize("missing", [{"ref_id": None}, {"source_sha256": None}])
def test_push_agenda_requires_ref_and_sha(endpoint_client, model, missing):
    item = {
        "kind": "meeting_agenda",
        "ref_id": str(uuid.uuid4()),
        "source_sha256": "a" * 64,
        "content": "x",
        "content_sha256": spec.content_sha("x"),
        "embedding": vec(0),
        **missing,
    }
    r = endpoint_client.post(
        "/api/internal/embeddings", json={"model": model, "items": [item]}, headers=HEADERS
    )
    assert r.status_code == 422


# ── 4. Endpoint ────────────────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_exact_measure_pinned_first(endpoint_client, model, monkeypatch):
    word = _token()
    bid, measure = await _with_conn(lambda c: _bill(c, f"An act about {word}"))
    # Another bill matching the keyword so fusion has competition.
    await _with_conn(lambda c: _bill(c, f"Concerning {word} and more {word}"))
    _embed_broken(monkeypatch)

    spaced = f"{measure[:2].lower()} {measure[2:]}"
    r = _search(endpoint_client, f"{spaced} {word}", types="bills")
    assert r.status_code == 200
    hits = r.json()["hits"]
    assert hits[0]["id"] == f"bill:{bid}"
    assert hits[0]["exact"] is True
    assert hits[0]["cite"]["bill_id"] == measure
    assert all(h["exact"] is False for h in hits[1:])


@pytest.mark.asyncio
async def test_degrades_to_keyword_never_503(endpoint_client, model, monkeypatch):
    word = _token()
    bid, _ = await _with_conn(lambda c: _bill(c, f"To regulate {word} permits"))
    _embed_broken(monkeypatch)

    r = _search(endpoint_client, f"{word} permits")
    assert r.status_code == 200
    body = r.json()
    assert body["degraded"] is True and body["degraded_reason"]
    # media-api is not configured in tests → those types are unavailable.
    assert body["unavailable"] == ["transcripts", "moments"]
    assert [h["id"] for h in body["hits"]] == [f"bill:{bid}"]
    assert body["hits"][0]["matched"] == "keyword"


@pytest.mark.asyncio
async def test_semantic_and_keyword_fuse(endpoint_client, model, monkeypatch):
    word = _token()

    async def seed(c):
        both, _ = await _bill(c, f"Concerning {word} grants")
        sem_only, _ = await _bill(c, "Letting parents use state money for private school")
        await _bill_embedding(c, both, model, vec(7))
        await _bill_embedding(c, sem_only, model, vec(7, 0.9))
        return both, sem_only

    both, sem_only = await _with_conn(seed)
    _embed_as(monkeypatch, vec(7))

    r = _search(endpoint_client, f"{word} grants", types="bills")
    assert r.status_code == 200
    body = r.json()
    assert body["degraded"] is False and body["unavailable"] == []
    by_id = {h["id"]: h for h in body["hits"]}
    assert by_id[f"bill:{both}"]["matched"] == "both"
    assert by_id[f"bill:{sem_only}"]["matched"] == "semantic"
    assert body["hits"][0]["id"] == f"bill:{both}"


@pytest.mark.asyncio
async def test_agenda_hits_keyword_and_semantic(endpoint_client, model, monkeypatch):
    word = _token()
    agenda = (
        "HOUSE EDUCATION COMMITTEE\nCALL TO ORDER\n"
        f"DISCUSSION OF THE {word.upper()} TEACHER PAY STUDY\n"
        + "Members will hear testimony on the study. "
        * 6
    )

    async def seed(c):
        mid = await _meeting(c, agenda, f"House Education {word}")
        did = await _document(c, mid, "Exhibit D", f"Presentation on {word} retention data. " * 10)
        return mid, did

    mid, did = await _with_conn(seed)
    # Index the meeting agenda only (hot dim 11); the document stays keyword-only.
    _push(endpoint_client, model, _pending_for(endpoint_client, mid), hot=11)
    _embed_as(monkeypatch, vec(11))

    r = _search(endpoint_client, word, types="agendas")
    assert r.status_code == 200
    hits = {h["id"]: h for h in r.json()["hits"]}
    meeting = hits[f"meeting:{mid}"]
    assert meeting["matched"] == "both"
    assert meeting["type"] == "agenda"
    assert meeting["cite"]["agenda_kind"] == "meeting"
    assert meeting["cite"]["meeting_id"] == str(mid)
    assert meeting["cite"]["meeting_date"] == "2099-03-04"
    assert meeting["cite"]["agenda_pdf_url"].endswith(".pdf")
    # Snippets are verbatim source text (original caps), never the
    # case-normalized embedding chunk.
    assert word.upper() in meeting["snippet"]

    doc = hits[f"document:{did}"]
    assert doc["matched"] == "keyword"
    assert doc["cite"]["agenda_kind"] == "document"
    assert doc["cite"]["document_label"] == "Exhibit D"
    assert word in doc["snippet"]


@pytest.mark.asyncio
async def test_local_scope(endpoint_client, model, monkeypatch):
    word = _token()

    async def seed(c):
        await _bill(c, f"A state bill about {word}")
        return await _local_item(c, f"Rezone {word} tract", "An ordinance to rezone the tract.")

    iid = await _with_conn(seed)
    _embed_broken(monkeypatch)

    r = _search(endpoint_client, word, jurisdiction="LOCAL", types="bills,agendas")
    assert r.status_code == 200
    hits = r.json()["hits"]
    assert [h["id"] for h in hits] == [f"local_item:{iid}"]
    assert hits[0]["cite"]["agenda_kind"] == "local_item"
    assert hits[0]["cite"]["meeting_date"] == "2099-03-04"

    # Default (AR) never returns local government records.
    r = _search(endpoint_client, word, types="bills,agendas")
    assert all(h["type"] == "bill" for h in r.json()["hits"])


def test_media_results_fused_and_clip_wins(endpoint_client, model, monkeypatch):
    _embed_as(monkeypatch, vec(3))
    hid = str(uuid.uuid4())
    calls = []

    async def fake_media(payload):
        calls.append(payload)
        seg = {
            "hearing_id": hid,
            "hearing_title": "Senate Education",
            "hearing_date": "2025-02-04",
            "platform_scheduled_meeting_id": None,
            "start_ms": 1000,
            "end_ms": 2000,
            "text": "we heard the voucher bill",
        }
        moment = {
            "moment_id": 42,
            "hearing_id": hid,
            "idx": 3,
            "start_ms": 900,
            "end_ms": 9000,
            "seg_start_idx": 10,
            "seg_end_idx": 20,
            "title": "Vouchers debate",
            "quote": "the voucher bill",
            "hearing_title": "Senate Education",
            "hearing_date": "2025-02-04",
            "platform_scheduled_meeting_id": None,
            "video_url": "https://video.example/1",
        }
        return {
            "model": model,
            "semantic_skipped": None,
            "transcripts": {
                "keyword": [{**seg, "segment_idx": 15}, {**seg, "segment_idx": 30}],
                "semantic": [],
            },
            "moments": {"keyword": [moment], "semantic": [{**moment, "score": 0.6}]},
        }

    monkeypatch.setattr(global_search, "_media_search", fake_media)
    r = _search(endpoint_client, "voucher bill", types="transcripts,moments")
    assert r.status_code == 200
    body = r.json()
    ids = [h["id"] for h in body["hits"]]
    assert ids[0] == "moment:42"
    assert f"transcript:{hid}:30" in ids
    assert f"transcript:{hid}:15" not in ids  # inside the clip's span
    assert body["hits"][0]["cite"]["video_url"] == "https://video.example/1"
    assert body["hits"][0]["cite"]["hearing_title"] == "Senate Education"
    # One keyword-only call at once, one semantic-only call with the vector.
    keyword_call = next(c for c in calls if c["embedding"] is None)
    semantic_call = next(c for c in calls if c["embedding"] is not None)
    assert len(calls) == 2 and keyword_call.get("keyword", True) is True
    assert semantic_call["embedding"] == vec(3) and semantic_call["model"] == model
    assert semantic_call["keyword"] is False
    assert semantic_call["types"] == ["transcripts", "moments"]


def test_media_failure_marks_unavailable(endpoint_client, model, monkeypatch):
    _embed_as(monkeypatch, vec(3))

    async def down(payload):
        raise RuntimeError("boom")

    monkeypatch.setattr(global_search, "_media_search", down)
    r = _search(endpoint_client, "anything at all", types="bills,moments")
    assert r.status_code == 200
    assert r.json()["unavailable"] == ["moments"]


def _at_cos(cos: float, hot: int = 7, other: int = 8) -> list[float]:
    """A unit vector whose cosine with vec(hot) is `cos`."""
    v = [0.0] * DIMS
    v[hot] = cos
    v[other] = (1 - cos * cos) ** 0.5
    return v


async def _text_embedding(conn, bill_uuid, model: str, embedding, content: str) -> None:
    await conn.execute(
        "INSERT INTO bill_embeddings (bill_id, source, doc_id, chunk_idx, "
        " chunk_total, content, content_sha256, model, embedding) "
        "VALUES ($1, 'version_text', 1, 0, 1, $4, 'sha', $2, CAST($3 AS vector))",
        bill_uuid,
        model,
        spec.to_vector_literal(embedding),
        content,
    )


@pytest.mark.asyncio
async def test_semantic_floor_and_title_bonus(endpoint_client, model, monkeypatch):
    async def seed(c):
        junk, _ = await _bill(c, "To congratulate a school team")
        card, _ = await _bill(c, "Concerning foreign gifts to universities")
        chunk, _ = await _bill(c, "To amend the higher education code")
        await _bill_embedding(c, junk, model, _at_cos(0.20))
        await _bill_embedding(c, card, model, _at_cos(0.50))
        await _text_embedding(
            c, chunk, model, _at_cos(0.51), "SECTION 2. A gift from a foreign source"
        )
        return junk, card, chunk

    junk, card, chunk = await _with_conn(seed)
    _embed_as(monkeypatch, vec(7))
    r = _search(endpoint_client, "money from abroad for colleges", types="bills")
    assert r.status_code == 200
    ids = [h["id"] for h in r.json()["hits"]]
    assert f"bill:{junk}" not in ids  # under the bill floor
    # The card edges out a text chunk of nearly the same score.
    assert ids.index(f"bill:{card}") < ids.index(f"bill:{chunk}")
    hit = next(h for h in r.json()["hits"] if h["id"] == f"bill:{chunk}")
    assert hit["snippet"] == "SECTION 2. A gift from a foreign source"


def test_media_semantic_floor(endpoint_client, model, monkeypatch):
    _embed_as(monkeypatch, vec(3))
    hid = str(uuid.uuid4())

    async def fake_media(payload):
        seg = {
            "hearing_id": hid,
            "hearing_title": "Senate Education",
            "hearing_date": "2025-02-04",
            "platform_scheduled_meeting_id": None,
            "start_ms": 1000,
            "end_ms": 2000,
            "text": "words",
        }
        return {
            "model": model,
            "semantic_skipped": None,
            "transcripts": {
                "keyword": [],
                "semantic": [
                    {**seg, "segment_idx": 1, "score": 0.55},
                    {**seg, "segment_idx": 2, "score": 0.21},
                ],
            },
        }

    monkeypatch.setattr(global_search, "_media_search", fake_media)
    r = _search(endpoint_client, "anything", types="transcripts")
    assert [h["id"] for h in r.json()["hits"]] == [f"transcript:{hid}:1"]


def test_speaker_limits_to_transcripts_and_reaches_media(endpoint_client, model, monkeypatch):
    _embed_as(monkeypatch, vec(3))
    calls = []
    who = uuid.uuid4()

    hid = str(uuid.uuid4())
    seg = {
        "hearing_id": hid,
        "hearing_title": "Revenue and Tax",
        "hearing_date": "2026-02-04",
        "platform_scheduled_meeting_id": None,
        "start_ms": 0,
        "end_ms": 1000,
        "text": "property taxes",
        "segment_idx": 1,
        "score": 0.6,
    }
    echo = {"on": True}

    async def fake_media(payload):
        calls.append(payload)
        out = {
            "model": model,
            "semantic_skipped": None,
            "transcripts": {"keyword": [], "semantic": [seg]},
        }
        return {**out, "speaker": payload["speaker"]} if echo["on"] else out

    async def no_bills(*a, **k):
        raise AssertionError("bills must not run for a speaker search")

    monkeypatch.setattr(global_search, "_media_search", fake_media)
    monkeypatch.setattr(global_search, "_keyword_bills", no_bills)
    r = _search(
        endpoint_client, "property taxes", types="bills,transcripts,moments", speaker=str(who)
    )
    assert r.status_code == 200, r.text
    assert r.json()["unavailable"] == []
    assert r.json()["speaker"] == str(who)
    assert calls and all(c["speaker"] == str(who) and c["types"] == ["transcripts"] for c in calls)
    assert [h["id"] for h in r.json()["hits"]] == [f"transcript:{hid}:1"]
    # A media API that ignores the filter must not have its lines served as this person's.
    echo["on"] = False
    r = _search(endpoint_client, "property taxes", speaker=str(who))
    assert r.json()["hits"] == [] and r.json()["unavailable"] == ["transcripts"]
    assert r.json()["speaker"] is None
    assert _search(endpoint_client, "property taxes", speaker="not-a-uuid").status_code == 422


def test_unknown_type_422(endpoint_client, model):
    r = _search(endpoint_client, "water", types="bills,legislators")
    assert r.status_code == 422


# ── 5. Latency: concurrency and the request budget ─────────────────────────


def _budget(monkeypatch, model: str, seconds: float) -> None:
    def settings():
        ns = _settings(model)
        ns.global_search_budget_s = seconds
        return ns

    monkeypatch.setattr(global_search, "get_settings", settings)


def test_stages_run_concurrently(endpoint_client, model, monkeypatch):
    import asyncio
    import time

    async def slow_embed(q: str) -> list[float]:
        await asyncio.sleep(0.4)
        return vec(5)

    async def slow_keyword(db, *args):
        await asyncio.sleep(0.4)
        return []

    monkeypatch.setattr(global_search, "embed_query", slow_embed)
    monkeypatch.setattr(global_search, "_keyword_bills", slow_keyword)
    monkeypatch.setattr(global_search, "_keyword_documents", slow_keyword)
    t = time.perf_counter()
    r = _search(endpoint_client, "concurrency probe", types="bills,agendas")
    elapsed = time.perf_counter() - t
    assert r.status_code == 200 and r.json()["degraded"] is False
    # Run one after another these would take 0.8 s or more.
    assert elapsed < 0.75, elapsed


def test_slow_stage_dropped_at_budget(endpoint_client, model, monkeypatch):
    import asyncio
    import time

    _embed_as(monkeypatch, vec(6))
    _budget(monkeypatch, model, 0.6)

    async def stuck(*args, **kwargs):
        await asyncio.sleep(5)
        return []

    monkeypatch.setattr(global_search, "_keyword_documents", stuck)
    monkeypatch.setattr(global_search, "_media_search", stuck)
    t = time.perf_counter()
    r = _search(endpoint_client, "budget probe", types="bills,agendas,transcripts")
    elapsed = time.perf_counter() - t
    assert r.status_code == 200
    assert elapsed < 1.5, elapsed
    body = r.json()
    # Transcripts had no stage finish; agendas lost only the document scan.
    assert body["unavailable"] == ["transcripts"]
    assert body["degraded"] is True and "agendas" in body["degraded_reason"]


def test_budget_ms_overrides_and_is_clamped(endpoint_client, model, monkeypatch):
    import asyncio
    import time

    _embed_as(monkeypatch, vec(6))
    _budget(monkeypatch, model, 0.6)

    async def slowish(db, *args):
        await asyncio.sleep(1.0)
        return []

    monkeypatch.setattr(global_search, "_keyword_documents", slowish)
    # A longer budget lets the 1 s stage finish.
    r = _search(endpoint_client, "budget probe", types="agendas", budget_ms=2500)
    assert r.status_code == 200 and r.json()["degraded"] is False
    # A tiny one is raised to the 300 ms floor, not zero.
    t = time.perf_counter()
    r = _search(endpoint_client, "budget probe", types="agendas", budget_ms=1)
    elapsed = time.perf_counter() - t
    assert r.status_code == 200 and r.json()["degraded"] is True
    assert 0.25 < elapsed < 0.9, elapsed


def test_embed_cache_skips_repeat_calls(monkeypatch):
    import asyncio

    from legtrack_platform.semsearch import client as embed_client

    posts = []

    class FakeResp:
        def raise_for_status(self):
            return None

        def json(self):
            return {"embeddings": [[0.25] * DIMS]}

    class FakeHttp:
        async def post(self, url, **kwargs):
            posts.append(kwargs["json"])
            return FakeResp()

    settings = types.SimpleNamespace(
        # A unique endpoint keeps this test's cache entries its own.
        embed_endpoint_url=f"http://embed-{uuid.uuid4().hex[:6]}.test",
        embed_endpoint_token="tok",
        embed_model="snowflake-arctic-embed2",
        embed_query_timeout_s=1.0,
    )
    monkeypatch.setattr(embed_client, "get_settings", lambda: settings)
    monkeypatch.setattr(embed_client, "http_client", lambda: FakeHttp())

    async def twice():
        a = await embed_client.embed_query("school vouchers")
        b = await embed_client.embed_query("school vouchers")
        c = await embed_client.embed_query("water rights")
        return a, b, c

    a, b, c = asyncio.run(twice())
    assert a == b == c == [0.25] * DIMS
    assert len(posts) == 2  # the repeat came from the cache


def test_summary_route_runs_the_search_with_plain_defaults(endpoint_client, model, monkeypatch):
    """/search/global/summary calls global_search() directly, so the new
    Query params must arrive as plain values, not FastAPI Query objects."""
    from legtrack_platform.api import ai_content

    _embed_as(monkeypatch, vec(3))
    seen = []

    async def fake_summary(db, *, key, q, run_search):
        seen.append(await run_search())
        return None, "off"

    monkeypatch.setattr(ai_content, "summary_for_search", fake_summary)
    r = endpoint_client.get("/api/search/global/summary", params={"q": "voucher bill"})
    assert r.status_code == 200, r.text
    assert seen and isinstance(seen[0], list)
