"""Unified alert control: who gets what, on which channel, how often.

docs/specs/unified-alert-control.md. The resolver is `alert_policy.py`; this
module loads rows, calls it, writes the result, and records the audit event.

Routes (all signed in; responses carry `Cache-Control: private, no-store`):

    GET    /me/alert-policy                        my effective policy in the active workspace
    PATCH  /me/alert-policy                        my overrides, preset, schedule, or reset
    GET    /org/alert-policy                       org defaults and locks (any active member)
    PATCH  /org/alert-policy                       org defaults and locks (owner/admin)
    GET    /org/members/alert-policies             every member's summary (owner/admin): role
                                                   and tier, list scope, live-alert settings
                                                   and resolved rules
    GET    /org/members/{user_id}/alert-policy     one member's effective policy (owner/admin)
    PATCH  /org/members/{user_id}/alert-policy     set/lock/reset a member's overrides (owner/admin)

The phone, consent and push-device routes that feed the `sms` and `push`
readiness here live in api/alert_channels.py.

`{user_id}` is the member's Clerk user id (as `GET /org/members` lists it) or
their internal users.id.

Errors: unknown categories/channels, invalid cadences, bad schedules and empty
patches are 422 `{"code": "invalid_policy", "path", "message"}`. A write that
touches a locked cell or schedule is refused whole with
403 `{"code": "rule_locked_by_org", "locked_paths": [...]}`. A body naming an
older `revision` is 409 `{"code": "stale"}`. Writes from a page drawn for
another account or organization are 409 `owner_changed` (auth.check_page_owner).

Legacy email preferences
------------------------
`users.email_event_cadences` (read by the legacy notifier, `GET/PATCH
/me/preferences` and the signed `/email/preferences` page) and the `email`
channel here are kept in step both ways: `sync_legacy_email_change` mirrors a
legacy write into the policy (refusing it when the rule is locked), and a
policy write mirrors any email cell it changes back into the legacy map. A
personal workspace with no policy row reads its email column from the legacy
map, so nobody's email preferences move when this ships.
"""

from __future__ import annotations

import dataclasses
import json
import re
import uuid
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm.attributes import set_committed_value

from .. import entitlements, org_audit, org_roles, team_roles
from ..admin_auth import is_admin_user
from ..alert_policy import (
    ACTOR_ADMIN,
    ACTOR_USER,
    CATEGORIES,
    CHANNEL_CADENCES,
    CHANNELS,
    EXTERNAL_CHANNELS,
    LEGACY_ROW_EVENT_TYPES,
    POST_LEGACY_ROWS,
    PRESET_KEYS,
    PRESETS,
    ConsentState,
    EffectiveAlertPolicy,
    LockedError,
    PlanError,
    PolicyError,
    apply_member_patch,
    apply_org_patch,
    channel_block,
    diff_paths,
    legacy_cadences_with,
    legacy_category_cadence,
    legacy_email_rules,
    resolve_alert_policy,
)
from ..alert_transports import mask_phone, sms_allowed, sms_live, sms_open_to_all
from ..auth import get_member_claims, request_user, user_for_clerk_id
from ..db import get_session
from ..models import User
from ..org_roles import Workspace, workspace_for
from ..sms_limits import limit_reached
from ..sms_org_hold import person_held, workspace_held

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_member_claims)]

router = APIRouter(tags=["alert-policy"])

NO_STORE = {"Cache-Control": "private, no-store"}
ACTION_ORG = "org.alerts.policy_updated"
ACTION_MEMBER = "org.alerts.member_policy_updated"
_CLERK_ID = re.compile(r"^[A-Za-z0-9_]{1,90}$")


# ── Errors ────────────────────────────────────────────────────────────────


async def locked_error_handler(_request: Request, exc: LockedError) -> JSONResponse:
    return JSONResponse(
        status_code=403,
        content={
            "code": "rule_locked_by_org",
            "message": "Your organization has locked this alert setting.",
            "locked_paths": exc.paths,
        },
        headers=NO_STORE,
    )


async def policy_error_handler(_request: Request, exc: PolicyError) -> JSONResponse:
    return JSONResponse(
        status_code=422,
        content={"code": "invalid_policy", "path": exc.path, "message": exc.message},
        headers=NO_STORE,
    )


def _org_required() -> HTTPException:
    return HTTPException(
        status_code=403,
        detail={"code": "org_required", "message": "Alert defaults belong to an organization."},
    )


def _stale(revision: int) -> HTTPException:
    return HTTPException(
        status_code=409,
        detail={"code": "stale", "message": "Someone else saved this first.", "revision": revision},
    )


# ── Loading ───────────────────────────────────────────────────────────────


def _json(value: Any) -> Any:
    if isinstance(value, str):
        return json.loads(value)
    return value


