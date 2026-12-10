"""Migration 0044: the scalar cadence pair becomes a per-type map.

The one thing this migration owes everybody is that DAY-ONE BEHAVIOR IS
UNCHANGED. Every existing recipient must end up with a map that means exactly
what their scalar cadence plus their allowlist meant, or the deploy silently
changes the volume, timing or content of somebody's mail.

These tests run the migration's REAL SQL — imported from the revision module,
not re-typed here — against seeded rows carrying the old columns. A test that
re-implemented the rule would only prove it agrees with itself.
"""

import datetime
import importlib.util
import json
import pathlib
import uuid

import asyncpg
import pytest

from legtrack_platform.alert_policy import POLICY_ROUTED_EVENT_TYPES
from legtrack_platform.email_subscribers import legacy_to_cadences
from legtrack_platform.models import USER_DEFAULT_EVENT_CADENCES
from legtrack_platform.workers.notifier import SUBSCRIBABLE_EVENT_TYPES
from tests.conftest import TEST_DB_DSN

# The types the scalar pair could ever stand for. The policy-routed types (wave
# 106Q) postdate it, and no migration backfills them into an existing map: a
# missing key is off, which is exactly right for "every new bill filed".
LEGACY_PAIR_TYPES = tuple(
    t for t in SUBSCRIBABLE_EVENT_TYPES if t not in POLICY_ROUTED_EVENT_TYPES
)


def _revision(filename: str = "0044_users_event_cadences.py"):
    """Load the revision module by path. Alembic's versions directory is not a
    package, so it cannot be imported by name."""
    path = (
        pathlib.Path(__file__).resolve().parents[1]
        / "alembic"
        / "versions"
        / filename
    )
    spec = importlib.util.spec_from_file_location(f"_rev_{path.stem}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _seed_legacy_user(
    conn,
    *,
    cadence: str,
    event_types: list[str] | None,
    last_digest_at=None,
) -> uuid.UUID:
    """A row as it looked BEFORE this migration: the scalar pair populated, and
    the new columns deliberately wrong so a no-op backfill cannot pass."""
    uid = uuid.uuid4()
    await conn.execute(
        "INSERT INTO users (id, clerk_user_id, email, email_enabled, "
        "                   email_cadence, email_event_types, "
        "                   email_last_digest_at, email_event_cadences, "
        "                   email_digest_clocks) "
        "VALUES ($1, $2, $3, true, $4, $5::jsonb, $6, "
        "        '{\"topic_match\": \"weekly\"}'::jsonb, "
        "        '{\"weekly\": \"1999-01-01T00:00:00+00:00\"}'::jsonb)",
        uid,
        f"mig_{uid.hex[:16]}",
        f"mig_{uid.hex[:8]}@example.com",
        cadence,
        None if event_types is None else json.dumps(event_types),
        last_digest_at,
    )
    return uid


async def _map(conn, uid) -> dict:
    return json.loads(
        await conn.fetchval(
            "SELECT email_event_cadences FROM users WHERE id = $1", uid
        )
    )


async def _clocks(conn, uid) -> dict:
    return json.loads(
        await conn.fetchval("SELECT email_digest_clocks FROM users WHERE id = $1", uid)
    )


