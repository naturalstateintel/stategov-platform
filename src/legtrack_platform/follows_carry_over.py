"""One-time carry-over of the retiring app's follows into core follows (D22).

specs/legacy-app-retirement-blockers.md section 1. Until 2026-09-08 the
retiring StateGov app (stategov-app) synced each tenant's watchlists into
`tenant_watch_subscriptions` under the APP's tenant uuid. This copies them to
the Clerk-keyed owners the family apps write through /api/follows:

- an org tenant becomes `org:<clerk org id>`, a personal one `user:<clerk user id>`;
- each legacy watchlist becomes one group (id = the watchlist id, label = its
  name), each item one follow with a new deterministic id and created_at = now,
  so nothing that already happened replays as news;
- the tenant's alert settings (cadence, event types, notify list) come along;
- the legacy settings row is marked superseded, which stops it mailing and
  freezes the legacy PUT. No legacy row is deleted or changed otherwise.

Inputs are read-only: the legacy app database (tenants, watchlists,
watchlist_items) and the core's legacy rows. Legislator follows were never
synced, so they come from the app database directly.
"""

from __future__ import annotations

import json
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .api.follows import ORG_PREFIX, USER_PREFIX, follow_item_id, upsert_follow
from .email_links import normalize_email
from .email_subscribers import SUBSCRIBER_TENANT_PREFIX
from .watch_list_scope import lock_owner_groups


@dataclass
class Plan:
    follows: list[dict] = field(default_factory=list)
    settings: dict[str, dict] = field(default_factory=dict)
    supersede: dict[str, str] = field(default_factory=dict)  # legacy tenant -> owner
    unresolved: list[str] = field(default_factory=list)
    skipped_tenants: list[str] = field(default_factory=list)
    before: dict[str, Counter] = field(default_factory=dict)  # owner -> types (app items)
    planned: dict[str, Counter] = field(default_factory=dict)  # owner -> types (new rows)
    # Retain the legacy app inputs so a captured plan can be rebuilt with
    # current core rows after acquiring the same locks as the full-set PUT.
    legacy: tuple[list[dict], list[dict], list[dict]] | None = field(default=None, repr=False)


def owner_key(tenant: dict) -> str | None:
    if tenant.get("clerk_org_id"):
        return f"org:{tenant['clerk_org_id']}"
    if tenant.get("clerk_user_id"):
        return f"user:{tenant['clerk_user_id']}"
    return None


def _label(item: dict) -> str | None:
    t = item["item_type"]
    if t == "bill":
        return item.get("bill_id")
    if t == "committee":
        return item.get("committee_name")
    if t == "topic":
        return item.get("topic_label")
    if t == "hearing":
        return item.get("hearing_label")
    if t == "legislator":
        return item.get("legislator_name")
    return None


def _json(v):
    return json.loads(v) if isinstance(v, str) else v


