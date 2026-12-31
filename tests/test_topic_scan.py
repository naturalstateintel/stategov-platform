"""Keyword matching reads only what changed, and still misses nothing
(workers/alert_events._changed_pairs_cte)."""

from __future__ import annotations

import json
import uuid

import pytest
from sqlalchemy import text

from legtrack_platform.workers import alert_events
from legtrack_platform.workers.alert_events import (
    emit_document_topic_match_events as scan_documents,
)
from legtrack_platform.workers.alert_events import emit_topic_match_events as scan_bills
from tests.test_watch_term_boundaries import (
    _matched_bill_ids,
    _measure,
    _payloads,
    _seed_bill,
    _seed_committee,
    _seed_document,
    _seed_meeting,
    _seed_topic_sub,
)

pytestmark = pytest.mark.asyncio


def _run() -> str:
    return uuid.uuid4().hex[:8]


async def _meeting(db, run):
    return await _seed_meeting(db, await _seed_committee(db, f"TS {run}"),
                               agenda_text=f"agenda {run}", location="Room B, MAC")


async def _docs(db, sub):
    return {p["document_id"] for p in await _payloads(db, sub)}


async def _set(db, sql, **p):
    await db.execute(text(sql), p)


async def _backdate(db, sub):
    """An edit restarts a follow's no-backfill date (cancel_watch_emails). Put it
    back, so an item read before the edit is one the edited follow may match."""
    await _set(db, "UPDATE tenant_watch_subscriptions SET created_at=now() - interval '1 hour' WHERE id=:i", i=sub)


async def _fresh_pairs(db, monkeypatch, scan) -> int:
    """How many pairs a pass would read now."""
    got = {}
    real = alert_events._run_topic_scan

    async def spy(db_, kind, sql, params):
        assert "SELECT count(*) FROM alerted" in sql
        async with db_.begin_nested() as sp:
            got["n"] = (await db_.execute(
                text(sql.replace("SELECT count(*) FROM alerted", "SELECT count(*) FROM pairs")),
                {**params, "kind": kind, "rules": alert_events._MATCH_RULES})).scalar_one()
            await sp.rollback()
        return 0

    monkeypatch.setattr(alert_events, "_run_topic_scan", spy)
    await scan(db)
    monkeypatch.setattr(alert_events, "_run_topic_scan", real)
    return got["n"]


async def test_second_pass_reads_nothing(db, monkeypatch):
    run = _run()
    await _seed_topic_sub(db, [f"zeta{run}"])
    await _seed_document(db, await _meeting(db, run), label="a", body="nothing here")
    await _seed_bill(db, _measure(run, 0), title="An act concerning nothing")
    for scan in (scan_documents, scan_bills):
        assert await _fresh_pairs(db, monkeypatch, scan) > 0
        await scan(db)
        assert await _fresh_pairs(db, monkeypatch, scan) == 0
        assert await scan(db) == 0


async def test_document_changes_that_must_still_alert(db):
    run = _run()
    word = f"zeta{run}"
    sub = await _seed_topic_sub(db, [word])
    meeting = await _meeting(db, run)
    old = await _seed_document(db, meeting, label="old", body="nothing here")
    await scan_documents(db)
    assert await _docs(db, sub) == set()

    new = await _seed_document(db, meeting, label="new", body=f"about {word}")
    await scan_documents(db)
    assert await _docs(db, sub) == {str(new)}

    # The same file replaced with new text.
    await _set(db, "UPDATE meeting_documents SET text_content=:t, char_count=99, pdf_sha256='x', "
                   "extracted_at=extracted_at + interval '1 minute' WHERE id=:i", t=f"now {word}", i=old)
    await scan_documents(db)
    assert await _docs(db, sub) == {str(new), str(old)}


async def test_edited_keywords_meet_documents_already_read(db):
    run = _run()
    sub = await _seed_topic_sub(db, [f"zeta{run}"])
    doc = await _seed_document(db, await _meeting(db, run), label="d", body=f"about theta{run}")
    await scan_documents(db)
    await _set(db, "UPDATE tenant_watch_subscriptions SET topic_terms=CAST(:t AS jsonb) WHERE id=:i",
               t=json.dumps([f"theta{run}"]), i=sub)
    await scan_documents(db)
    assert await _docs(db, sub) == set()  # posted before the edit
    await _backdate(db, sub)
    await scan_documents(db)
    assert await _docs(db, sub) == {str(doc)}


