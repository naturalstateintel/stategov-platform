"""A failed optional job must not erase or abort a successfully ingested poll."""
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from sqlalchemy import text

from legtrack_platform import account_purge
from legtrack_platform.config import get_settings
from legtrack_platform.workers import alert_events, arkleg_committee_roster, arkleg_ingester


@pytest.mark.parametrize("stage", ["html", "documents", "rosters", "purge", "fiscal", "topics"])
async def test_optional_database_failure_preserves_poll(db, monkeypatch, stage):
    monkeypatch.setenv("ARKLEG_FTP_PASSWORD", "isolated-test-placeholder")
    monkeypatch.setenv("ARKLEG_FTP_TLS_SPKI_PIN", "isolated-test-placeholder")
    get_settings.cache_clear()
    worker = arkleg_ingester
    files = {name: b"" for name in worker.FILES_TO_SYNC}
    title = f"Replay isolation {uuid4()}"
    measure = ["S", "SB", "615", title] + [""] * 9 + ["2025-04-02", "", "", "SB615", "2099R"]
    files["LegislativeMeasures.txt"] = "|".join(measure).encode("utf-16")
    files["ChamberActions.txt"] = "1|S|SB|615||2025-04-08 16:34:57|Motion to Expunge the Vote by which SB615 failed. Motion Carried.|S||SB615|2099R".encode("utf-16")

    class FTP:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def cwd(self, path):
            assert path == "/Session Information"

    @asynccontextmanager
    async def session():
        yield db

    async def fail(*args, **kwargs):
        # Real SQL failure leaves the PostgreSQL transaction aborted unless
        # the optional stage owns a savepoint.
        await db.execute(text("SELECT 1 / 0"))

    monkeypatch.setattr(worker, "session_scope", session)
    monkeypatch.setattr(worker.arkleg_ftp, "connect", lambda **kw: FTP())
    monkeypatch.setattr(worker.arkleg_ftp, "fetch", lambda ftp, name: files[name])
    monkeypatch.setattr(worker, "_ingest_html_agendas", fail if stage == "html" else AsyncMock())
    monkeypatch.setattr(worker, "_ingest_meeting_document_texts", fail if stage == "documents" else AsyncMock())
    monkeypatch.setattr(arkleg_committee_roster, "ingest_committee_rosters", fail if stage == "rosters" else AsyncMock())
    monkeypatch.setattr(account_purge, "sweep_deleted_accounts", fail if stage == "purge" else AsyncMock())
    if stage == "topics":
        fail.__name__ = "emit_topic_match_events"
        monkeypatch.setattr(alert_events, "emit_topic_match_events", fail)
    monkeypatch.setattr(worker, "dispatch_pending_alerts", AsyncMock())
    monkeypatch.setattr(worker, "run_anomaly_detectors", AsyncMock())
    monkeypatch.setattr(worker.arkleg_bill_pdf, "run_pass", AsyncMock())
    fiscal = AsyncMock(side_effect=RuntimeError("upstream unavailable") if stage == "fiscal" else None)
    monkeypatch.setattr(worker.arkleg_fiscal_impacts, "run_pass", fiscal)
    try:
        await worker.poll_once()
        fiscal.assert_awaited_once()
        assert (await db.execute(text("SELECT count(*) FROM bill_actions ba JOIN bills b ON b.id=ba.bill_id WHERE b.title=:title AND ba.action_description LIKE 'Motion to Expunge%'"), {"title": title})).scalar_one() == 1
        assert (await db.execute(text("SELECT status FROM bills WHERE title=:title"), {"title": title})).scalar_one().startswith("Motion to Expunge")
    finally:
        get_settings.cache_clear()