def build_plan(
    tenants: list[dict],
    watchlists: list[dict],
    items: list[dict],
    core_rows: list[dict],
    core_settings: list[dict],
) -> Plan:
    """Pure: work out every row to write. Nothing touches a database here."""
    plan = Plan(legacy=(tenants, watchlists, items))
    tenant_by_id = {str(t["id"]): t for t in tenants}
    wl_by_id = {str(w["id"]): w for w in watchlists}
    core_by_id = {(r["tenant_key"], str(r["id"])): r for r in core_rows}
    seen = {}

    for it in items:
        wl = wl_by_id.get(str(it["watchlist_id"]))
        if wl is None:
            plan.unresolved.append(f"{it['id']} missing watchlist")
            continue
        tid = str(wl["tenant_id"])
        core = core_by_id.pop((tid, str(it["id"])), None)
        if wl.get("archived_at") is not None:
            continue
        tenant = tenant_by_id.get(tid)
        owner = owner_key(tenant) if tenant else None
        if owner is None:
            if tid not in plan.skipped_tenants:
                plan.skipped_tenants.append(tid)
            continue
        plan.before.setdefault(owner, Counter())[it["item_type"]] += 1
        plan.supersede[tid] = owner
        group = str(wl["id"])
        label = (_label(it) or "").strip() or None
        if core and (core["item_type"] != it["item_type"]
                     or core["watchlist_id"] not in (None, group)):
            plan.unresolved.append(f"{tid}/{it['id']} inconsistent source")
            continue
        values: dict = {
            "tenant_key": owner,
            "watchlist_id": group,
            "watchlist_label": wl.get("name"),
            "item_type": it["item_type"],
            "jurisdiction": (core or it).get("jurisdiction") or "AR",
            "label": label,
            "bill_id": None,
            "committee_id": None,
            "scheduled_meeting_id": None,
            "topic_terms": None,
            "exclude_terms": None,
            "legislator_ref": None,
        }
        t = it["item_type"]
        if t == "legislator":
            ref = (it.get("legislator_id") or "").strip()
            if not ref:
                plan.unresolved.append(f"{tid}/{it['id']} legislator")
                continue
            values["legislator_ref"] = ref
            natural = f"legislator|{ref}"
        elif core is None:
            plan.unresolved.append(f"{tid}/{it['id']} {t} (never synced)")
            continue
        elif t == "bill":
            values["bill_id"] = core["bill_id"]
            natural = f"bill|{core['bill_id']}"
        elif t == "committee":
            values["committee_id"] = core["committee_id"]
            natural = f"committee|{core['committee_id']}"
        elif t == "hearing":
            values["scheduled_meeting_id"] = core["scheduled_meeting_id"]
            natural = f"hearing|{core['scheduled_meeting_id']}"
        elif t == "topic":
            values["topic_terms"] = _json(core["topic_terms"])
            values["exclude_terms"] = _json(core.get("exclude_terms"))
            key = (label or " ".join(values["topic_terms"] or [])).lower()
            natural = f"topic|{key}"
        else:
            plan.unresolved.append(f"{tid}/{it['id']} {t}")
            continue
        values["id"] = follow_item_id(owner, group, natural)
        if values["id"] in seen:
            # A label alone is not enough to collapse two topics. The
            # destination has only one row for that natural key.
            if t == "topic" and seen[values["id"]] != values:
                plan.unresolved.append(f"{tid}/{it['id']} conflicting topic coverage")
                continue
            # Same thing twice in one list: one follow, counted once below.
            plan.planned.setdefault(owner, Counter())[f"{t} (duplicate)"] += 1
            continue
        seen[values["id"]] = values
        plan.follows.append(values)
        plan.planned.setdefault(owner, Counter())[t] += 1

    # A full-set PUT may have added rows absent from the legacy input.
    # Never freeze that source while silently omitting its new subscriptions.
    for tid, item_id in core_by_id:
        if owner_key(tenant_by_id.get(tid, {})):
            plan.unresolved.append(f"{tid}/{item_id} missing legacy item")

    # Settings travel with every mapped tenant that has them, follows or not.
    for st in core_settings:
        tid = st["tenant_key"]
        tenant = tenant_by_id.get(tid)
        owner = owner_key(tenant) if tenant else None
        if owner is None:
            continue
        plan.supersede.setdefault(tid, owner)
        if st.get("superseded_at") is not None:
            continue
        ids = [c for c in (_json(st["notify_clerk_user_ids"]) or []) if isinstance(c, str)]
        if owner.startswith("user:") and owner[5:] not in ids:
            ids.append(owner[5:])
        # Never union recipients across sources. Before transferring, check
        # this candidate against every source, including those without settings.
        candidate = plan.settings.setdefault(
            owner,
            {
                "notify_clerk_user_ids": ids,
                "notify_emails": _json(st["notify_emails"]) or [],
                "notify_cadence": st["notify_cadence"],
                "notify_event_types": _json(st["notify_event_types"]),
            },
        )
        if (candidate["notify_cadence"] != st["notify_cadence"]
                or candidate["notify_event_types"] != _json(st["notify_event_types"])):
            plan.unresolved.append(f"{tid} conflicting notification preferences")
    return plan


def parity(plan: Plan, after: dict[str, Counter]) -> list[dict]:
    """Per owner: follows in the legacy app vs follows the owner now has."""
    out = []
    for owner in sorted(set(plan.before) | set(after)):
        b = plan.before.get(owner, Counter())
        dup = sum(v for k, v in plan.planned.get(owner, Counter()).items() if "duplicate" in k)
        a = after.get(owner, Counter())
        out.append(
            {
                "owner": owner,
                "before": sum(b.values()),
                "after": sum(a.values()),
                "duplicates_collapsed": dup,
                "by_type_before": dict(sorted(b.items())),
                "by_type_after": dict(sorted(a.items())),
                "match": sum(b.values()) == sum(a.values()) + dup,
            }
        )
    return out


