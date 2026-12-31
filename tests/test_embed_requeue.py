"""Re-embed switch (settings.embed_requeue_before) + pull/push batch bounds.

Covers:
  1. Off by default: an old vector for unchanged content is never re-offered.
  2. On: stale bill titles and version-text docs are offered AFTER new
     content, and one push drains them (created_at=now() on upsert).
  3. A meeting document longer than a small pull's leftover room still rides
     as the first doc of its section, and the pull stays within the push cap.

Isolation: the suite DB persists across files, so each test first marks every
existing bill, version text and agenda source as freshly embedded for its own
unique model. Only the rows the test seeds can then be pending.
"""

import json
import random
import types
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime

import asyncpg
import pytest

from legtrack_platform.api import embeddings_sync
from legtrack_platform.config import get_settings
from legtrack_platform.semsearch import spec
from tests.conftest import TEST_DB_DSN, purge_embedding_model

IDX_TOKEN = "idx-test-token"
HEADERS = {"x-stateleg-indexer-token": IDX_TOKEN}
DIMS = spec.EMBED_DIMS
OLD = datetime(2026, 7, 1, tzinfo=UTC)
FAR_FUTURE = datetime(2099, 3, 4, 15, 0, tzinfo=UTC)


@pytest.fixture
def settings(monkeypatch) -> Iterator[types.SimpleNamespace]:
    s = types.SimpleNamespace(
        embed_model=f"test-model-{uuid.uuid4().hex[:10]}",
        embed_indexer_token=IDX_TOKEN,
        embed_requeue_before=None,
    )
    monkeypatch.setattr(embeddings_sync, "get_settings", lambda: s)
    # The body cap in front of the route reads the app's own settings.
    monkeypatch.setattr(get_settings(), "embed_indexer_token", IDX_TOKEN)
    monkeypatch.setattr(embeddings_sync, "CHANGE_SWEEP_S", 0.0)
    monkeypatch.setattr(embeddings_sync, "_last_sweep", {})
    yield s
    purge_embedding_model(s.embed_model)


def _vec(seed: int) -> list[float]:
    rng = random.Random(seed)
    return [rng.gauss(0, 1) for _ in range(DIMS)]


async def _mark_all_current(conn, model: str) -> None:
    emb = spec.to_vector_literal(_vec(1))
    fresh = "now() + interval '1 hour'"
    await conn.execute(
        "INSERT INTO bill_embeddings (bill_id, source, doc_id, chunk_idx, chunk_total, "
        " content, content_sha256, model, embedding, created_at) "
        f"SELECT id, 'title', NULL, 0, 1, 'current', 'sha', $1, CAST($2 AS vector), {fresh} "
        "FROM bills WHERE title IS NOT NULL "
        "ON CONFLICT ON CONSTRAINT uq_bill_embeddings_key DO NOTHING",
        model,
        emb,
    )
    await conn.execute(
        "INSERT INTO bill_embeddings (bill_id, source, doc_id, chunk_idx, chunk_total, "
        " content, content_sha256, model, embedding, created_at) "
        f"SELECT DISTINCT ON (bv.bill_id) bv.bill_id, 'version_text', bv.doc_id, 0, 1, "
        f" 'current', 'sha', $1, CAST($2 AS vector), {fresh} "
        "FROM bill_versions bv JOIN bill_version_texts bvt ON bvt.bill_version_id = bv.id "
        "WHERE bvt.extract_status = 'ok' AND bv.doc_id IS NOT NULL AND bvt.char_count >= 200 "
        "ORDER BY bv.bill_id, bv.filed_date DESC NULLS LAST, bv.created_at DESC "
        "ON CONFLICT ON CONSTRAINT uq_bill_embeddings_key DO NOTHING",
        model,
        emb,
    )
    for kind, src in embeddings_sync._AGENDA_SOURCES.items():
        src = src.replace(":minc", str(embeddings_sync.MIN_AGENDA_CHARS))
        await conn.execute(
            "INSERT INTO search_embeddings (kind, ref_id, chunk_idx, chunk_total, content, "
            " content_sha256, source_sha256, model, embedding) "
            "SELECT $1, ref_id, 0, 1, 'current', 'sha', "
            "       encode(sha256(convert_to(body, 'UTF8')), 'hex'), $2, CAST($3 AS vector) "
            f"FROM ({src}) s "
            "ON CONFLICT ON CONSTRAINT uq_search_embeddings_key DO NOTHING",
            kind,
            model,
            emb,
        )
    await _true_card_shas(conn, model)


