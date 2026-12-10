"""A bill added to an organization watch list: who is told, and their alert rows.

Wave 106Q. When a person adds bills to one of their organization's watch lists
(`PUT /api/follows/groups/{id}?scope=org`, or promoting a list of their own
into the organization), every other member who may read
that list gets one `watchlist_bill_added` row in `alert_events`, keyed to them
(`user_id`; `tenant_key` stays NULL so the row is theirs alone, never the whole
organization's). The row shows in their Alerts feed and is routed by the
notification router on their `watchlist_additions` alert policy in that
organization: right away, in the digest, or not at all.

Who is told, decided when the bill is added and checked again before any mail
leaves (`still_wanted`):

- an active member: a row in `org_member_roles` that is not an outside reviewer;
- who may read the list: not scoped, or scoped and granted this list. The
  scope is read whatever the member's role, so a doubt reads as "no";
- not walled off from the organization (`org_restricted_users`);
- who has not muted the bill there;
- and never the person who added it.

Operator-hidden bills are never announced. Only a person's own add is: an add
the app made by itself (AI, system, import) tells nobody, and neither does a
bulk load of more than MAX_ADDED_PER_WRITE bills in one save.

Nothing here sends mail, and `announce` never raises: a problem is logged and
the list write it rides on goes through regardless.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Awaitable, Callable, Iterable
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .live_bill_pings import LIST_READABLE_SQL, NOT_MUTED_SQL, NOT_WALLED_SQL
from .notifier import watchlist_markup_path

logger = logging.getLogger(__name__)

EVENT_TYPE = "watchlist_bill_added"
# A person's own add, or a person accepting a suggestion (api/org_shares.py).
HUMAN_ORIGINS = ("manual", "suggestion")
# One save that adds more than this is a bulk load (an import, a copied list),
# not somebody adding a bill; it would bury every member's feed.
MAX_ADDED_PER_WRITE = 25
# A bill taken off a list and put back within this window is not news twice.
REPEAT_WINDOW_HOURS = 24
LIST_NAME_MAX = 200
NAME_MAX = 120

# Every bill on one list, as upper-case 'SESSION:MEASURE' keys: the group's
# bill follows and the app's own saved copy of the list.
_LIST_BILLS_SQL = """
    SELECT upper(se.code || ':' || b.bill_id)
      FROM tenant_watch_subscriptions s
      JOIN bills b ON b.id = s.bill_id
      JOIN sessions se ON se.id = b.session_id
     WHERE s.tenant_key = :tk AND s.item_type = 'bill'
       AND coalesce(s.watchlist_id, 'default') = :l
    UNION
    SELECT upper(regexp_replace(gb.ref, '^bill:', '', 'i'))
      FROM tenant_watch_groups g,
           jsonb_array_elements_text(
               CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                    THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
           ) AS gb(ref)
     WHERE g.tenant_key = :tk AND g.watchlist_id = :l
"""

# The organization's active members as (tenant_key, user_id) rows named `cand`,
# the shape the live-alert predicates read (workers/live_bill_pings.py).
_MEMBERS_SQL = """
    SELECT 'org:' || r.org_id AS tenant_key, r.user_id
      FROM org_member_roles r
     WHERE r.org_id = :org AND r.role <> 'outside_reviewer'
"""

# `cand` may be told about bill (:bk) on list (:l): reads the list, is not
# walled off, and has not muted the bill.
_ELIGIBLE_SQL = f"""
    {LIST_READABLE_SQL.format(list_id=":l")}
    AND {NOT_WALLED_SQL}
    AND {NOT_MUTED_SQL}
"""

_INSERT_SQL = f"""
    INSERT INTO alert_events (user_id, bill_id, event_type, payload)
    SELECT u.id, CAST(:bid AS uuid), '{EVENT_TYPE}', CAST(:payload AS jsonb)
      FROM ({_MEMBERS_SQL}) cand
      JOIN users u ON u.clerk_user_id = cand.user_id
     WHERE cand.user_id <> :actor
       AND {_ELIGIBLE_SQL}
       AND NOT EXISTS (
           SELECT 1 FROM alert_events e
            WHERE e.user_id = u.id AND e.bill_id = CAST(:bid AS uuid)
              AND e.event_type = '{EVENT_TYPE}'
              AND e.payload ->> 'workspace' = :tk
              AND e.payload ->> 'list_id' = :l
              AND e.created_at > now() - make_interval(hours => :repeat))
"""

# The events of `:ids` still owed: the recipient is still an eligible member
# and the bill is still on the list and not hidden.
_STILL_WANTED_SQL = f"""
    SELECT e.id
      FROM alert_events e
      JOIN users u ON u.id = e.user_id
      JOIN bills b ON b.id = e.bill_id
      JOIN sessions se ON se.id = b.session_id
      JOIN LATERAL (
          SELECT e.payload ->> 'workspace' AS tenant_key, u.clerk_user_id AS user_id,
                 e.payload ->> 'list_id' AS list_id,
                 upper(se.code || ':' || b.bill_id) AS bill_key
      ) cand ON true
     WHERE e.id = ANY(:ids) AND e.event_type = '{EVENT_TYPE}'
       AND cand.tenant_key LIKE 'org:%'
       AND NOT bill_is_hidden(b.id)
       AND EXISTS (
           SELECT 1 FROM org_member_roles mr
            WHERE mr.org_id = substr(cand.tenant_key, 5) AND mr.user_id = cand.user_id
              AND mr.role <> 'outside_reviewer')
       AND {LIST_READABLE_SQL.format(list_id="cand.list_id")}
       AND {NOT_WALLED_SQL}
       AND {NOT_MUTED_SQL.replace(":bk", "cand.bill_key")}
       AND (
           EXISTS (
               SELECT 1 FROM tenant_watch_subscriptions s
                WHERE s.tenant_key = cand.tenant_key AND s.item_type = 'bill'
                  AND s.bill_id = b.id AND coalesce(s.watchlist_id, 'default') = cand.list_id)
           OR EXISTS (
               SELECT 1 FROM tenant_watch_groups g,
                      jsonb_array_elements_text(
                          CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                               THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
                      ) AS gb(ref)
                WHERE g.tenant_key = cand.tenant_key AND g.watchlist_id = cand.list_id
                  AND upper(regexp_replace(gb.ref, '^bill:', '', 'i')) = cand.bill_key)
       )
