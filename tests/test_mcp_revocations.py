"""Synthetic delivery failures must not reopen a membership or lose its cutoff."""

from contextlib import asynccontextmanager

import httpx
import pytest
from sqlalchemy import text

from legtrack_platform import mcp_revocations as queue
from legtrack_platform.workers import arkleg_ingester


async def test_retry_preserves_cutoff_and_scope(db, monkeypatch):
    settings = queue.get_settings()
    monkeypatch.setattr(settings, "entitlements_url", "https://entitlements.test")
    monkeypatch.setattr(settings, "entitlements_service_token", "synthetic")
    monkeypatch.setattr(settings, "mcp_revocation_token", "r" * 40)
    sent = []

    async def post(self, url, **kwargs):
        assert url == "https://entitlements.test/v1/mcp/revoke-through"
        assert kwargs["headers"]["Authorization"] == "Bearer " + "r" * 40
        sent.append(kwargs["json"])
        return httpx.Response(503 if len(sent) == 1 else 204)

    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await db.execute(text("DELETE FROM mcp_revocations"))
    await queue.enqueue(db, org="org_old", user="user_removed", removed_at=1700000000)
    with monkeypatch.context() as missing:
        missing.setattr(settings, "mcp_revocation_token", "")
        await queue.dispatch(db)
        assert not sent
    await queue.dispatch(db)
    assert (await db.execute(text("SELECT attempts FROM mcp_revocations"))).scalar_one() == 1
    await db.execute(text("UPDATE mcp_revocations SET next_attempt=now()"))
    await queue.dispatch(db)
    assert sent[0] == sent[1] == {
        "org": "org_old", "user": "user_removed", "through": "2023-11-14T22:13:20+00:00",
    }
    assert not (await db.execute(text("SELECT 1 FROM mcp_revocations"))).first()
    await queue.enqueue(db, user="user_deleted")
    await queue.enqueue(db, org="org_deleted")
    await queue.dispatch(db)
    assert sent[2]["org"] is None and sent[3]["user"] is None
    assert not (await db.execute(text("SELECT 1 FROM mcp_revocations"))).first()


@pytest.mark.parametrize("fast", [False, True])
async def test_scheduled_poll_retries_even_if_ingest_fails(db, monkeypatch, fast):
    """Railway invokes --once. A failed poll must not undo a queued retry."""
    settings = queue.get_settings()
    monkeypatch.setattr(settings, "entitlements_url", "https://entitlements.test")
    monkeypatch.setattr(settings, "mcp_revocation_token", "r" * 40)
    calls = []

    @asynccontextmanager
    async def session():
        yield db

    async def post(self, url, **kwargs):
        calls.append("dispatch")
        return httpx.Response(503 if len(calls) == 1 else 204)

    async def poll(*, full):
        assert full is not fast
        calls.append("poll")
        if len(calls) == 2:
            raise RuntimeError("source down")

    monkeypatch.setattr(arkleg_ingester, "session_scope", session)
    monkeypatch.setattr(arkleg_ingester, "poll_once", poll)
    monkeypatch.setattr(httpx.AsyncClient, "post", post)
    await db.execute(text("DELETE FROM mcp_revocations"))
    await queue.enqueue(db, org="org_scheduled", user="user_removed")
    argv = ["--once", "--fast"] if fast else ["--once"]
    with pytest.raises(RuntimeError, match="source down"):
        await arkleg_ingester.main(argv)
    assert calls == ["dispatch", "poll"]
    assert (await db.execute(text("SELECT attempts FROM mcp_revocations"))).scalar_one() == 1
    await db.execute(text("UPDATE mcp_revocations SET next_attempt=now()"))
    await arkleg_ingester.main(argv)
    assert calls == ["dispatch", "poll", "dispatch", "poll"]
    assert not (await db.execute(text("SELECT 1 FROM mcp_revocations"))).first()


async def test_scheduled_dispatch_error_does_not_skip_poll(monkeypatch):
    def fail():
        raise RuntimeError("queue unavailable")

    polls = []

    async def poll(*, full):
        polls.append(full)

    monkeypatch.setattr(arkleg_ingester, "session_scope", fail)
    monkeypatch.setattr(arkleg_ingester, "poll_once", poll)
    await arkleg_ingester.main(["--once"])
    assert polls == [True]
