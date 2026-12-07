"""SQL for the social tables (alembic 0053_legislator_social)."""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

PLATFORMS = ("x", "instagram", "facebook", "tiktok")
STATUSES = ("candidate", "held", "verified", "rejected")
ACCOUNT_TYPES = ("official", "campaign", "personal", "unknown")


@dataclass
class Candidate:
    id: UUID
    legislator_id: UUID
    full_name: str
    chamber: str | None
    district: str | None
    party: str | None
    jurisdiction: str
    platform: str
    handle: str
    url: str


def week_start(now: datetime) -> datetime:
    """Monday 00:00 UTC of the week holding `now`. The budget resets here."""
    now = now.astimezone(UTC)
    day = now.replace(hour=0, minute=0, second=0, microsecond=0)
    return day - timedelta(days=day.weekday())


async def upsert_candidate(
    db: AsyncSession,
    *,
    legislator_id: UUID,
    platform: str,
    handle: str,
    url: str,
    source: str,
    confidence: float,
) -> bool:
    """Insert a found handle as `candidate`. An existing row (any status) is
    left exactly as it is, so a re-discovery never changes a verdict. Returns
    True when the row is new."""
    row = (
        await db.execute(
            text(
                """
                INSERT INTO legislator_social_accounts
                    (legislator_id, platform, handle, url, discovery_source, discovery_confidence)
                VALUES (:lid, :platform, :handle, :url, :source, :conf)
                ON CONFLICT (legislator_id, platform, lower(handle)) DO NOTHING
                RETURNING id
                """
            ),
            {
                "lid": legislator_id,
                "platform": platform,
                "handle": handle,
                "url": url,
                "source": source,
                "conf": max(0.0, min(1.0, confidence)),
            },
        )
    ).first()
    if row is not None:
        await _audit(db, row[0], None, "candidate", f"discovery:{source}", None, None)
    return row is not None


async def _audit(
    db: AsyncSession,
    account_id: UUID,
    from_status: str | None,
    to_status: str,
    actor: str,
    evidence: dict[str, Any] | None,
    note: str | None,
) -> None:
    await db.execute(
        text(
            """
            INSERT INTO legislator_social_reviews
                (account_id, from_status, to_status, actor, evidence, note)
            VALUES (:aid, :f, :t, :actor, CAST(:ev AS JSONB), :note)
            """
        ),
        {
            "aid": account_id,
            "f": from_status,
            "t": to_status,
            "actor": actor,
            "ev": json.dumps(evidence) if evidence is not None else None,
            "note": note,
        },
    )


async def record_agent_verdict(
    db: AsyncSession,
    account_id: UUID,
    *,
    status: str,
    account_type: str,
    evidence: dict[str, Any],
) -> bool:
    """Write the AI check's result. Only touches a row still in `candidate`,
    so the AI can never overwrite a person's verdict or its own earlier one."""
    assert status in ("verified", "rejected", "held")
    if status == "verified" and not evidence:
        raise ValueError("a verified status needs evidence")
    row = (
        await db.execute(
            text(
                """
                UPDATE legislator_social_accounts
                SET status = :status, decided_by = 'agent', decided_at = now(),
                    evidence = CAST(:ev AS JSONB), account_type = :atype, updated_at = now()
                WHERE id = :id AND status = 'candidate'
                RETURNING id
                """
            ),
            {
                "id": account_id,
                "status": status,
                "ev": json.dumps(evidence),
                "atype": account_type if account_type in ACCOUNT_TYPES else "unknown",
            },
        )
    ).first()
    if row is None:
        return False
    await _audit(db, account_id, "candidate", status, "agent", evidence, None)
    return True


async def record_human_verdict(
    db: AsyncSession,
    account_id: UUID,
    *,
    status: str,
    reviewer: str,
    note: str | None,
) -> dict[str, Any] | None:
    """An operator's verdict. Overrides any earlier verdict; the AI evidence
    stays on the row for the record."""
    assert status in ("verified", "rejected")
    before = (
        await db.execute(
            text("SELECT status FROM legislator_social_accounts WHERE id = :id FOR UPDATE"),
            {"id": account_id},
        )
    ).first()
    if before is None:
        return None
    await db.execute(
        text(
            """
            UPDATE legislator_social_accounts
            SET status = :status, decided_by = 'human', decided_at = now(),
                reviewer = :reviewer, review_note = :note, updated_at = now()
            WHERE id = :id
            """
        ),
        {"id": account_id, "status": status, "reviewer": reviewer, "note": note},
    )
    await _audit(db, account_id, before[0], status, f"human:{reviewer}", None, note)
    return {"id": str(account_id), "from": before[0], "status": status}