"""


def _line(value: Any, limit: int) -> str:
    return " ".join(str(value or "").split())[:limit]


async def list_bill_keys(db: AsyncSession, tenant_key: str, list_id: str) -> set[str]:
    """The bills on one list right now, as upper-case 'SESSION:MEASURE' keys."""
    rows = await db.execute(text(_LIST_BILLS_SQL), {"tk": tenant_key, "l": list_id})
    return {r[0] for r in rows if r[0]}


async def snapshot(db: AsyncSession, tenant_key: str, list_id: str) -> set[str] | None:
    """`list_bill_keys` before a save, for `announce`. Never raises: None means
    "could not tell", and `announce` then tells nobody."""
    if not tenant_key.startswith("org:"):
        return None
    try:
        async with db.begin_nested():
            return await list_bill_keys(db, tenant_key, list_id)
    except Exception:
        logger.exception("watch-list additions: could not read %s/%s", tenant_key, list_id)
        return None


async def _stored_list_name(db: AsyncSession, tenant_key: str, list_id: str) -> str | None:
    return (
        await db.execute(
            text(
                """
                SELECT coalesce(
                    (SELECT g.label FROM tenant_watch_groups g
                      WHERE g.tenant_key = :tk AND g.watchlist_id = :l),
                    (SELECT max(s.watchlist_label) FROM tenant_watch_subscriptions s
                      WHERE s.tenant_key = :tk AND s.watchlist_id = :l))
                """
            ),
            {"tk": tenant_key, "l": list_id},
        )
    ).scalar_one_or_none()


async def still_wanted(db: AsyncSession, event_ids: Iterable[Any]) -> set[Any]:
    """The `watchlist_bill_added` events among `event_ids` that should still go out."""
    ids = list(event_ids)
    if not ids:
        return set()
    return set((await db.execute(text(_STILL_WANTED_SQL), {"ids": ids})).scalars())


async def _emit(
    db: AsyncSession,
    *,
    tenant_key: str,
    list_id: str,
    list_name: str | None,
    added_keys: set[str],
    actor_user_id: str,
    actor_name: str | None,
) -> int:
    bills = (
        await db.execute(
            text(
                """
                SELECT b.id, b.bill_id AS number, b.title, se.code AS session_code
                  FROM bills b JOIN sessions se ON se.id = b.session_id
                 WHERE upper(se.code || ':' || b.bill_id) = ANY(:keys)
                   AND NOT bill_is_hidden(b.id)
                 ORDER BY se.code, b.bill_id
                """
            ),
            {"keys": sorted(added_keys)},
        )
    ).all()
    created = 0
    for bill in bills:
        bill_key = f"{bill.session_code}:{bill.number}"
        payload = {
            "workspace": tenant_key,
            "list_id": list_id,
            "list_name": _line(list_name, LIST_NAME_MAX) or "Watch list",
            "bill_key": bill_key,
            "bill_id": bill.number,
            "bill_title": _line(bill.title, 400),
            "added_by_name": _line(actor_name, NAME_MAX),
            "added_by_user_id": actor_user_id,
            "link": watchlist_markup_path(bill_key, list_id),
        }
        result = await db.execute(
            text(_INSERT_SQL),
            {
                "bid": bill.id,
                "payload": json.dumps(payload),
                "org": tenant_key[4:],
                "tk": tenant_key,
                "l": list_id,
                "bk": bill_key.upper(),
                "actor": actor_user_id,
                "repeat": REPEAT_WINDOW_HOURS,
            },
        )
        created += result.rowcount or 0
    return created


async def announce(
    db: AsyncSession,
    *,
    tenant_key: str,
    list_id: str,
    list_name: str | None,
    before: set[str] | None,
    actor_user_id: str,
    actor_name: Callable[[], Awaitable[str | None]] | None = None,
    origin: str = "manual",
) -> int:
    """Write the alert rows for the bills this save added to the list. Never raises.

    `before` is `snapshot` taken before the save; the bills on the list now
    and not in it are the ones added. `actor_name` is asked for the adder's
    display name only when there is something to announce. Runs inside a
    savepoint on the caller's transaction, so a failure here undoes only its
    own rows and the list write commits as if this had not been called.
    Returns the rows written.
    """
    if before is None or not tenant_key.startswith("org:") or origin not in HUMAN_ORIGINS:
        return 0
    try:
        async with db.begin_nested():
            added = await list_bill_keys(db, tenant_key, list_id) - before
            if not added:
                return 0
            if len(added) > MAX_ADDED_PER_WRITE:
                logger.info(
                    "watch-list additions: %d bills in one save to %s/%s, treated as a bulk load",
                    len(added), tenant_key, list_id,
                )
                return 0
            return await _emit(
                db,
                tenant_key=tenant_key,
                list_id=list_id,
                list_name=list_name or await _stored_list_name(db, tenant_key, list_id),
                added_keys=added,
                actor_user_id=actor_user_id,
                actor_name=await actor_name() if actor_name is not None else None,
            )
    except Exception:
        logger.exception(
            "watch-list additions: could not write alerts for %s/%s; the list was saved",
            tenant_key, list_id,
        )
        return 0
