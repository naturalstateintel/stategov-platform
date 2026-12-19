#!/usr/bin/env python3
"""Restore deleted customer rows from `tenant_row_archive` in one transaction.

Usage:
    python scripts/restore_from_archive.py --tenant org:org_xxx --since 2026-12-10T15:30:00Z
    python scripts/restore_from_archive.py --tenant org:org_xxx --since 2026-12-10T15:30:00Z --apply

Dry-run is the default. `--apply` restores archived rows in FK-safe order using
`jsonb_populate_record`, advances `updated_at` for lists with recovered
metadata, subscriptions or alert preferences, bumps
`revision = revision + 1` on versioned `org_*` tables so stale browser tabs
see server-newer state, preserves original `id` and `created_at` on
`tenant_watch_subscriptions` (protecting alert no-backfill gates), and logs an
`operator.archive_restore` event in `org_audit_events`.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections.abc import Sequence
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

# FK-safe restoration order for protected customer-state tables.
RESTORE_ORDER: tuple[str, ...] = (
    "tenant_watch_settings",
    "tenant_watch_groups",
    "tenant_watch_subscriptions",
    "tenant_watch_group_alerts",
    "watch_list_viewer_grants",
    "watch_list_keyword_ignores",
    "org_bill_records",
    "org_bill_notes",
    "org_branding",
    "org_saved_reports",
    "org_report_templates",
    "org_reports",
    "org_feedback_requests",
    "org_experts",
    "org_feedback_positions",
    "org_alert_routing",
    "org_alert_levels",
    "org_public_trackers",
    "org_constant_contact",
    "org_email_layouts",
    "org_member_roles",
    "org_member_list_scope",
    "org_review_bills",
    "org_review_entries",
    "org_review_annotations",
    "review_requests",
    "review_recipients",
    "review_comments",
)

# Tables that carry a `revision` column bumped on restore so stale browser caches
# never treat restored data as older than local state.
REVISIONED_TABLES: frozenset[str] = frozenset(
    {
        "org_bill_records",
        "org_bill_notes",
        "org_branding",
        "org_saved_reports",
        "org_feedback_requests",
        "org_experts",
        "org_feedback_positions",
        "org_alert_routing",
    }
)


def _normalize_async_url(url: str) -> str:
    if url.startswith("postgres://"):
        return "postgresql+asyncpg://" + url[len("postgres://") :]
    if url.startswith("postgresql://") and "+asyncpg" not in url:
        return "postgresql+asyncpg://" + url[len("postgresql://") :]
    return url


async def restore_from_archive(
    db: AsyncSession,
    *,
    tenant_key: str,
    since: datetime,
    until: datetime | None = None,
    tables: Sequence[str] | None = None,
    apply: bool = False,
    actor_id: str = "operator:cli",
) -> dict[str, int]:
    """Inspect or restore archived rows for `tenant_key` deleted in [since, until]."""
    wanted = [t for t in RESTORE_ORDER if not tables or t in tables]
    if tables:
        unknown = set(tables) - set(RESTORE_ORDER)
        if unknown:
            raise ValueError(f"Unsupported tables for archive restore: {sorted(unknown)}")

    org_id = tenant_key[4:] if tenant_key.startswith("org:") else None
    params: dict[str, object] = {
        "tk": tenant_key,
        "org": org_id,
        "since": since,
        "until": until,
        "tables": wanted,
    }
    where = (
        "(tenant_key = :tk OR org_id = CAST(:org AS text)) "
        "AND archived_at >= :since "
        "AND (CAST(:until AS timestamptz) IS NULL OR archived_at <= CAST(:until AS timestamptz)) "
        "AND table_name = ANY(:tables)"
    )

    # Legacy lists may consist entirely of subscriptions. Inserting either
    # kind of row makes the list live, even for a table-filtered recovery.
    list_tables = {"tenant_watch_groups", "tenant_watch_subscriptions"}
    versioned_tables = list_tables | {"tenant_watch_group_alerts"}
    if apply and versioned_tables.intersection(wanted):
        from legtrack_platform.watch_list_scope import lock_owner_groups

        await lock_owner_groups(db, tenant_key)

    rows = (
        await db.execute(
            text(
                f"SELECT id, archived_at, txid, table_name, row_data "
                f"FROM tenant_row_archive WHERE {where} "
                f"ORDER BY archived_at DESC, id DESC"
            ),
            params,
        )
    ).mappings().all()

    by_table: dict[str, list[dict]] = {}
    for r in rows:
        by_table.setdefault(r["table_name"], []).append(dict(r))

    if not apply:
        return {t: len(by_table[t]) for t in wanted if t in by_table}

    restored: dict[str, int] = {}
    restored_lists: set[str] = set()
    changed_lists: set[str] = set()
    for tbl in wanted:
        items = by_table.get(tbl)
        if not items:
            continue
        count = 0
        for item in items:
            row_data = dict(item["row_data"])
            if tbl == "tenant_watch_groups" and not row_data.get("updated_at"):
                # Keep older archives insertable before advancing the shared version.
                row_data["updated_at"] = datetime.now(UTC).isoformat()
            if tbl in REVISIONED_TABLES and isinstance(row_data.get("revision"), int):
                row_data["revision"] = row_data["revision"] + 1
            res = await db.execute(
                text(
                    f"INSERT INTO {tbl} "
                    f"SELECT * FROM jsonb_populate_record(NULL::{tbl}, CAST(:row AS jsonb)) "
                    f"ON CONFLICT DO NOTHING"
                ),
                {"row": json.dumps(row_data, default=str)},
            )
            if (
                res.rowcount == 1
                and tbl in versioned_tables
                and row_data.get("tenant_key") == tenant_key
            ):
                gid = row_data.get("watchlist_id")
                if gid:
                    changed_lists.add(gid)
                    if tbl in list_tables:
                        restored_lists.add(gid)
                elif tbl == "tenant_watch_subscriptions":
                    # The follows API displays ungrouped subscriptions here.
                    changed_lists.add("default")
            count += res.rowcount or 0
        if count:
            restored[tbl] = count

    # Staged recovery may change a list whose metadata was restored earlier.
    # Advance its shared version once, without synthesizing legacy metadata.
    if changed_lists:
        await db.execute(
            text(
                "UPDATE tenant_watch_groups "
                "SET updated_at = GREATEST(clock_timestamp(), updated_at + INTERVAL '1 microsecond') "
                "WHERE tenant_key = :tk AND watchlist_id = ANY(:ids)"
            ),
            {"tk": tenant_key, "ids": sorted(changed_lists)},
        )

    # Clear each receipt once under the same lock and transaction. Skipped
    # rows and alert preferences alone cannot bring a list back to life.
    if restored_lists:
        await db.execute(
            text("DELETE FROM tenant_watch_deletions "
                 "WHERE tenant_key = :tk AND watchlist_id = ANY(:ids)"),
            {"tk": tenant_key, "ids": sorted(restored_lists)},
        )

    if tenant_key.startswith("org:") and restored:
        await db.execute(
            text(
                """
                INSERT INTO org_audit_events
                    (tenant_key, actor_id, actor_role, action, object_type, object_id, detail)
                VALUES (:tk, :actor, 'admin', 'operator.archive_restore', 'workspace', NULL, CAST(:detail AS jsonb))
                """
            ),
            {
                "tk": tenant_key,
                "actor": actor_id,
                "detail": json.dumps(
                    {
                        "since": since.isoformat(),
                        "until": until.isoformat() if until else None,
                        "restored": restored,
                    }
                ),
            },
        )
    return restored


async def _main() -> int:
    ap = argparse.ArgumentParser(description="Restore deleted tenant rows from tenant_row_archive.")
    ap.add_argument("--tenant", required=True, help="Tenant key, e.g. org:org_3Mvh8kG74FtTsrrj6gBtqUgdhoZ")
    ap.add_argument("--since", required=True, help="ISO-8601 UTC start timestamp")
    ap.add_argument("--until", default=None, help="Optional ISO-8601 UTC end timestamp")
    ap.add_argument("--tables", default="", help="Optional comma-separated table list")
    ap.add_argument("--apply", action="store_true", help="Commit restoration (default is dry-run)")
    ap.add_argument("--actor", default="operator:cli", help="Actor label for audit log")
    args = ap.parse_args()

    db_url = os.environ.get("DATABASE_URL") or os.environ.get("STATEGOV_PG_CANONICAL_TAILNET_URL")
    if not db_url:
        print("ERROR: set DATABASE_URL or STATEGOV_PG_CANONICAL_TAILNET_URL", file=sys.stderr)
        return 2

    since = datetime.fromisoformat(args.since.replace("Z", "+00:00"))
    until = datetime.fromisoformat(args.until.replace("Z", "+00:00")) if args.until else None
    tables = [t.strip() for t in args.tables.split(",") if t.strip()] or None

    engine = create_async_engine(_normalize_async_url(db_url))
    session_factory = async_sessionmaker(engine, expire_on_commit=False)
    try:
        async with session_factory() as db:
            counts = await restore_from_archive(
                db,
                tenant_key=args.tenant,
                since=since,
                until=until,
                tables=tables,
                apply=args.apply,
                actor_id=args.actor,
            )
            if args.apply:
                await db.commit()
                print(json.dumps({"mode": "applied", "tenant": args.tenant, "restored": counts}, indent=2))
            else:
                print(json.dumps({"mode": "dry_run", "tenant": args.tenant, "candidates": counts}, indent=2))
    finally:
        await engine.dispose()
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
