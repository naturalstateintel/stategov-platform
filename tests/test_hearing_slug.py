"""Hearing-slug derivation tests.

Two concerns:

1. **Behavior** — `arkleg_hearing_slug(date, name)` returns the
   expected `YYYY-MM-DD-<slug>` string for representative inputs,
   including TZ-edge cases that bit us during the design discussion.

2. **SQL ↔ Python lockstep** — the migration 0015 backfill computes
   the slug in pure SQL (so the migration is self-contained, per
   design). The Python and SQL implementations must agree exactly,
   forever. This test runs both against a battery of names and
   asserts byte-for-byte equality. Run with a real Postgres available
   via `DATABASE_URL`; the SQL half is skipped otherwise (still
   useful in CI for the Python half).
"""

from __future__ import annotations

import os
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

from legtrack_platform.workers.hearing_slug import (
    AR_TZ,
    arkleg_hearing_slug,
    slugify_committee_name,
)

# Representative names — chosen to exercise:
#   - hyphens in canonical names
#   - "&" punctuation
#   - trailing/leading punctuation
#   - all-caps + mixed case
#   - committee names that collide if normalization is too aggressive
NAMES = [
    "ARKANSAS LEGISLATIVE COUNCIL-EXECUTIVE SUBCOMMITTEE",
    "REVENUE & TAXATION- HOUSE",
    "JOINT BUDGET COMMITTEE",
    "AR LEGISLATIVE COUNCIL - SENATE",
    "ECONOMIC AND TAX POLICY",
    "TAX REFORM AND RELIEF LEGISLATIVE TASK FORCE",
]


def test_slugify_strips_punctuation_and_collapses_runs() -> None:
    assert (
        slugify_committee_name("REVENUE & TAXATION- HOUSE") == "revenue-taxation-house"
    )
    assert slugify_committee_name("  Multiple   spaces  ") == "multiple-spaces"
    assert slugify_committee_name("--leading and trailing--") == "leading-and-trailing"


def test_slug_uses_ar_local_date_for_tz_edge() -> None:
    # 11:30pm CT on May 18 = early May 19 UTC; slug must stay May 18.
    late_ct = datetime(2026, 5, 18, 23, 30, tzinfo=AR_TZ)
    utc = ZoneInfo("UTC")
    same_instant_utc = datetime(2026, 5, 19, 4, 30, tzinfo=utc)
    assert arkleg_hearing_slug(late_ct, "JOINT BUDGET COMMITTEE").startswith(
        "2026-05-18-"
    )
    assert arkleg_hearing_slug(
        same_instant_utc, "JOINT BUDGET COMMITTEE"
    ).startswith("2026-05-18-")


@pytest.mark.asyncio
async def test_python_and_sql_slugify_match() -> None:
    """Lockstep check for migration 0015's SQL backfill formula.

    Skips if DATABASE_URL isn't set (CI without Postgres).
    """
    db_url = os.environ.get("DATABASE_URL")
    if not db_url:
        pytest.skip("DATABASE_URL not set; SQL lockstep check skipped")

    engine = create_async_engine(db_url)
    try:
        async with engine.connect() as conn:
            for name in NAMES:
                row = await conn.execute(
                    text(
                        """
                        SELECT trim(both '-' from regexp_replace(
                            lower(:n), '[^a-z0-9]+', '-', 'g'
                        ))
                        """
                    ),
                    {"n": name},
                )
                sql_result = row.scalar_one()
                py_result = slugify_committee_name(name)
                assert sql_result == py_result, (
                    f"slug mismatch for {name!r}: "
                    f"sql={sql_result!r} py={py_result!r}"
                )
    finally:
        await engine.dispose()