async def add_manual_account(
    db: AsyncSession,
    *,
    legislator_id: UUID,
    platform: str,
    handle: str,
    url: str,
    reviewer: str,
    note: str | None,
) -> UUID | None:
    """An operator adds a handle they checked themselves: human-verified.
    Returns None when the handle already exists for that legislator."""
    row = (
        await db.execute(
            text(
                """
                INSERT INTO legislator_social_accounts
                    (legislator_id, platform, handle, url, discovery_source, discovery_confidence,
                     status, decided_by, decided_at, reviewer, review_note)
                VALUES (:lid, :platform, :handle, :url, 'manual', 1,
                        'verified', 'human', now(), :reviewer, :note)
                ON CONFLICT (legislator_id, platform, lower(handle)) DO NOTHING
                RETURNING id
                """
            ),
            {
                "lid": legislator_id,
                "platform": platform,
                "handle": handle,
                "url": url,
                "reviewer": reviewer,
                "note": note,
            },
        )
    ).first()
    if row is None:
        return None
    await _audit(db, row[0], None, "verified", f"human:{reviewer}", None, note)
    return row[0]


async def verified_for_legislator(db: AsyncSession, legislator_id: UUID) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                """
                SELECT platform, handle, url, account_type, decided_by, decided_at
                FROM legislator_social_accounts
                WHERE legislator_id = :lid AND status = 'verified' AND active
                ORDER BY CASE platform WHEN 'x' THEN 0 WHEN 'facebook' THEN 1
                                       WHEN 'instagram' THEN 2 ELSE 3 END, handle
                """
            ),
            {"lid": legislator_id},
        )
    ).mappings()
    return [dict(r) for r in rows]


async def verified_for_jurisdiction(
    db: AsyncSession, jurisdiction: str, platform: str | None
) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                """
                SELECT a.legislator_id, l.full_name, l.sponsor_name, l.chamber, l.district,
                       a.platform, a.handle, a.url, a.account_type, a.decided_by, a.decided_at
                FROM legislator_social_accounts a
                JOIN legislators l ON l.id = a.legislator_id
                WHERE l.jurisdiction = :jur AND a.status = 'verified' AND a.active
                  AND (CAST(:platform AS TEXT) IS NULL OR a.platform = :platform)
                ORDER BY l.full_name,
                         CASE a.platform WHEN 'x' THEN 0 WHEN 'facebook' THEN 1
                                         WHEN 'instagram' THEN 2 ELSE 3 END, a.handle
                """
            ),
            {"jur": jurisdiction, "platform": platform},
        )
    ).mappings()
    return [dict(r) for r in rows]


async def pending_candidates(
    db: AsyncSession, platforms: list[str], jurisdictions: list[str], limit: int
) -> list[Candidate]:
    rows = (
        await db.execute(
            text(
                """
                SELECT a.id, a.legislator_id, l.full_name, l.chamber, l.district, l.party,
                       l.jurisdiction, a.platform, a.handle, a.url
                FROM legislator_social_accounts a
                JOIN legislators l ON l.id = a.legislator_id
                WHERE a.status = 'candidate' AND a.active
                  AND a.platform = ANY(:platforms) AND l.jurisdiction = ANY(:jurs)
                ORDER BY a.discovery_confidence DESC, a.created_at
                LIMIT :limit
                """
            ),
            {"platforms": platforms, "jurs": jurisdictions, "limit": limit},
        )
    ).all()
    return [Candidate(*r) for r in rows]


