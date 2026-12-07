"""One-time carry-over of the legacy app's social handles into the core.

specs/legacy-feature-port.md section 3: the legacy verdicts carry over and
nobody re-reviews what is already decided.

Reads stategov-app's `legislator_social_accounts` (Postgres-App) and writes
`legislator_social_accounts` here, keyed by the same legislator id:

  legacy verified  -> verified, same decided_by (agent|human) and time, evidence kept
  legacy rejected  -> rejected, same
  legacy candidate -> held (the legacy review queue: the AI check left it for a person)

Idempotent (legacy_id is unique; an existing handle is never touched). Every
row written gets an audit row with actor `carryover:stategov-app`. Ends with a
parity check of counts per (platform, status).

    LEGACY_DATABASE_URL=... python -m legtrack_platform.scripts.social_carryover          # dry run
    LEGACY_DATABASE_URL=... python -m legtrack_platform.scripts.social_carryover --apply
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from collections import Counter

import asyncpg
from sqlalchemy import text

from ..db import session_scope

STATUS_MAP = {"verified": "verified", "rejected": "rejected", "candidate": "held"}
LEGACY_REVIEWER = "legacy-admin@stategov-app"


def map_row(r: dict) -> dict:
    status = STATUS_MAP[r["verification_status"]]
    decided_by = r["verified_by"] if r["verified_by"] in ("agent", "human") else None
    evidence = r["verification_evidence"]
    if isinstance(evidence, str):
        evidence = json.loads(evidence)
    if status == "verified" and decided_by != "human" and not evidence:
        raise ValueError(f"legacy verified row {r['id']} has no evidence and no human verdict")
    return {
        "legacy_id": r["id"],
        "legislator_id": str(r["legislator_id"]),
        "platform": r["platform"],
        "handle": r["handle"],
        "url": r["url"],
        "account_type": r["account_type"],
        "discovery_source": r["discovery_source"],
        "discovery_confidence": float(r["discovery_confidence"] or 0),
        "status": status,
        "decided_by": decided_by if status != "held" else None,
        "decided_at": r["verified_at"] if status != "held" else None,
        "evidence": json.dumps(evidence) if evidence else None,
        "reviewer": LEGACY_REVIEWER if decided_by == "human" else None,
        "review_note": "Verdict carried over from stategov-app" if decided_by == "human" else None,
        "active": r["active"],
        "created_at": r["created_at"],
    }


async def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--apply", action="store_true")
    args = ap.parse_args(argv)
    legacy_url = os.environ.get("LEGACY_DATABASE_URL", "")
    if not legacy_url:
        print("LEGACY_DATABASE_URL is required", file=sys.stderr)
        return 2
    conn = await asyncpg.connect(legacy_url)
    try:
        legacy = [
            dict(r)
            for r in await conn.fetch(
                """
                SELECT id::text AS id, legislator_id, platform, handle, url, account_type,
                       discovery_source, discovery_confidence, verification_status, verified_by,
                       verified_at, verification_evidence, active, created_at
                FROM legislator_social_accounts
                """
            )
        ]
    finally:
        await conn.close()
    rows = [map_row(r) for r in legacy]
    want = Counter((r["platform"], r["status"]) for r in rows)
    print(f"legacy rows: {len(rows)}  {dict(sorted(want.items()))}")

    async with session_scope() as db:
        known = {
            str(r[0])
            for r in (await db.execute(text("SELECT id FROM legislators"))).all()
        }
        missing = [r for r in rows if r["legislator_id"] not in known]
        if missing:
            print(f"{len(missing)} legacy rows point at legislators not in the core; stopping")
            return 1
        if not args.apply:
            print("dry run; re-run with --apply to write")
            return 0
        written = 0
        for r in rows:
            new = (
                await db.execute(
                    text(
                        """
                        INSERT INTO legislator_social_accounts
                            (legacy_id, legislator_id, platform, handle, url, account_type,
                             discovery_source, discovery_confidence, status, decided_by,
                             decided_at, evidence, reviewer, review_note, active, created_at)
                        VALUES (:legacy_id, :legislator_id, :platform, :handle, :url,
                                :account_type, :discovery_source, :discovery_confidence,
                                :status, :decided_by, :decided_at, CAST(:evidence AS JSONB),
                                :reviewer, :review_note, :active, :created_at)
                        ON CONFLICT DO NOTHING
                        RETURNING id
                        """
                    ),
                    r,
                )
            ).first()
            if new is None:
                continue
            written += 1
            await db.execute(
                text(
                    """
                    INSERT INTO legislator_social_reviews
                        (account_id, from_status, to_status, actor, evidence, note)
                    VALUES (:aid, NULL, :status, 'carryover:stategov-app', CAST(:ev AS JSONB), :note)
                    """
                ),
                {
                    "aid": new[0],
                    "status": r["status"],
                    "ev": r["evidence"],
                    "note": f"legacy id {r['legacy_id']}, legacy status, decided_by {r['decided_by']}",
                },
            )
        await db.commit()
        got = Counter(
            (p, s)
            for p, s in (
                await db.execute(
                    text(
                        "SELECT platform, status FROM legislator_social_accounts "
                        "WHERE legacy_id IS NOT NULL"
                    )
                )
            ).all()
        )
    print(f"written now: {written}; core carried-over rows: {dict(sorted(got.items()))}")
    if got != want:
        print("PARITY MISMATCH")
        return 1
    print("parity OK")
    return 0


if __name__ == "__main__":
    sys.exit(asyncio.run(main()))