async def _true_card_shas(conn, model: str) -> None:
    """Give seeded title rows the sha of the card they would embed today, so
    the card change sweep sees them as current."""
    sql = str(embeddings_sync._SWEEP_TITLES_SQL).replace(":model", "$1")
    rows = await conn.fetch(sql, model)

    def sha(r) -> str:
        # asyncpg hands JSONB back as text; the API sees decoded sentences.
        bid, measure, title, subtitle, sponsor, sentences, _ = r
        sentences = json.loads(sentences) if sentences else None
        return embeddings_sync._title_item(
            bid, measure, title, subtitle, sponsor, sentences
        ).content_sha256

    await conn.executemany(
        "UPDATE bill_embeddings SET content_sha256=$3 "
        "WHERE bill_id=$1 AND model=$2 AND source='title' AND chunk_idx=0",
        [(r[0], model, sha(r)) for r in rows],
    )


async def _bill(conn, title: str) -> uuid.UUID:
    sid = await conn.fetchval("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")
    if sid is None:
        sid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO sessions (id, code, year, session_type, name, jurisdiction) "
            "VALUES ($1, '2025R', 2025, 'regular', '2025R Session', 'AR')",
            sid,
        )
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
    return bid


async def _version_text(conn, bill_uuid, body: str) -> int:
    doc_id = 1_000_000 + uuid.uuid4().int % 1_000_000_000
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
    return doc_id


async def _stale_embedding(conn, bill_uuid, model, source, doc_id=None, chunk_idx=0):
    await conn.execute(
        "INSERT INTO bill_embeddings (bill_id, source, doc_id, chunk_idx, chunk_total, "
        " content, content_sha256, model, embedding, created_at) "
        "VALUES ($1, $2, $3, $4, 1, 'july', 'sha', $5, CAST($6 AS vector), $7)",
        bill_uuid,
        source,
        doc_id,
        chunk_idx,
        model,
        spec.to_vector_literal(_vec(2)),
        OLD,
    )


async def _with_conn(fn):
    conn = await asyncpg.connect(TEST_DB_DSN)
    try:
        return await fn(conn)
    finally:
        await conn.close()


def _pending(client, limit=512) -> dict:
    r = client.get(f"/api/internal/embeddings/pending?limit={limit}", headers=HEADERS)
    assert r.status_code == 200, r.text
    return r.json()


def _push(client, model, items) -> None:
    r = client.post(
        "/api/internal/embeddings",
        json={
            "model": model,
            "items": [{**it, "embedding": _vec(i)} for i, it in enumerate(items)],
        },
        headers=HEADERS,
    )
    assert r.status_code == 200, r.text
    assert r.json()["written"] == len(items)