async def legislators_to_search(
    db: AsyncSession,
    *,
    platform: str,
    source: str,
    jurisdictions: list[str],
    since: datetime,
    limit: int,
) -> list[dict[str, Any]]:
    """Legislators with no live (candidate, held or verified) account on the
    platform whom `source` has not looked for since `since`."""
    rows = (
        await db.execute(
            text(
                """
                SELECT l.id, l.full_name, l.chamber, l.district, l.party, l.jurisdiction
                FROM legislators l
                WHERE l.jurisdiction = ANY(:jurs)
                  AND NOT EXISTS (
                      SELECT 1 FROM legislator_social_accounts a
                      WHERE a.legislator_id = l.id AND a.platform = :platform
                        AND a.status IN ('candidate', 'held', 'verified'))
                  AND NOT EXISTS (
                      SELECT 1 FROM legislator_social_searches s
                      WHERE s.legislator_id = l.id AND s.platform = :platform
                        AND s.source = :source AND s.searched_at >= :since)
                ORDER BY l.full_name
                LIMIT :limit
                """
            ),
            {
                "jurs": jurisdictions,
                "platform": platform,
                "source": source,
                "since": since,
                "limit": limit,
            },
        )
    ).mappings()
    return [dict(r) for r in rows]


async def record_search(
    db: AsyncSession, legislator_id: UUID, platform: str, source: str, found: int
) -> None:
    await db.execute(
        text(
            """
            INSERT INTO legislator_social_searches (legislator_id, platform, source, found)
            VALUES (:lid, :platform, :source, :found)
            ON CONFLICT (legislator_id, platform, source)
            DO UPDATE SET searched_at = now(), found = EXCLUDED.found
            """
        ),
        {"lid": legislator_id, "platform": platform, "source": source, "found": found},
    )


async def week_spend(db: AsyncSession, now: datetime) -> Decimal:
    row = (
        await db.execute(
            text("SELECT COALESCE(SUM(cost_usd), 0) FROM social_ai_runs WHERE started_at >= :ws"),
            {"ws": week_start(now)},
        )
    ).first()
    return Decimal(row[0]) if row else Decimal(0)


async def start_run(db: AsyncSession) -> int:
    row = (await db.execute(text("INSERT INTO social_ai_runs DEFAULT VALUES RETURNING id"))).first()
    assert row is not None
    return int(row[0])


async def update_run(db: AsyncSession, run_id: int, **fields: Any) -> None:
    allowed = {
        "status", "searched", "discovered", "judged", "verified", "rejected",
        "held", "errors", "cost_usd", "error", "notes", "finished_at",
    }
    sets = []
    params: dict[str, Any] = {"id": run_id}
    for k, v in fields.items():
        if k not in allowed:
            raise ValueError(k)
        if k == "notes":
            sets.append("notes = CAST(:notes AS JSONB)")
            params[k] = json.dumps(v)
        else:
            sets.append(f"{k} = :{k}")
            params[k] = v
    await db.execute(text(f"UPDATE social_ai_runs SET {', '.join(sets)} WHERE id = :id"), params)


async def recent_runs(db: AsyncSession, limit: int = 10) -> list[dict[str, Any]]:
    rows = (
        await db.execute(
            text(
                """
                SELECT id, started_at, finished_at, status, searched, discovered, judged,
                       verified, rejected, held, errors, cost_usd, error
                FROM social_ai_runs ORDER BY started_at DESC LIMIT :limit
                """
            ),
            {"limit": limit},
        )
    ).mappings()
    return [dict(r) for r in rows]


async def review_queue(db: AsyncSession) -> list[dict[str, Any]]:
    """Every account with its legislator, for the operator screen."""
    rows = (
        await db.execute(
            text(
                """
                SELECT a.id, a.legislator_id, l.full_name, l.chamber, l.district, l.party,
                       l.jurisdiction, a.platform, a.handle, a.url, a.account_type,
                       a.discovery_source, a.discovery_confidence, a.status, a.decided_by,
                       a.decided_at, a.evidence, a.reviewer, a.review_note, a.active
                FROM legislator_social_accounts a
                JOIN legislators l ON l.id = a.legislator_id
                ORDER BY CASE a.status WHEN 'held' THEN 0 WHEN 'candidate' THEN 1
                                       WHEN 'verified' THEN 2 ELSE 3 END,
                         l.full_name, a.platform
                """
            )
        )
    ).mappings()
    return [dict(r) for r in rows]
