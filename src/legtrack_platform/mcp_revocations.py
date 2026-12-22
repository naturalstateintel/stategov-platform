"""Offboarding is transactional. Delivery is at least once and time bounded."""

import logging
from datetime import UTC

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings

logger = logging.getLogger(__name__)


async def enqueue(
    db: AsyncSession, *, org: str | None = None, user: str | None = None,
    removed_at: float | None = None,
) -> None:
    await db.execute(
        text("""
            INSERT INTO mcp_revocations (member_org, member_user, cutoff)
            VALUES (:org, :user, least(clock_timestamp(), to_timestamp(:removed_at)))
        """),
        {"org": org, "user": user, "removed_at": removed_at},
    )


async def dispatch(db: AsyncSession) -> None:
    pending = (await db.execute(text("""
        SELECT id, member_org, member_user, cutoff FROM mcp_revocations
        WHERE next_attempt <= now() ORDER BY next_attempt, id LIMIT 8 FOR UPDATE SKIP LOCKED
    """))).all()
    if not pending:
        return
    settings = get_settings()
    base = settings.entitlements_url.rstrip("/")
    token = settings.mcp_revocation_token.strip()
    if not base or len(token) < 32 or token == settings.entitlements_service_token.strip():
        logger.error("MCP revocations pending without service configuration")
        return
    async with httpx.AsyncClient(timeout=3, follow_redirects=False) as client:
        for row in pending:
            try:
                response = await client.post(
                    f"{base}/v1/mcp/revoke-through",
                    headers={"Authorization": f"Bearer {token}"},
                    json={"org": row.member_org, "user": row.member_user,
                          "through": row.cutoff.astimezone(UTC).isoformat()},
                )
                if response.status_code == 204:
                    await db.execute(text("DELETE FROM mcp_revocations WHERE id=:id"), {"id": row.id})
                    continue
            except httpx.HTTPError:
                pass
            logger.error("MCP revocation delivery failed, retry queued id=%s", row.id)
            await db.execute(text("""
                UPDATE mcp_revocations SET attempts=attempts+1,
                next_attempt=now()+interval '1 minute' * least(attempts+1,15) WHERE id=:id
            """), {"id": row.id})
            # Do not stall ingestion on a failing downstream service.
            break
