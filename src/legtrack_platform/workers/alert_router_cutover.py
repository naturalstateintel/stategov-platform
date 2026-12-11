"""Who delivers an alert event: the legacy notifier or the notification router.

Wave 108, the `ALERT_ROUTER_ENABLED` cutover. Two senders read `alert_events`:
the legacy passes in workers/notifier.py and the unified router in
workers/notification_router.py. This module is the one place that says which
of them owns an event, so that no event is ever delivered by both.

The boundary
------------
`alert_router_windows` holds one row per period in which the router delivers.
For every event type except the policy-routed ones:

    the router owns an event   when its `created_at` is inside a window
                               (`started_at <= created_at < ended_at`, an open
                               window has no end), or the ledger
                               (`notification_deliveries`) already holds it;
    the legacy notifier owns   every other event.

`LEGACY_OWNED_SQL` and `ROUTER_OWNED_SQL` are those two rules as SQL, written
against the same `alert_router_windows` rows, and every legacy pass and the
router's scan carry one of them. `created_at` never changes and a window's
bounds never move once set, so an event's owner never changes either.

The policy-routed types (`alert_policy.POLICY_ROUTED_EVENT_TYPES`) are outside
all of this: the router always delivers them and the legacy passes never
select them, whatever the windows say.

Why the windows are rows and not an environment variable: the legacy notifier
runs in more than one service (the ArkLeg ingester and the vote ingester).
A flag set on one service says nothing to the other; a row is read by both.
`ALERT_ROUTER_ENABLED` on the ArkLeg ingester is the only switch, and
`sync_router_window` turns it into rows.

Turning the flag on (`false -> true`)
-------------------------------------
The first poll opens a window that starts at the database clock (or at
`ALERT_ROUTER_CUTOVER_AFTER` when that names a later instant). Nothing created
before that instant is ever routed: not the events the legacy notifier already
mailed, not the old rows it never mailed. There is no lookback, so there is
nothing to replay. Events created before the window stay with the legacy
passes, which keep draining them exactly as before (a daily or weekly digest
that was being held is still sent on its legacy clock).

Turning the flag off (`true -> false`, rollback)
------------------------------------------------
The first poll closes the open window. It ends at the oldest in-window event
the router had not routed yet (or at the database clock when there is none),
so those events go back to the legacy passes and nothing is left without an
owner. Ledger rows still waiting to be sent (a held digest, a quiet-hours
hold) are suppressed with `router_window_closed`: the router stops at once and
nothing it queued is sent later, by anyone. With no window open the legacy
passes select exactly what they selected before this module existed.

Leftover ledger rows are suppressed again whenever a window opens, so turning
the flag back on never releases a queue from an earlier window.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import UTC, datetime

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_policy import POLICY_ROUTED_EVENT_TYPES
from ..config import get_settings

logger = logging.getLogger(__name__)

# Serializes opening and closing a window across workers.
_WINDOW_LOCK = 52704323
# Same lock as notification_router._ROUTE_LOCK; acquired after _WINDOW_LOCK on close so
# no concurrent router pass commits ledger rows after leftovers are suppressed.
_ROUTE_LOCK = 52704322
# Pull ended_at back on close so concurrent uncommitted inserts (e.g. vote ingester or API)
# whose transaction started before close never land stranded inside a closed window.
_CLOSE_MARGIN_MINUTES = 15

# Why a ledger row a closed (or earlier) window left behind was not sent.
REASON_WINDOW_CLOSED = "router_window_closed"

# `e` is the alert_events row. The same expression in both rules below.
IN_ROUTER_WINDOW_SQL = (
    "EXISTS (SELECT 1 FROM alert_router_windows rw "
    "WHERE e.created_at >= rw.started_at "
    "AND (rw.ended_at IS NULL OR e.created_at < rw.ended_at))"
)

# An event a legacy notifier pass may select: outside every router window and
# not already in the router's ledger. True for every row while the router has
# never been turned on, so the legacy passes are unchanged until it is.
LEGACY_OWNED_SQL = (
    f"(NOT {IN_ROUTER_WINDOW_SQL} "
    "AND NOT EXISTS (SELECT 1 FROM notification_deliveries rd WHERE rd.alert_event_id = e.id))"
)

# An event (not policy-routed) the router may route: inside a window, and never
# touched by the legacy notifier. A legacy pass stamps `dispatched_at` when it
# handles a row and writes `alert_email_receipts` when it mails one; a row
# carrying either is never routed.
ROUTER_OWNED_SQL = (
    f"({IN_ROUTER_WINDOW_SQL} AND e.dispatched_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM alert_email_receipts rr WHERE rr.event_id = e.id))"
)

# What every router scan requires of an event before it is routed, whatever its
# type: inside the dispatch floor and the email policy start, not routed yet,
# not cancelled. Shared with the handback below so the two can never disagree.
# Binds `:now` and `:floor`.
UNROUTED_SQL = """(
    e.created_at >= CAST(:now AS timestamptz) - make_interval(hours => :floor)
    AND e.created_at >= coalesce(
        (SELECT started_at FROM alert_email_policy WHERE id = 1), '-infinity')
    AND NOT EXISTS (SELECT 1 FROM notification_deliveries d WHERE d.alert_event_id = e.id)
    AND NOT EXISTS (SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
)"""


class CutoverConfigError(ValueError):
    """`ALERT_ROUTER_CUTOVER_AFTER` is set to something that is not an instant."""


@dataclass(frozen=True)
class RouterWindow:
    id: int
    started_at: datetime
    ended_at: datetime | None


@dataclass(frozen=True)
class WindowSync:
    """What `sync_router_window` found or did."""

    # The open window, when the router owns new events; None when the legacy
    # notifier does.
    window: RouterWindow | None
    opened: bool = False
    closed: RouterWindow | None = None
    # Ledger rows suppressed because the window they were queued in is over.
    suppressed: int = 0

    @property
    def changed(self) -> bool:
        return self.opened or self.closed is not None


def parse_cutover_after(raw: str | None) -> datetime | None:
    """`ALERT_ROUTER_CUTOVER_AFTER` as a UTC instant, None when unset.

    It must be ISO 8601 with a UTC offset ("2026-12-17T15:00:00+00:00" or
    "...Z"). A value without an offset is refused rather than guessed at.
    """
    value = (raw or "").strip()
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00").replace("z", "+00:00"))
    except ValueError as exc:
        raise CutoverConfigError(
            "ALERT_ROUTER_CUTOVER_AFTER must be an ISO 8601 instant with a UTC offset"
        ) from exc
    if parsed.tzinfo is None:
        raise CutoverConfigError(
            "ALERT_ROUTER_CUTOVER_AFTER must carry a UTC offset (for example a trailing Z)"
        )
    return parsed.astimezone(UTC)


async def open_window(db: AsyncSession) -> RouterWindow | None:
    """The open router window, if any. Reads only."""
    row = (
        await db.execute(
            text(
                "SELECT id, started_at, ended_at FROM alert_router_windows "
                "WHERE ended_at IS NULL ORDER BY id LIMIT 1"
            )
        )
    ).first()
    return RouterWindow(row.id, row.started_at, row.ended_at) if row else None


async def _suppress_leftovers(db: AsyncSession) -> int:
    """Suppress every ledger row still waiting to be sent, except in-app rows
    and the policy-routed types (those belong to no window)."""
    result = await db.execute(
        text(
            """
            UPDATE notification_deliveries d
               SET status = 'suppressed', last_error = :reason
             WHERE d.status IN ('pending', 'failed', 'sending')
               AND d.channel <> 'in_app'
               AND EXISTS (
                   SELECT 1 FROM alert_events te
                    WHERE te.id = d.alert_event_id
                      AND NOT (te.event_type = ANY(:policy_types)))
            """
        ),
        {"reason": REASON_WINDOW_CLOSED, "policy_types": list(POLICY_ROUTED_EVENT_TYPES)},
    )
    return result.rowcount or 0


async def sync_router_window(db: AsyncSession, enabled: bool | None = None) -> WindowSync:
    """Make the windows say what `ALERT_ROUTER_ENABLED` says. Commits a change.

    `enabled` defaults to the setting. On: open a window unless one is open.
    Off: close the open one. Called at the top of each poll, before either
    sender runs, on the poll's own session so the handback sees the events the
    poll has just written. A call that changes nothing writes nothing and does
    not commit.

    Raises CutoverConfigError when the flag is on, no window is open and
    `ALERT_ROUTER_CUTOVER_AFTER` cannot be read: no window is opened, so the
    legacy notifier keeps every event.
    """
    settings = get_settings()
    if enabled is None:
        enabled = settings.alert_router_enabled
    current = await open_window(db)
    if enabled == (current is not None):
        return WindowSync(window=current)

    await db.execute(text(f"SELECT pg_advisory_xact_lock({_WINDOW_LOCK})"))
    current = await open_window(db)

    if enabled:
        if current is not None:
            await db.commit()
            return WindowSync(window=current)
        after = parse_cutover_after(settings.alert_router_cutover_after)
        suppressed = await _suppress_leftovers(db)
        row = (
            await db.execute(
                text(
                    """
                    INSERT INTO alert_router_windows (started_at)
                    SELECT greatest(
                        clock_timestamp(),
                        CAST(:after AS timestamptz),
                        (SELECT max(ended_at) FROM alert_router_windows))
                    RETURNING id, started_at, ended_at
                    """
                ),
                {"after": after},
            )
        ).one()
        await db.commit()
        window = RouterWindow(row.id, row.started_at, row.ended_at)
        logger.warning(
            "alert router cutover: window %s opened at %s; the router owns events "
            "created from then on (%d leftover ledger rows suppressed)",
            window.id,
            window.started_at.isoformat(),
            suppressed,
        )
        return WindowSync(window=window, opened=True, suppressed=suppressed)

    if current is None:
        await db.commit()
        return WindowSync(window=None)
    # Wait for any in-flight router pass to commit before closing and suppressing leftovers.
    await db.execute(text(f"SELECT pg_advisory_xact_lock({_ROUTE_LOCK})"))
    # Hand back what the router has not routed yet, plus a close margin so any
    # concurrent uncommitted transaction whose created_at predates close lands
    # outside the closed window and is delivered by the legacy notifier instead
    # of being orphaned. Events already in notification_deliveries stay router-owned
    # via LEGACY_OWNED_SQL, so pulling ended_at back cannot double-send.
    row = (
        await db.execute(
            text(
                f"""
                UPDATE alert_router_windows w
                   SET ended_at = greatest(
                       w.started_at,
                       least(
                           clock_timestamp() - make_interval(mins => :close_margin_mins),
                           (SELECT min(e.created_at) FROM alert_events e
                             WHERE e.created_at >= w.started_at
                               AND NOT (e.event_type = ANY(:policy_types))
                               AND {ROUTER_OWNED_SQL}
                               AND {UNROUTED_SQL})))
                 WHERE w.id = :id
                RETURNING id, started_at, ended_at
                """
            ),
            {
                "id": current.id,
                "close_margin_mins": _CLOSE_MARGIN_MINUTES,
                "policy_types": list(POLICY_ROUTED_EVENT_TYPES),
                "now": datetime.now(UTC),
                "floor": settings.alert_dispatch_floor_hours,
            },
        )
    ).one()
    suppressed = await _suppress_leftovers(db)
    # Stamp dispatched_at on router-handled in-window events so a subsequent code
    # rollback to pre-W108 cannot replay router-skipped or suppressed events.
    await db.execute(
        text(
            """
            UPDATE alert_events e
               SET dispatched_at = COALESCE(e.dispatched_at, clock_timestamp())
             WHERE e.created_at >= :started_at
               AND e.dispatched_at IS NULL
               AND NOT (e.event_type = ANY(:policy_types))
               AND EXISTS (
                   SELECT 1 FROM notification_deliveries d
                    WHERE d.alert_event_id = e.id)
            """
        ),
        {
            "started_at": row.started_at,
            "policy_types": list(POLICY_ROUTED_EVENT_TYPES),
        },
    )
    await db.commit()
    closed = RouterWindow(row.id, row.started_at, row.ended_at)
    logger.warning(
        "alert router cutover: window %s closed at %s; the legacy notifier owns "
        "events created from then on (%d queued ledger rows suppressed)",
        closed.id,
        closed.ended_at.isoformat() if closed.ended_at else "?",
        suppressed,
    )
    return WindowSync(window=None, closed=closed, suppressed=suppressed)


__all__ = [
    "IN_ROUTER_WINDOW_SQL",
    "LEGACY_OWNED_SQL",
    "REASON_WINDOW_CLOSED",
    "ROUTER_OWNED_SQL",
    "UNROUTED_SQL",
    "CutoverConfigError",
    "RouterWindow",
    "WindowSync",
    "open_window",
    "parse_cutover_after",
    "sync_router_window",
]
