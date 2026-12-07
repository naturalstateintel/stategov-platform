"""The Square's OpenRouter key balance, written by the docket-ingester.

The ingester holds the key, so it reads the balance from OpenRouter's key
endpoint (a GET that spends nothing) after every run and upserts one
``local_key_balances`` row per key role. ``GET /api/docket/health`` reads the
row, so the web service never needs the key.

A row is **stale** once it is older than ``stale_after_seconds``: twice the
ingest interval, written by the ingester because the web service cannot see
that interval. Health counts a key ok only when its row is fresh, readable and
not low (``docs/docket-health.md`` section 7).

Writing the row is bookkeeping, like a heartbeat: it never stops or fails the
ingest run, and a failed write is only logged. Nothing here logs the key or a
request that carries it.
"""

from __future__ import annotations

import logging
import os
from datetime import datetime

import httpx
from sqlalchemy import Boolean, DateTime, Float, Integer, String, Text
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from ..config import get_settings
from ..db import Base, sessionmaker
from ..models import _updated_at

log = logging.getLogger(__name__)

OPENROUTER_KEY_URL = "https://openrouter.ai/api/v1/key"
# role -> env var names in the order the ingester uses them. The docket key
# falls back to the shared key exactly as config.Settings.docket_api_key does.
# WS1 adds its separate key names here when it wires them.
KEY_ROLES: dict[str, tuple[str, ...]] = {
    "docket": ("OPENROUTER_DOCKET_API_KEY", "OPENROUTER_API_KEY"),
}
# Low: under this many dollars left, or under this share of the key's limit.
KEY_LOW_USD = 1.0
KEY_LOW_SHARE = 0.10


class LocalKeyBalance(Base):
    __tablename__ = "local_key_balances"

    role: Mapped[str] = mapped_column(String(32), primary_key=True)
    # The env var name the ingester found the key under, never its value.
    env: Mapped[str | None] = mapped_column(String(64))
    limit_usd: Mapped[float | None] = mapped_column(Float)
    usage_usd: Mapped[float | None] = mapped_column(Float)
    usage_weekly_usd: Mapped[float | None] = mapped_column(Float)
    remaining_usd: Mapped[float | None] = mapped_column(Float)
    limit_reset: Mapped[str | None] = mapped_column(String(32))
    low: Mapped[bool | None] = mapped_column(Boolean)
    error: Mapped[str | None] = mapped_column(Text)
    checked_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    stale_after_seconds: Mapped[int] = mapped_column(Integer, nullable=False)
    updated_at: Mapped[datetime] = _updated_at()


def _num(v) -> float | None:
    return round(float(v), 4) if isinstance(v, int | float) and not isinstance(v, bool) else None


def _key_value(names: tuple[str, ...]) -> tuple[str | None, str | None]:
    """(env name, value) of the first name set on this service."""
    settings = get_settings()
    for name in names:
        value = os.environ.get(name) or getattr(settings, name.lower(), "") or ""
        if value:
            return name, value
    return None, None


async def fetch_key_info(api_key: str) -> dict:
    """OpenRouter's description of one key (limit, usage). A GET; spends nothing."""
    async with httpx.AsyncClient(timeout=httpx.Timeout(10.0, connect=5.0)) as client:
        resp = await client.get(OPENROUTER_KEY_URL, headers={"Authorization": f"Bearer {api_key}"})
        resp.raise_for_status()
        data = resp.json().get("data")
        if not isinstance(data, dict):
            raise ValueError("unexpected answer from the key endpoint")
        return data


async def read_balance(role: str, names: tuple[str, ...]) -> dict:
    """One key's balance as row fields. Unknown stays None and ``error`` says why."""
    env, value = _key_value(names)
    out: dict = {
        "env": env,
        "limit_usd": None,
        "usage_usd": None,
        "usage_weekly_usd": None,
        "remaining_usd": None,
        "limit_reset": None,
        "low": None,
        "error": None,
    }
    if value is None:
        out["error"] = "No key is set on the docket-ingester."
        return out
    try:
        info = await fetch_key_info(value)
    except Exception as exc:
        # Never log the request: its headers hold the key.
        log.warning("docket key balance for %s unreadable (%s)", role, type(exc).__name__)
        out["error"] = "The key's balance could not be read."
        return out
    limit = _num(info.get("limit"))
    usage = _num(info.get("usage"))
    remaining = _num(info.get("limit_remaining"))
    if remaining is None and limit is not None and usage is not None:
        remaining = round(limit - usage, 4)
    reset = info.get("limit_reset")
    out.update(
        limit_usd=limit,
        usage_usd=usage,
        usage_weekly_usd=_num(info.get("usage_weekly")),
        remaining_usd=remaining,
        limit_reset=reset[:32] if isinstance(reset, str) else None,
    )
    if remaining is None:
        # A key with no limit has no balance to watch, so it can never be ok.
        out["error"] = "The key has no limit, so it has no balance to check."
    else:
        out["low"] = remaining < KEY_LOW_USD or (bool(limit) and remaining < KEY_LOW_SHARE * limit)
    return out


async def write(db: AsyncSession, now: datetime, stale_after_seconds: int) -> int:
    """Read every role's balance and upsert its row in ``db`` (the caller
    commits). Returns the rows written."""
    written = 0
    t = LocalKeyBalance.__table__
    for role, names in KEY_ROLES.items():
        values = {
            "role": role,
            **await read_balance(role, names),
            "checked_at": now,
            "stale_after_seconds": int(stale_after_seconds),
        }
        update = {k: v for k, v in values.items() if k != "role"} | {"updated_at": now}
        stmt = (
            insert(t).values(**values).on_conflict_do_update(index_elements=["role"], set_=update)
        )
        try:
            async with db.begin_nested():
                await db.execute(stmt)
        except Exception:
            log.warning("docket key balance for %s not written", role, exc_info=True)
            continue
        written += 1
    return written


async def record(now: datetime, stale_after_seconds: int) -> int:
    """``write`` in its own session and transaction, for the ingester's loop."""
    try:
        async with sessionmaker()() as db:
            written = await write(db, now, stale_after_seconds)
            await db.commit()
            return written
    except Exception:
        log.warning("docket key balances not written", exc_info=True)
        return 0