def user_parity(
    plan: Plan, core_settings: list[dict], after: dict[str, Counter]
) -> list[dict]:
    """Per Clerk user on a notify list: distinct follows that alerted them
    through legacy tenants vs follows that alert them through the new owners.
    A follow listed twice in one legacy list counts once on both sides."""
    before: Counter = Counter()
    counted = set()
    for st in core_settings:
        owner = plan.supersede.get(st["tenant_key"])
        if owner is None or st.get("superseded_at") is not None:
            continue
        n = sum(plan.before.get(owner, Counter()).values()) - sum(
            v for k, v in plan.planned.get(owner, Counter()).items() if "duplicate" in k
        )
        recipients = set(_json(st["notify_clerk_user_ids"]) or [])
        if owner.startswith(USER_PREFIX):
            recipients.add(owner[len(USER_PREFIX):])
        for c in recipients:
            if (c, owner) not in counted:
                counted.add((c, owner))
                before[c] += n
    now: Counter = Counter()
    for owner, st in plan.settings.items():
        n = sum(after.get(owner, Counter()).values())
        for c in st["notify_clerk_user_ids"]:
            now[c] += n
    return [
        {"clerk_user_id": u, "before": before[u], "after": now[u], "match": before[u] == now[u]}
        for u in sorted(set(before) | set(now))
    ]


async def owner_counts(db: AsyncSession, owners: list[str]) -> dict[str, Counter]:
    rows = (
        await db.execute(
            text(
                "SELECT tenant_key, item_type, count(*) FROM tenant_watch_subscriptions "
                "WHERE tenant_key = ANY(:o) GROUP BY 1, 2"
            ),
            {"o": owners},
        )
    ).all()
    out: dict[str, Counter] = defaultdict(Counter)
    for tk, t, n in rows:
        out[tk][t] = n
    return out


class TransferError(ValueError):
    """A safe operator-facing failure, with no committed changes."""

    def __init__(self, reason: str, report: dict | None = None):
        super().__init__(reason)
        self.report = report or _empty_report()


def _empty_report() -> dict:
    return {
        "owners": [], "users": [], "follows_written": 0,
        "settings_owners": [], "superseded_legacy_tenants": [],
        "already_superseded": [], "unresolved": [], "skipped_tenants": [],
    }


async def _refresh(db: AsyncSession, plan: Plan) -> tuple[Plan, list[dict], dict]:
    # Lock even sources without settings or subscriptions yet. The declaring
    # app tables are held stable by the CLI for this entire transaction.
    sources = set(plan.supersede)
    if plan.legacy is not None:
        sources.update(str(t["id"]) for t in plan.legacy[0] if owner_key(t))
    for source in sorted(sources):
        if source.startswith((USER_PREFIX, ORG_PREFIX, SUBSCRIBER_TENANT_PREFIX)):
            raise TransferError("Reserved legacy source key")
        await lock_owner_groups(db, source)

    async def records(stmt: str) -> list[dict]:
        rows = await db.execute(text(stmt), {"ids": sorted(sources)})
        return [dict(row) for row in rows.mappings()]

    settings = await records("SELECT * FROM tenant_watch_settings WHERE tenant_key = ANY(:ids) FOR UPDATE")
    if plan.legacy is not None:
        rows = await records("SELECT * FROM tenant_watch_subscriptions WHERE tenant_key = ANY(:ids)")
        plan = build_plan(*plan.legacy, rows, settings)
    moved = {
        st["tenant_key"]: st["superseded_by"] for st in settings
        if st["superseded_at"] is not None and st["tenant_key"] in plan.supersede
    }
    if any(plan.supersede[source] != owner for source, owner in moved.items()):
        raise TransferError("Legacy tenant already moved to a different owner")
    done = set(moved.values())
    if any(owner in done and source not in moved for source, owner in plan.supersede.items()):
        raise TransferError("Cannot merge fresh and previously moved tenants into the same owner")
    return plan, settings, moved


