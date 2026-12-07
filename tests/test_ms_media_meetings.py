"""MS meetings sync — media hearing catalog → platform scheduled_meetings.

Pure mapper tests + a DB round-trip with the media HTTP layer stubbed. The
load-bearing properties: the upsert is idempotent on the (jurisdiction,
arkleg_meeting_id) natural key, re-runs don't churn meeting UUIDs (the media
backlink would dangle), and only media rows not already linked get a
platform-link callback.
"""

from __future__ import annotations

import uuid
from datetime import datetime
from zoneinfo import ZoneInfo

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform.models import ScheduledMeeting
from legtrack_platform.workers.ms_media_meetings import meeting_row

_MS_TZ = ZoneInfo("America/Chicago")


def _hearing(
    ext: str, *, title="MS Finance", date="2026-03-30", linked=None, jurisdiction="MS"
):
    return {
        "hearing_id": str(uuid.uuid4()),
        "arkleg_hearing_id": ext,
        "title": title,
        "date": date,
        "platform_scheduled_meeting_id": linked,
        "jurisdiction": jurisdiction,
    }


# ---------------------------------------------------------------------------
# Pure mapper
# ---------------------------------------------------------------------------


def test_meeting_row_maps_media_hearing() -> None:
    row = meeting_row(_hearing("ms-abc123XYZ-_"))
    assert row == {
        "jurisdiction": "MS",
        "arkleg_meeting_id": "ms-abc123XYZ-_",
        "meeting_date": datetime(2026, 3, 30, tzinfo=_MS_TZ),  # midnight Central
        "description": "MS Finance",
        "is_legislative": True,
    }


def test_meeting_row_requires_explicit_ms_jurisdiction() -> None:
    """Deploy-skew guard: an old media-api ignores ?jurisdiction= and returns
    every state's hearings WITHOUT a jurisdiction field — those must be
    skipped, or AR hearings would be written as MS meetings."""
    h = _hearing("ms-x")
    del h["jurisdiction"]  # old-API payload shape
    assert meeting_row(h) is None
    assert meeting_row(_hearing("sliq-123", jurisdiction="AR")) is None
    assert meeting_row(_hearing("ms-x", jurisdiction="ms")) is not None


def test_meeting_row_skips_unusable_rows() -> None:
    assert meeting_row(_hearing("")) is None  # no external id
    assert meeting_row(_hearing("ms-x", date=None)) is None  # no date
    assert meeting_row(_hearing("ms-x", date="not-a-date")) is None
    assert meeting_row(_hearing("x" * 33)) is None  # exceeds String(32)
    # Untitled hearing still maps (description nullable).
    assert meeting_row(_hearing("ms-x", title=""))["description"] is None


# ---------------------------------------------------------------------------
# DB round trip (stubbed HTTP)
# ---------------------------------------------------------------------------


async def test_sync_upserts_meetings_and_links_only_unlinked(
    db: AsyncSession, monkeypatch
) -> None:
    """Two passes against the (transaction-rolled-back) test DB: the second
    pass must not churn meeting UUIDs, and must skip the already-linked row."""
    import legtrack_platform.workers.ms_media_meetings as mod

    run = uuid.uuid4().hex[:10]
    ext_a, ext_b = f"ms-a{run}"[:32], f"ms-b{run}"[:32]
    hearings = [_hearing(ext_a, title="Finance"), _hearing(ext_b, title="MS Senate Floor")]
    linked: list[tuple[str, str]] = []

    async def _fake_fetch(client, base_url):
        return hearings

    async def _fake_link(client, base_url, token, hearing_id, meeting_id):
        linked.append((hearing_id, str(meeting_id)))
        return True

    class _NoopClient:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

    monkeypatch.setattr(mod, "_fetch_ms_hearings", _fake_fetch)
    monkeypatch.setattr(mod, "_post_platform_link", _fake_link)
    monkeypatch.setattr(mod.httpx, "AsyncClient", lambda **kw: _NoopClient())

    # Route the worker's session_scope at the test transaction.
    class _Scope:
        async def __aenter__(self):
            return db

        async def __aexit__(self, *a):
            await db.flush()
            return False

    monkeypatch.setattr(mod, "session_scope", lambda: _Scope())

    counters = await mod.sync_ms_meetings("http://media.test", "tok")
    assert counters["meetings_upserted"] == 2
    assert counters["linked"] == 2

    ids = {
        ext: mid
        for ext, mid in (
            await db.execute(
                select(ScheduledMeeting.arkleg_meeting_id, ScheduledMeeting.id).where(
                    ScheduledMeeting.arkleg_meeting_id.in_([ext_a, ext_b])
                )
            )
        ).all()
    }
    assert set(ids) == {ext_a, ext_b}
    meeting = (
        await db.execute(
            select(ScheduledMeeting).where(
                ScheduledMeeting.arkleg_meeting_id == ext_a
            )
        )
    ).scalar_one()
    assert meeting.jurisdiction == "MS"
    assert meeting.is_legislative is True
    assert meeting.committee_id is None  # visible-unlinked until MS committees
    assert meeting.meeting_date == datetime(2026, 3, 30, tzinfo=_MS_TZ)

    # Second pass: media now reports row A linked; only B should re-link, and
    # the meeting UUIDs must be stable.
    hearings[0]["platform_scheduled_meeting_id"] = str(ids[ext_a])
    linked.clear()
    counters = await mod.sync_ms_meetings("http://media.test", "tok")
    assert counters["meetings_upserted"] == 2  # idempotent upsert
    assert [h for h, _ in linked] == [hearings[1]["hearing_id"]]

    ids_after = {
        ext: mid
        for ext, mid in (
            await db.execute(
                select(ScheduledMeeting.arkleg_meeting_id, ScheduledMeeting.id).where(
                    ScheduledMeeting.arkleg_meeting_id.in_([ext_a, ext_b])
                )
            )
        ).all()
    }
    assert ids_after == ids  # stable UUIDs — the media backlink never dangles