async def load_org_policy(
    db: AsyncSession, tenant_key: str | None, *, for_update: bool = False
) -> dict | None:
    if not tenant_key or not tenant_key.startswith("org:"):
        return None
    row = (
        (
            await db.execute(
                text(
                    "SELECT tenant_key, rules, digest_schedule, revision, updated_by, updated_at "
                    "FROM org_alert_policies WHERE tenant_key = :tk"
                    + (" FOR UPDATE" if for_update else "")
                ),
                {"tk": tenant_key},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return {
        "rules": _json(row["rules"]) or {},
        "digest_schedule": _json(row["digest_schedule"]) or {},
        "revision": row["revision"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


async def load_member_row(
    db: AsyncSession, user_id: uuid.UUID, tenant_key: str | None, *, for_update: bool = False
) -> dict | None:
    row = (
        (
            await db.execute(
                text(
                    "SELECT id, rules, digest_schedule, digest_schedule_locked_by_admin, revision, "
                    "updated_by, updated_at FROM user_alert_policies "
                    "WHERE user_id = :uid AND COALESCE(tenant_key, '') = COALESCE(CAST(:tk AS text), '')"
                    + (" FOR UPDATE" if for_update else "")
                ),
                {"uid": user_id, "tk": tenant_key},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return None
    return {
        "id": row["id"],
        "rules": _json(row["rules"]) or {},
        "digest_schedule": _json(row["digest_schedule"]),
        "digest_schedule_locked_by_admin": row["digest_schedule_locked_by_admin"],
        "revision": row["revision"],
        "updated_by": row["updated_by"],
        "updated_at": row["updated_at"],
    }


def member_doc(row: dict | None, legacy_cadences: dict | None, tenant_key: str | None) -> dict:
    """The member document the resolver reads.

    A personal workspace with no row yet reads its email column from the
    legacy per-type map, so the unified policy starts exactly where the
    account's email preferences already are.
    """
    if row is not None:
        return {
            "rules": row["rules"],
            "digest_schedule": row["digest_schedule"],
            "digest_schedule_locked_by_admin": row["digest_schedule_locked_by_admin"],
        }
    if tenant_key is None:
        return {
            "rules": legacy_email_rules(legacy_cadences),
            "digest_schedule": None,
            "digest_schedule_locked_by_admin": False,
        }
    return {"rules": {}, "digest_schedule": None, "digest_schedule_locked_by_admin": False}


_mask_phone = mask_phone


def sms_consent(sms: Any) -> tuple[bool, bool, bool, bool]:
    """(phone present, verified, opted in, opted out) from a user_sms_channels row or None.

    A carrier STOP sets `opted_out_at` and only an explicit re-opt-in (a
    verified code, or START) clears it, so a set `opted_out_at` is an opt-out
    whatever else the row says. The SMS adapter applies the same rule at send
    time.
    """
    if sms is None:
        return False, False, False, False
    opted_out = sms["opted_out_at"] is not None
    return (
        bool(sms["phone_e164"]),
        sms["verified_at"] is not None,
        sms["opted_in_at"] is not None and not opted_out,
        opted_out,
    )


async def load_consent(db: AsyncSession, user: User) -> tuple[ConsentState, dict]:
    """The recipient's consent gates, and the readiness facts the UI shows."""
    email = (user.email or "").strip()
    row = (
        (
            await db.execute(
                text(
                    """
                SELECT
                  EXISTS (SELECT 1 FROM email_suppressions es
                          WHERE lower(es.email) = lower(CAST(:email AS text))) AS suppressed,
                  (SELECT email_enabled FROM users WHERE id = :uid) AS email_enabled,
                  (SELECT count(*) FROM notification_devices nd
                   WHERE nd.user_id = :uid AND nd.active) AS push_devices,
                  sms.user_id AS sms_user, sms.phone_e164, sms.verified_at, sms.opted_in_at,
                  sms.opted_out_at, sms.verification_expires_at
                FROM (SELECT 1) one
                LEFT JOIN user_sms_channels sms ON sms.user_id = :uid
                """
                ),
                {"email": email, "uid": user.id},
            )
        )
        .mappings()
        .one()
    )
    present, verified, opted_in, opted_out = sms_consent(
        row if row["sms_user"] is not None else None
    )
    consent = ConsentState(
        email_present=bool(email),
        email_suppressed=bool(email) and bool(row["suppressed"]),
        email_enabled=bool(row["email_enabled"]),
        phone_present=present,
        phone_verified=verified,
        sms_opted_in=opted_in,
        sms_opted_out=opted_out,
        push_device_count=int(row["push_devices"] or 0),
    )
    expires = row["verification_expires_at"]
    return consent, {
        "phone": row["phone_e164"],
        "phone_masked": mask_phone(row["phone_e164"]),
        "pending_verification": expires is not None and expires > datetime.now(UTC),
    }


def readiness(consent: ConsentState, facts: dict) -> dict:
    email_block = channel_block("email", consent)
    sms_block = channel_block("sms", consent)
    push_block = channel_block("push", consent)
    return {
        "in_app": {"ready": True, "blocked_reason": None},
        "email": {
            "ready": email_block is None,
            "blocked_reason": email_block,
            "entitled": consent.email_entitled,
            "address_present": consent.email_present,
            "suppressed": consent.email_suppressed,
            "enabled": consent.email_enabled,
        },
        "sms": {
            "available": bool(facts.get("sms_available")),
            "ready": sms_block is None,
            "blocked_reason": sms_block,
            "entitled": consent.sms_entitled,
            "phone_masked": facts.get("phone_masked"),
            "verified": consent.phone_verified,
            "opted_in": consent.sms_opted_in,
            "opted_out": consent.sms_opted_out,
            "pending_verification": bool(facts.get("pending_verification")),
            "limit": facts.get("sms_limit"),
        },
        "push": {
            "ready": push_block is None,
            "blocked_reason": push_block,
            "device_count": consent.push_device_count,
        },
    }


CATALOG = {
    "categories": [{"key": k, "label": label} for k, label in CATEGORIES],
    "channels": [
        {"key": k, "label": label, "cadences": list(CHANNEL_CADENCES[k])} for k, label in CHANNELS
    ],
    "presets": list(PRESET_KEYS),
}


def _has_unlocked_overrides(doc: dict) -> bool:
    for row in (doc.get("rules") or {}).values():
        for cell in (row or {}).values():
            if isinstance(cell, dict) and not cell.get("locked_by_admin"):
                return True
    return doc.get("digest_schedule") is not None and not doc.get("digest_schedule_locked_by_admin")


def member_status(row: dict | None) -> str:
    """`inheriting` (no overrides), `admin_set` (any admin-written override), else `custom`."""
    if row is None:
        return "inheriting"
    cells = [
        cell
        for r in (row.get("rules") or {}).values()
        for cell in (r or {}).values()
        if isinstance(cell, dict)
    ]
    schedule = row.get("digest_schedule")
    if not cells and schedule is None:
        return "inheriting"
    admin = any(c.get("set_by") == ACTOR_ADMIN or c.get("locked_by_admin") for c in cells)
    if isinstance(schedule, dict) and schedule.get("set_by") == ACTOR_ADMIN:
        admin = True
    if row.get("digest_schedule_locked_by_admin"):
        admin = True
    return "admin_set" if admin else "custom"


async def texts_offered(
    db: AsyncSession, user: User, tenant_key: str | None, phone: str | None
) -> bool:
    """Whether Settings may offer this person text alerts now.

    The routes and the SMS adapter decide what is sent. This only keeps the app
    from offering a number box that would be refused. During the pilot the
    offer goes to listed numbers and to our own admins, who have none on file yet.
    """
    if not sms_live():
        return False
    if not (
        sms_open_to_all()
        or (phone and sms_allowed(phone))
        or await is_admin_user(user.clerk_user_id or "", user.email)
    ):
        return False
    return not workspace_held(tenant_key) and await person_held(db, user.clerk_user_id) is False


async def _resolved_for(
    db: AsyncSession, user: User, tenant_key: str | None
) -> tuple[dict | None, dict | None, dict, EffectiveAlertPolicy, ConsentState, dict]:
    org = await load_org_policy(db, tenant_key)
    row = await load_member_row(db, user.id, tenant_key)
    doc = member_doc(row, user.email_event_cadences, tenant_key)
    consent, facts = await load_consent(db, user)
    facts["sms_available"] = await texts_offered(db, user, tenant_key, facts.pop("phone"))
    if facts["sms_available"]:
        facts["sms_limit"] = await limit_reached(db, user.id, datetime.now(UTC))
    consent = await with_plan(consent, user.clerk_user_id, tenant_key)
    return org, row, doc, resolve_alert_policy(org, doc, consent), consent, facts


async def with_plan(
    consent: ConsentState,
    clerk_user_id: str | None,
    tenant_key: str | None,
    *,
    unknown_allows: bool = False,
) -> ConsentState:
    """`consent` with the plan gates (alerts_email, alerts_sms) for this workspace."""
    gates = await entitlements.channel_gates(
        tenant_key, clerk_user_id, unknown_allows=unknown_allows
    )
    return dataclasses.replace(consent, email_entitled=gates["email"], sms_entitled=gates["sms"])


async def unentitled_channels(clerk_user_id: str | None, tenant_key: str | None) -> frozenset[str]:
    """The paid channels this member's plan lacks, for apply_member_patch."""
    gates = await entitlements.channel_gates(tenant_key, clerk_user_id)
    return frozenset(ch for ch, ok in gates.items() if not ok)


def _policy_out(
    *,
    user: User,
    tenant_key: str | None,
    org: dict | None,
    row: dict | None,
    doc: dict,
    effective: EffectiveAlertPolicy,
    consent: ConsentState,
    facts: dict,
    can_manage_org: bool,
) -> dict:
    return {
        "user_id": user.clerk_user_id,
        "workspace": tenant_key or f"user:{user.clerk_user_id}",
        "tenant_key": tenant_key,
        **effective.to_dict(),
        "channels": readiness(consent, facts),
        "push_device_count": consent.push_device_count,
        "status": member_status(row) if tenant_key else ("custom" if row else "inheriting"),
        "has_overrides": _has_unlocked_overrides(doc) if row is not None else False,
        "locked_count": effective.locked_count(),
        "can_manage_org": can_manage_org,
        "revision": row["revision"] if row else 0,
        "org_revision": org["revision"] if org else 0,
        "catalog": CATALOG,
    }


def _no_store(response: Response) -> None:
    response.headers.update(NO_STORE)


# ── Writing ───────────────────────────────────────────────────────────────


async def _write_member_row(
    db: AsyncSession,
    user_id: uuid.UUID,
    tenant_key: str | None,
    doc: dict,
    actor_id: uuid.UUID,
) -> int:
    """Upsert one member row with `doc`, bumping its revision. Returns the new revision."""
    params = {
        "uid": user_id,
        "tk": tenant_key,
        "rules": json.dumps(doc["rules"]),
        "sched": None if doc["digest_schedule"] is None else json.dumps(doc["digest_schedule"]),
        "locked": bool(doc["digest_schedule_locked_by_admin"]),
        "actor": actor_id,
    }
    return (
        await db.execute(
            text(
                """
                INSERT INTO user_alert_policies
                    (user_id, tenant_key, rules, digest_schedule,
                     digest_schedule_locked_by_admin, updated_by)
                VALUES (:uid, :tk, CAST(:rules AS jsonb), CAST(:sched AS jsonb), :locked, :actor)
                ON CONFLICT (user_id, (COALESCE(tenant_key, ''))) DO UPDATE SET
                    rules = EXCLUDED.rules,
                    digest_schedule = EXCLUDED.digest_schedule,
                    digest_schedule_locked_by_admin = EXCLUDED.digest_schedule_locked_by_admin,
                    updated_by = EXCLUDED.updated_by,
                    updated_at = now(),
                    revision = user_alert_policies.revision + 1
                RETURNING revision
                """
            ),
            params,
        )
    ).scalar_one()


async def _lock_member_row(db: AsyncSession, user_id: uuid.UUID, tenant_key: str | None) -> None:
    """Serialize writers on one member row, creating nothing.

    A row-level lock when the row exists; otherwise a transaction advisory
    lock on the (user, workspace) pair, so two first writes cannot race.
    """
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"user_alert_policies:{user_id}:{tenant_key or ''}"},
    )


def _doc_key(doc: dict) -> str:
    return json.dumps(
        {
            "rules": doc.get("rules") or {},
            "digest_schedule": doc.get("digest_schedule"),
            "digest_schedule_locked_by_admin": bool(doc.get("digest_schedule_locked_by_admin")),
        },
        sort_keys=True,
    )


def _touched_email_categories(
    patch: dict[str, Any], after: EffectiveAlertPolicy, *, include_post_legacy: bool
) -> set[str]:
    """Legacy email categories explicitly touched by `patch`.

    When an organization member has no policy row yet, `before` resolves from
    the system default (Daily Brief) rather than `users.email_event_cadences`,
    which may still hold older all-immediate values. Tracking the categories
    the patch named ensures clicking a preset or turning documents off still
    mirrors to `users.email_event_cadences` even when `before` and `after`
    share the same effective cadence.
    """
    allowed = {
        cat
        for cat in LEGACY_ROW_EVENT_TYPES
        if include_post_legacy or cat not in POST_LEGACY_ROWS
    }
    touched: set[str] = set()
    if patch.get("reset"):
        return allowed
    preset = patch.get("preset")
    if isinstance(preset, str) and preset in PRESETS:
        for cat, cells in PRESETS[preset].items():
            if cat in allowed and "email" in cells:
                touched.add(cat)
    rules = patch.get("rules")
    if isinstance(rules, dict):
        for cat, cells in rules.items():
            if cat not in allowed:
                continue
            if cells is None or (isinstance(cells, dict) and "email" in cells):
                touched.add(cat)
    if "digest_schedule" in patch:
        sched = patch["digest_schedule"]
        if sched is None or (isinstance(sched, dict) and "frequency" in sched):
            for cat in allowed:
                if after.cell(cat, "email").cadence == "digest":
                    touched.add(cat)
    return touched


async def _mirror_email_to_legacy(
    db: AsyncSession,
    user: User,
    before: EffectiveAlertPolicy,
    after: EffectiveAlertPolicy,
    *,
    include_post_legacy: bool = True,
    touched_categories: set[str] | None = None,
) -> None:
    """Rewrite the legacy per-type rows whose effective email cadence this write changed."""
    current = (
        await db.execute(
            text("SELECT email_event_cadences FROM users WHERE id = :uid"), {"uid": user.id}
        )
    ).scalar_one()
    cadences = dict(_json(current) or {})
    updated = dict(cadences)
    frequency = after.digest_schedule["frequency"]
    for category in LEGACY_ROW_EVENT_TYPES:
        if not include_post_legacy and category in POST_LEGACY_ROWS:
            continue
        old = before.cell(category, "email").cadence
        new = after.cell(category, "email").cadence
        schedule_moved = new == "digest" and before.digest_schedule["frequency"] != frequency
        explicitly_touched = bool(touched_categories and category in touched_categories)
        if old != new or schedule_moved or explicitly_touched:
            updated = legacy_cadences_with(updated, category, new, frequency)
    if updated != cadences:
        await db.execute(
            text("UPDATE users SET email_event_cadences = CAST(:c AS jsonb) WHERE id = :uid"),
            {"c": json.dumps(updated), "uid": user.id},
        )
        set_committed_value(user, "email_event_cadences", updated)


async def sync_legacy_email_change(
    db: AsyncSession,
    user: User,
    old_cadences: dict | None,
    new_cadences: dict | None,
    tenant_keys: list[str | None],
) -> None:
    """Mirror a legacy email-preference write into the unified policy. Caller commits.

    Only the legacy rows whose cadence actually changed are considered. If any
    of them is locked (by the organization, or by an admin for this member) in
    any of `tenant_keys`, nothing is written and LockedError is raised.
    """
    changed = {
        category: legacy_category_cadence(new_cadences, category)
        for category in LEGACY_ROW_EVENT_TYPES
        if legacy_category_cadence(old_cadences, category)
        != legacy_category_cadence(new_cadences, category)
    }
    if not changed:
        return
    plans = []
    locked: list[str] = []
    for tenant_key in dict.fromkeys(tenant_keys):
        await _lock_member_row(db, user.id, tenant_key)
        org = await load_org_policy(db, tenant_key)
        row = await load_member_row(db, user.id, tenant_key, for_update=True)
        doc = member_doc(row, old_cadences, tenant_key)
        effective = resolve_alert_policy(org, doc, None)
        for category, cadence in changed.items():
            cell = effective.cell(category, "email")
            if cell.locked and cell.cadence != cadence:
                locked.append(f"rules.{category}.email")
        plans.append((tenant_key, row, doc, effective))
    if locked:
        raise LockedError(locked)
    for tenant_key, _row, doc, effective in plans:
        rules = json.loads(json.dumps(doc["rules"]))
        for category, cadence in changed.items():
            if effective.cell(category, "email").locked:
                continue
            rules.setdefault(category, {})["email"] = {
                "cadence": cadence,
                "set_by": ACTOR_USER,
                "locked_by_admin": False,
            }
        new_doc = {**doc, "rules": rules}
        if _doc_key(new_doc) != _doc_key(doc):
            await _write_member_row(db, user.id, tenant_key, new_doc, user.id)


async def known_org_tenants(db: AsyncSession, user_id: uuid.UUID) -> list[str]:
    """Organization workspaces whose alert policy reaches this account without a
    session to name them: ones it already has a policy row in, active org
    memberships (excluding outside reviewers and walled-off rows), plus ones
    whose alert list names it and that have set an organization policy."""
    return list(
        (
            await db.execute(
                text(
                    "SELECT tenant_key FROM user_alert_policies "
                    "WHERE user_id = :uid AND tenant_key LIKE 'org:%' "
                    "UNION "
                    "SELECT 'org:' || r.org_id FROM org_member_roles r "
                    "JOIN org_alert_policies p ON p.tenant_key = 'org:' || r.org_id "
                    "JOIN users u ON u.id = :uid "
                    "WHERE r.user_id = u.clerk_user_id AND r.role <> 'outside_reviewer' "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM org_restricted_users ru "
                    "   WHERE ru.clerk_org_id = r.org_id "
                    "     AND (ru.clerk_user_id = r.user_id OR lower(ru.email) = lower(u.email))"
                    ") "
                    "UNION "
                    "SELECT s.tenant_key FROM tenant_watch_settings s "
                    "JOIN org_alert_policies p ON p.tenant_key = s.tenant_key "
                    "JOIN users u ON u.id = :uid "
                    "WHERE s.tenant_key LIKE 'org:%' "
                    "AND s.notify_clerk_user_ids @> jsonb_build_array(u.clerk_user_id) "
                    "ORDER BY 1"
                ),
                {"uid": user_id},
            )
        ).scalars()
    )


# ── Request bodies ────────────────────────────────────────────────────────


class PolicyPatchIn(BaseModel):
    """A partial policy write. Omitted fields are left alone.

    `rules`: {category: {channel: cadence | null | {"cadence", "locked"}}}; null
    clears an override back to inherited. `locked` is for admins only.
    `digest_schedule`: partial schedule object (merged onto the current one),
    or null to inherit; admins may add `"locked": bool`.
    `preset`: session_live | daily_brief | quiet (writes unlocked cells only).
    `reset`: true clears overrides back to the inherited defaults.
    `revision`: the revision the client read; an older one is 409 stale.
    """

    model_config = ConfigDict(extra="forbid")

    rules: dict[str, Any] | None = None
    digest_schedule: dict[str, Any] | None = None
    preset: str | None = None
    reset: bool | None = None
    revision: int | None = None


def _patch_dict(body: PolicyPatchIn) -> dict:
    fields = body.model_fields_set
    for name in ("rules", "preset", "reset"):
        if name in fields and getattr(body, name) is None:
            raise PolicyError(name, "null is not allowed")
    patch = {
        k: getattr(body, k) for k in ("rules", "digest_schedule", "preset", "reset") if k in fields
    }
    if not patch or (set(patch) == {"reset"} and not patch["reset"]):
        raise PolicyError("body", "empty patch")
    return patch


# ── Workspace and people ──────────────────────────────────────────────────


async def _workspace(claims: dict) -> Workspace:
    return await workspace_for(claims)


async def _org_admin(claims: dict) -> Workspace:
    ws = await workspace_for(claims)
    if not ws.is_org:
        raise _org_required()
    ws.require("admin")
    return ws


async def _target_member(db: AsyncSession, ws: Workspace, ref: str) -> User:
    """The users row of an active member of `ws`'s organization, or 404."""
    user: User | None = None
    clerk_id = ref
    try:
        internal = uuid.UUID(ref)
    except ValueError:
        internal = None
    if internal is not None:
        found = (
            await db.execute(
                text("SELECT clerk_user_id FROM users WHERE id = :id"), {"id": internal}
            )
        ).scalar_one_or_none()
        if found is None:
            raise _member_not_found()
        clerk_id = found
    elif not _CLERK_ID.match(ref or ""):
        raise _member_not_found()
    role = await org_roles.clerk_member_role(ws.org_id or "", clerk_id)
    if role is None:
        raise _member_not_found()
    user = await user_for_clerk_id(db, clerk_id)
    return user


def _member_not_found() -> HTTPException:
    return HTTPException(
        status_code=404,
        detail={
            "code": "member_not_found",
            "message": "No active member of this organization has that id.",
        },
    )


async def _audit(
    db: AsyncSession,
    ws: Workspace,
    action: str,
    object_id: str,
    changes: list[dict],
    **extra: Any,
) -> None:
    await org_audit.record(
        db,
        ws.tenant_key,
        ws.user_id,
        action,
        role=ws.role,
        object_type="alert_policy",
        object_id=object_id,
        detail={
            "org": ws.tenant_key,
            "at": datetime.now(UTC).isoformat(),
            "changes": changes,
            **extra,
        },
    )


# The notice shipped in stategov-one 5ed7fe6c. Older accounts can also have
# synthetic "user_override" cells from legacy defaults. Require a dated,
# personal write to this exact workspace, with a choice still in effect.
_NOTICE_AT = datetime(2026, 12, 13, 23, 40, 44, tzinfo=UTC)


def _review_previous_alerts(row: dict | None, user_id: uuid.UUID) -> bool:
    if not row or row["updated_by"] != user_id or row["updated_at"] >= _NOTICE_AT:
        return False
    schedule = row.get("digest_schedule") or {}
    if (
        not row["digest_schedule_locked_by_admin"]
        and isinstance(schedule, dict)
        and schedule.get("set_by") == ACTOR_USER
    ):
        return True
    return any(
        cell.get("set_by") == ACTOR_USER and not cell.get("locked_by_admin")
        for channels in (row.get("rules") or {}).values()
        if isinstance(channels, dict)
        for cell in channels.values()
        if isinstance(cell, dict)
    )


# ── /me/alert-policy ──────────────────────────────────────────────────────


async def read_user_policy(
    request: Request, response: Response, db: AsyncSession, ws: Workspace
) -> dict:
    """Resolve and format the effective alert policy for `ws` (personal or org member)."""
    _no_store(response)
    user = await request_user(request, db, ws.user_id)
    tenant_key = ws.tenant_key if ws.is_org else None
    org, row, doc, effective, consent, facts = await _resolved_for(db, user, tenant_key)
    policy = _policy_out(
        user=user,
        tenant_key=tenant_key,
        org=org,
        row=row,
        doc=doc,
        effective=effective,
        consent=consent,
        facts=facts,
        can_manage_org=ws.is_org and ws.can("admin"),
    )
    policy["review_previous_alerts"] = _review_previous_alerts(row, user.id)
    return policy


async def update_user_policy(
    body: PolicyPatchIn,
    request: Request,
    response: Response,
    db: AsyncSession,
    ws: Workspace,
) -> dict:
    """Apply a user-actor patch to `ws`'s own alert policy, honoring org locks and plan gates."""
    _no_store(response)
    patch = _patch_dict(body)
    user = await request_user(request, db, ws.user_id)
    tenant_key = ws.tenant_key if ws.is_org else None
    await _lock_member_row(db, user.id, tenant_key)
    org = await load_org_policy(db, tenant_key)
    row = await load_member_row(db, user.id, tenant_key, for_update=True)
    if body.revision is not None and body.revision != (row["revision"] if row else 0):
        raise _stale(row["revision"] if row else 0)
    doc = member_doc(row, user.email_event_cadences, tenant_key)
    try:
        new_doc = apply_member_patch(
            doc,
            org,
            patch,
            actor=ACTOR_USER,
            unentitled=await unentitled_channels(user.clerk_user_id, tenant_key),
        )
    except PlanError as exc:
        await db.rollback()
        raise entitlements.not_entitled(
            exc.feature, "Upgrade your plan to turn on this alert channel."
        ) from exc
    before = resolve_alert_policy(org, doc, None)
    after = resolve_alert_policy(org, new_doc, None)
    changed = _doc_key(new_doc) != _doc_key(doc)
    if changed:
        await _write_member_row(db, user.id, tenant_key, new_doc, user.id)
    # Mirror email rules onto `users.email_event_cadences` for both personal
    # and organization saves so legacy notifier passes (and personal-scoped
    # committee-follow alerts) honor choices made in an org workspace. Post-
    # legacy rows (`watchlist_additions`, `new_bills`) are already policy-
    # routed per workspace and stay scoped to their org row.
    include_post_legacy = tenant_key is None
    touched = _touched_email_categories(patch, after, include_post_legacy=include_post_legacy)
    if changed or touched:
        await _mirror_email_to_legacy(
            db,
            user,
            before,
            after,
            include_post_legacy=include_post_legacy,
            touched_categories=touched,
        )
    # Commit either way: a no-op wrote nothing and only releases the row lock.
    await db.commit()
    org, row, doc, effective, consent, facts = await _resolved_for(db, user, tenant_key)
    return _policy_out(
        user=user,
        tenant_key=tenant_key,
        org=org,
        row=row,
        doc=doc,
        effective=effective,
        consent=consent,
        facts=facts,
        can_manage_org=ws.is_org and ws.can("admin"),
    )


@router.get("/me/alert-policy")
async def get_my_policy(
    request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    ws = await _workspace(claims)
    return await read_user_policy(request, response, db, ws)


@router.patch("/me/alert-policy")
async def patch_my_policy(
    body: PolicyPatchIn, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    ws = await _workspace(claims)
    return await update_user_policy(body, request, response, db, ws)


# ── /org/alert-policy ─────────────────────────────────────────────────────


def _org_out(ws: Workspace, org: dict | None) -> dict:
    effective = resolve_alert_policy(org, None, None).to_dict()
    rules = {
        cat: {ch: {k: cell[k] for k in ("cadence", "source", "locked")} for ch, cell in row.items()}
        for cat, row in effective["rules"].items()
    }
    return {
        "tenant_key": ws.tenant_key,
        "rules": rules,
        "digest_schedule": effective["digest_schedule"],
        "revision": org["revision"] if org else 0,
        "updated_at": org["updated_at"].isoformat() if org and org["updated_at"] else None,
        "updated_by": str(org["updated_by"]) if org and org["updated_by"] else None,
        "can_manage": ws.can("admin"),
        "catalog": CATALOG,
    }


@router.get("/org/alert-policy")
async def get_org_policy(response: Response, db: DbSession, claims: Claims) -> dict:
    _no_store(response)
    ws = await _workspace(claims)
    if not ws.is_org:
        raise _org_required()
    return _org_out(ws, await load_org_policy(db, ws.tenant_key))


@router.patch("/org/alert-policy")
async def patch_org_policy(
    body: PolicyPatchIn, request: Request, response: Response, db: DbSession, claims: Claims
) -> dict:
    _no_store(response)
    patch = _patch_dict(body)
    ws = await _org_admin(claims)
    actor = await request_user(request, db, claims["sub"])
    # The row lock serializes writers once the row exists; the advisory lock
    # covers the first write, when there is no row to lock yet.
    await db.execute(
        text("SELECT pg_advisory_xact_lock(hashtext(:k))"),
        {"k": f"org_alert_policies:{ws.tenant_key}"},
    )
    org = await load_org_policy(db, ws.tenant_key, for_update=True)
    current = org["revision"] if org else 0
    if body.revision is not None and body.revision != current:
        raise _stale(current)
    before = {
        "rules": org["rules"] if org else {},
        "digest_schedule": org["digest_schedule"] if org else {},
    }
    after = apply_org_patch(before, patch)
    changes = diff_paths(before, after)
    if not changes:
        await db.commit()
        return _org_out(ws, org)
    await db.execute(
        text(
            """
            INSERT INTO org_alert_policies (tenant_key, rules, digest_schedule, updated_by)
            VALUES (:tk, CAST(:r AS jsonb), CAST(:s AS jsonb), :u)
            ON CONFLICT (tenant_key) DO UPDATE SET
                rules = EXCLUDED.rules,
                digest_schedule = EXCLUDED.digest_schedule,
                updated_by = EXCLUDED.updated_by,
                updated_at = now(),
                revision = org_alert_policies.revision + 1
            """
        ),
        {
            "tk": ws.tenant_key,
            "r": json.dumps(after["rules"]),
            "s": json.dumps(after["digest_schedule"]),
            "u": actor.id,
        },
    )
    await _audit(db, ws, ACTION_ORG, ws.tenant_key, changes)
    await db.commit()
    return _org_out(ws, await load_org_policy(db, ws.tenant_key))


# ── /org/members/*/alert-policy ───────────────────────────────────────────


@router.get("/org/members/alert-policies")
async def list_member_policies(response: Response, db: DbSession, claims: Claims) -> dict:
    _no_store(response)
    ws = await _org_admin(claims)
    members, known = await org_roles.clerk_org_members(ws.org_id or "")
    clerk_ids = [m["user_id"] for m in members]
    users = {
        r.clerk_user_id: r
        for r in (
            await db.execute(
                text(
                    "SELECT id, clerk_user_id, email, email_enabled, email_event_cadences "
                    "FROM users WHERE clerk_user_id = ANY(:ids)"
                ),
                {"ids": clerk_ids},
            )
        ).all()
    }
    user_ids = [u.id for u in users.values()]
    rows: dict[uuid.UUID, dict] = {}
    sms: dict[uuid.UUID, Any] = {}
    if user_ids:
        for r in (
            await db.execute(
                text(
                    "SELECT user_id, rules, digest_schedule, digest_schedule_locked_by_admin, "
                    "revision FROM user_alert_policies WHERE tenant_key = :tk AND user_id = ANY(:ids)"
                ),
                {"tk": ws.tenant_key, "ids": user_ids},
            )
        ).mappings():
            rows[r["user_id"]] = {
                "rules": _json(r["rules"]) or {},
                "digest_schedule": _json(r["digest_schedule"]),
                "digest_schedule_locked_by_admin": r["digest_schedule_locked_by_admin"],
                "revision": r["revision"],
            }
        for r in (
            await db.execute(
                text("SELECT * FROM user_sms_channels WHERE user_id = ANY(:ids)"), {"ids": user_ids}
            )
        ).mappings():
            sms[r["user_id"]] = r
        devices = {
            r.user_id: int(r.n)
            for r in (
                await db.execute(
                    text(
                        "SELECT user_id, count(*) AS n FROM notification_devices "
                        "WHERE user_id = ANY(:ids) AND active GROUP BY user_id"
                    ),
                    {"ids": user_ids},
                )
            ).all()
        }
    else:
        devices = {}
    emails = [(m.get("email") or "").strip().lower() for m in members if m.get("email")] + [
        (u.email or "").strip().lower() for u in users.values() if u.email
    ]
    suppressed = (
        set(
            (
                await db.execute(
                    text(
                        "SELECT lower(email) FROM email_suppressions WHERE lower(email) = ANY(:e)"
                    ),
                    {"e": emails},
                )
            ).scalars()
        )
        if emails
        else set()
    )
    org = await load_org_policy(db, ws.tenant_key)
    # The team view of each member (wave 106Q): tier, which lists an admin
    # scoped them to, and their live-alert settings.
    tiers = {
        m["user_id"]: team_roles.tier(m.get("role"))
        for m in await org_roles.overlay_app_roles(db, ws.org_id or "", members)
    }
    scopes = await _member_scopes(db, ws.org_id or "", clerk_ids)
    live = await _member_live_alerts(db, ws.tenant_key, clerk_ids)
    out = []
    for m in members:
        u = users.get(m["user_id"])
        email = ((u.email if u else None) or m.get("email") or "").strip().lower()
        present, verified, opted_in, opted_out = sms_consent(sms.get(u.id) if u else None)
        consent = ConsentState(
            email_present=bool(email),
            email_suppressed=email in suppressed,
            email_enabled=bool(u.email_enabled) if u else False,
            phone_present=present,
            phone_verified=verified,
            sms_opted_in=opted_in,
            sms_opted_out=opted_out,
            push_device_count=devices.get(u.id, 0) if u else 0,
        )
        row = rows.get(u.id) if u else None
        effective = resolve_alert_policy(org, member_doc(row, None, ws.tenant_key), consent)
        channels = {}
        for ch in EXTERNAL_CHANNELS:
            block = effective.channel_blocks[ch]
            channels[ch] = {
                "ready": block is None,
                "blocked": block is not None,
                "blocked_reason": block,
            }
        out.append(
            {
                "user_id": m["user_id"],
                "name": m.get("name"),
                "email": m.get("email"),
                "role": m.get("role"),
                "status": member_status(row),
                "locked_count": effective.locked_count(),
                "channels": channels,
                "revision": row["revision"] if row else 0,
                "tier": tiers.get(m["user_id"], "team_leader"),
                **scopes.get(m["user_id"], {"scoped": False, "assigned_lists": []}),
                "live_alerts": live.get(m["user_id"]) or dict(DEFAULT_LIVE_ALERTS),
                "rules": effective.to_dict()["rules"],
            }
        )
    return {"members": out, "known": known, "org_revision": org["revision"] if org else 0}


# A member with no hearing_coverage_prefs row: live alerts are on by default
# (api/hearing_coverage.py, workers/live_bill_pings.DEFAULT_CHANNELS).
LIVE_ALERT_CHANNELS = ("in_app", "email", "push", "sms")
DEFAULT_LIVE_ALERTS: dict[str, Any] = {
    "live_alerts_enabled": True,
    "topic_alerts_enabled": True,
    "default_channels": ["in_app", "email", "push"],
}


async def _member_scopes(db: AsyncSession, org_id: str, clerk_ids: list[str]) -> dict[str, dict]:
    """user id -> {"scoped", "assigned_lists"} for the members an admin gave a
    list scope. `scoped` is the stored flag, the one alert delivery reads
    (whatever the member's role); `assigned_lists` are the lists granted to a
    scoped member, each with its name, and empty for everyone else."""
    if not clerk_ids:
        return {}
    scoped = {
        r.user_id
        for r in (
            await db.execute(
                text(
                    "SELECT user_id FROM org_member_list_scope "
                    "WHERE org_id = :o AND scoped AND user_id = ANY(:ids)"
                ),
                {"o": org_id, "ids": clerk_ids},
            )
        ).all()
    }
    out: dict[str, dict] = {u: {"scoped": True, "assigned_lists": []} for u in scoped}
    if not scoped:
        return out
    for r in (
        await db.execute(
            text(
                """
                SELECT g.user_id, g.list_id,
                       coalesce(
                           wg.label,
                           (SELECT max(s.watchlist_label) FROM tenant_watch_subscriptions s
                             WHERE s.tenant_key = 'org:' || g.org_id
                               AND s.watchlist_id = g.list_id)
                       ) AS label
                  FROM watch_list_viewer_grants g
                  LEFT JOIN tenant_watch_groups wg
                    ON wg.tenant_key = 'org:' || g.org_id AND wg.watchlist_id = g.list_id
                 WHERE g.org_id = :o AND g.user_id = ANY(:ids)
                """
            ),
            {"o": org_id, "ids": sorted(scoped)},
        )
    ).all():
        out[r.user_id]["assigned_lists"].append({"id": r.list_id, "name": r.label})
    for entry in out.values():
        # By name as the admin reads it (the id for a list with none), then id.
        entry["assigned_lists"].sort(key=lambda x: ((x["name"] or x["id"]).casefold(), x["id"]))
    return out


async def _member_live_alerts(
    db: AsyncSession, tenant_key: str, clerk_ids: list[str]
) -> dict[str, dict]:
    """user id -> live-alert settings, for the members who saved any."""
    if not clerk_ids:
        return {}
    out: dict[str, dict] = {}
    for r in (
        await db.execute(
            text(
                "SELECT user_id, auto_cover_tracked, topic_alerts_enabled, default_channels "
                "FROM hearing_coverage_prefs WHERE tenant_key = :tk AND user_id = ANY(:ids)"
            ),
            {"tk": tenant_key, "ids": clerk_ids},
        )
    ).all():
        chosen = _json(r.default_channels)
        have = {c for c in chosen if isinstance(c, str)} if isinstance(chosen, list) else set()
        out[r.user_id] = {
            "live_alerts_enabled": bool(r.auto_cover_tracked),
            "topic_alerts_enabled": bool(r.topic_alerts_enabled),
            "default_channels": [c for c in LIVE_ALERT_CHANNELS if c in have],
        }
    return out


@router.get("/org/members/{user_id}/alert-policy")
async def get_member_policy(
    user_id: str, response: Response, db: DbSession, claims: Claims
) -> dict:
    _no_store(response)
    ws = await _org_admin(claims)
    target = await _target_member(db, ws, user_id)
    org, row, doc, effective, consent, facts = await _resolved_for(db, target, ws.tenant_key)
    return _policy_out(
        user=target,
        tenant_key=ws.tenant_key,
        org=org,
        row=row,
        doc=doc,
        effective=effective,
        consent=consent,
        facts=facts,
        can_manage_org=True,
    )


@router.patch("/org/members/{user_id}/alert-policy")
async def patch_member_policy(
    user_id: str,
    body: PolicyPatchIn,
    request: Request,
    response: Response,
    db: DbSession,
    claims: Claims,
) -> dict:
    _no_store(response)
    patch = _patch_dict(body)
    ws = await _org_admin(claims)
    target = await _target_member(db, ws, user_id)
    actor = await request_user(request, db, claims["sub"])
    await _lock_member_row(db, target.id, ws.tenant_key)
    org = await load_org_policy(db, ws.tenant_key)
    row = await load_member_row(db, target.id, ws.tenant_key, for_update=True)
    if body.revision is not None and body.revision != (row["revision"] if row else 0):
        raise _stale(row["revision"] if row else 0)
    doc = member_doc(row, None, ws.tenant_key)
    new_doc = apply_member_patch(doc, org, patch, actor=ACTOR_ADMIN)
    changes = diff_paths(json.loads(_doc_key(doc)), json.loads(_doc_key(new_doc)))
    if changes:
        await _write_member_row(db, target.id, ws.tenant_key, new_doc, actor.id)
        await _audit(
            db,
            ws,
            ACTION_MEMBER,
            target.clerk_user_id,
            changes,
            target_user_id=target.clerk_user_id,
        )
    # W108/B6: Do NOT mirror org-admin edits of a member's org policy into
    # global users.email_event_cadences. Mirroring leaks org-specific policy
    # into the member's personal tracked-bill mail and other org workspaces.
    # Commit either way: a no-op wrote nothing and only releases the row lock.
    await db.commit()
    org, row, doc, effective, consent, facts = await _resolved_for(db, target, ws.tenant_key)
    return _policy_out(
        user=target,
        tenant_key=ws.tenant_key,
        org=org,
        row=row,
        doc=doc,
        effective=effective,
        consent=consent,
        facts=facts,
        can_manage_org=True,
    )
