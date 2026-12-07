"""How often the ArkLeg workers poll: faster in the day, slower overnight.

The day runs 6 AM to 11 PM Central, when the legislature posts. Each worker
reads its two intervals from the environment, so a cadence can be slowed
without a deploy if ArkLeg pushes back.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime
from zoneinfo import ZoneInfo

logger = logging.getLogger(__name__)

_CT = ZoneInfo("America/Chicago")
DAY_START_HOUR = 6
DAY_END_HOUR = 23


def env_seconds(name: str, default: int, *, floor: int = 60) -> int:
    """An interval in seconds from the environment, never below ``floor``."""
    raw = os.environ.get(name, "").strip()
    if not raw:
        return default
    try:
        return max(floor, int(raw))
    except ValueError:
        logger.warning("%s=%r is not a whole number of seconds; using %s", name, raw, default)
        return default


def is_day(now: datetime | None = None) -> bool:
    t = (now or datetime.now(_CT)).astimezone(_CT)
    return DAY_START_HOUR <= t.hour < DAY_END_HOUR


def interval(day_seconds: int, night_seconds: int, now: datetime | None = None) -> int:
    return day_seconds if is_day(now) else night_seconds