# ── 1-2. Re-embed switch ───────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_requeue_offers_stale_after_new_and_drains(endpoint_client, settings):
    model = settings.embed_model
    body = ("Section 1. Qyzlik reservoirs shall be inspected every year. " * 150).strip()
    n_chunks = len(spec.chunk_bill_text(body))
    assert n_chunks >= 2

    async def seed(c):
        await _mark_all_current(c, model)
        stale = await _bill(c, "A STALE QYZLIK BILL.")
        doc_id = await _version_text(c, stale, body)
        # Unchanged since July: the title and text are current, the vectors old.
        await c.execute("UPDATE bills SET updated_at=$2 WHERE id=$1", stale, OLD)
        await _stale_embedding(c, stale, model, "title")
        await _true_card_shas(c, model)
        # July chunking differed: more chunks than today, all must be replaced.
        for idx in range(n_chunks + 2):
            await _stale_embedding(c, stale, model, "version_text", doc_id, idx)
        new = await _bill(c, "A NEW QYZLIK BILL.")
        return stale, new

    stale, new = await _with_conn(seed)

    # Off by default: only the new bill is pending.
    body_off = _pending(endpoint_client)
    assert {it["bill_id"] for it in body_off["items"]} == {str(new)}

    # On: new content first, then the stale doc's chunks, then the stale title.
    settings.embed_requeue_before = datetime.now(UTC)
    on = _pending(endpoint_client)["items"]
    assert on[0]["bill_id"] == str(new)
    requeued = on[1:]
    assert all(it["bill_id"] == str(stale) for it in requeued)
    assert [it["kind"] for it in requeued] == ["bill_text"] * n_chunks + ["bill_title"]
    assert [it["chunk_idx"] for it in requeued[:n_chunks]] == list(range(n_chunks))

    # One push drains everything; the switch stays on but nothing comes back.
    _push(endpoint_client, model, on)
    after = _pending(endpoint_client)
    assert after["items"] == [] and after["more"] is False

    rows = await _with_conn(
        lambda c: c.fetch(
            "SELECT source, chunk_idx, created_at FROM bill_embeddings "
            "WHERE bill_id=$1 AND model=$2 ORDER BY source, chunk_idx",
            stale,
            model,
        )
    )
    assert len(rows) == n_chunks + 1  # extra July chunks pruned
    assert all(r["created_at"] >= settings.embed_requeue_before for r in rows)


@pytest.mark.asyncio
async def test_requeue_respects_limit(endpoint_client, settings):
    model = settings.embed_model

    async def seed(c):
        await _mark_all_current(c, model)
        bills = [await _bill(c, f"STALE TITLE {i}.") for i in range(5)]
        for b in bills:
            await c.execute("UPDATE bills SET updated_at=$2 WHERE id=$1", b, OLD)
            await _stale_embedding(c, b, model, "title")
        await _true_card_shas(c, model)
        return bills

    await _with_conn(seed)
    settings.embed_requeue_before = datetime.now(UTC)
    first = _pending(endpoint_client, limit=3)
    assert len(first["items"]) == 3 and first["more"] is True
    _push(endpoint_client, model, first["items"])
    second = _pending(endpoint_client, limit=3)
    assert len(second["items"]) == 2
    _push(endpoint_client, model, second["items"])
    assert _pending(endpoint_client, limit=3)["items"] == []


@pytest.mark.asyncio
async def test_card_that_loses_its_summary_reoffers(endpoint_client, settings):
    """A summary replaced by a failed regeneration changes the card without
    moving any timestamp the pending query watches; the sha sweep catches it."""
    model = settings.embed_model

    async def seed(c):
        await _mark_all_current(c, model)
        bid = await _bill(c, "AN ACT CONCERNING WIDGETS.")
        vid = uuid.uuid4()
        await c.execute(
            "INSERT INTO bill_versions (id, bill_id, doc_id, version_label, filed_date) "
            "VALUES ($1, $2, $3, 'Introduced', now())",
            vid,
            bid,
            1_000_000 + uuid.uuid4().int % 1_000_000_000,
        )
        await c.execute(
            "INSERT INTO bill_summaries (id, bill_id, bill_version_id, status, "
            " source_sha256, sentences, prompt_version, generated_at) "
            "VALUES ($1, $2, $3, 'ok', 'x', $4::jsonb, 'v1', now() - interval '1 hour')",
            uuid.uuid4(),
            bid,
            vid,
            '[{"text": "Bans qyzlik widgets."}]',
        )
        return bid

    bid = await _with_conn(seed)
    items = _pending(endpoint_client)["items"]
    assert [it["bill_id"] for it in items] == [str(bid)]
    assert "Bans qyzlik widgets." in items[0]["content"]
    _push(endpoint_client, model, items)
    assert _pending(endpoint_client)["items"] == []

    await _with_conn(
        lambda c: c.execute(
            "UPDATE bill_summaries SET status='error', sentences=NULL WHERE bill_id=$1", bid
        )
    )
    again = _pending(endpoint_client)["items"]
    assert [it["bill_id"] for it in again] == [str(bid)]
    assert "qyzlik" not in again[0]["content"]