@pytest.mark.asyncio
async def test_backfill_preserves_every_existing_recipients_behavior():
    """The four shapes a pre-migration row could have, and what each must mean.

    Run inside a transaction that is rolled back: the backfill statements are
    unfiltered UPDATEs over the whole table, which is correct for a one-shot
    migration and unacceptable to leave behind in a shared test database.
    """
    rev = _revision()
    conn = await asyncpg.connect(TEST_DB_DSN)
    tx = conn.transaction()
    await tx.start()
    try:
        # 1. The overwhelmingly common row: immediate, no allowlist. Means
        #    "every emailable type, right away".
        default = await _seed_legacy_user(conn, cadence="immediate", event_types=None)
        # 2. A narrowed weekly subscriber — the population the retirement
        #    horizon exists to protect.
        weekly = await _seed_legacy_user(
            conn, cadence="weekly", event_types=["status_changed", "vote_recorded"]
        )
        # 3. A deliberate all-off. An empty list was never the same as NULL.
        all_off = await _seed_legacy_user(conn, cadence="daily", event_types=[])
        # 4. A daily subscriber mid-window. Their clock must survive, or they
        #    come due the instant this deploys and get an extra digest.
        mid_window = await _seed_legacy_user(
            conn,
            cadence="daily",
            event_types=None,
            last_digest_at=datetime.datetime(2026, 8, 5, 12, 0, tzinfo=datetime.UTC),
        )

        await conn.execute(rev.BACKFILL_CADENCES_SQL)
        await conn.execute(rev.BACKFILL_CLOCKS_SQL)
        # The row then goes through every later migration that touches it.
        await conn.execute(_revision("20261028b_amend_chamber_alerts.py").BACKFILL_USER_CADENCES_SQL)
        await conn.execute(_revision("20261202_bill_fiscal_impacts.py").BACKFILL_USER_CADENCES_SQL)

        assert await _map(conn, default) == {
            t: "immediate" for t in LEGACY_PAIR_TYPES
        }
        assert await _map(conn, weekly) == {
            "status_changed": "weekly",
            "vote_recorded": "weekly",
            "important_action": "weekly",
        }
        assert await _map(conn, all_off) == {}
        assert await _map(conn, mid_window) == {
            t: "daily" for t in LEGACY_PAIR_TYPES
        }

        # Clocks: only a non-immediate row has a bucket, and it keeps its time.
        assert await _clocks(conn, default) == {}
        assert await _clocks(conn, weekly) == {}
        assert await _clocks(conn, mid_window) == {
            "daily": "2026-08-05T12:00:00+00:00"
        }
    finally:
        await tx.rollback()
        await conn.close()


@pytest.mark.asyncio
async def test_backfill_agrees_with_the_helper_the_api_uses():
    """`legacy_to_cadences` is what `PATCH /api/me/preferences` applies when a
    client sends the old scalar pair. If it ever disagreed with the migration,
    the same request would mean one thing on a migrated row and another on a
    row written afterwards."""
    rev = _revision()
    cases = [
        ("immediate", None),
        ("daily", None),
        ("weekly", ["status_changed"]),
        ("daily", []),
        ("weekly", ["document_added"]),
        ("weekly", ["hearing_scheduled", "topic_match"]),
    ]
    conn = await asyncpg.connect(TEST_DB_DSN)
    tx = conn.transaction()
    await tx.start()
    try:
        uids = [
            await _seed_legacy_user(conn, cadence=c, event_types=t) for c, t in cases
        ]
        await conn.execute(rev.BACKFILL_CADENCES_SQL)
        await conn.execute(_revision("20261028b_amend_chamber_alerts.py").BACKFILL_USER_CADENCES_SQL)
        await conn.execute(_revision("20261202_bill_fiscal_impacts.py").BACKFILL_USER_CADENCES_SQL)
        for uid, (cadence, types) in zip(uids, cases, strict=True):
            assert await _map(conn, uid) == legacy_to_cadences(cadence, types)
    finally:
        await tx.rollback()
        await conn.close()


def test_migrations_frozen_type_list_still_matches_the_code():
    """The migration hardcodes the thirteen subscribable types, because a
    migration must produce the same rows in five years as it did on the day it
    ran. This is the loud half of that trade: adding an event type has to be a
    deliberate decision about what it means for already-migrated rows, not a
    silent change of meaning.
    """
    # 0044 froze thirteen types. 20261028b added important_action, and decided
    # what it means for migrated rows: it copies each row's status_changed
    # cadence. The newest frozen list is the one that must match the code.
    # 20261214 (wave 106Q) added watchlist_bill_added and new_bill_filed and
    # decided what they mean for rows that exist: nothing is backfilled, so a
    # stored map reads them as off until the person chooses otherwise.
    assert set(_revision()._SUBSCRIBABLE_EVENT_TYPES) == (
        set(SUBSCRIBABLE_EVENT_TYPES)
        - {"important_action", "fiscal_impact_posted", *POLICY_ROUTED_EVENT_TYPES}
    )
    latest = _revision("20261214_w106q_stream_alerts.py")
    assert sorted(latest._SUBSCRIBABLE_EVENT_TYPES) == sorted(SUBSCRIBABLE_EVENT_TYPES)


