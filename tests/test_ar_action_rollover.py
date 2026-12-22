"""Real PostgreSQL regression, opt-in isolated local synthetic database only.

Set AR_ACTION_TEST_DSN to postgresql+asyncpg://...@127.0.0.1:PORT/ar_action_audit_test.
Uses a unique temporary schema, never production data or shared migration tables.
"""
import os
from uuid import uuid4

import pytest
import pytest_asyncio
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from legtrack_platform.workers.alert_events import emit_action_added_events
from legtrack_platform.workers.arkleg_ingester import _ingest_bill_actions


@pytest.fixture(scope="session", autouse=True)
def _migrations():
    """Minimal isolated schema, not application migrations."""


@pytest_asyncio.fixture
async def isolated_db():
    dsn = os.environ.get("AR_ACTION_TEST_DSN")
    if not dsn:
        pytest.skip("AR_ACTION_TEST_DSN not set; requires isolated local PostgreSQL")
    url = make_url(dsn)
    assert url.host in {"127.0.0.1", "localhost"}
    assert url.database in {"ar_action_audit_test", "audit_completeness"}
    schema = "action_test_" + uuid4().hex
    engine = create_async_engine(dsn, connect_args={"server_settings": {"search_path": schema}})
    try:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'CREATE SCHEMA "{schema}"')
            for ddl in [
                "CREATE TABLE bill_action_import_baselines (action_id uuid PRIMARY KEY)",
                "CREATE TABLE sessions (id uuid PRIMARY KEY, jurisdiction text NOT NULL, code text)",
                "CREATE TABLE bills (id uuid PRIMARY KEY, session_id uuid REFERENCES sessions, "
                "status text, disposition text, last_action_date timestamptz, bill_id text, "
                "chamber varchar(8), bill_type varchar(8), introduced_date date)",
                "CREATE TABLE bill_actions (id uuid PRIMARY KEY, bill_id uuid REFERENCES bills, "
                "action_date timestamptz NOT NULL, chamber varchar(8), action_code varchar(32), "
                "action_description text, sequence integer NOT NULL, arkleg_rcs varchar(32), "
                "validation_status varchar(16) NOT NULL DEFAULT 'clean', "
                "created_at timestamptz NOT NULL DEFAULT now(), UNIQUE(bill_id,action_date,sequence))",
                "CREATE TABLE bill_watchers (bill_id uuid, user_id uuid, tenant_key text, "
                "subscription_item_id uuid, watcher_since timestamptz)",
                "CREATE TABLE alert_events (id uuid PRIMARY KEY, user_id uuid, tenant_key text, "
                "subscription_item_id uuid, bill_id uuid, event_type text, payload jsonb, "
                "created_at timestamptz)",
                "CREATE TABLE anomalies (id uuid PRIMARY KEY DEFAULT gen_random_uuid(), "
                "jurisdiction text, rule varchar(64), "
                "surfaced_at timestamptz DEFAULT now(), payload jsonb)",
                # BLR validation reads these (workers/blr_validator.py).
                "CREATE TABLE amendments (bill_id uuid, chamber varchar(8), "
                "amendment_number varchar(32))",
                "CREATE TABLE roll_call_votes (bill_id uuid, chamber varchar(8), "
                "arkleg_rcs varchar(32), yeas int, nays int, present int, non_voting int, "
                "excused int)",
                "CREATE TABLE editorial_overlays (target_id uuid, target_type text, "
                "overlay_kind text, status text, expires_at timestamptz)",
                "CREATE TABLE bill_action_quarantine (id uuid PRIMARY KEY "
                "DEFAULT gen_random_uuid(), action_id uuid NOT NULL, bill_id uuid NOT NULL, "
                "rule varchar(8) NOT NULL, detail text, status varchar(16) NOT NULL, "
                "polls_seen int NOT NULL DEFAULT 1, suspect_row jsonb NOT NULL, "
                "prior_state jsonb, candidate_bills jsonb, anomaly_id uuid, "
                "first_seen_at timestamptz, last_seen_at timestamptz, "
                "resolved_at timestamptz, resolution text)",
            ]:
                await conn.exec_driver_sql(ddl)
        async with AsyncSession(engine) as db:
            yield db
            await db.rollback()
    finally:
        async with engine.begin() as conn:
            await conn.exec_driver_sql(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
        await engine.dispose()


async def seed(db):
    sessions = {code: uuid4() for code in ("2025R", "2026F", "2027R", "MS2026")}
    bills = {code: uuid4() for code in sessions}
    for code, sid in sessions.items():
        await db.execute(text("INSERT INTO sessions (id,jurisdiction,code) "
                              "VALUES (:sid,:juris,:code)"),
                         {"sid": sid, "juris": "MS" if code.startswith("MS") else "AR",
                          "code": code})
        await db.execute(text("INSERT INTO bills "
                              "(id,session_id,status,disposition,bill_id,chamber,bill_type) "
                              "VALUES (:bid,:sid,'Historical','historical','HB1','H','HB')"),
                         {"bid": bills[code], "sid": sid})
        if code != "2027R":
            await db.execute(text("INSERT INTO bill_actions "
                                  "(id,bill_id,action_date,action_description,sequence) "
                                  "VALUES (:id,:bid,'2025-01-01','Historical',0)"),
                             {"id": uuid4(), "bid": bills[code]})
    await db.execute(text("INSERT INTO bill_watchers VALUES (:bid,:uid,NULL,NULL,now())"),
                     {"bid": bills["2027R"], "uid": uuid4()})
    index = {"_session_codes": {k: v for k, v in sessions.items() if not k.startswith("MS")}}
    index.update({(sid, "HB1"): bills[code] for code, sid in sessions.items()})
    return bills, index


def source(description="Read", width=11):
    fields = ["1", "H", "HB", "1", "Stamp", "2027-01-01 12:00:00", description]
    if width == 11:
        fields.append("S")  # action chamber differs from bill chamber
    return "|".join([*fields, "123", "HB1", "2027R"])


async def history(db, bids):
    return (await db.execute(text(
        "SELECT ba.id,ba.bill_id,ba.created_at,b.status,b.disposition "
        "FROM bill_actions ba JOIN bills b ON b.id=ba.bill_id "
        "WHERE ba.bill_id=ANY(CAST(:ids AS uuid[])) ORDER BY ba.id"
    ), {"ids": bids})).all()


@pytest.mark.parametrize("width", [10, 11])
async def test_rollover_replay_holds_removals_and_corrections_for_review(isolated_db, width, monkeypatch):
    db = isolated_db
    async def no_storage(*args, **kwargs):
        return None
    from legtrack_platform.workers import action_completeness
    monkeypatch.setattr(action_completeness.storage, "put_bytes", no_storage)
    bills, index = await seed(db)
    historical_ids = [bid for code, bid in bills.items() if code != "2027R"]
    before = await history(db, historical_ids)
    await _ingest_bill_actions(db, source(width=width), index)
    assert await emit_action_added_events(db) == 1
    original = await history(db, [bills["2027R"]])
    chamber, rcs = (await db.execute(text("SELECT chamber,arkleg_rcs FROM bill_actions "
                                          "WHERE bill_id=:id"), {"id": bills["2027R"]})).one()
    assert chamber == ("S" if width == 11 else None)
    assert rcs == "123"
    await _ingest_bill_actions(db, source(width=width), index)
    assert await emit_action_added_events(db) == 0
    assert await history(db, [bills["2027R"]]) == original
    # New action, same timestamp and different text: exactly one new event.
    await _ingest_bill_actions(db, source(width=width) + "\n" + source("Passed", width), index)
    assert await emit_action_added_events(db) == 1
    passed_id = (await db.execute(text("SELECT id FROM bill_actions "
                                      "WHERE action_description='Passed'"))).scalar_one()
    # Even a syntactically valid source cannot silently remove observed facts.
    complete = await history(db, [bills["2027R"]])
    await _ingest_bill_actions(db, source("Passed", width), index)
    assert await emit_action_added_events(db) == 0
    remaining = await history(db, [bills["2027R"]])
    assert remaining == complete and passed_id in {r.id for r in remaining}
    # A proposed correction remains held, with an audit record for review.
    await _ingest_bill_actions(db, source("Corrected", width), index)
    assert await emit_action_added_events(db) == 0
    assert await history(db, [bills["2027R"]]) == complete
    # Count held snapshots only: the validator also flags these rows as future-dated
    # (BLR-07) until 2027-01-01, so an unfiltered count would change with the clock.
    assert (await db.execute(text("SELECT count(*) FROM anomalies WHERE "
                                  "rule='source_snapshot_rejected'"))).scalar_one() == 2
    assert await history(db, historical_ids) == before
    assert len(before) == 3  # AR2025, AR2026, MS all retained byte-for-byte here.


async def test_repeated_occurrences_and_invalid_partial_input(isolated_db):
    db = isolated_db
    bills, index = await seed(db)
    await _ingest_bill_actions(db, source() + "\n" + source(), index)
    assert await emit_action_added_events(db) == 2
    before = await history(db, list(bills.values()))
    await _ingest_bill_actions(db, source() + "\n" + source(), index)
    assert await emit_action_added_events(db) == 0
    assert await history(db, list(bills.values())) == before
    for invalid in ("", source() + "\nbroken|row", source() + "\n" + source(width=10),
                    source() + "\n" + source().replace("HB1|2027R", "HB2|2027R")):
        await _ingest_bill_actions(db, invalid, index)
        assert await history(db, list(bills.values())) == before
        assert await emit_action_added_events(db) == 0
