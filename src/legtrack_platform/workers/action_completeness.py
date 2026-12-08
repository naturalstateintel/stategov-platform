"""Hold destructive cumulative action snapshots for explicit source review.

This detects disappearance of previously observed occurrences, not records the
source has never supplied. Neither a stable newest timestamp nor a stable row
count is a completeness certificate.

BLR-09 separates two kinds of disappearance:

- Mass truncation (more than 25 rows, or more than 2% of the retained rows in
  the represented sessions) always holds the whole snapshot for review.
- A targeted clerk correction (1 to 5 rows across at most 3 bills, or rows the
  BLR validator had already quarantined or flagged) passes through. The diff
  is recorded as a structured anomaly and any quarantined rows that vanished
  are marked reconciled.

Anything in between is still held, as before.
"""
from __future__ import annotations

import hashlib
import json
import logging
from collections import Counter
from collections.abc import Mapping
from typing import Any

from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from .. import storage
from ..models import Anomaly

logger = logging.getLogger(__name__)

ACTION_IDENTITY_FIELDS = (
    "bill_id", "action_date", "chamber", "action_code",
    "action_description", "arkleg_rcs",
)
_EXAMPLE_LIMIT = 25
REJECTION_RULE = "source_snapshot_rejected"
CORRECTION_RULE = "source_targeted_correction"
MASS_MISSING_ROWS = 25
MASS_MISSING_SHARE = 0.02
TARGETED_MAX_ROWS = 5
TARGETED_MAX_BILLS = 3


