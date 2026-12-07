"""Opt-in local full-migration regression. No production connections or sends.

AR_ACTION_TEST_DSN must select ar_action_audit_test on loopback. Unlike the
minimal-schema rollover suite, this suite runs every real Alembic migration.
"""
import os
from pathlib import Path
from uuid import uuid4

import pytest
import pytest_asyncio
from alembic.config import Config
from sqlalchemy import insert, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from alembic import command
from legtrack_platform.config import get_settings
from legtrack_platform.models import Bill, Session
from legtrack_platform.workers.alert_events import emit_action_added_events
from legtrack_platform.workers.arkleg_ingester import _ingest_bill_actions


def local_dsn():
    dsn = os.environ.get("AR_ACTION_TEST_DSN")
    if not dsn:
        pytest.skip("AR_ACTION_TEST_DSN not set")
    url = make_url(dsn)
    assert url.host in {"127.0.0.1", "localhost"}
    assert url.database in {"ar_action_audit_test", "audit_completeness"}
    assert not url.query  # no alternate host/socket through query parameters
    return dsn


@pytest.fixture(scope="session", autouse=True)
def _migrations():
    dsn = local_dsn()
    previous = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = dsn
    get_settings.cache_clear()
    try:
        root = Path(__file__).resolve().parent.parent
        cfg = Config(str(root / "alembic.ini"))
        cfg.set_main_option("script_location", str(root / "alembic"))
        command.upgrade(cfg, "head")
    finally:
        if previous is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = previous
        get_settings.cache_clear()


@pytest_asyncio.fixture
async def full_db():
    engine = create_async_engine(local_dsn())
    try:
        async with AsyncSession(engine) as db:
            yield db
            await db.rollback()
    finally:
        await engine.dispose()


@pytest.mark.parametrize("width", [10, 11])
async def test_missing_final_action_preserves_rollup_pending_review(full_db, width, monkeypatch):
    db = full_db
    async def no_storage(*args, **kwargs):
        return None
    from legtrack_platform.workers import action_completeness
    monkeypatch.setattr(action_completeness.storage, "put_bytes", no_storage)
    index = {"_session_codes": {}}
    bids = {}
    for code, jurisdiction, year in [("2027R", "AR", 2027), ("2025R", "AR", 2025),
                                      ("MS2026", "MS", 2026)]:
        sid = uuid4()
        await db.execute(insert(Session).values(id=sid, code=code, jurisdiction=jurisdiction,
                         year=year, session_type="regular", name="Synthetic schema test"))
        index["_session_codes"][code] = sid
        for number in [1, 2]:
            bid = uuid4()
            bids[(code, number)] = bid
            index[(sid, f"HB{number}")] = bid
            await db.execute(insert(Bill).values(id=bid, session_id=sid, bill_id=f"HB{number}",
                             chamber="H", bill_type="HB", bill_number=number,
                             status="Historical sentinel", disposition="enacted"))
    uid = uuid4()
    await db.execute(text("INSERT INTO users(id,clerk_user_id) VALUES (:id,:clerk)"),
                     {"id": uid, "clerk": "synthetic-" + str(uid)})
    await db.execute(text("INSERT INTO tracked_bills(user_id,bill_id) VALUES (:uid,:bid)"),
                     {"uid": uid, "bid": bids[("2027R", 2)]})

    def source(number):
        fields = ["1", "H", "HB", str(number), "Read", "2027-01-01 12:00:00",
                  "Signed by the Governor"]
        return "|".join(fields + (["H"] if width == 11 else [])
                        + ["", f"HB{number}", "2027R"])

    async def state(bid):
        return (await db.execute(text("SELECT status,last_action_date,disposition FROM bills "
                                       "WHERE id=:bid"), {"bid": bid})).one()

    sentinels = {bid: await state(bid) for (code, _), bid in bids.items() if code != "2027R"}
    await _ingest_bill_actions(db, source(1) + "\n" + source(2), index)
    assert await emit_action_added_events(db) == 1
    removed_bid = bids[("2027R", 2)]
    assert (await state(removed_bid)).disposition == "enacted"
    last_accepted = await state(removed_bid)
    await _ingest_bill_actions(db, source(1), index)
    assert await emit_action_added_events(db) == 0
    assert await state(removed_bid) == last_accepted
    assert (await state(bids[("2027R", 1)])).disposition == "enacted"
    assert {bid: await state(bid) for bid in sentinels} == sentinels
    await _ingest_bill_actions(db, source(1), index)
    assert await emit_action_added_events(db) == 0
    assert await state(removed_bid) == last_accepted
    assert (await db.execute(text("SELECT count(*) FROM anomalies WHERE "
                                  "rule='source_snapshot_rejected' AND payload->>'missing_count'='1'"))).scalar_one() == 1