async def _lock_destinations(db: AsyncSession, plan: Plan, done: set[str]) -> set[str]:
    targets: dict[str, set[str]] = defaultdict(set)
    for values in plan.follows:
        targets[values["tenant_key"]].add(values["watchlist_id"])
    owners = (targets.keys() | plan.settings.keys()) - done
    # Acquire even the skipped owners for a stable read of their real counts.
    for owner in sorted(owners | done, key=lambda k: (not k.startswith(USER_PREFIX), k)):
        await lock_owner_groups(db, owner)
        # A one-time carry creates subscription-only groups. Once someone
        # edits or deletes one, the old snapshot is no longer safe to replay.
        if owner in owners and targets[owner] and await db.scalar(
            text(
                "SELECT EXISTS (SELECT 1 FROM tenant_watch_groups "
                "WHERE tenant_key = :tk AND watchlist_id = ANY(:ids)) "
                "OR EXISTS (SELECT 1 FROM tenant_watch_deletions "
                "WHERE tenant_key = :tk AND watchlist_id = ANY(:ids)) "
                "OR EXISTS (SELECT 1 FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND watchlist_id = ANY(:ids)) "
                "OR EXISTS (SELECT 1 FROM tenant_watch_group_alerts "
                "WHERE tenant_key = :tk AND watchlist_id = ANY(:ids))"
            ),
            {"tk": owner, "ids": sorted(targets[owner])},
        ):
            raise TransferError("Legacy carry-over would modify an edited or deleted watch list")
    return owners


async def _write(db: AsyncSession, plan: Plan, owners: set[str], moved: dict) -> int:
    written = 0
    for values in plan.follows:
        if values["tenant_key"] in owners:
            await upsert_follow(db, values)
            written += 1
    for owner, st in plan.settings.items():
        if owner not in owners:
            continue
        # An existing destination must already agree. Leave its settings
        # untouched and verify the actual row again before commit.
        await db.execute(
            text(
                """
                INSERT INTO tenant_watch_settings
                    (tenant_key, notify_clerk_user_ids, notify_emails,
                     notify_cadence, notify_event_types)
                VALUES (:tk, CAST(:ids AS jsonb), CAST(:emails AS jsonb), :cad,
                        CAST(:types AS jsonb))
                ON CONFLICT (tenant_key) DO NOTHING
                """
            ),
            {
                "tk": owner,
                "ids": json.dumps(st["notify_clerk_user_ids"]),
                "emails": json.dumps(st["notify_emails"]),
                "cad": st["notify_cadence"],
                "types": None
                if st["notify_event_types"] is None
                else json.dumps(st["notify_event_types"]),
            },
        )
    for tid, owner in plan.supersede.items():
        if tid in moved:
            continue
        await db.execute(
            text(
                "INSERT INTO tenant_watch_settings (tenant_key, superseded_by, superseded_at) "
                "VALUES (:tk, :o, now()) ON CONFLICT (tenant_key) DO UPDATE "
                "SET superseded_by = :o, superseded_at = now() WHERE tenant_watch_settings.superseded_at IS NULL"
            ),
            {"tk": tid, "o": owner},
        )
    return written


async def _destination_counts(
    db: AsyncSession, plan: Plan, owners: set[str], *, project: bool,
) -> dict[str, Counter]:
    """Count just the transferred rows. Existing, unrelated follows are not part of parity."""
    intended = {v["id"]: v for v in plan.follows}
    rows = (await db.execute(
        text("SELECT * FROM tenant_watch_subscriptions WHERE id = ANY(:ids)"),
        {"ids": list(intended)},
    )).mappings()
    counts: dict[str, Counter] = defaultdict(Counter)
    for row in rows:
        values = intended[row["id"]]
        owner = values["tenant_key"]
        if owner != row["tenant_key"] or values["watchlist_id"] != row["watchlist_id"]:
            raise TransferError("Conflicting subscription ID")
        if owner in owners:
            if project:
                raise TransferError("Conflicting subscription ID")
            if any(row[key] != value for key, value in values.items()):
                raise TransferError("Transferred subscription does not match its source")
        counts[owner][row["item_type"]] += 1
    if project:
        for values in plan.follows:
            if values["tenant_key"] in owners:
                counts[values["tenant_key"]][values["item_type"]] += 1
    return counts


def _audience(owner: str, row) -> tuple[set[str], set[str]]:
    """Compare configured identities, independent of current delivery opt-outs.

    Keep literal addresses separate from Clerk IDs even when a member happens
    to use that address today. The router applies different policies to them.
    """
    ids = set(row["notify_clerk_user_ids"]) if row is not None else set()
    emails = {normalize_email(e) for e in row["notify_emails"]} if row is not None else set()
    if owner.startswith(USER_PREFIX):
        # A private owner always receives their own events. Other Clerk IDs
        # would be ignored by the router but mailed by the legacy notifier.
        personal = owner[len(USER_PREFIX):]
        if ids - {personal}:
            raise TransferError("Private destination cannot preserve other Clerk recipients")
        ids.add(personal)
    return ids, emails


