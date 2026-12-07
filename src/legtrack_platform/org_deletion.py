"""Deleting an organization at the end of its contract (scripts/delete_org.py).

Staff-run, on the customer's written request or at contract end. One run:

1. counts every row the organization holds (account_purge.OWNER_TABLES)
2. exports all of it to a zip (org_export), unless told not to
3. deletes the organization in Clerk, and on request the member accounts that
   belong to no other organization
4. purges the database directly, not trusting the `organization.deleted`
   webhook to arrive
5. counts again, refuses to call the run done unless every count is zero, and
   writes a deletion receipt (JSON and plain text) for the customer

A dry run does steps 1 and 3's lookups only and writes nothing.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Protocol

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import org_audit
from .account_purge import owner_footprint, purge_clerk_org, purge_clerk_user
from .org_export import export_files, export_workspace, write_export

BACKUP_NOTE = (
    "Copies held in encrypted database backups are not edited; they expire on the "
    "backup retention schedule."
)
AUDIT_NOTE = (
    "The organization's audit log (who did what and when; no workspace content) is "
    "kept for one year after deletion and then deleted."
)


class DeletionError(Exception):
    pass


class ClerkOrgApi(Protocol):
    async def org(self, org_id: str) -> dict | None: ...
    async def members(self, org_id: str) -> list[dict]: ...
    async def user_org_count(self, user_id: str) -> int: ...
    async def delete_org(self, org_id: str) -> bool: ...
    async def delete_user(self, user_id: str) -> bool: ...


class ClerkOrgs:
    """The Clerk Backend API calls deletion needs (CLERK_SECRET_KEY's instance)."""

    def __init__(self, secret_key: str, api_url: str = "https://api.clerk.com") -> None:
        self._client = httpx.AsyncClient(
            base_url=f"{api_url.rstrip('/')}/v1",
            headers={"Authorization": f"Bearer {secret_key}"},
            timeout=15.0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    def _check(self, r: httpx.Response, what: str) -> None:
        if r.status_code >= 300:
            raise DeletionError(f"Clerk {what} answered {r.status_code}")

    async def org(self, org_id: str) -> dict | None:
        r = await self._client.get(f"/organizations/{org_id}")
        if r.status_code == 404:
            return None
        self._check(r, "organization lookup")
        return r.json()

    async def members(self, org_id: str) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            r = await self._client.get(
                f"/organizations/{org_id}/memberships", params={"limit": 100, "offset": offset}
            )
            if r.status_code == 404:
                return out
            self._check(r, "member list")
            data = r.json().get("data") or []
            for m in data:
                uid = (m.get("public_user_data") or {}).get("user_id")
                if isinstance(uid, str):
                    out.append({"user_id": uid, "role": m.get("role")})
            if len(data) < 100:
                return out
            offset += 100

    async def user_org_count(self, user_id: str) -> int:
        r = await self._client.get(
            f"/users/{user_id}/organization_memberships", params={"limit": 100}
        )
        if r.status_code == 404:
            return 0
        self._check(r, "membership lookup")
        body = r.json()
        return int(body.get("total_count", len(body.get("data") or [])))

    async def delete_org(self, org_id: str) -> bool:
        """True when Clerk deleted it now, False when it was already gone."""
        r = await self._client.delete(f"/organizations/{org_id}")
        if r.status_code == 404:
            return False
        self._check(r, "organization delete")
        return True

    async def delete_user(self, user_id: str) -> bool:
        r = await self._client.delete(f"/users/{user_id}")
        if r.status_code == 404:
            return False
        self._check(r, "user delete")
        return True


@dataclass
class DeletionRun:
    org_id: str
    operator: str
    reason: str
    export_dir: Path | None
    receipt_dir: Path
    delete_members: bool = False
    dry_run: bool = True
    clerk: ClerkOrgApi | None = None
    log: list[str] = field(default_factory=list)


async def _org_name(db: AsyncSession, run: DeletionRun) -> str | None:
    name = (
        await db.execute(
            text("SELECT name FROM org_profiles WHERE tenant_key = :tk"), {"tk": f"org:{run.org_id}"}
        )
    ).scalar_one_or_none()
    if name:
        return name
    if run.clerk is not None:
        org = await run.clerk.org(run.org_id)
        if org and isinstance(org.get("name"), str):
            return org["name"]
    return None


async def delete_org(db: AsyncSession, run: DeletionRun) -> dict[str, Any]:
    """Run one deletion. Returns the receipt (a plan, on a dry run)."""
    owner = f"org:{run.org_id}"
    if not run.org_id.startswith("org_"):
        raise DeletionError("an organization id starts with org_")
    started = datetime.now(UTC)
    name = await _org_name(db, run)
    before = await owner_footprint(db, owner)
    members: list[dict] = []
    if run.delete_members:
        if run.clerk is None:
            raise DeletionError("deleting member accounts needs CLERK_SECRET_KEY")
        members = await run.clerk.members(run.org_id)

    receipt: dict[str, Any] = {
        "organization": {"id": run.org_id, "name": name},
        "requested_by": run.operator,
        "reason": run.reason,
        "started_at": started.isoformat(),
        "rows_before": {k: v for k, v in before.items() if v},
    }
    if run.dry_run:
        receipt["dry_run"] = True
        receipt["would_delete_members"] = [m["user_id"] for m in members]
        receipt["clerk"] = "would delete" if run.clerk else "not configured; Clerk left alone"
        return receipt

    # Export first: once the purge commits there is nothing left to hand over.
    if run.export_dir is not None:
        data = await export_workspace(db, owner)
        receipt["export"] = write_export(data, owner, run.export_dir, await export_files(db, owner))
        await org_audit.record(
            db, owner, f"staff:{run.operator}", "org.export",
            detail={"sha256": receipt["export"].get("sha256"), "reason": "deletion"},
        )
        await db.commit()

    # Clerk next. Deleting the organization there ends every member's access to
    # it at their next token, and fires `organization.deleted`, which purges the
    # same rows again (a no-op by then).
    if run.clerk is not None:
        receipt["clerk_organization"] = (
            "deleted" if await run.clerk.delete_org(run.org_id) else "already gone"
        )
    else:
        receipt["clerk_organization"] = "not deleted: no Clerk key on this run"

    deleted_members: list[str] = []
    kept_members: list[str] = []
    for m in members:
        uid = m["user_id"]
        # An account that also belongs to another organization is that person's,
        # not this customer's: leave it.
        if run.clerk is not None and await run.clerk.user_org_count(uid) > 0:
            kept_members.append(uid)
            continue
        if run.clerk is not None:
            await run.clerk.delete_user(uid)
        await purge_clerk_user(db, uid)
        deleted_members.append(uid)
    if run.delete_members:
        receipt["member_accounts_deleted"] = deleted_members
        receipt["member_accounts_kept_other_orgs"] = kept_members

    counts = await purge_clerk_org(db, run.org_id)
    await org_audit.record(
        db, owner, f"staff:{run.operator}", "org.deleted",
        detail={"reason": run.reason, "rows": {k: v for k, v in counts.items() if v},
                "members_deleted": len(deleted_members)},
    )
    await db.commit()
    after = await owner_footprint(db, owner)
    left = {k: v for k, v in after.items() if v}
    if left:
        raise DeletionError(f"rows remain after the purge: {left}")
    finished = datetime.now(UTC)
    receipt.update(
        {
            "rows_deleted": {k: v for k, v in counts.items() if v},
            "rows_remaining": 0,
            "finished_at": finished.isoformat(),
            "backups": BACKUP_NOTE,
            "audit_log": AUDIT_NOTE,
        }
    )
    receipt["receipt_files"] = write_receipt(receipt, run.receipt_dir, run.org_id, finished)
    return receipt


def receipt_text(r: dict[str, Any]) -> str:
    org = r["organization"]
    lines = [
        "StateGov organization deletion receipt",
        "",
        f"Organization: {org.get('name') or '(no name on record)'} ({org['id']})",
        f"Requested by: {r['requested_by']}",
        f"Reason: {r['reason']}",
        f"Started: {r['started_at']}",
        f"Finished: {r['finished_at']}",
        f"Sign-in provider (Clerk) organization: {r['clerk_organization']}",
    ]
    if "member_accounts_deleted" in r:
        lines.append(f"Member accounts deleted: {len(r['member_accounts_deleted'])}")
        if r["member_accounts_kept_other_orgs"]:
            lines.append(
                "Member accounts kept because they belong to another organization: "
                f"{len(r['member_accounts_kept_other_orgs'])}"
            )
    if "export" in r:
        lines.append(f"Export handed over: {Path(r['export']['zip']).name} (SHA-256 {r['export']['sha256']})")
    lines += ["", "Records deleted:"]
    lines += [f"  {t}: {n}" for t, n in sorted(r["rows_deleted"].items())] or ["  (none held)"]
    lines += [
        "",
        "Workspace records remaining in the StateGov database for this organization: 0",
        r["backups"],
        r.get("audit_log", AUDIT_NOTE),
        "",
    ]
    return "\n".join(lines)


def write_receipt(r: dict[str, Any], folder: Path, org_id: str, at: datetime) -> dict[str, str]:
    folder.mkdir(parents=True, exist_ok=True)
    stem = folder / f"deletion-{org_id}-{at.strftime('%Y%m%d-%H%M%S')}"
    js, txt = stem.with_suffix(".json"), stem.with_suffix(".txt")
    js.write_text(json.dumps(r, indent=2, default=str))
    txt.write_text(receipt_text(r))
    return {"json": str(js), "text": str(txt)}
