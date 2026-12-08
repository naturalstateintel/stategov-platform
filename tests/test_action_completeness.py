"""Observed-action loss regressions in an isolated, local test database.

Set ACTION_COMPLETENESS_TEST_DSN to audit_completeness on loopback port 55433.
Optional ACTION_ARCHIVE_DIR reuses the recorded 2025 BLR files; no network fetch.
"""
import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from legtrack_platform.api.anomalies import _explainer
from legtrack_platform.workers import action_completeness as guard
from legtrack_platform.workers import arkleg_ingester as worker


@pytest.fixture(scope="session", autouse=True)
def _migrations():
    """Each test owns a minimal schema, never shared migration tables."""


@pytest_asyncio.fixture
async def action_db(monkeypatch):
    dsn = os.environ.get("ACTION_COMPLETENESS_TEST_DSN")
    if not dsn:
        pytest.skip("ACTION_COMPLETENESS_TEST_DSN not set")
    url = make_url(dsn)
    assert url.host in {"localhost", "127.0.0.1"} and url.port == 55433
    assert url.database == "audit_completeness" and not url.query
    schema = "completeness_" + uuid4().hex
    engine = create_async_engine(dsn, connect_args={"server_settings": {"search_path": schema}})
    async def no_storage(*args, **kwargs):
        return None
    monkeypatch.setattr(guard.storage, "put_bytes", no_storage)
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            for ddl in [
                "CREATE TABLE sessions(id uuid PRIMARY KEY,jurisdiction text NOT NULL,code text)",
                "CREATE TABLE bills(id uuid PRIMARY KEY,session_id uuid REFERENCES sessions,"
                "status text,disposition text,last_action_date timestamptz,bill_id text,"
                "chamber varchar(8),bill_type varchar(8),introduced_date date)",
                "CREATE TABLE bill_actions(id uuid PRIMARY KEY,bill_id uuid REFERENCES bills,"
                "action_date timestamptz NOT NULL,chamber varchar(8),action_code varchar(32),"
                "action_description text,sequence integer NOT NULL,arkleg_rcs varchar(32),"
                "validation_status varchar(16) NOT NULL DEFAULT 'clean',"
                "created_at timestamptz NOT NULL DEFAULT now(),UNIQUE(bill_id,action_date,sequence))",
                "CREATE TABLE anomalies(id uuid PRIMARY KEY DEFAULT gen_random_uuid(),jurisdiction text,"
                "rule varchar(64),surfaced_at timestamptz DEFAULT now(),payload jsonb)",
                # BLR validation reads these (workers/blr_validator.py).
                "CREATE TABLE amendments(bill_id uuid,chamber varchar(8),amendment_number varchar(32))",
                "CREATE TABLE roll_call_votes(bill_id uuid,chamber varchar(8),arkleg_rcs varchar(32),"
                "yeas int,nays int,present int,non_voting int,excused int)",
                "CREATE TABLE editorial_overlays(target_id uuid,target_type text,overlay_kind text,"
                "status text,expires_at timestamptz)",
                "CREATE TABLE bill_action_quarantine(id uuid PRIMARY KEY DEFAULT gen_random_uuid(),"
                "action_id uuid NOT NULL,bill_id uuid NOT NULL,rule varchar(8) NOT NULL,detail text,"
                "status varchar(16) NOT NULL,polls_seen int NOT NULL DEFAULT 1,suspect_row jsonb NOT NULL,"
                "prior_state jsonb,candidate_bills jsonb,anomaly_id uuid,first_seen_at timestamptz,"
                "last_seen_at timestamptz,resolved_at timestamptz,resolution text)",
            ]:
                await conn.exec_driver_sql(ddl)
        async with AsyncSession(engine) as db:
            yield db
            await db.rollback()
    finally:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await engine.dispose()


async def seed(db, code="2025R", names=("HB1",)):
    sid = uuid4()
    await db.execute(text("INSERT INTO sessions VALUES(:id,'AR')"), {"id": sid})
    index = {"_session_codes": {code: sid}}
    for name in names:
        bid = uuid4()
        await db.execute(text("INSERT INTO bills(id,session_id,bill_id,chamber) VALUES(:id,:sid,:name,:ch)"),
                         {"id": bid, "sid": sid, "name": name, "ch": name[:1]})
        index[(sid, name)] = bid
    return index


