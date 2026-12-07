"""A regressive cumulative snapshot needs review before removing newer facts."""
from datetime import UTC, datetime
from uuid import uuid4

from sqlalchemy import insert, select

from legtrack_platform.models import Bill, BillAction, Session
from legtrack_platform.workers.arkleg_ingester import _ingest_bill_actions


async def test_stale_snapshot_cannot_remove_newer_actions(db):
    sid, bid = uuid4(), uuid4()
    await db.execute(insert(Session).values(id=sid, code=f"test-{sid.hex[:8]}", year=2025,
                     name="Synthetic fault", session_type="regular", jurisdiction="AR"))
    await db.execute(insert(Bill).values(id=bid, session_id=sid, bill_id="SB615", chamber="S", bill_type="SB", bill_number=615))
    index = {"_session_codes": {"2025R": sid}, (sid, "SB615"): bid}
    old = "1|S|B|615||2025-04-08 16:31:39|Read the third time and failed.|S|952|SB615|2025R"
    new = "2|S|B|615||2025-04-08 16:34:57|Motion to Expunge the Vote by which SB615 failed. Motion Carried.|S||SB615|2025R"
    await _ingest_bill_actions(db, old + "\n" + new, index)
    before = set((await db.execute(select(BillAction.id).where(BillAction.bill_id == bid))).scalars())
    await _ingest_bill_actions(db, old, index)
    after = set((await db.execute(select(BillAction.id).where(BillAction.bill_id == bid))).scalars())
    assert after == before
    assert (await db.execute(select(Bill.last_action_date).where(Bill.id == bid))).scalar_one() == datetime(2025, 4, 8, 21, 34, 57, tzinfo=UTC)
