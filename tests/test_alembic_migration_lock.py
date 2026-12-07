"""`alembic upgrade` takes a Postgres advisory lock, so the Railway services
that all run it as their preDeployCommand take turns instead of racing on the
same CREATE SCHEMA (818de47: 4 of 8 deploys failed on a duplicate
pg_namespace). Found in the Square WS9 review."""

from __future__ import annotations

import asyncio
import os
import re
import threading
import time
from pathlib import Path

import asyncpg
from alembic.config import Config

from alembic import command
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

API_ROOT = Path(__file__).resolve().parent.parent


def _lock_key() -> int:
    src = (API_ROOT / "alembic" / "env.py").read_text()
    m = re.search(r"^MIGRATION_LOCK_KEY = (0x[0-9A-Fa-f]+)", src, re.M)
    assert m, "env.py must define MIGRATION_LOCK_KEY"
    return int(m.group(1), 16)


def _upgrade() -> None:
    from legtrack_platform.config import get_settings

    get_settings.cache_clear()
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = TEST_DB_URL
    try:
        cfg = Config(str(API_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
        cfg.set_main_option("sqlalchemy.url", TEST_DB_URL)
        command.upgrade(cfg, "head")
    finally:
        get_settings.cache_clear()
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


def test_upgrade_waits_for_the_migration_lock_then_runs():
    key = _lock_key()
    loop = asyncio.new_event_loop()
    holder = loop.run_until_complete(asyncpg.connect(TEST_DB_DSN))
    errors: list[BaseException] = []

    def run() -> None:
        try:
            _upgrade()
        except BaseException as e:  # surfaced below
            errors.append(e)

    try:
        loop.run_until_complete(holder.execute("SELECT pg_advisory_lock($1)", key))
        worker = threading.Thread(target=run, daemon=True)
        worker.start()
        time.sleep(2.0)
        assert worker.is_alive(), "upgrade ran while another session held the migration lock"
        loop.run_until_complete(holder.execute("SELECT pg_advisory_unlock($1)", key))
        worker.join(timeout=120)
        assert not worker.is_alive(), "upgrade never finished after the lock was released"
        assert not errors, errors
        # The upgrade released the lock when it was done.
        got = loop.run_until_complete(holder.fetchval("SELECT pg_try_advisory_lock($1)", key))
        assert got is True
        loop.run_until_complete(holder.execute("SELECT pg_advisory_unlock($1)", key))
    finally:
        loop.run_until_complete(holder.close())
        loop.close()
