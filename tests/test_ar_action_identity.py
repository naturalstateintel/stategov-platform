"""AR full-refresh identity regressions; no database or network required."""
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy.dialects import postgresql

from legtrack_platform.workers import arkleg_ingester as worker


@pytest.fixture(scope="session", autouse=True)
def _migrations():
    """This module tests pure matching and a recording DB, not migrations."""


def action(**changes):
    return dict(bill_id=uuid4(), action_date=datetime(2026, 1, 1, tzinfo=UTC),
                chamber="H", action_code="Read", action_description="Read first time",
                arkleg_rcs=None, sequence=0, **changes)


def persisted(row):
    return dict(row, id=uuid4(), created_at=datetime(2026, 1, 2, tzinfo=UTC))


def test_unchanged_refresh_reuses_uuid_and_created_at():
    row = action()
    old = persisted(row)
    assert worker._reuse_action_identity([row], [old]) == [old]
    assert "id" not in row


def test_reorder_is_not_a_new_action():
    a = action()
    b = dict(a, sequence=1, action_description="Read second time")
    old_a, old_b = persisted(a), persisted(b)
    result = worker._reuse_action_identity([dict(b, sequence=0), dict(a, sequence=1)],
                                          [old_a, old_b])
    assert [r["id"] for r in result] == [old_b["id"], old_a["id"]]
    assert [r["sequence"] for r in result] == [0, 1]


def test_identical_occurrences_preserve_multiplicity_and_new_occurrence():
    a = action()
    old = [persisted(a), persisted(dict(a, sequence=1))]
    result = worker._reuse_action_identity([dict(a, sequence=i) for i in range(3)], old)
    assert [r["id"] for r in result[:2]] == [r["id"] for r in old]
    assert len({r["id"] for r in result}) == 3
    assert worker._reuse_action_identity([a], old)[0]["id"] == old[0]["id"]


@pytest.mark.parametrize("field,value", [
    ("bill_id", uuid4()), ("action_date", datetime(2026, 1, 3, tzinfo=UTC)),
    ("chamber", "S"), ("action_code", "Corrected"),
    ("action_description", "Corrected description"), ("arkleg_rcs", "123"),
])
def test_changed_source_content_gets_new_identity(field, value):
    a = action()
    old = persisted(a)
    result = worker._reuse_action_identity([dict(a, **{field: value})], [old])
    assert result[0]["id"] != old["id"]


def test_removed_source_action_is_not_carried_forward():
    a = action()
    b = dict(a, action_description="Removed", sequence=1)
    old_a, old_b = persisted(a), persisted(b)
    assert worker._reuse_action_identity([a], [old_a, old_b]) == [old_a]


@pytest.mark.parametrize("payload", ["", "bad|row", "1|H|HB|1|R|bad-date|Read|H||HB1|2026R",
    "1|H|HB|1|R|2026-01-01 12:00:00|Read|H||HB1|2026R"])
async def test_empty_or_invalid_snapshot_never_wipes(payload, monkeypatch):
    db = SimpleNamespace(execute=AsyncMock())
    wipe = AsyncMock()
    monkeypatch.setattr(worker, "_wipe_bill_actions", wipe)
    await worker._ingest_bill_actions(db, payload, {"_session_codes": {}})
    db.execute.assert_not_awaited()
    wipe.assert_not_awaited()


async def test_ingest_reuses_identity_and_scopes_lookup(monkeypatch):
    bid, sid = uuid4(), uuid4()
    source = "1|H|HB|1|Read|2026-01-01 12:00:00|Read first time|H||HB1|2026R"
    old = persisted(dict(action(), bill_id=bid,
                         action_date=worker._parse_dt("2026-01-01 12:00:00")))
    lookup = SimpleNamespace(mappings=lambda: SimpleNamespace(all=lambda: [old]))
    db = SimpleNamespace(execute=AsyncMock(side_effect=[lookup, None]))
    wipe, status, disposition = AsyncMock(), AsyncMock(), AsyncMock()
    monkeypatch.setattr(worker, "_wipe_bill_actions", wipe)
    monkeypatch.setattr(worker, "_refresh_bill_status", status)
    monkeypatch.setattr(worker, "_refresh_bill_disposition", disposition)

    async def validated(_db, rows, _sids):  # BLR replay has its own tests
        return [{**row, "validation_status": "clean"} for row in rows]

    monkeypatch.setattr(worker.blr_validator, "validate_incoming", validated)
    await worker._ingest_bill_actions(db, source,
                                     {"_session_codes": {"2026R": sid}, (sid, "HB1"): bid})
    lookup_sql = db.execute.await_args_list[0].args[0].compile(dialect=postgresql.dialect())
    assert "sessions.jurisdiction" in str(lookup_sql)
    assert "AR" in lookup_sql.params.values()
    insert = db.execute.await_args_list[1].args[0].compile(dialect=postgresql.dialect())
    assert insert.params["id_m0"] == old["id"]
    assert insert.params["created_at_m0"] == old["created_at"]
    wipe.assert_awaited_once_with(db, session_ids=[sid])
    status.assert_awaited_once_with(db, session_ids=[sid])
    disposition.assert_awaited_once_with(db, session_ids=[sid])


@pytest.mark.parametrize("bad", [
    "bad|row",  # truncated width
    "1|H|HB|1|Read|bad-date|Read|H||HB1|2027R",
    "1|H|HB|1|Read|2027-01-01 12:00:00|Read|H||HB2|2027R",  # unknown bill
    "1|H|HB|1|Read|2027-01-01 12:00:00|Read|H||HB1|UNKNOWN",
    "1|H|HB|1|Read|2027-01-01 12:00:00|Read||HB1|2027R",  # mixed valid schemas
])
async def test_mixed_partial_snapshot_is_rejected_before_any_io(bad):
    sid, bid = uuid4(), uuid4()
    good = "1|H|HB|1|Read|2027-01-01 12:00:00|Read|H||HB1|2027R"
    db = SimpleNamespace(execute=AsyncMock())
    await worker._ingest_bill_actions(db, good + "\n" + bad,
                                     {"_session_codes": {"2027R": sid}, (sid, "HB1"): bid})
    db.execute.assert_not_awaited()


async def test_explicit_empty_session_scope_never_wipes():
    db = SimpleNamespace(execute=AsyncMock())
    await worker._wipe_bill_actions(db, session_ids=[])
    db.execute.assert_not_awaited()
