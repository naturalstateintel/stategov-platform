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

from .api.follows import follow_item_id, upsert_follow


@dataclass
class Plan:
    follows: list[dict] = field(default_factory=list)
    settings: dict[str, dict] = field(default_factory=dict)
    supersede: dict[str, str] = field(default_factory=dict)  # legacy tenant -> owner
    unresolved: list[str] = field(default_factory=list)
    skipped_tenants: list[str] = field(default_factory=list)
    before: dict[str, Counter] = field(default_factory=dict)  # owner -> types (app items)
    planned: dict[str, Counter] = field(default_factory=dict)  # owner -> types (new rows)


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
    plan = Plan()
    tenant_by_id = {str(t["id"]): t for t in tenants}
    wl_by_id = {str(w["id"]): w for w in watchlists}
    core_by_id = {str(r["id"]): r for r in core_rows}
    seen: set = set()

    for it in items:
        wl = wl_by_id.get(str(it["watchlist_id"]))
        if wl is None or wl.get("archived_at") is not None:
            continue
        tid = str(wl["tenant_id"])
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
        core = core_by_id.get(str(it["id"]))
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
            # Same thing twice in one list: one follow, counted once below.
            plan.planned.setdefault(owner, Counter())[f"{t} (duplicate)"] += 1
            continue
        seen.add(values["id"])
        plan.follows.append(values)
        plan.planned.setdefault(owner, Counter())[t] += 1

    # Settings travel with every mapped tenant that has them, follows or not.
    for st in core_settings:
        tid = st["tenant_key"]
        tenant = tenant_by_id.get(tid)
        owner = owner_key(tenant) if tenant else None
        if owner is None or st.get("superseded_at") is not None:
            continue
        plan.supersede.setdefault(tid, owner)
        ids = [c for c in (_json(st["notify_clerk_user_ids"]) or []) if isinstance(c, str)]
        if owner.startswith("user:") and owner[5:] not in ids:
            ids.append(owner[5:])
        merged = plan.settings.setdefault(
            owner,
            {
                "notify_clerk_user_ids": [],
                "notify_emails": [],
                "notify_cadence": st["notify_cadence"],
                "notify_event_types": _json(st["notify_event_types"]),
            },
        )
        for c in ids:
            if c not in merged["notify_clerk_user_ids"]:
                merged["notify_clerk_user_ids"].append(c)
        for e in _json(st["notify_emails"]) or []:
            if e not in merged["notify_emails"]:
                merged["notify_emails"].append(e)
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
    for st in core_settings:
        owner = plan.supersede.get(st["tenant_key"])
        if owner is None:
            continue
        n = sum(plan.before.get(owner, Counter()).values()) - sum(
            v for k, v in plan.planned.get(owner, Counter()).items() if "duplicate" in k
        )
        for c in _json(st["notify_clerk_user_ids"]) or []:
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


async def apply_plan(db: AsyncSession, plan: Plan) -> None:
    """Write the plan in the caller's transaction. Idempotent: deterministic
    ids upsert in place, settings merge, and supersede only stamps once."""
    for values in plan.follows:
        await upsert_follow(db, values)
    for owner, st in plan.settings.items():
        existing = (
            await db.execute(
                text(
                    "SELECT notify_clerk_user_ids, notify_emails FROM tenant_watch_settings "
                    "WHERE tenant_key = :tk"
                ),
                {"tk": owner},
            )
        ).first()
        if existing is None:
            await db.execute(
                text(
                    """
                    INSERT INTO tenant_watch_settings
                        (tenant_key, notify_clerk_user_ids, notify_emails,
                         notify_cadence, notify_event_types)
                    VALUES (:tk, CAST(:ids AS jsonb), CAST(:emails AS jsonb), :cad,
                            CAST(:types AS jsonb))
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
        else:
            ids = list(_json(existing[0]) or [])
            ids += [c for c in st["notify_clerk_user_ids"] if c not in ids]
            emails = list(_json(existing[1]) or [])
            emails += [e for e in st["notify_emails"] if e not in emails]
            await db.execute(
                text(
                    "UPDATE tenant_watch_settings SET notify_clerk_user_ids = CAST(:ids AS jsonb), "
                    "notify_emails = CAST(:emails AS jsonb), updated_at = now() "
                    "WHERE tenant_key = :tk"
                ),
                {"tk": owner, "ids": json.dumps(ids), "emails": json.dumps(emails)},
            )
    for tid, owner in plan.supersede.items():
        await db.execute(
            text(
                "UPDATE tenant_watch_settings SET superseded_by = :o, superseded_at = now() "
                "WHERE tenant_key = :tk AND superseded_at IS NULL"
            ),
            {"tk": tid, "o": owner},
        )
