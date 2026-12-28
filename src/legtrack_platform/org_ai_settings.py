"""Organization policy: the two AI controls, and whether reports stay with admins
(report_access.py). A workspace without a stored policy uses the defaults."""

from fastapi import HTTPException
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from . import org_audit
from .org_roles import Workspace

DEFAULTS = {
    "ai_summaries_enabled": True,
    "ai_connectors_enabled": True,
    "reports_admin_only": False,
}
_SELECT = (
    "SELECT ai_summaries_enabled, ai_connectors_enabled, reports_admin_only "
    "FROM org_ai_settings WHERE tenant_key = :tk"
)


async def read_settings(db: AsyncSession, tenant_key: str) -> dict[str, bool]:
    row = (await db.execute(text(_SELECT), {"tk": tenant_key})).mappings().one_or_none()
    return dict(row) if row is not None else DEFAULTS.copy()


async def patch_settings(
    db: AsyncSession, ws: Workspace, patch: dict[str, bool], request_id: str
) -> dict[str, bool]:
    params = {"tk": ws.tenant_key}
    # The unique key serializes competing first inserts. Lock the committed row
    # before merging the patch so independent field edits both survive.
    await db.execute(
        text("INSERT INTO org_ai_settings (tenant_key) VALUES (:tk) ON CONFLICT DO NOTHING"),
        params,
    )
    before = (await db.execute(text(_SELECT + " FOR UPDATE"), params)).mappings().one()
    changes = {k: v for k, v in patch.items() if before[k] != v}
    settings = {**before, **changes}
    if changes:
        await db.execute(
            text("""
                UPDATE org_ai_settings SET ai_summaries_enabled = :ai_summaries_enabled,
                    ai_connectors_enabled = :ai_connectors_enabled,
                    reports_admin_only = :reports_admin_only, revision = revision + 1,
                    updated_by = :actor, updated_at = clock_timestamp() WHERE tenant_key = :tk
            """),
            {**params, **settings, "actor": ws.user_id},
        )
        reports = {k: v for k, v in changes.items() if k == "reports_admin_only"}
        ai = {k: v for k, v in changes.items() if k not in reports}
        for action, part in (
            ("org.settings.ai_updated", ai),
            ("org.settings.reports_updated", reports),
        ):
            if part:
                await org_audit.record(
                    db,
                    ws.tenant_key,
                    ws.user_id,
                    action,
                    role=ws.role,
                    object_type="org",
                    object_id=ws.org_id,
                    detail={
                        "request_id": request_id,
                        "before": {k: before[k] for k in part},
                        "after": part,
                    },
                )
    await db.commit()
    return settings


DB_UNAVAILABLE_ERRORS = (SQLAlchemyError, OSError, TimeoutError)
_LEGACY_SELECT = """
    SELECT
        COALESCE(BOOL_AND(ai_summaries_enabled), TRUE) AS ai_summaries_enabled,
        COALESCE(BOOL_AND(ai_connectors_enabled), TRUE) AS ai_connectors_enabled
    FROM org_ai_settings
    WHERE tenant_key IN (
        SELECT superseded_by FROM tenant_watch_settings
        WHERE tenant_key = :tk AND superseded_at IS NOT NULL
        UNION ALL
        SELECT 'org:' || clerk_org_id FROM tenants WHERE id::text = :tk
    )
"""


async def read_effective_settings(db: AsyncSession, tenant_key: str) -> dict[str, bool]:
    """Resolve both AI policy flags for an org key or any linked legacy tenant key."""
    if tenant_key.startswith("org:"):
        settings = await read_settings(db, tenant_key)
        return {k: settings[k] for k in ("ai_summaries_enabled", "ai_connectors_enabled")}
    row = (await db.execute(text(_LEGACY_SELECT), {"tk": tenant_key})).mappings().one()
    return {
        "ai_summaries_enabled": bool(row["ai_summaries_enabled"]),
        "ai_connectors_enabled": bool(row["ai_connectors_enabled"]),
    }


async def connector_denial(db: AsyncSession, tenant_key: str) -> JSONResponse | None:
    """Check the organization behind a feed credential, including legacy tenant IDs."""
    try:
        blocked = not (await read_effective_settings(db, tenant_key))["ai_connectors_enabled"]
    except DB_UNAVAILABLE_ERRORS as exc:
        raise HTTPException(
            status_code=503,
            detail="Organization AI policy unavailable",
            headers={"Cache-Control": "private, no-store"},
        ) from exc
    if blocked:
        return JSONResponse(
            {"code": "ai_connectors_blocked"},
            status_code=403,
            headers={"Cache-Control": "private, no-store"},
        )
    return None
