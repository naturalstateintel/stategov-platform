"""Reconcile public capture evidence with a positive SLIQ flag, never write an end time."""

import asyncio
import logging
import time
from datetime import UTC, datetime
from typing import Literal

import httpx
from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .config import get_settings
from .live_hearings import AR_TZ

logger = logging.getLogger(__name__)


class Observation(BaseModel):
    model_config = ConfigDict(strict=True, allow_inf_nan=False)
    source_at: float
    speech_at: float
    sound_at: float
    picture_at: float
    pcm_at: float = 0
    media_at: float
    agenda_at: float
    closing: bool
    blank_since: float
    samples: int = Field(ge=0)
    health: Literal["unknown", "active", "blank", "stalled", "unavailable"]


class Decision(BaseModel):
    status: Literal["live", "uncertain", "likely_ended"]
    reason: str
    last_speech_at: datetime | None = None
    evidence: Observation | None = None


def decide(raw: dict | None, current: dict | None, now: datetime) -> Decision:
    stamp = now.timestamp()
    try:
        agenda = datetime.fromisoformat((current or {})["start_time"]).replace(tzinfo=AR_TZ).timestamp()
    except (KeyError, TypeError, ValueError):
        agenda = 0
    recent_item = 0 <= stamp - agenda <= 300
    try:
        a = Observation.model_validate(raw)
        times = (a.pcm_at, a.source_at, a.speech_at, a.sound_at, a.picture_at, a.media_at,
                 a.agenda_at, a.blank_since)
        if min(times) < 0 or max(times) > stamp + 5 or stamp - a.source_at > 30:
            raise ValueError
    except (ValidationError, ValueError):
        return Decision(status="live" if recent_item else "uncertain",
                        reason="agenda" if recent_item else "capture_unavailable")

    def result(status, reason):
        return Decision(status=status, reason=reason, evidence=a,
                        last_speech_at=datetime.fromtimestamp(a.speech_at, UTC) if a.speech_at else None)

    latest = max(agenda, a.agenda_at, a.speech_at, a.sound_at)
    if stamp - latest <= 90 or recent_item:
        return result("live", "recent_activity")
    if stamp - a.media_at > 75 or a.health in ("unknown", "stalled", "unavailable"):
        return result("uncertain", "media_unverified")
    if (a.health == "blank" and a.closing and a.speech_at > 0 and a.samples >= 5
            and a.blank_since >= max(latest, a.picture_at)
            and a.media_at - a.blank_since >= 300):
        return result("likely_ended", "closing_and_blank_media")
    if a.health == "active" and stamp - a.picture_at <= 75 and not a.closing:
        return result("live", "picture")
    return result("uncertain", "quiet")


# One bounded metadata-only read for all rooms. Never fetch transcripts per viewer.
_cache: dict = {}
_expires = 0.0
_lock = asyncio.Lock()


async def observations() -> dict:
    global _cache, _expires
    async with _lock:
        if time.monotonic() >= _expires:
            settings = get_settings()
            base = settings.live_state_url or settings.live_activity_base_url
            if not base:
                return {}
            try:
                async with asyncio.timeout(1.5), httpx.AsyncClient() as client:
                    response = await client.get(base.rstrip("/") + "/api/activity")
                    response.raise_for_status()
                    data = response.json()
                    _cache = data if isinstance(data, dict) else {}
            except (TimeoutError, httpx.HTTPError, ValueError):
                if _cache:
                    logger.warning("Hearing activity feed unavailable")
                _cache = {}
            _expires = time.monotonic() + 12
        return _cache
