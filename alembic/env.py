"""Alembic environment — async-aware, pulls metadata from app models."""

from __future__ import annotations

import asyncio
from logging.config import fileConfig

from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

from alembic import context
from legtrack_platform import models  # noqa: F401  (registers tables on Base)
from legtrack_platform.config import get_settings
from legtrack_platform.db import Base
from legtrack_platform.docket import app_state as docket_app_state  # noqa: F401
from legtrack_platform.docket import geo_spine as docket_geo_spine  # noqa: F401
from legtrack_platform.docket import models as docket_models  # noqa: F401

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)

config.set_main_option("sqlalchemy.url", get_settings().database_url)

target_metadata = Base.metadata

# pg_advisory_lock key for `alembic upgrade` ('alembic' in ASCII). Other keys in
# this repo: money/refresh.py 'money', media ai_content sweep 'AICT'.
MIGRATION_LOCK_KEY = 0x616C656D626963


def run_migrations_offline() -> None:
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def do_run_migrations(connection: Connection) -> None:
    context.configure(
        connection=connection,
        target_metadata=target_metadata,
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


async def run_async_migrations() -> None:
    connectable = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    # Every Railway service built from this app runs `alembic upgrade head` as
    # its preDeployCommand, all at once on a fleet deploy. Without a lock two of
    # them can run the same CREATE SCHEMA / CREATE TABLE and the losers fail
    # their deploy (seen on 818de47: duplicate pg_namespace for docket_records).
    # A session-level advisory lock on a side connection makes them take turns;
    # the ones that wait then read the new version table and have nothing to do.
    async with connectable.connect() as lock_conn:
        await lock_conn.execute(text("SELECT pg_advisory_lock(:k)"), {"k": MIGRATION_LOCK_KEY})
        await lock_conn.commit()  # the session lock outlives the transaction
        try:
            async with connectable.connect() as connection:
                await connection.run_sync(do_run_migrations)
        finally:
            await lock_conn.execute(
                text("SELECT pg_advisory_unlock(:k)"), {"k": MIGRATION_LOCK_KEY}
            )
            await lock_conn.commit()
    await connectable.dispose()


def run_migrations_online() -> None:
    asyncio.run(run_async_migrations())


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
