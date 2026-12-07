"""Authoritative archive planning and insert-only, notification-suppressed recovery.

Never polls a source, commits a transaction, updates bill metadata, deletes rows,
or dispatches notifications. Caller owns backup, transaction and rollout gates.
"""

import hashlib
from collections import Counter, defaultdict
from uuid import NAMESPACE_URL, UUID, uuid5

from sqlalchemy import text
from sqlalchemy.dialects.postgresql import insert as pg_insert

from legtrack_platform.models import BillAction

from .arkleg_ingester import _decode, _opt, _parse_dt, _rows

HISTORICAL_SESSIONS = {"2025R", "2026F", "2026S1"}


def plan_archive(actions, measures, bills, *, expected_actions_sha256, expected_measures_sha256):
    for data, expected in (
        (actions, expected_actions_sha256),
        (measures, expected_measures_sha256),
    ):
        if hashlib.sha256(data).hexdigest() != expected:
            raise ValueError("Archive checksum mismatch")
    canonical = {}
    for bill in bills:
        key = (bill["session_code"], bill["bill_id"])
        if bill["jurisdiction"] != "AR" or key[0] not in HISTORICAL_SESSIONS:
            continue
        if key in canonical:
            raise ValueError("Ambiguous canonical bill join")
        canonical[key] = UUID(str(bill["id"]))
    source_measures = set()
    for fields in _rows(_decode(measures)):
        if len(fields) != 18 or not fields[16] or fields[17] not in HISTORICAL_SESSIONS:
            raise ValueError("Invalid archive measure row")
        key = (fields[17], fields[16])
        if key in source_measures or key not in canonical:
            raise ValueError("Duplicate or unmatched archive measure")
        source_measures.add(key)
    if not source_measures:
        raise ValueError("Empty archive measures")
    counts, occurrences, sequences = Counter(), Counter(), defaultdict(int)
    rows = []
    for number, fields in enumerate(_rows(_decode(actions))):
        if len(fields) != 11:
            raise ValueError("Unknown archive action schema")
        key = (fields[10], fields[9])
        stamp = _parse_dt(fields[5])
        if (
            key not in source_measures
            or stamp is None
            or not fields[0]
            or not fields[6]
            or len(fields[7]) > 8
            or len(fields[4]) > 32
            or len(fields[8]) > 32
        ):
            raise ValueError("Invalid or unjoinable archive action")
        bill_id = canonical[key]
        sequence_key = (bill_id, stamp)
        row = {
            "id": uuid5(NAMESPACE_URL, f"stategov:ar-recovery:{expected_actions_sha256}:{number}"),
            "bill_id": bill_id,
            "action_date": stamp,
            "chamber": _opt(fields[7]),
            "action_code": _opt(fields[4]),
            "action_description": fields[6],
            "arkleg_rcs": _opt(fields[8]),
            "sequence": sequences[sequence_key],
        }
        sequences[sequence_key] += 1
        identity = tuple(
            row[k]
            for k in (
                "bill_id",
                "action_date",
                "chamber",
                "action_code",
                "action_description",
                "arkleg_rcs",
            )
        )
        occurrences[identity] += 1
        rows.append(row)
        counts[key[0]] += 1
    if not rows:
        raise ValueError("Empty archive actions")
    return {
        "rows": rows,
        "joins": {bid: key for key, bid in canonical.items() if key in source_measures},
        "summary": {
            "source_sha256": expected_actions_sha256,
            "measures_sha256": expected_measures_sha256,
            "measures_joined": len(source_measures),
            "actions": len(rows),
            "actions_by_session": dict(counts),
            "repeated_identical_occurrences": sum(n - 1 for n in occurrences.values()),
            "earliest": min(r["action_date"] for r in rows).isoformat(),
            "latest": max(r["action_date"] for r in rows).isoformat(),
            "unmatched": 0,
            "updates": 0,
            "deletions": 0,
            "identity_policy": "New deterministic occurrence UUIDs, not recovered original DB UUIDs",
            "metadata_policy": "Existing bill status, dates and disposition are preserved",
        },
    }


async def insert_missing_archive(db, plan, *, source_uri):
    """Insert only when historical AR actions are entirely absent. Never commits.

    Baselines and facts must commit atomically. Every active action emitter must
    already include the baseline exclusion. No alert_events rows are created.
    Baselines deliberately have no FK cascade to bill_actions, whose normal
    reconciliation deletes/reinserts rows with stable UUIDs.
    """
    rows = plan["rows"]
    if not rows or not source_uri.startswith("arkleg-ftps:/Assembly/2025/"):
        raise ValueError("Recovery provenance missing")
    await db.execute(text("SET LOCAL lock_timeout = '3s'"))
    await db.execute(text("SET LOCAL statement_timeout = '30s'"))
    await db.execute(text("LOCK TABLE bill_actions IN SHARE ROW EXCLUSIVE MODE"))
    count = (
        await db.execute(
            text(
                "SELECT count(*) FROM bill_actions a JOIN bills b ON b.id=a.bill_id "
                "JOIN sessions s ON s.id=b.session_id WHERE s.jurisdiction='AR' "
                "AND s.code IN ('2025R','2026F','2026S1')"
            )
        )
    ).scalar_one()
    if count:
        raise ValueError(
            "Historical AR actions no longer empty; refuse overwrite or implicit replay"
        )
    # Validate joins AGAIN inside the write transaction, not only in the plan.
    known = {
        r.id: (r.code, r.bill_id)
        for r in (
            await db.execute(
                text(
                    "SELECT b.id,s.code,b.bill_id FROM bills b JOIN sessions s ON s.id=b.session_id "
                    "WHERE s.jurisdiction='AR' AND s.code IN ('2025R','2026F','2026S1')"
                )
            )
        ).all()
    }
    if any(known.get(bid) != key for bid, key in plan["joins"].items()):
        raise ValueError("Canonical join changed before recovery")
    baseline = text(
        "INSERT INTO bill_action_import_baselines(action_id,source_sha256,source_uri) "
        "VALUES (:action_id,:source_sha256,:source_uri)"
    )
    for offset in range(0, len(rows), 1000):
        chunk = rows[offset : offset + 1000]
        await db.execute(pg_insert(BillAction.__table__).values(chunk))
        await db.execute(
            baseline,
            [
                {
                    "action_id": r["id"],
                    "source_sha256": plan["summary"]["source_sha256"],
                    "source_uri": source_uri,
                }
                for r in chunk
            ],
        )
    return len(rows)