async def test_document_held_out_then_let_in_meets_a_follow_made_meanwhile(db):
    run = _run()
    word = f"zeta{run}"
    meeting = await _meeting(db, run)
    doc = await _seed_document(db, meeting, label="d", body=f"about {word}")
    await scan_documents(db)
    # Out of the candidates while the follow arrives and is read, then back.
    await _set(db, "UPDATE scheduled_meetings SET meeting_date=meeting_date + interval '5 years' WHERE id=:i", i=meeting)
    sub = await _seed_topic_sub(db, [word])
    await scan_documents(db)
    assert await _docs(db, sub) == set()
    await _set(db, "UPDATE scheduled_meetings SET meeting_date=meeting_date - interval '5 years' WHERE id=:i", i=meeting)
    await scan_documents(db)
    assert await _docs(db, sub) == {str(doc)}


async def test_bill_retitled_and_exclusion_lifted_still_alert(db):
    run = _run()
    word = f"zeta{run}"
    sub = await _seed_topic_sub(db, [word])
    bill = await _seed_bill(db, _measure(run, 0), title="An act concerning nothing")
    held = await _seed_bill(db, _measure(run, 1), title=f"A resolution honoring {word}")
    await _set(db, "UPDATE tenant_watch_subscriptions SET exclude_terms='[\"honoring\"]' WHERE id=:i", i=sub)
    await _backdate(db, sub)
    await scan_bills(db)
    assert await _matched_bill_ids(db, sub) == set()
    await _set(db, "UPDATE bills SET title=:t WHERE id=:i", t=f"An act concerning {word}", i=bill)
    await scan_bills(db)
    assert await _matched_bill_ids(db, sub) == {bill}
    await _set(db, "UPDATE tenant_watch_subscriptions SET exclude_terms=NULL WHERE id=:i", i=sub)
    await _backdate(db, sub)
    await scan_bills(db)
    assert await _matched_bill_ids(db, sub) == {bill, held}


async def test_failed_pass_is_read_again(db):
    run = _run()
    word = f"zeta{run}"
    sub = await _seed_topic_sub(db, [word])
    bill = await _seed_bill(db, _measure(run, 0), title=f"An act concerning {word}")

    async def broken(s):
        await scan_bills(s)
        raise RuntimeError("late failure")

    assert await alert_events._isolated(db, broken) == 0
    assert await _matched_bill_ids(db, sub) == set()
    await scan_bills(db)
    assert await _matched_bill_ids(db, sub) == {bill}


async def test_new_matching_rules_reread_everything(db, monkeypatch):
    run = _run()
    await _seed_topic_sub(db, [f"zeta{run}"])
    await _seed_bill(db, _measure(run, 0), title="An act concerning nothing")
    await scan_bills(db)
    assert await _fresh_pairs(db, monkeypatch, scan_bills) == 0
    monkeypatch.setattr(alert_events, "_MATCH_RULES", "different")
    assert await _fresh_pairs(db, monkeypatch, scan_bills) > 0


async def test_a_second_scan_at_once_leaves_it_for_the_next_pass(db):
    from sqlalchemy.ext.asyncio import create_async_engine

    from tests.conftest import TEST_DB_URL

    run = _run()
    word = f"zeta{run}"
    sub = await _seed_topic_sub(db, [word])
    bill = await _seed_bill(db, _measure(run, 0), title=f"An act concerning {word}")
    other = create_async_engine(TEST_DB_URL)
    try:
        async with other.connect() as c:
            await c.execute(text("SELECT pg_advisory_xact_lock(hashtext('topic_scan:bill'))"))
            assert await scan_bills(db) == 0
            await c.rollback()
    finally:
        await other.dispose()
    await scan_bills(db)
    assert await _matched_bill_ids(db, sub) == {bill}
