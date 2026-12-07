"""Export a frozen snapshot of The Square's tables for the golden test.

Read-only. Every statement runs inside one ``REPEATABLE READ READ ONLY``
transaction (and the session default is read-only too), so the export is one
consistent picture of the source database and cannot write to it.

What is exported:

- every ``public.local_*`` table, in full (the docket data: jurisdictions,
  bodies, members, meetings, items, outcomes, roll calls, sources, boundaries,
  zip coverage, change log);
- the Arkansas legislators, and for each one the 50 most recent roll-call
  positions that have a source URL (ties at the cut are kept), with the roll
  calls, bills and sessions those positions point at. That is everything
  ``/api/docket/reps``, ``/bodies`` and ``/members`` read from the state tables
  with ``votes_limit`` up to 50.

Not exported: ``docket_app.devices`` (push tokens are private). Only the
``(kind, target_id)`` pairs of ``docket_app.follows`` are written, to
``follow_targets.json``, so the golden test can prove every followed id
survives.

Usage (from apps/platform-api; the URL is read from the environment or stdin
so it never lands in a command line or a log):

    SOURCE_DATABASE_URL=postgresql://... uv run python scripts/docket_golden_export.py OUTDIR
    printf '%s\\n' "$URL" | uv run python scripts/docket_golden_export.py OUTDIR

Then freeze responses from it with ``python -m tests.docket_golden.freeze``.
"""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import io
import json
import os
import sys
from pathlib import Path

import asyncpg

STATE_VOTES_PER_LEGISLATOR = 50

# The positions kept: per Arkansas legislator, the newest STATE_VOTES_PER_LEGISLATOR
# roll calls with a source URL (rank() keeps ties at the cut). Inlined in each
# query below because a read-only transaction cannot create a temp table.
_PICKED = (
    """
    _picked as (
        select vote_id, legislator_id from (
            select lv.vote_id, lv.legislator_id,
                   rank() over (partition by lv.legislator_id
                                order by r.vote_date desc nulls last) as rk
            from public.legislator_votes lv
            join public.roll_call_votes r on r.id = lv.vote_id
            join public.legislators l on l.id = lv.legislator_id
            where l.jurisdiction = 'AR' and r.source_url is not null
        ) ranked where rk <= """
    + str(STATE_VOTES_PER_LEGISLATOR)
    + """
    )
"""
)

STATE_QUERIES: dict[str, str] = {
    "legislators": "select {cols} from public.legislators t where t.jurisdiction = 'AR' order by t.id",
    "legislator_votes": "with"
    + _PICKED
    + """
        select {cols} from public.legislator_votes t
        join _picked k on k.vote_id = t.vote_id and k.legislator_id = t.legislator_id
        order by t.vote_id, t.legislator_id
    """,
    "roll_call_votes": "with"
    + _PICKED
    + """
        select {cols} from public.roll_call_votes t
        where t.id in (select vote_id from _picked) order by t.id
    """,
    "bills": "with"
    + _PICKED
    + """
        select {cols} from public.bills t
        where t.id in (select bill_id from public.roll_call_votes
                       where id in (select vote_id from _picked))
        order by t.id
    """,
    "sessions": "with"
    + _PICKED
    + """
        select {cols} from public.sessions t
        where t.id in (select session_id from public.bills where id in (
            select bill_id from public.roll_call_votes
            where id in (select vote_id from _picked)))
        order by t.id
    """,
}


async def _columns(conn: asyncpg.Connection, table: str) -> list[str]:
    rows = await conn.fetch(
        "select column_name from information_schema.columns"
        " where table_schema = 'public' and table_name = $1 order by ordinal_position",
        table,
    )
    return [r["column_name"] for r in rows]


async def _pk(conn: asyncpg.Connection, table: str) -> list[str]:
    rows = await conn.fetch(
        """
        select a.attname from pg_index i
        join pg_attribute a on a.attrelid = i.indrelid and a.attnum = any(i.indkey)
        where i.indrelid = ('public.' || $1)::regclass and i.indisprimary
        order by array_position(i.indkey, a.attnum)
        """,
        table,
    )
    return [r["attname"] for r in rows]


def _q(name: str) -> str:
    return '"' + name.replace('"', '""') + '"'


async def _copy(conn: asyncpg.Connection, query: str) -> bytes:
    buf = io.BytesIO()
    await conn.copy_from_query(query, output=buf, format="text")
    return buf.getvalue()


async def export(url: str, out: Path) -> dict:
    snap = out / "snapshot"
    snap.mkdir(parents=True, exist_ok=True)
    conn = await asyncpg.connect(url, server_settings={"default_transaction_read_only": "on"})
    try:
        tr = conn.transaction(isolation="repeatable_read", readonly=True)
        await tr.start()
        meta = await conn.fetchrow(
            "select now() as captured_at, current_setting('server_version') as server_version,"
            " (select version_num from alembic_version) as alembic_version"
        )
        local_tables = [
            r["table_name"]
            for r in await conn.fetch(
                "select table_name from information_schema.tables where table_schema = 'public'"
                " and table_type = 'BASE TABLE' and table_name like 'local\\_%' order by 1"
            )
        ]
        tables: list[dict] = []
        for table in [*local_tables, *STATE_QUERIES]:
            cols = await _columns(conn, table)
            col_sql = ", ".join("t." + _q(c) for c in cols)
            if table in STATE_QUERIES:
                query = STATE_QUERIES[table].format(cols=col_sql)
            else:
                order = ", ".join("t." + _q(c) for c in (await _pk(conn, table) or cols[:1]))
                query = f"select {col_sql} from public.{_q(table)} t order by {order}"
            data = await _copy(conn, query)
            name = f"{table}.tsv.gz"
            (snap / name).write_bytes(gzip.compress(data, mtime=0))
            tables.append(
                {
                    "schema": "public",
                    "table": table,
                    "file": name,
                    "columns": cols,
                    "rows": data.count(b"\n"),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            )
        follows = [
            {"kind": r["kind"], "target_id": str(r["target_id"])}
            for r in await conn.fetch(
                "select distinct kind, target_id from docket_app.follows order by 1, 2"
            )
        ]
        devices = await conn.fetchval("select count(*) from docket_app.devices")
        await tr.rollback()
    finally:
        await conn.close()
    manifest = {
        "captured_at": meta["captured_at"].isoformat(),
        "source": "production read-only (Railway Postgres, project StateGov)",
        "server_version": meta["server_version"],
        "alembic_version": meta["alembic_version"],
        "state_votes_per_legislator": STATE_VOTES_PER_LEGISLATOR,
        "tables": tables,
    }
    (snap / "manifest.json").write_text(json.dumps(manifest, indent=2) + "\n")
    (out / "prod_follows.json").write_text(
        json.dumps(
            {
                "captured_at": manifest["captured_at"],
                "devices": devices,
                "follows": follows,
            },
            indent=2,
        )
        + "\n"
    )
    return manifest


def main() -> None:
    if len(sys.argv) != 2:
        sys.exit(__doc__)
    url = os.environ.get("SOURCE_DATABASE_URL") or sys.stdin.readline().strip()
    if not url:
        sys.exit("No source database URL (SOURCE_DATABASE_URL or stdin).")
    url = url.replace("postgresql+asyncpg://", "postgresql://", 1)
    manifest = asyncio.run(export(url, Path(sys.argv[1])))
    for t in manifest["tables"]:
        print(f"{t['table']}: {t['rows']} rows")
    print("captured_at", manifest["captured_at"], "alembic", manifest["alembic_version"])


if __name__ == "__main__":
    main()
