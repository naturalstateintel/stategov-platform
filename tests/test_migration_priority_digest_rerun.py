"""20261130_org_priority_digest commits its schema work, then validates the
priority check in a second transaction, and Alembic stamps the revision only
after that. A deploy that dies in between leaves the schema in place with
alembic_version still on the prior revision. The next deploy reruns the
migration on that database, and it must succeed."""

from __future__ import annotations

import asyncio
import os
import uuid
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import asyncpg
from alembic.config import Config

from alembic import command
from tests.conftest import TEST_DB_DSN, TEST_DB_URL

API_ROOT = Path(__file__).resolve().parent.parent
REVISION = "20261130_org_priority_digest"
PRIOR = "20261124_arkleg_versions_shadow"


def _upgrade(url: str, target: str) -> None:
    from legtrack_platform.config import get_settings

    get_settings.cache_clear()
    prev = os.environ.get("DATABASE_URL")
    os.environ["DATABASE_URL"] = url
    try:
        cfg = Config(str(API_ROOT / "alembic.ini"))
        cfg.set_main_option("script_location", str(API_ROOT / "alembic"))
        cfg.set_main_option("sqlalchemy.url", url)
        command.upgrade(cfg, target)
    finally:
        get_settings.cache_clear()
        if prev is None:
            os.environ.pop("DATABASE_URL", None)
        else:
            os.environ["DATABASE_URL"] = prev


def _with_db(dsn: str, name: str) -> str:
    """The same server and credentials, another database name."""
    u = urlsplit(dsn)
    return urlunsplit(u._replace(path=f"/{name}"))


async def _sql(dsn: str, query: str, *args):
    conn = await asyncpg.connect(dsn)
    try:
        return await conn.fetch(query, *args)
    finally:
        await conn.close()


def test_upgrade_reruns_after_schema_committed_but_revision_not_stamped():
    # Its own database, migrated to exactly REVISION, so the suite's shared
    # database and any later head are never touched.
    run = asyncio.run
    name = f"legtrack_mig_{uuid.uuid4().hex[:12]}"
    url, dsn = _with_db(TEST_DB_URL, name), _with_db(TEST_DB_DSN, name)
    run(_sql(TEST_DB_DSN, f'CREATE DATABASE "{name}"'))
    try:
        _upgrade(url, REVISION)
        # The half state: the committed phase is in, the VALIDATE never
        # finished, and the version table still names the prior revision.
        run(_sql(dsn, "ALTER TABLE org_bill_records DROP CONSTRAINT ck_obr_priority"))
        run(
            _sql(
                dsn,
                "ALTER TABLE org_bill_records ADD CONSTRAINT ck_obr_priority "
                "CHECK (priority IS NULL OR priority IN ('top','high','watch')) NOT VALID",
            )
        )
        run(_sql(dsn, "UPDATE alembic_version SET version_num = $1", PRIOR))
        _upgrade(url, REVISION)

        (ver,) = run(_sql(dsn, "SELECT version_num FROM alembic_version"))
        assert ver["version_num"] == REVISION
        (row,) = run(
            _sql(
                dsn,
                "SELECT convalidated FROM pg_constraint "
                "WHERE conname = 'ck_obr_priority' AND conrelid = 'org_bill_records'::regclass",
            )
        )
        assert row["convalidated"] is True
        idx = run(
            _sql(
                dsn,
                "SELECT indexname FROM pg_indexes WHERE tablename = 'org_digest_prefs' "
                "AND indexname LIKE 'ix_org_digest_prefs_%' ORDER BY 1",
            )
        )
        assert [r["indexname"] for r in idx] == [
            "ix_org_digest_prefs_enabled",
            "ix_org_digest_prefs_user",
        ]
    finally:
        run(_sql(TEST_DB_DSN, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'))