async def _has_watch_history(db: AsyncSession, owner: str) -> bool:
    # No settings row is not proof of a fresh destination. Include pending
    # events and restorable lists even when no subscription remains.
    return await db.scalar(
        text(
            "SELECT EXISTS (SELECT FROM tenant_watch_subscriptions WHERE tenant_key=:tk) "
            "OR EXISTS (SELECT FROM tenant_watch_groups WHERE tenant_key=:tk) "
            "OR EXISTS (SELECT FROM tenant_watch_group_alerts WHERE tenant_key=:tk) "
            "OR EXISTS (SELECT FROM tenant_watch_deletions WHERE tenant_key=:tk) "
            "OR EXISTS (SELECT FROM alert_events WHERE tenant_key=:tk)"
        ),
        {"tk": owner},
    )


async def _verify_settings(db: AsyncSession, plan: Plan, owners: set[str], *, project: bool) -> None:
    keys = owners | plan.supersede.keys()
    rows = (await db.execute(
        text("SELECT * FROM tenant_watch_settings WHERE tenant_key = ANY(:ids) FOR UPDATE"),
        {"ids": sorted(keys)},
    )).mappings()
    settings = {row["tenant_key"]: row for row in rows}
    # Each source and the destination share a single recipient policy after
    # transfer. Any mismatch exposes one list to another list's recipients,
    # or silently loses a source's recipients. Never print the addresses.
    for source, owner in plan.supersede.items():
        if owner in owners and _audience(owner, settings.get(source)) != _audience(owner, plan.settings.get(owner)):
            raise TransferError("Legacy sources have conflicting notification recipients")
    for owner in owners:
        desired = plan.settings.get(owner)
        row = settings.get(owner)
        if row is not None and row["superseded_at"] is not None:
            raise TransferError("Destination settings have been superseded")
        if desired is not None:
            if project and row is None and not await _has_watch_history(db, owner):
                continue
            if row is None and not project:
                raise TransferError("Missing transferred settings")
            if row is not None and any(
                row[key] != desired[key] for key in ("notify_cadence", "notify_event_types")
            ):
                raise TransferError("Destination notification preferences conflict with source")
        if _audience(owner, row) != _audience(owner, desired):
            raise TransferError("Destination notification recipients conflict with source")
    if not project:
        for source, owner in plan.supersede.items():
            row = settings.get(source)
            if row is None or row["superseded_at"] is None or row["superseded_by"] != owner:
                raise TransferError("Legacy source freeze could not be confirmed")


async def transfer(db: AsyncSession, plan: Plan, *, dry_run: bool) -> dict:
    """Preview or stage one complete transfer. The caller owns the outer transaction."""
    # A failed readback must roll back rows, baselines, settings and freeze
    # markers even if a caller catches the error and commits the outer session.
    async with db.begin_nested():
        plan, settings, moved = await _refresh(db, plan)
        report = {
            **_empty_report(), "already_superseded": sorted(moved), "unresolved": plan.unresolved,
            "skipped_tenants": plan.skipped_tenants,
        }
        if plan.unresolved:
            raise TransferError("Legacy carry-over has unresolved items", report)

        owners = await _lock_destinations(db, plan, set(moved.values()))

        async def check(*, project: bool) -> None:
            counts = await _destination_counts(db, plan, owners, project=project)
            await _verify_settings(db, plan, owners, project=project)
            # Hand-built plans have no legacy item counters. Always check
            # physical rows, and additionally check app parity when available.
            report["owners"] = parity(plan, counts) if plan.before else []
            report["users"] = user_parity(plan, settings, counts)
            expected = sum(v["tenant_key"] in owners for v in plan.follows)
            if (sum(sum(counts.get(o, {}).values()) for o in owners) != expected
                    or not all(row["match"] for row in report["owners"] + report["users"])):
                raise TransferError("Legacy carry-over parity failed", report)

        await check(project=True)
        if not dry_run:
            written = await _write(db, plan, owners, moved)
            await check(project=False)
            report["follows_written"] = written
            report["settings_owners"] = sorted(plan.settings.keys() & owners)
            report["superseded_legacy_tenants"] = sorted(plan.supersede.keys() - moved.keys())
        return report


async def apply_plan(db: AsyncSession, plan: Plan) -> int:
    """Transfer each source once in the caller's transaction. Return rows written."""
    return (await transfer(db, plan, dry_run=False))["follows_written"]
