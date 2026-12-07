"""Derive MS `scheduled_meetings` from the media module's hearing catalog.

Mississippi has no official calendar source during the interim (committee
rosters/agendas are a pre-2027 work item), but the media pipeline IS
recording hearings off YouTube — so during the interim, the recordings are
the schedule. This sync makes `/api/hearings?jurisdiction=MS` light up from
data the media module already holds:

  1. GET media-api `/api/modules/media/hearings?jurisdiction=MS` (public,
     paginated) — title, date, and the stable `ms-<video_id>` external id.
  2. UPSERT `scheduled_meetings` rows: jurisdiction='MS',
     `arkleg_meeting_id` = the media external id (the AR-historical column
     name holds a generic external key, same convention as
     `legislators.arkleg_member_id`), `meeting_date` = midnight Central
     (media dates are date-only; matches the MS spine's date anchoring),
     `description` = hearing title, `is_legislative` = true (the MS worker
     only ingests committee hearings + floor sessions). `committee_id` stays
     NULL — visible-unlinked, never silent — until MS committees exist.
  3. POST media-api `/internal/hearings/{id}/platform-link` (token-authed)
     for any media row not yet pointing at our meeting row, closing the
     media↔platform join from the platform side. Media never writes platform
     tables; platform writes media ONLY through that endpoint.

Runs inside the MS ingester's poll loop (same kill-switch); requires
`settings.media_api_url` + `settings.media_api_internal_token` — either
empty makes it a logged no-op so the dataset poll never depends on media.
"""

from __future__ import annotations

import logging
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert

from ..db import session_scope
from ..models import ScheduledMeeting

logger = logging.getLogger(__name__)

_MS_TZ = ZoneInfo("America/Chicago")

_PAGE_LIMIT = 200
_HTTP_TIMEOUT = 30.0


# ---------------------------------------------------------------------------
# Pure mapping
# ---------------------------------------------------------------------------


def meeting_row(hearing: dict[str, Any]) -> dict[str, Any] | None:
    """Map one media hearing-list item to a `scheduled_meetings` upsert row.

    Returns None (skip, never fake) when the external id or date is missing —
    both are required NOT NULL / natural-key inputs — or when the payload does
    not EXPLICITLY declare jurisdiction 'MS'. The explicit check is the
    deploy-skew guard: an older media-api ignores ?jurisdiction= and omits the
    field, so an un-upgraded server returns ALL states' hearings — without
    this check the sync would write Arkansas hearings as MS meetings.
    """
    if (hearing.get("jurisdiction") or "").strip().upper() != "MS":
        return None
    ext_id = (hearing.get("arkleg_hearing_id") or "").strip()
    raw_date = hearing.get("date")
    if not ext_id or not raw_date or len(ext_id) > 32:
        return None
    try:
        d = date.fromisoformat(str(raw_date)[:10])
    except ValueError:
        return None
    title = (hearing.get("title") or "").strip() or None
    return {
        "jurisdiction": "MS",
        "arkleg_meeting_id": ext_id,
        "meeting_date": datetime(d.year, d.month, d.day, tzinfo=_MS_TZ),
        "description": title,
        "is_legislative": True,
    }


# ---------------------------------------------------------------------------
# Media API client
# ---------------------------------------------------------------------------


async def _fetch_ms_hearings(
    client: httpx.AsyncClient, base_url: str
) -> list[dict[str, Any]]:
    """All MS hearings from the media module's public list, paginated."""
    out: list[dict[str, Any]] = []
    offset = 0
    while True:
        resp = await client.get(
            f"{base_url}/api/modules/media/hearings",
            params={"jurisdiction": "MS", "limit": _PAGE_LIMIT, "offset": offset},
        )
        resp.raise_for_status()
        body = resp.json()
        page = body.get("hearings") or []
        out.extend(page)
        offset += len(page)
        if not page or offset >= int(body.get("total") or 0):
            return out


async def _post_platform_link(
    client: httpx.AsyncClient,
    base_url: str,
    token: str,
    hearing_id: str,
    meeting_id: Any,
) -> bool:
    resp = await client.post(
        f"{base_url}/internal/hearings/{hearing_id}/platform-link",
        json={"platform_scheduled_meeting_id": str(meeting_id)},
        headers={"Authorization": f"Bearer {token}"},
    )
    resp.raise_for_status()
    return bool(resp.json().get("changed"))


# ---------------------------------------------------------------------------
# Sync
# ---------------------------------------------------------------------------


async def sync_ms_meetings(base_url: str, token: str) -> dict[str, int]:
    """One full sync pass. Returns counters (for logs/tests)."""
    counters = {"hearings": 0, "meetings_upserted": 0, "skipped": 0, "linked": 0}
    base_url = base_url.rstrip("/")

    async with httpx.AsyncClient(timeout=_HTTP_TIMEOUT) as client:
        hearings = await _fetch_ms_hearings(client, base_url)
        counters["hearings"] = len(hearings)
        if not hearings:
            return counters

        rows: list[dict[str, Any]] = []
        seen: set[str] = set()
        for h in hearings:
            row = meeting_row(h)
            if row is None or row["arkleg_meeting_id"] in seen:
                counters["skipped"] += row is None
                continue
            seen.add(row["arkleg_meeting_id"])
            rows.append(row)

        async with session_scope() as db:
            for row in rows:
                stmt = (
                    pg_insert(ScheduledMeeting.__table__)
                    .values(**row)
                    .on_conflict_do_update(
                        index_elements=["jurisdiction", "arkleg_meeting_id"],
                        set_={
                            "meeting_date": row["meeting_date"],
                            "description": row["description"],
                        },
                    )
                )
                await db.execute(stmt)
            counters["meetings_upserted"] = len(rows)

            id_map = {
                ext: mid
                for ext, mid in (
                    await db.execute(
                        select(
                            ScheduledMeeting.arkleg_meeting_id, ScheduledMeeting.id
                        ).where(ScheduledMeeting.jurisdiction == "MS")
                    )
                ).all()
            }

        # Close the join from the platform side: link any media row that isn't
        # already pointing at our meeting. Failures are per-row and non-fatal —
        # the next poll retries (the media field is the convergence check).
        for h in hearings:
            ext = (h.get("arkleg_hearing_id") or "").strip()
            mid = id_map.get(ext)
            if mid is None:
                continue
            if str(h.get("platform_scheduled_meeting_id") or "") == str(mid):
                continue
            try:
                await _post_platform_link(
                    client, base_url, token, str(h["hearing_id"]), mid
                )
                counters["linked"] += 1
            except Exception:
                logger.exception(
                    "ms meetings sync: platform-link failed for media hearing %s",
                    h.get("hearing_id"),
                )

    return counters


async def sync_ms_meetings_if_configured(settings: Any) -> None:
    """Failure-isolated entry point for the MS ingester poll loop."""
    if not settings.media_api_url or not settings.media_api_internal_token:
        logger.info(
            "ms meetings sync: media_api_url/internal_token unset; skipping"
        )
        return
    try:
        counters = await sync_ms_meetings(
            settings.media_api_url, settings.media_api_internal_token
        )
        logger.info(
            "ms meetings sync: %d media hearings -> %d meetings upserted "
            "(%d skipped), %d newly linked",
            counters["hearings"],
            counters["meetings_upserted"],
            counters["skipped"],
            counters["linked"],
        )
    except Exception:
        logger.exception("ms meetings sync failed (dataset poll unaffected)")