def test_new_account_default_is_todays_behavior():
    """A fresh `users` row defaults to the Daily Brief cadence map:
    hearings immediate, documents (including fiscal impacts) off, all other
    subscribable types daily.
    """
    from legtrack_platform.alert_policy import LEGACY_ROW_EVENT_TYPES, PRESETS

    expected = {}
    for category, event_types in LEGACY_ROW_EVENT_TYPES.items():
        cadence = PRESETS["daily_brief"][category]["email"]
        legacy = "daily" if cadence == "digest" else cadence
        for event_type in event_types:
            expected[event_type] = legacy
    assert set(expected) == set(SUBSCRIBABLE_EVENT_TYPES)
    assert expected == USER_DEFAULT_EVENT_CADENCES


@pytest.mark.asyncio
async def test_the_server_default_on_the_column_matches_that_map():
    """Asserted against the DATABASE, not the model: the server default is what
    an INSERT that omits the columns actually gets, and the migration is what
    put it there."""
    conn = await asyncpg.connect(TEST_DB_DSN)
    tx = conn.transaction()
    await tx.start()
    try:
        uid = uuid.uuid4()
        await conn.execute(
            "INSERT INTO users (id, clerk_user_id, email) "
            "VALUES ($1, $2, $3)",
            uid,
            f"dflt_{uid.hex[:16]}",
            f"dflt_{uid.hex[:8]}@example.com",
        )
        enabled = await conn.fetchval(
            "SELECT email_enabled FROM users WHERE id = $1", uid
        )
        assert enabled is True
        assert await _map(conn, uid) == USER_DEFAULT_EVENT_CADENCES
        assert await _clocks(conn, uid) == {}
    finally:
        await tx.rollback()
        await conn.close()


@pytest.mark.asyncio
async def test_20261028b_gives_important_action_the_status_changed_cadence():
    """important_action joins the 'bill moves' group at whatever cadence the
    row already chose for status_changed; a row with status_changed off stays
    without it, and a row that already has it keeps its own choice."""
    rev = _revision("20261028b_amend_chamber_alerts.py")
    conn = await asyncpg.connect(TEST_DB_DSN)
    # Rolled back: the backfill is an unfiltered UPDATE, and a daily or weekly
    # user left behind widens the notifier's retention horizon for every later
    # test in the shared database.
    tx = conn.transaction()
    await tx.start()
    try:
        ids = {}
        for name, cadences in {
            "daily": {"status_changed": "daily", "vote_recorded": "immediate"},
            "off": {"vote_recorded": "weekly"},
            "kept": {"status_changed": "weekly", "important_action": "immediate"},
        }.items():
            uid = uuid.uuid4()
            await conn.execute(
                "INSERT INTO users (id, clerk_user_id, email, email_event_cadences) "
                "VALUES ($1, $2, $3, $4::jsonb)",
                uid, f"ia_{uid.hex[:16]}", f"ia_{uid.hex[:8]}@example.com",
                json.dumps(cadences),
            )
            ids[name] = uid
        await conn.execute(rev.BACKFILL_USER_CADENCES_SQL)

        assert await _map(conn, ids["daily"]) == {
            "status_changed": "daily",
            "vote_recorded": "immediate",
            "important_action": "daily",
        }
        assert await _map(conn, ids["off"]) == {"vote_recorded": "weekly"}
        assert await _map(conn, ids["kept"]) == {
            "status_changed": "weekly",
            "important_action": "immediate",
        }
    finally:
        await tx.rollback()
        await conn.close()
