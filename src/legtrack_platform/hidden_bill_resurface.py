"""A hidden bill comes back when a new amendment is filed on it.

Arkansas files shell bills: a title and no substance, amended later into the
real measure. A bill someone put out of sight as empty or irrelevant can be
rewritten in full by one amendment, and nobody who hid it would see it happen.
So an amendment first seen AFTER a bill was hidden undoes the hiding, in the
three places a bill can be put out of sight:

- the operator's `hide_bill` overlay (editorial_overlays): marked reconciled,
  the way an overlay ends when the official record overtakes it. The overlay
  and its audit trail stay;
- an organization's "ignore" on a watch-list radar hit
  (watch_list_keyword_ignores): the row is removed, so the bill is offered
  again. The delete is archived by the tenant row archive and audited;
- a watch list's dismissed suggestions (tenant_watch_groups.dismissed): the
  bill's key is dropped from the list.

"After" compares the amendment's first-seen time (amendments.created_at) with
when the bill was hidden, so hiding a bill again once it has come back holds
until the next new amendment. Each statement is its own guard: running this
again changes nothing.

Called at the top of emit_alert_events(), before the amendment emitters, so
the amendment that brought a bill back is also the first alert about it
(bill_watchers leaves hidden bills out).
"""

from __future__ import annotations

import logging

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import org_audit
from .config import get_settings

logger = logging.getLogger(__name__)

ACTOR = "system:amendment"
_REASON = "amendment_resurface"

_OVERLAYS = text(
    """
    UPDATE editorial_overlays o
       SET status = 'reconciled', reconciled_at = statement_timestamp(),
           reconciled_by_source = 'amendment_filed:' || coalesce(x.chamber, '') || x.amendment_number,
           updated_at = statement_timestamp(), updated_by = 'official'
      FROM (
          SELECT DISTINCT ON (h.id) h.id, a.chamber, a.amendment_number
          FROM editorial_overlays h
          JOIN amendments a ON a.bill_id = h.target_id AND a.created_at > h.created_at
          WHERE h.target_type = 'bill' AND h.overlay_kind = 'hide_bill' AND h.status = 'active'
            AND (h.expires_at IS NULL OR h.expires_at > statement_timestamp())
          ORDER BY h.id, a.created_at DESC, a.id
      ) x
     WHERE o.id = x.id AND o.status = 'active'
    RETURNING o.id, o.target_id, o.reconciled_by_source
    """
)

_IGNORES = text(
    """
    DELETE FROM watch_list_keyword_ignores i
     WHERE i.source_type = 'bill' AND i.action = 'ignored'
       AND EXISTS (
           SELECT 1 FROM amendments a
           WHERE CAST(a.bill_id AS text) = i.source_id AND a.created_at > i.created_at)
    RETURNING i.tenant_key, i.list_id, i.source_id
    """
)

# A dismissed suggestion is the bill's key as the app wrote it: '2027R:HB1022'
# or 'bill:2027R:HB1022'. The list keeps no time per entry, so the group's last
# change stands in for when the bill was dismissed.
_DISMISSED = text(
    """
    WITH amended AS (
        SELECT s.code || ':' || b.bill_id AS key, max(a.created_at) AS amended_at
        FROM amendments a
        JOIN bills b ON b.id = a.bill_id
        JOIN sessions s ON s.id = b.session_id
        GROUP BY s.code, b.bill_id
    ), hit AS (
        SELECT g.tenant_key, g.watchlist_id,
               array_agg(am.key) || array_agg('bill:' || am.key) AS keys
        FROM tenant_watch_groups g
        JOIN amended am
          ON g.dismissed ?| ARRAY[am.key, 'bill:' || am.key] AND am.amended_at > g.updated_at
        WHERE g.dismissed <> '[]'::jsonb
        GROUP BY g.tenant_key, g.watchlist_id
    )
    UPDATE tenant_watch_groups g
       SET dismissed = (
               SELECT coalesce(jsonb_agg(d.v ORDER BY d.n), '[]'::jsonb)
               FROM jsonb_array_elements(g.dismissed) WITH ORDINALITY AS d(v, n)
               WHERE NOT ((d.v #>> '{}') = ANY(hit.keys))),
           updated_at = statement_timestamp(), updated_by = :actor
      FROM hit
     WHERE g.tenant_key = hit.tenant_key AND g.watchlist_id = hit.watchlist_id
    RETURNING g.tenant_key, g.watchlist_id, hit.keys
    """
)


async def resurface_amended_bills(db: AsyncSession) -> dict[str, int]:
    """Undo every hide older than the newest amendment on its bill, in the
    caller's transaction. Returns what came back, by kind."""
    counts = {"overlays": 0, "ignores": 0, "dismissed": 0}
    if not get_settings().hidden_bill_resurface_enabled:
        return counts

    overlays = (await db.execute(_OVERLAYS)).all()
    counts["overlays"] = len(overlays)
    for overlay_id, bill_id, source in overlays:
        logger.info(
            "hidden bill resurfaced: hide_bill overlay %s on bill %s ended by %s",
            overlay_id, bill_id, source,
        )

    # The tenant row archive stamps each deleted row with who and why. Put the
    # caller's values back after: this runs inside the ingester's transaction.
    before = (
        await db.execute(
            text(
                "SELECT current_setting('app.actor_id', true), "
                "current_setting('app.delete_reason', true)"
            )
        )
    ).one()
    await _archive_context(db, ACTOR, _REASON)
    ignores = (await db.execute(_IGNORES)).all()
    await _archive_context(db, before[0], before[1])
    counts["ignores"] = len(ignores)
    for tenant_key, list_id, bill_id in ignores:
        await org_audit.record(
            db, tenant_key, ACTOR, "list.radar.resurface", object_type="list", object_id=list_id,
            detail={"source_type": "bill", "source_id": bill_id, "reason": "amendment_filed"},
        )

    dismissed = (await db.execute(_DISMISSED, {"actor": ACTOR})).all()
    counts["dismissed"] = len(dismissed)
    for tenant_key, list_id, keys in dismissed:
        await org_audit.record(
            db, tenant_key, ACTOR, "list.dismissed.resurface", object_type="list",
            object_id=list_id,
            detail={"bills": sorted(k for k in keys if not k.startswith("bill:")),
                    "reason": "amendment_filed"},
        )
    if any(counts.values()):
        logger.info(
            "hidden bills resurfaced on new amendments: overlays=%(overlays)d "
            "ignores=%(ignores)d dismissed=%(dismissed)d", counts,
        )
    return counts


async def _archive_context(db: AsyncSession, actor: str | None, reason: str | None) -> None:
    await db.execute(
        text(
            "SELECT set_config('app.actor_id', :actor, true), "
            "set_config('app.delete_reason', :reason, true)"
        ),
        {"actor": actor or "", "reason": reason or ""},
    )