# ── 3. Batch bounds ────────────────────────────────────────────────────────


def test_doc_fits_rule():
    cap = embeddings_sync.PUSH_MAX_ITEMS
    assert embeddings_sync.doc_fits(10, 20, 64, first_in_section=False)
    assert not embeddings_sync.doc_fits(50, 20, 64, first_in_section=False)
    assert embeddings_sync.doc_fits(50, 120, 64, first_in_section=True)
    assert not embeddings_sync.doc_fits(cap - 10, 20, 64, first_in_section=True)


@pytest.mark.asyncio
async def test_long_agenda_doc_rides_small_pull_within_push_cap(endpoint_client, settings):
    model = settings.embed_model
    body = ("The board reviewed the qyzlik grant ledger line by line. " * 6000).strip()
    label = "Exhibit Z"
    n_chunks = len(spec.chunk_text(spec.agenda_content(f"{label}\n{body}")))
    assert n_chunks > 64

    async def seed(c):
        await _mark_all_current(c, model)
        for i in range(40):  # a bill backlog bigger than the title budget
            await _bill(c, f"BACKLOG BILL {i}.")
        sid = await c.fetchval("SELECT id FROM sessions WHERE code='2025R' AND jurisdiction='AR'")
        cid, mid, did = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
        await c.execute(
            "INSERT INTO committees (id, session_id, name, chamber) VALUES ($1,$2,$3,'H')",
            cid,
            sid,
            f"Joint Budget {uuid.uuid4().hex[:8]}",
        )
        await c.execute(
            "INSERT INTO scheduled_meetings (id, arkleg_meeting_id, committee_id, meeting_date) "
            "VALUES ($1,$2,$3,$4)",
            mid,
            f"RQ-{mid.hex[:10]}",
            cid,
            FAR_FUTURE,
        )
        await c.execute(
            "INSERT INTO meeting_documents (id, meeting_id, label, url, item_order, "
            " text_content, char_count, extract_status) "
            "VALUES ($1,$2,$3,$4,0,$5,$6,'ok')",
            did,
            mid,
            label,
            f"https://arkleg.example/doc/{did.hex[:8]}.pdf",
            body,
            len(body),
        )
        return did, mid, cid

    did, mid, cid = await _with_conn(seed)
    try:
        items = _pending(endpoint_client, limit=64)["items"]
        titles = [it for it in items if it["kind"] == "bill_title"]
        doc = [it for it in items if it["ref_id"] == str(did)]
        assert len(titles) == 32  # title budget: half of 64
        assert len(doc) == n_chunks  # whole doc, despite only 32 slots left
        assert 64 < len(items) <= embeddings_sync.PUSH_MAX_ITEMS
        _push(endpoint_client, model, items)  # the push cap accepts the whole pull
    finally:
        # The meeting sits at FAR_FUTURE with a ~330k-char document. Left
        # behind, it ties every later FAR_FUTURE meeting on sort order in
        # pending and crowds smaller test documents out of the pull.
        async def drop(c):
            await c.execute("DELETE FROM scheduled_meetings WHERE id=$1", mid)
            await c.execute("DELETE FROM committees WHERE id=$1", cid)

        await _with_conn(drop)