def _key(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(row.get(field) for field in ACTION_IDENTITY_FIELDS)


def _json(value: Any) -> str:
    return json.dumps(value, default=str, sort_keys=True, separators=(",", ":"))


def snapshot_fingerprint(rows: list[Mapping[str, Any]]) -> str:
    """Order-independent fingerprint that retains duplicate occurrences."""
    payload = sorted(_json([row.get(field) for field in ACTION_IDENTITY_FIELDS]) for row in rows)
    return hashlib.sha256(_json(payload).encode()).hexdigest()


def missing_occurrences(
    prior: list[Mapping[str, Any]], incoming: list[Mapping[str, Any]],
) -> list[Mapping[str, Any]]:
    remaining = Counter(_key(row) for row in incoming)
    missing = []
    for row in prior:
        key = _key(row)
        if remaining[key]:
            remaining[key] -= 1
        else:
            missing.append(row)
    return missing


def classify_disappearance(
    missing: list[Mapping[str, Any]], prior_count: int, quarantined_ids: set[Any],
) -> str:
    """Return "none", "mass", "targeted" or "hold" for a set of vanished rows."""
    if not missing:
        return "none"
    if len(missing) > MASS_MISSING_ROWS or len(missing) > MASS_MISSING_SHARE * prior_count:
        return "mass"
    if all(row.get("id") in quarantined_ids for row in missing):
        return "targeted"
    bills = {row.get("bill_id") for row in missing}
    if len(missing) <= TARGETED_MAX_ROWS and len(bills) <= TARGETED_MAX_BILLS:
        return "targeted"
    return "hold"


async def _quarantined_ids(db: AsyncSession, rows: list[Mapping[str, Any]]) -> set[Any]:
    from .blr_validator import open_quarantined_ids

    withheld = {row.get("id") for row in rows if row.get("validation_status") in ("quarantined", "suppressed")}
    ids = [row.get("id") for row in rows if row.get("id") is not None]
    return withheld | await open_quarantined_ids(db, ids)


async def _record_correction(
    db: AsyncSession, missing: list[Mapping[str, Any]], added: list[Mapping[str, Any]],
    quarantined_ids: set[Any], session_ids: list[Any],
) -> None:
    from datetime import UTC, datetime

    from .blr_validator import RECONCILED, resolve

    fields = (*ACTION_IDENTITY_FIELDS, "id", "validation_status")
    def examples(rows):
        return json.loads(_json([{field: row.get(field) for field in fields}
                                 for row in rows[:_EXAMPLE_LIMIT]]))
    reconciled = [row["id"] for row in missing if row.get("id") in quarantined_ids]
    logger.warning(
        "bill_actions: BLR-09 targeted correction missing=%d added=%d bills=%d reconciled=%d; snapshot accepted",
        len(missing), len(added), len({row.get("bill_id") for row in missing}), len(reconciled),
    )
    await db.execute(pg_insert(Anomaly.__table__).values(
        jurisdiction="AR", rule=CORRECTION_RULE,
        payload={
            "blr_rule": "BLR-09",
            "source": "ArkLeg FTPS /Session Information/ChamberActions.txt",
            "session_ids": sorted(map(str, session_ids)),
            "missing_count": len(missing), "added_count": len(added),
            "missing_bill_ids": sorted({str(row.get("bill_id")) for row in missing}),
            "missing_examples": examples(missing), "added_examples": examples(added),
            "reconciled_quarantine_action_ids": sorted(map(str, reconciled)),
        },
    ))
    if reconciled:
        await resolve(db, reconciled, RECONCILED, "source removed the quarantined row", now=datetime.now(UTC))


async def hold_destructive_snapshot(
    db: AsyncSession, source_text: str,
    incoming: list[Mapping[str, Any]], prior: list[Mapping[str, Any]],
    session_ids: list[Any],
) -> bool:
    """Return True and record evidence before a snapshot could remove facts.

    A targeted correction (BLR-09) returns False after recording the diff.
    """
    missing = missing_occurrences(prior, incoming)
    if not missing:
        return False
    added = missing_occurrences(incoming, prior)
    quarantined_ids = await _quarantined_ids(db, missing)
    verdict = classify_disappearance(missing, len(prior), quarantined_ids)
    if verdict == "targeted":
        await _record_correction(db, missing, added, quarantined_ids, session_ids)
        return False
    source_bytes = source_text.encode("utf-8")
    source_hash = hashlib.sha256(source_bytes).hexdigest()
    prior_hash = snapshot_fingerprint(prior)
    incoming_hash = snapshot_fingerprint(incoming)
    evidence_key = hashlib.sha256(_json([
        sorted(map(str, session_ids)), prior_hash, incoming_hash,
    ]).encode()).hexdigest()
    logger.error(
        "bill_actions: source_snapshot_rejected missing=%d added=%d retained=%d "
        "incoming_sha256=%s; retaining last accepted actions pending source review",
        len(missing), len(added), len(prior), source_hash,
    )
    already_recorded = (await db.execute(
        select(Anomaly.id).where(
            Anomaly.jurisdiction == "AR", Anomaly.rule == REJECTION_RULE,
            Anomaly.payload["evidence_key"].astext == evidence_key,
        ).limit(1)
    )).scalar_one_or_none()
    if already_recorded is not None:
        return True
    # Best-effort raw evidence. The DB record states explicitly when object
    # storage was unavailable; a hash alone is not a retained source copy.
    object_key = await storage.put_bytes(
        f"source-rejections/chamber-actions/{source_hash}.txt", source_bytes,
        content_type="text/plain; charset=utf-8",
    )
    fields = (*ACTION_IDENTITY_FIELDS, "id", "created_at")
    def examples(rows):
        return json.loads(_json([{field: row.get(field) for field in fields}
                                 for row in rows[:_EXAMPLE_LIMIT]]))
    await db.execute(pg_insert(Anomaly.__table__).values(
        jurisdiction="AR", rule=REJECTION_RULE,
        payload={
            "source": "ArkLeg FTPS /Session Information/ChamberActions.txt",
            "reason": "previously_observed_occurrences_missing",
            "blr09_verdict": verdict,
            "status_at_observation": "held_for_review",
            "evidence_key": evidence_key,
            "session_ids": sorted(map(str, session_ids)),
            "incoming_sha256": source_hash,
            "incoming_encoding": "decoded UTF-8 text",
            "prior_fingerprint": prior_hash,
            "incoming_fingerprint": incoming_hash,
            "raw_object_key": object_key,
            "retained_count": len(prior), "incoming_count": len(incoming),
            "missing_count": len(missing), "added_count": len(added),
            "missing_examples": examples(missing), "added_examples": examples(added),
            "example_limit": _EXAMPLE_LIMIT,
            "disclosure": "Last accepted actions retained. This source update is held for review; new actions in this update were not published.",
            "coverage_limit": "Cannot detect records never supplied by the source; this is not proof of completeness.",
        },
    ))
    return True