def source(description="Filed", stamp="2025-01-01 12:00:00", bill="HB1", code="2025R"):
    return f"1|H|HB|1|Read|{stamp}|{description}|H||{bill}|{code}"


async def state(db):
    return (await db.execute(text(
        "SELECT a.id,a.bill_id,a.action_date,a.action_description,a.sequence,a.created_at,"
        "b.status,b.last_action_date,b.disposition FROM bill_actions a "
        "JOIN bills b ON b.id=a.bill_id ORDER BY a.id"
    ))).all()


async def receipts(db):
    return (await db.execute(text("SELECT payload FROM anomalies ORDER BY surfaced_at,id"))).scalars().all()


@pytest.mark.parametrize("allow_time_regression", [False, True])
async def test_old_row_omission_retaining_newest_is_held_and_repeated_failure_dedupes(action_db, allow_time_regression):
    db = action_db
    index = await seed(db)
    old, newest = source(), source("Passed", "2025-04-01 15:00:00")
    await worker._ingest_bill_actions(db, old + "\n" + newest, index)
    before = await state(db)
    for _ in range(2):
        await worker._ingest_bill_actions(
            db, newest, index, allow_time_regression=allow_time_regression,
        )
        assert await state(db) == before
    events = await receipts(db)
    assert len(events) == 1
    assert events[0]["missing_count"] == 1 and events[0]["added_count"] == 0
    assert events[0]["retained_count"] == 2 and events[0]["incoming_count"] == 1
    assert events[0]["raw_object_key"] is None
    assert events[0]["missing_examples"][0]["action_description"] == "Filed"
    assert "held for review" in _explainer(guard.REJECTION_RULE, events[0])


async def test_equal_count_correction_is_held_with_prior_and_candidate_evidence(action_db):
    db = action_db
    index = await seed(db)
    newest = source("Passed", "2025-04-01 15:00:00")
    await worker._ingest_bill_actions(db, source() + "\n" + newest, index)
    before = await state(db)
    await worker._ingest_bill_actions(db, source("Corrected filing") + "\n" + newest, index)
    assert await state(db) == before
    event = (await receipts(db))[0]
    assert event["missing_count"] == event["added_count"] == 1
    assert event["incoming_count"] == event["retained_count"] == 2
    assert event["missing_examples"][0]["id"] in {str(r.id) for r in before}
    assert event["added_examples"][0]["action_description"] == "Corrected filing"
    assert event["prior_fingerprint"] != event["incoming_fingerprint"]


async def test_reappearance_accepts_new_actions_once_and_preserves_rejection_history(action_db):
    db = action_db
    index = await seed(db)
    old, newest = source(), source("Passed", "2025-04-01 15:00:00")
    await worker._ingest_bill_actions(db, old + "\n" + newest, index)
    ids = {row.id for row in await state(db)}
    await worker._ingest_bill_actions(db, newest, index)
    restored = [old, newest, source("Signed", "2025-04-02 15:00:00")]
    await worker._ingest_bill_actions(db, "\n".join(restored), index)
    recovered = await state(db)
    assert len(recovered) == 3 and ids < {row.id for row in recovered}
    await worker._ingest_bill_actions(db, "\n".join(reversed(restored)), index)
    assert await state(db) == recovered
    assert len(await receipts(db)) == 1  # historical evidence survives recovery


async def test_duplicate_occurrence_loss_is_not_hidden_by_equal_total(action_db):
    db = action_db
    index = await seed(db)
    await worker._ingest_bill_actions(db, source() + "\n" + source(), index)
    before = await state(db)
    await worker._ingest_bill_actions(db, source() + "\n" + source("Different"), index)
    assert await state(db) == before
    assert (await receipts(db))[0]["missing_count"] == 1


async def test_empty_snapshot_and_new_session_preserve_prior_history(action_db):
    db = action_db
    index = await seed(db)
    await worker._ingest_bill_actions(db, source(), index)
    before = await state(db)
    await worker._ingest_bill_actions(db, "", index)
    assert await state(db) == before
    new_index = await seed(db, code="2027R")
    await worker._ingest_bill_actions(db, source(code="2027R"), new_index)
    assert len(await state(db)) == 2
    assert {row.id for row in before} < {row.id for row in await state(db)}
    assert await receipts(db) == []


async def test_never_observed_omission_has_no_completeness_proof(action_db):
    db = action_db
    index = await seed(db)
    # A first snapshot with only the latest action has no earlier baseline.
    # Acceptance cannot establish whether an older source row was omitted.
    await worker._ingest_bill_actions(db, source("Passed", "2025-04-01 15:00:00"), index)
    assert len(await state(db)) == 1 and await receipts(db) == []
    assert guard.missing_occurrences([], [{"action_description": "Passed"}]) == []


async def test_rejection_examples_bounded_without_weakening_counts(action_db):
    db = action_db
    index = await seed(db)
    incoming = [source(f"Observed {i}") for i in range(31)]
    await worker._ingest_bill_actions(db, "\n".join(incoming), index)
    await worker._ingest_bill_actions(db, incoming[-1], index)
    event = (await receipts(db))[0]
    assert event["missing_count"] == 30 and len(event["missing_examples"]) == 25
    assert len(await state(db)) == 31


async def test_recorded_23316_archive_accepts_one_row_targeted_correction(action_db):
    """BLR-09: one vanished row out of 23316 is a clerk correction, not truncation."""
    root = os.environ.get("ACTION_ARCHIVE_DIR")
    if not root:
        pytest.skip("ACTION_ARCHIVE_DIR not set; reuses recorded source files only")
    path = Path(root)
    rows = [r for r in worker._rows(worker._decode((path / "ChamberActions.txt").read_bytes())) if r[-1] == "2025R"]
    measures = [r for r in worker._rows(worker._decode((path / "LegislativeMeasures.txt").read_bytes())) if r[-1] == "2025R"]
    assert len(rows) == 23316 and len(measures) == 1928
    db = action_db
    index = await seed(db, names=tuple(r[-2] for r in measures))
    await worker._ingest_bill_actions(db, "\n".join("|".join(r) for r in rows), index)
    before = await state(db)
    await worker._ingest_bill_actions(db, "\n".join("|".join(r) for r in rows[1:]), index)
    after = await state(db)
    events = await receipts(db)
    corrections = [e for e in events if e.get("blr_rule") == "BLR-09"]
    rejections = [e for e in events if "evidence_key" in e and "prior_fingerprint" in e]
    evidence_path = os.environ.get("ACTION_COMPLETENESS_RESULT_PATH")
    if evidence_path:
        Path(evidence_path).write_text(json.dumps({
            "observed_at": datetime.now(UTC).isoformat(),
            "scenario": "Recorded 2025R archive after accepting all rows, then rows[1:] retaining newest timestamp",
            "accepted_before": len(before), "incoming_count": len(rows) - 1,
            "retained_after": len(after), "lost": len(before) - len(after),
            "surviving_identifiers_preserved": {r.id for r in after} < {r.id for r in before},
            "rejection_records": len(rejections),
            "targeted_correction_records": len(corrections),
            "missing_count": corrections[0]["missing_count"] if corrections else None,
            "source_sha256": hashlib.sha256((path / "ChamberActions.txt").read_bytes()).hexdigest(),
            "network_requests": 0, "production_writes": 0,
            "limit": "Observed-row deletion guard only. Never-observed omissions remain unknown.",
        }, indent=2) + "\n")
    assert len(before) == 23316 and len(after) == 23315
    assert {r.id for r in after} < {r.id for r in before}
    assert rejections == [] and len(corrections) == 1
    assert corrections[0]["missing_count"] == 1 and corrections[0]["added_count"] == 0


def test_snapshot_fingerprint_ignores_order_not_multiplicity():
    a, b = {"action_description": "One"}, {"action_description": "Two"}
    assert guard.snapshot_fingerprint([a, b]) == guard.snapshot_fingerprint([b, a])
    assert guard.snapshot_fingerprint([a, a, b]) != guard.snapshot_fingerprint([a, b])
