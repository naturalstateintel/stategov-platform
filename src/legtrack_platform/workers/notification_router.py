"""Unified notification router (docs/specs/unified-alert-control.md, Wave A).

Two steps, both behind `ALERT_ROUTER_ENABLED` (off by default):

1. `route_pending_events` reads `alert_events` inside the dispatch floor that
   have not been routed yet, works out who should hear about each one, resolves
   each recipient's alert policy (`alert_policy.resolve_alert_policy`) and writes
   one `notification_deliveries` row per (event, recipient, channel):

   - cadence `off`: no row.
   - a consent gate blocks the channel: a `suppressed` row naming the reason,
     so the ledger shows why nothing went out.
   - otherwise a `pending` row, due when `alert_policy.scheduled_for` says:
     in-app at once; external immediate after the 60-second burst window (or at
     the end of quiet hours); digests at the next slot of the digest schedule.
     Rows that fall due together share a `batch_key`, which is what makes a
     burst one message.

   Every event that produces no row gets one `suppressed` marker row instead,
   so it is not scanned again.

2. Channel adapters drain due rows grouped by `batch_key`:

   - `InAppAdapter` marks in-app rows delivered (the feed reads them).
   - `EmailAdapter` renders the existing digest template, persists the message
     to `alert_email_batches` and `alert_email_receipts` before calling Resend,
     throttles to 4 requests a second, and quarantines a message still unsent
     after 23 hours (Resend keeps idempotency keys for 24).

Running alongside the legacy notifier: both write the same receipts table,
keyed (event, recipient), and each skips a pair the other already holds. The
provider idempotency key is the batch id in the legacy format, so if the legacy
pass ever re-sends one of this router's unsent batches, Resend drops the copy.

   - `SmsAdapter` (Wave 3) texts each due batch as one message of at most 320
     characters with a link into the app. Consent is checked again at send
     time (verified number, opted in, no STOP), and the account's daily SMS
     cap is claimed before Twilio is called; a batch over the cap is
     suppressed, never queued. A batch is marked `sending` before the call and
     is never retried from that state (Twilio has no idempotency key), so a
     crash can lose a text but never send one twice.
   - `PushAdapter` (Wave 3) sends each due batch to every active device in
     `notification_devices`. A provider receipt that says a token is gone
     deactivates that device (`active = FALSE`, `invalidated_at`), and the
     account's push readiness drops back to `no_push_device` once none is left.

Both new adapters run only when their provider is set up: SMS with Twilio
configured, push with ALERT_PUSH_ENABLED. Until then their rows stay pending.

Policy-routed types (wave 106Q, `alert_policy.POLICY_ROUTED_EVENT_TYPES`):

   - `watchlist_bill_added` and `new_bill_filed` leave only through this
     ledger, and do so whether or not `ALERT_ROUTER_ENABLED` is on
     (`run_policy_alert_router`): the legacy notifier never selects them.
   - A `watchlist_bill_added` row is one member's (workers/watchlist_additions);
     it is routed on that member's policy in the organization the list belongs
     to, and dropped if they or the bill left the list in the meantime.
   - A `new_bill_filed` row is one bill's. It goes to every account whose
     `new_bills` policy is on in any workspace (off by default), once per
     account. A poll that files fifteen bills is one email, because their
     immediate deliveries share one burst window.
   - Before any of their mail leaves: an operator-hidden bill is suppressed,
     and so is everything while ORG_MAIL_KILL is on (suppressed, not held, so
     lifting the switch never releases a backlog).

Hot Bills (P1 B-12):

   - SMS gate. While an account's `user_sms_channels.hot_bills_only` is TRUE
     (the default), a bill alert gets an `sms` row only when the bill is one of
     the account's pinned Hot Bills (`user_hot_bills`) in the workspace the
     alert came from. Other bill alerts still go to in-app, email and push as
     the policy says; alerts about no bill follow the policy alone, which keeps
     SMS off until someone turns it on.
   - Burst collapse. A batch holding several alerts about the same bill reads
     as one line: the highest-signal milestone (SIGNAL_RANK) plus
     "+ N more updates". It is how the SMS and push text read, and the subject
     of an immediate email. A floor sequence (amendment, vote, status change)
     is one message, never one per step.
"""

from __future__ import annotations

import asyncio
import logging
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_policy import (
    BLOCK_PLAN_REQUIRED,
    CHANNEL_FEATURES,
    DIGEST,
    IMMEDIATE,
    NEW_BILLS_TENANT_KEY,
    OFF,
    POLICY_ROUTED_EVENT_TYPES,
    SYSTEM_DEFAULT_SCHEDULE,
    ConsentState,
    EffectiveAlertPolicy,
    category_for,
    resolve_alert_policy,
    scheduled_for,
)
from ..alert_transports import (
    ExpoPushTransport,
    PushMessage,
    PushTransport,
    SmsSender,
    send_sms,
    twilio_configured,
)
from ..api.alert_channels import claim_sms_slot, record_carrier_opt_out
from ..api.alert_policy import (
    load_consent,
    load_member_row,
    load_org_policy,
    member_doc,
    with_plan,
)
from ..config import get_settings
from ..email_links import normalize_email
from ..entitlements import workspace_feature, workspace_parties
from . import watchlist_additions
from .list_alerts import ListAlertGate
from .live_bill_pings import NOT_WALLED_SQL, ORG_ACTIVE_MEMBER_SQL
from .notifier import (
    _RESEND_MIN_INTERVAL_S,
    HOT_BILL_IMMEDIATE_TYPES,
    LIVE_ONLY_EVENT_TYPES,
    SUBSCRIBABLE_EVENT_TYPES,
    _bill_app_url,
    _esc,
    _normalize_or_skip,
    _render_digest,
    _send_alert_email,
    _type_allowed,
    is_suppressed,
    load_amendment_triage,
)

logger = logging.getLogger(__name__)

# Every channel has an adapter. SMS and push rows wait, pending, until their
# provider is configured.
ROUTED_CHANNELS: tuple[str, ...] = ("in_app", "email", "sms", "push")

# Event types that may leave the app (email, and later SMS and push). The clerk
# firehose (action_added, version_added) stays in-app only, exactly as the
# legacy notifier keeps it out of email.
EXTERNAL_EVENT_TYPES: frozenset[str] = frozenset(SUBSCRIBABLE_EVENT_TYPES) | {
    "fiscal_impact_posted",
    "review_comment",
    "guest_review_comment",
    "review_nudge",
    # Wave 106Q. Already subscribable; named here because this ledger is the
    # only way either one ever leaves the app.
    "watchlist_bill_added",
    "new_bill_filed",
}

# Serializes the routing step across workers; the adapters lock row by row.
_ROUTE_LOCK = 52704322
_SCAN_LIMIT = 1000
_DRAIN_LIMIT = 200
_QUARANTINE_AFTER = "23 hours"
_MAX_ATTEMPTS = 5

# Ledger reasons that are not consent gates.
REASON_NO_RECIPIENTS = "no_recipients"
REASON_BASELINE = "baseline"
REASON_UNCATEGORIZED = "uncategorized"
REASON_ALREADY_DISPATCHED = "already_dispatched"
REASON_CANCELLED = "cancelled"
REASON_STALE = "stale_fact"
REASON_RENDER_EMPTY = "render_empty"
REASON_SMS_CAP = "sms_daily_cap"
# The recipient's plan lacks the channel (alerts_email / alerts_sms), at routing
# or again at send time after a downgrade.
REASON_PLAN = "plan_not_entitled"
# The event's bill is hidden by an operator (visibility.hide_bill).
REASON_HIDDEN = "bill_hidden"
# ORG_MAIL_KILL was on when a policy-routed email fell due.
REASON_MAIL_KILLED = "org_mail_kill"
# A watchlist_bill_added row whose member can no longer read the list, or
# whose bill is no longer on it.
REASON_NOT_WANTED = "no_longer_on_list"

# A batch still `sending` this long after it fell due was interrupted mid-call.
# SMS and push have no provider idempotency key, so it is quarantined, never
# re-sent.
_STUCK_SENDING = "1 hour"


def _now() -> datetime:
    return datetime.now(UTC)


def delivery_key(event_id: Any, recipient: str, channel: str) -> str:
    """The deterministic ledger key: one row per (event, recipient, channel)."""
    return f"{event_id}:{recipient}:{channel}"


def batch_key_for(recipient: str, channel: str, tag: str) -> str:
    return f"{recipient}|{channel}|{tag}"


@dataclass
class _Recipient:
    """One person (or email-only subscriber) an event reaches, with their policy."""

    key: str  # "user:<uuid>" or "sub:<uuid>"
    user_id: uuid.UUID | None
    subscriber_id: uuid.UUID | None
    policy: EffectiveAlertPolicy
    # The channels this recipient may get the event on (email-only subscribers
    # and tenants whose allowlist excludes the type are narrowed here).
    channels: tuple[str, ...] = ROUTED_CHANNELS
    # The workspace whose policy and Hot Bills apply: NULL (personal) or `org:<id>`.
    workspace: str | None = None


@dataclass
class _Account:
    id: uuid.UUID
    email: str | None
    email_event_cadences: dict | None
    clerk_user_id: str | None = None


@dataclass
class RouteResult:
    events: int = 0
    pending: int = 0
    suppressed: int = 0
    markers: int = 0


@dataclass
class DrainResult:
    sent: int = 0
    failed: int = 0
    suppressed: int = 0
    quarantined: int = 0
    messages: int = 0
    devices_invalidated: int = 0
    reasons: dict[str, int] = field(default_factory=dict)


# ── Recipients ────────────────────────────────────────────────────────────


def hot_bill_key(ref: str | None) -> str:
    """A Hot Bills `bill_ref` or an event's bill key, compared without `bill:` or case."""
    ref = (ref or "").strip()
    if ref.lower().startswith("bill:"):
        ref = ref[5:]
    return ref.upper()


class _PolicyCache:
    """Per-pass cache of resolved policies, keyed (user, workspace)."""

    def __init__(self) -> None:
        self._accounts: dict[Any, _Account | None] = {}
        self._policies: dict[tuple[uuid.UUID, str | None], EffectiveAlertPolicy] = {}
        self._hot_only: dict[uuid.UUID, bool] = {}
        self._hot: dict[tuple[uuid.UUID, str | None], frozenset[str]] = {}
        self.new_bill_audience: list[_Recipient] | None = None

    async def sms_allows_bill(
        self, db: AsyncSession, user_id: uuid.UUID, tenant_key: str | None, bill_key: str | None
    ) -> bool:
        """The Hot Bills SMS gate for one bill alert.

        True when the account texts every bill (hot_bills_only FALSE) or the bill
        is pinned in this workspace. An account with no SMS row reads as the
        default, hot bills only.
        """
        if user_id not in self._hot_only:
            value = await db.scalar(
                text("SELECT hot_bills_only FROM user_sms_channels WHERE user_id = :uid"),
                {"uid": user_id},
            )
            self._hot_only[user_id] = True if value is None else bool(value)
        if not self._hot_only[user_id]:
            return True
        return await self.is_hot(db, user_id, tenant_key, bill_key)

    async def is_hot(
        self, db: AsyncSession, user_id: uuid.UUID, tenant_key: str | None, bill_key: str | None
    ) -> bool:
        """The account pinned this bill as a Hot Bill in this workspace."""
        key = (user_id, tenant_key)
        if key not in self._hot:
            refs = (
                await db.execute(
                    text(
                        "SELECT bill_ref FROM user_hot_bills WHERE user_id = :uid "
                        "AND COALESCE(tenant_key, '') = COALESCE(CAST(:tk AS text), '')"
                    ),
                    {"uid": user_id, "tk": tenant_key},
                )
            ).scalars()
            self._hot[key] = frozenset(hot_bill_key(r) for r in refs)
        return bool(bill_key) and hot_bill_key(bill_key) in self._hot[key]

    async def account(self, db: AsyncSession, *, user_id=None, clerk_id=None) -> _Account | None:
        cache_key = ("id", user_id) if user_id is not None else ("clerk", clerk_id)
        if cache_key not in self._accounts:
            row = (
                await db.execute(
                    text(
                        "SELECT id, email, email_event_cadences, clerk_user_id FROM users "
                        + ("WHERE id = :v" if user_id is not None else "WHERE clerk_user_id = :v")
                    ),
                    {"v": user_id if user_id is not None else clerk_id},
                )
            ).first()
            self._accounts[cache_key] = (
                _Account(row.id, row.email, row.email_event_cadences or {}, row.clerk_user_id)
                if row
                else None
            )
        return self._accounts[cache_key]

    async def policy(
        self, db: AsyncSession, account: _Account, tenant_key: str | None
    ) -> EffectiveAlertPolicy:
        key = (account.id, tenant_key)
        if key not in self._policies:
            org = await load_org_policy(db, tenant_key)
            row = await load_member_row(db, account.id, tenant_key)
            doc = member_doc(row, account.email_event_cadences, tenant_key)
            consent, _facts = await load_consent(db, account)  # type: ignore[arg-type]
            # The plan gates. A lookup that did not answer routes as entitled;
            # the adapters check again before anything is sent.
            consent = await with_plan(
                consent, account.clerk_user_id, tenant_key, unknown_allows=True
            )
            self._policies[key] = resolve_alert_policy(org, doc, consent)
        return self._policies[key]


def _subscriber_policy(cadence: str) -> tuple[str, dict]:
    """An email-only subscriber's (cadence, schedule) for one event type."""
    if cadence == IMMEDIATE:
        return IMMEDIATE, dict(SYSTEM_DEFAULT_SCHEDULE)
    if cadence in ("daily", "weekly"):
        return DIGEST, {**SYSTEM_DEFAULT_SCHEDULE, "frequency": cadence}
    return OFF, dict(SYSTEM_DEFAULT_SCHEDULE)


# Every (account, workspace) pair that could have `new_bills` on. The category
# is off unless someone chose otherwise, so only a place that names it can turn
# it on: the account's own policy row or legacy map (personal workspace), its
# policy row in an organization, or an organization's defaults (every member).
# An organization pair counts only for an active member who is not walled off.
_NEW_BILL_CANDIDATES_SQL = f"""
    SELECT u.id AS user_id, CAST(NULL AS text) AS tenant_key
      FROM users u
     WHERE EXISTS (
               SELECT 1 FROM user_alert_policies p
                WHERE p.user_id = u.id AND p.tenant_key IS NULL
                  AND jsonb_exists(p.rules, 'new_bills'))
        OR coalesce(u.email_event_cadences ->> 'new_bill_filed', 'off') <> 'off'
    UNION
    SELECT u.id, cand.tenant_key
      FROM (
          SELECT p.tenant_key, pu.clerk_user_id AS user_id
            FROM user_alert_policies p JOIN users pu ON pu.id = p.user_id
           WHERE p.tenant_key LIKE 'org:%' AND jsonb_exists(p.rules, 'new_bills')
          UNION
          SELECT o.tenant_key, r.user_id
            FROM org_alert_policies o
            JOIN org_member_roles r ON 'org:' || r.org_id = o.tenant_key
           WHERE jsonb_exists(o.rules, 'new_bills')
      ) cand
      JOIN users u ON u.clerk_user_id = cand.user_id
     WHERE {ORG_ACTIVE_MEMBER_SQL} AND {NOT_WALLED_SQL}
     ORDER BY 1, 2
"""

_LOUDNESS = {OFF: 0, DIGEST: 1, IMMEDIATE: 2}


def _loudness(policy: EffectiveAlertPolicy, category: str) -> tuple[int, int, int, int]:
    """How much this workspace's policy would deliver of `category`, for ordering."""
    email = policy.cell(category, "email")
    in_app = policy.cell(category, "in_app")
    return (
        int(email.deliverable),
        _LOUDNESS[email.cadence],
        int(in_app.deliverable),
        sum(_LOUDNESS[policy.cell(category, ch).cadence] for ch in ("sms", "push")),
    )


async def _new_bill_recipients(db: AsyncSession, cache: _PolicyCache) -> list[_Recipient]:
    """Who hears about every new bill filed: the accounts with `new_bills` on.

    Nobody follows a bill that was filed a minute ago, so there is no follow to
    read. One entry per (account, workspace) whose policy has any channel on,
    each account's loudest workspace first: the ledger holds one row per
    (event, account, channel), so the first workspace to claim a channel wins
    and a person in two workspaces is never told twice. Worked out once a pass.
    """
    if cache.new_bill_audience is not None:
        return cache.new_bill_audience
    found: list[tuple[tuple[int, int, int, int], _Recipient]] = []
    for row in (await db.execute(text(_NEW_BILL_CANDIDATES_SQL))).all():
        account = await cache.account(db, user_id=row.user_id)
        if account is None:
            continue
        policy = await cache.policy(db, account, row.tenant_key)
        if all(policy.cell("new_bills", ch).cadence == OFF for ch in ROUTED_CHANNELS):
            continue
        found.append(
            (
                _loudness(policy, "new_bills"),
                _Recipient(
                    f"user:{account.id}", account.id, None, policy, ROUTED_CHANNELS, row.tenant_key
                ),
            )
        )
    found.sort(key=lambda pair: (pair[1].key, [-n for n in pair[0]], pair[1].workspace or ""))
    cache.new_bill_audience = [recipient for _rank, recipient in found]
    return cache.new_bill_audience


async def _watchlist_recipients(
    db: AsyncSession, event: Any, cache: _PolicyCache
) -> list[_Recipient]:
    """The one member a watchlist_bill_added row was written for, on their
    policy in the organization the list belongs to. Nobody when they can no
    longer read the list or the bill is no longer on it."""
    payload = event.payload if isinstance(event.payload, dict) else {}
    workspace = payload.get("workspace")
    if event.user_id is None or not isinstance(workspace, str) or not workspace.startswith("org:"):
        return []
    if event.id not in await watchlist_additions.still_wanted(db, [event.id]):
        return []
    account = await cache.account(db, user_id=event.user_id)
    if account is None:
        return []
    policy = await cache.policy(db, account, workspace)
    return [_Recipient(f"user:{account.id}", account.id, None, policy, ROUTED_CHANNELS, workspace)]


async def _recipients(
    db: AsyncSession, event: Any, cache: _PolicyCache, gate: ListAlertGate
) -> list[_Recipient]:
    """Everyone the event reaches, each with the policy of the right workspace."""
    tenant_key = event.tenant_key or ""
    out: list[_Recipient] = []
    if event.event_type == "new_bill_filed":
        if tenant_key != NEW_BILLS_TENANT_KEY:
            return out
        return await _new_bill_recipients(db, cache)
    if event.event_type == "watchlist_bill_added":
        return await _watchlist_recipients(db, event, cache)
    if event.user_id is not None:
        account = await cache.account(db, user_id=event.user_id)
        if account:
            policy = await cache.policy(db, account, None)
            out.append(_Recipient(f"user:{account.id}", account.id, None, policy))
        return out
    if tenant_key.startswith("user:"):
        if not await gate.allows(db, event):
            return out
        account = await cache.account(db, clerk_id=tenant_key[5:])
        if account:
            policy = await cache.policy(db, account, None)
            out.append(_Recipient(f"user:{account.id}", account.id, None, policy))
        return out
    if tenant_key.startswith("org:"):
        if not await gate.allows(db, event):
            return out
        settings_row = (
            await db.execute(
                text(
                    "SELECT notify_clerk_user_ids, notify_event_types FROM tenant_watch_settings "
                    "WHERE tenant_key = :tk AND superseded_at IS NULL"
                ),
                {"tk": tenant_key},
            )
        ).first()
        if settings_row is None:
            return out
        external_ok = _type_allowed(settings_row.notify_event_types, event.event_type)
        clerk_ids = sorted(
            {c for c in (settings_row.notify_clerk_user_ids or []) if isinstance(c, str) and c}
        )
        for clerk_id in clerk_ids:
            account = await cache.account(db, clerk_id=clerk_id)
            if account is None:
                continue
            policy = await cache.policy(db, account, tenant_key)
            channels = ROUTED_CHANNELS if external_ok else ("in_app",)
            out.append(
                _Recipient(f"user:{account.id}", account.id, None, policy, channels, tenant_key)
            )
        return out
    if tenant_key.startswith("sub:"):
        sub = (
            await db.execute(
                text(
                    "SELECT id, email, event_cadences FROM email_subscribers "
                    "WHERE tenant_key = :tk AND confirmed_at IS NOT NULL"
                ),
                {"tk": tenant_key},
            )
        ).first()
        if sub is None:
            return out
        raw = (sub.event_cadences or {}).get(event.event_type, OFF)
        suppressed = await is_suppressed(db, sub.email) if sub.email else True
        cadence, schedule = _subscriber_policy(raw)
        out.append(
            _Recipient(
                f"sub:{sub.id}",
                None,
                sub.id,
                _subscriber_effective(event.event_type, cadence, schedule, sub.email, suppressed),
                ("email",),
            )
        )
    return out


def _subscriber_effective(
    event_type: str, cadence: str, schedule: dict, email: str | None, suppressed: bool
) -> EffectiveAlertPolicy:
    """A one-cell policy for an email-only subscriber, run through the same resolver."""
    category = category_for(event_type)
    rules: dict = {}
    if category is not None:
        rules = {category: {"email": {"cadence": cadence, "set_by": "user"}}}
    consent = ConsentState(
        email_present=bool(email),
        email_suppressed=suppressed,
        email_enabled=True,
    )
    doc = {"rules": rules, "digest_schedule": schedule, "digest_schedule_locked_by_admin": False}
    return resolve_alert_policy(None, doc, consent)


# ── Router pass ───────────────────────────────────────────────────────────


async def _open_burst(
    db: AsyncSession, recipient: str, channel: str, now: datetime
) -> tuple[datetime, str] | None:
    """The burst window still open for this recipient and channel, if any."""
    row = (
        await db.execute(
            text(
                "SELECT batch_key, scheduled_for FROM notification_deliveries "
                "WHERE batch_key LIKE :prefix AND channel = :ch AND status = 'pending' "
                "AND scheduled_for > :now ORDER BY scheduled_for DESC LIMIT 1"
            ),
            {
                "prefix": batch_key_for(recipient, channel, "burst:") + "%",
                "ch": channel,
                "now": now,
            },
        )
    ).first()
    return (row.scheduled_for, row.batch_key) if row else None


async def _insert(
    db: AsyncSession,
    *,
    event: Any,
    recipient: _Recipient | None,
    channel: str,
    cadence: str,
    status: str,
    when: datetime,
    batch_key: str | None,
    idempotency_key: str,
    reason: str | None = None,
) -> bool:
    result = await db.execute(
        text(
            """
            INSERT INTO notification_deliveries
              (alert_event_id, user_id, subscriber_id, tenant_key, channel, cadence, status,
               scheduled_for, batch_key, idempotency_key, last_error)
            VALUES (:event, :uid, :sid, :tk, :ch, :cad, :status, :when, :batch, :key, :reason)
            ON CONFLICT (idempotency_key) DO NOTHING
            """
        ),
        {
            "event": event.id,
            "uid": recipient.user_id if recipient else None,
            "sid": recipient.subscriber_id if recipient else None,
            # A policy-routed row belongs to the workspace whose policy sent
            # it (NULL = personal), which is also whose plan is checked again
            # at send time. Every other row keeps the event's own tenant.
            "tk": (
                recipient.workspace
                if recipient is not None and event.event_type in POLICY_ROUTED_EVENT_TYPES
                else event.tenant_key
            ),
            "ch": channel,
            "cad": cadence,
            "status": status,
            "when": when,
            "batch": batch_key,
            "key": idempotency_key,
            "reason": reason,
        },
    )
    return bool(result.rowcount)


async def _marker(db: AsyncSession, event: Any, reason: str, now: datetime) -> bool:
    """Record that an event was routed and reached no one, so it is not rescanned."""
    return await _insert(
        db,
        event=event,
        recipient=None,
        channel="in_app",
        cadence=IMMEDIATE,
        status="suppressed",
        when=now,
        batch_key=None,
        idempotency_key=f"{event.id}:routed",
        reason=reason,
    )


async def route_pending_events(
    db: AsyncSession,
    now: datetime | None = None,
    *,
    only_types: Sequence[str] | None = None,
) -> RouteResult:
    """Write ledger rows for every unrouted event inside the dispatch floor. Commits.

    `only_types` narrows the pass to those event types (the policy-routed ones,
    while the router as a whole is switched off); None routes everything.
    """
    now = now or _now()
    result = RouteResult()
    locked = await db.scalar(text(f"SELECT pg_try_advisory_xact_lock({_ROUTE_LOCK})"))
    if not locked:
        return result
    events = (
        await db.execute(
            text(
                """
                SELECT e.id, e.user_id, e.tenant_key, e.event_type, e.bill_id, e.payload,
                       e.subscription_item_id, e.created_at, b.disposition,
                       s.code || ':' || b.bill_id AS bill_key,
                       (e.bill_id IS NOT NULL AND bill_is_hidden(e.bill_id)) AS bill_hidden
                FROM alert_events e
                LEFT JOIN bills b ON b.id = e.bill_id
                LEFT JOIN sessions s ON s.id = b.session_id
                WHERE e.created_at >= CAST(:now AS timestamptz) - make_interval(hours => :floor)
                  AND e.created_at >= coalesce(
                      (SELECT started_at FROM alert_email_policy WHERE id = 1), '-infinity')
                  AND NOT EXISTS (
                      SELECT 1 FROM notification_deliveries d WHERE d.alert_event_id = e.id)
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_email_cancellations c WHERE c.event_id = e.id)
                  AND (CAST(:only AS text[]) IS NULL OR e.event_type = ANY(CAST(:only AS text[])))
                ORDER BY e.created_at, e.id
                LIMIT :limit
                """
            ),
            {
                "now": now,
                "floor": get_settings().alert_dispatch_floor_hours,
                "limit": _SCAN_LIMIT,
                "only": list(only_types) if only_types is not None else None,
            },
        )
    ).all()
    cache = _PolicyCache()
    gate = ListAlertGate()
    for event in events:
        result.events += 1
        written = 0
        payload = event.payload if isinstance(event.payload, dict) else {}
        category = category_for(event.event_type)
        if payload.get("baseline"):
            result.markers += await _marker(db, event, REASON_BASELINE, now)
            continue
        if category is None:
            result.markers += await _marker(db, event, REASON_UNCATEGORIZED, now)
            continue
        if event.bill_hidden and event.event_type in POLICY_ROUTED_EVENT_TYPES:
            # Nobody is told about a bill an operator hid, on any channel.
            result.markers += await _marker(db, event, REASON_HIDDEN, now)
            continue
        external = event.event_type in EXTERNAL_EVENT_TYPES and not (
            (event.disposition or "pending") != "pending"
            and event.event_type in LIVE_ONLY_EVENT_TYPES
        )
        for recipient in await _recipients(db, event, cache, gate):
            for channel in recipient.channels:
                if channel != "in_app" and not external:
                    continue
                cell = recipient.policy.cell(category, channel)
                if cell.cadence == OFF:
                    continue
                cadence = cell.cadence
                # Hot Bills: an amendment on a pinned bill goes out right away
                # even when this channel takes amendments as a digest. A cell an
                # organization or an admin locked keeps its cadence, and off
                # stays off (above).
                if (
                    cadence == DIGEST
                    and not cell.locked
                    and event.event_type in HOT_BILL_IMMEDIATE_TYPES
                    and event.bill_id is not None
                    and recipient.user_id is not None
                    and await cache.is_hot(
                        db, recipient.user_id, recipient.workspace, event.bill_key
                    )
                ):
                    cadence = IMMEDIATE
                # The Hot Bills gate: a bill alert is texted only for a pinned
                # bill unless the account texts every bill. Like cadence off,
                # a gated text writes no row.
                if (
                    channel == "sms"
                    and event.bill_id is not None
                    and recipient.user_id is not None
                    and not await cache.sms_allows_bill(
                        db, recipient.user_id, recipient.workspace, event.bill_key
                    )
                ):
                    continue
                key = delivery_key(event.id, recipient.key, channel)
                if not cell.deliverable:
                    ok = await _insert(
                        db,
                        event=event,
                        recipient=recipient,
                        channel=channel,
                        cadence=cell.cadence,
                        status="suppressed",
                        when=now,
                        batch_key=None,
                        idempotency_key=key,
                        reason=(
                            REASON_PLAN
                            if cell.blocked_reason == BLOCK_PLAN_REQUIRED
                            else cell.blocked_reason
                        ),
                    )
                    result.suppressed += ok
                    written += ok
                    continue
                when, tag = scheduled_for(
                    cadence, channel, recipient.policy.digest_schedule, now
                )
                if tag == "burst":
                    found = await _open_burst(db, recipient.key, channel, now)
                    if found:
                        when, batch = found
                    else:
                        batch = batch_key_for(recipient.key, channel, f"burst:{when.isoformat()}")
                else:
                    batch = batch_key_for(recipient.key, channel, tag)
                ok = await _insert(
                    db,
                    event=event,
                    recipient=recipient,
                    channel=channel,
                    cadence=cadence,
                    status="pending",
                    when=when,
                    batch_key=batch,
                    idempotency_key=key,
                )
                result.pending += ok
                written += ok
        if not written:
            result.markers += await _marker(db, event, REASON_NO_RECIPIENTS, now)
    await db.commit()
    return result


# ── Adapters ──────────────────────────────────────────────────────────────


# Narrows a drain to deliveries of some event types (`:only`, NULL for all).
# The always-on pass drains the policy-routed types only, so rows of any other
# type left in the ledger from a time the whole router was on stay where they are.
_ONLY_TYPES_SQL = (
    " AND (CAST(:only AS text[]) IS NULL OR EXISTS ("
    "SELECT 1 FROM alert_events te WHERE te.id = d.alert_event_id "
    "AND te.event_type = ANY(CAST(:only AS text[]))))"
)


def _only(only_types: Sequence[str] | None) -> list[str] | None:
    return list(only_types) if only_types is not None else None


class InAppAdapter:
    """In-app rows are delivered the moment they are due: the feed reads the ledger."""

    channel = "in_app"

    def __init__(self, only_types: Sequence[str] | None = None) -> None:
        self.only_types = _only(only_types)

    async def drain(self, db: AsyncSession, now: datetime | None = None) -> int:
        now = now or _now()
        result = await db.execute(
            text(
                "UPDATE notification_deliveries d SET status = 'sent', sent_at = :now, "
                "attempt_count = attempt_count + 1 "
                "WHERE d.channel = 'in_app' AND d.status IN ('pending', 'failed') "
                "AND d.scheduled_for <= :now" + _ONLY_TYPES_SQL
            ),
            {"now": now, "only": self.only_types},
        )
        await db.commit()
        return result.rowcount or 0


_EVENT_ROWS_SQL = """
    SELECT e.*, b.bill_id AS bill_number, b.chamber, b.title, b.status,
           b.last_action_date, b.disposition, s.code AS session_code,
           (e.bill_id IS NOT NULL AND bill_is_hidden(e.bill_id)) AS bill_hidden
    FROM alert_events e
    LEFT JOIN bills b ON b.id = e.bill_id
    LEFT JOIN sessions s ON s.id = b.session_id
    WHERE e.id = ANY(:ids)
    ORDER BY e.created_at, e.id
"""


async def unwanted_events(db: AsyncSession, events: Iterable[Any]) -> dict[Any, str]:
    """Events that must not be sent after all, by id, each with the ledger reason.

    Checked when a batch is rendered, so what changed after routing still
    counts: a bill an operator hid since (any event type), and a
    watchlist_bill_added row whose member lost the list or whose bill left it.
    """
    events = list(events)
    out: dict[Any, str] = {e.id: REASON_HIDDEN for e in events if getattr(e, "bill_hidden", False)}
    added = [
        e.id for e in events if e.event_type == watchlist_additions.EVENT_TYPE and e.id not in out
    ]
    if added:
        wanted = await watchlist_additions.still_wanted(db, added)
        out.update({event_id: REASON_NOT_WANTED for event_id in added if event_id not in wanted})
    return out


async def plan_filter(rows: list, channel: str) -> tuple[list, list, list]:
    """Split due rows by the recipient's plan for `channel`: (kept, denied, deferred).

    A batch is one recipient but may hold rows from several workspaces, so each
    row is checked against its own (`org:<id>` checks the organization, anything
    else the person). Denied rows are suppressed as plan_not_entitled; deferred
    rows (the lookup did not answer) stay pending for the next drain. Rows for
    an email-only subscriber are not on a plan and are kept, unless the address
    belongs to an account (`account_clerk_user_id`): then that account's plan,
    or a paying organization the person belongs to, decides, so a Free account
    cannot get email by subscribing its own address.
    """
    feature = CHANNEL_FEATURES[channel]
    known: dict[tuple[str | None, str | None], bool | None] = {}
    kept: list = []
    denied: list = []
    deferred: list = []
    for r in rows:
        if r.user_id is None:
            account = getattr(r, "account_clerk_user_id", None)
            if account is None:
                kept.append(r)
                continue
            tenant_key, clerk_user_id = None, account
        else:
            tenant_key = r.tenant_key if (r.tenant_key or "").startswith("org:") else None
            clerk_user_id = r.clerk_user_id
        parties = workspace_parties(tenant_key, clerk_user_id)
        if parties not in known:
            known[parties] = await workspace_feature(tenant_key, clerk_user_id, feature)
        answer = known[parties]
        (kept if answer is True else denied if answer is False else deferred).append(r)
    return kept, denied, deferred


class EmailAdapter:
    """Sends each due email batch as one message through the existing template."""

    channel = "email"

    def __init__(self, only_types: Sequence[str] | None = None) -> None:
        self._attempts = 0
        self.only_types = _only(only_types)

    async def _set(
        self, db: AsyncSession, ids: list, status: str, reason: str | None = None, **extra: Any
    ) -> None:
        if not ids:
            return
        sets = ["status = :status", "last_error = :reason"]
        params: dict[str, Any] = {"ids": ids, "status": status, "reason": reason}
        if status == "sent":
            sets.append("sent_at = now()")
        if extra.get("batch_id") is not None:
            sets.append("provider_message_id = :batch")
            params["batch"] = str(extra["batch_id"])
        if extra.get("attempt"):
            sets.append("attempt_count = attempt_count + 1")
        await db.execute(
            text(f"UPDATE notification_deliveries SET {', '.join(sets)} WHERE id = ANY(:ids)"),
            params,
        )

    async def _quarantine(self, db: AsyncSession, out: DrainResult) -> None:
        result = await db.execute(
            text(
                f"""
                UPDATE notification_deliveries d SET status = 'quarantined'
                WHERE d.channel = 'email' AND d.status IN ('sending', 'failed')
                  AND (
                    d.attempt_count >= {_MAX_ATTEMPTS}
                    OR EXISTS (
                      SELECT 1 FROM alert_email_batches b
                      WHERE b.id::text = d.provider_message_id AND b.sent_at IS NULL
                        AND b.created_at < now() - interval '{_QUARANTINE_AFTER}')
                  )
                """
            )
        )
        out.quarantined += result.rowcount or 0
        if result.rowcount:
            logger.error(
                "notification router: %d email deliveries quarantined; "
                "inspect delivery status, never replay automatically",
                result.rowcount,
            )
        await db.commit()

    async def drain(self, db: AsyncSession, now: datetime | None = None) -> DrainResult:
        now = now or _now()
        out = DrainResult()
        await self._quarantine(db, out)
        keys = list(
            (
                await db.execute(
                    text(
                        "SELECT d.batch_key FROM notification_deliveries d "
                        "WHERE d.channel = 'email' "
                        "AND d.status IN ('pending', 'failed', 'sending') "
                        "AND d.scheduled_for <= :now AND d.batch_key IS NOT NULL"
                        + _ONLY_TYPES_SQL
                        + " GROUP BY d.batch_key ORDER BY min(d.scheduled_for) LIMIT :limit"
                    ),
                    {"now": now, "limit": _DRAIN_LIMIT, "only": self.only_types},
                )
            ).scalars()
        )
        for key in keys:
            try:
                await self._send_batch(db, key, now, out)
            except Exception:
                logger.exception("notification router: email batch %s failed", key)
                await db.rollback()
        return out

    async def _send_batch(
        self, db: AsyncSession, key: str, now: datetime, out: DrainResult
    ) -> None:
        settings = get_settings()
        rows = (
            await db.execute(
                text(
                    """
                    SELECT d.id, d.alert_event_id, d.user_id, d.subscriber_id, d.status,
                           d.provider_message_id, d.tenant_key, u.clerk_user_id,
                           coalesce(u.email, sub.email) AS address,
                           u.email_enabled, sub.confirmed_at,
                           (SELECT a.clerk_user_id FROM users a
                            WHERE d.user_id IS NULL AND sub.email IS NOT NULL
                              AND a.clerk_user_id IS NOT NULL
                              AND lower(a.email) = lower(sub.email)
                            ORDER BY a.clerk_user_id LIMIT 1) AS account_clerk_user_id
                    FROM notification_deliveries d
                    LEFT JOIN users u ON u.id = d.user_id
                    LEFT JOIN email_subscribers sub ON sub.id = d.subscriber_id
                    WHERE d.batch_key = :key AND d.channel = 'email'
                      AND d.status IN ('pending', 'failed', 'sending')
                      AND d.scheduled_for <= :now
                      """
                    + _ONLY_TYPES_SQL
                    + """
                    ORDER BY d.created_at, d.id
                    FOR UPDATE OF d SKIP LOCKED
                    """
                ),
                {"key": key, "now": now, "only": self.only_types},
            )
        ).all()
        if not rows:
            await db.commit()
            return
        if settings.org_mail_kill:
            # ORG_MAIL_KILL stops the policy-routed mail, new and retried alike.
            killed_events = set(
                (
                    await db.execute(
                        text(
                            "SELECT id FROM alert_events WHERE id = ANY(:ids) "
                            "AND event_type = ANY(:types)"
                        ),
                        {
                            "ids": [r.alert_event_id for r in rows],
                            "types": list(POLICY_ROUTED_EVENT_TYPES),
                        },
                    )
                ).scalars()
            )
            killed = [r.id for r in rows if r.alert_event_id in killed_events]
            if killed:
                await self._set(db, killed, "suppressed", REASON_MAIL_KILLED)
                out.suppressed += len(killed)
                out.reasons[REASON_MAIL_KILLED] = out.reasons.get(REASON_MAIL_KILLED, 0) + len(
                    killed
                )
                rows = [r for r in rows if r.alert_event_id not in killed_events]
            if not rows:
                await db.commit()
                return
        # The plan again at send time: a downgrade after routing stops the mail.
        rows, denied, deferred = await plan_filter(rows, "email")
        if denied:
            await self._set(db, [r.id for r in denied], "suppressed", REASON_PLAN)
            out.suppressed += len(denied)
            out.reasons[REASON_PLAN] = out.reasons.get(REASON_PLAN, 0) + len(denied)
        if deferred:
            logger.warning(
                "notification router: plan lookup unavailable, %d email deliveries wait",
                len(deferred),
            )
        if not rows:
            await db.commit()
            return
        ids = [r.id for r in rows]
        address = normalize_email(rows[0].address) if rows[0].address else None

        # Consent is checked again at send time: a suppression or a switched-off
        # account that landed after routing still stops the mail.
        reason = None
        if not address:
            reason = "no_email_address"
        elif await is_suppressed(db, address):
            reason = "email_suppressed"
        elif rows[0].user_id is not None and not rows[0].email_enabled:
            reason = "email_disabled"
        elif rows[0].subscriber_id is not None and rows[0].confirmed_at is None:
            reason = "unconfirmed"
        if reason:
            await self._set(db, ids, "suppressed", reason)
            out.suppressed += len(ids)
            out.reasons[reason] = out.reasons.get(reason, 0) + len(ids)
            await db.commit()
            return

        # A retry of a message already persisted: resend the same batch. Its
        # body cannot be rendered again, so if anything in it must no longer
        # go out (a bill hidden since, a member who lost the list) the whole
        # stored message is dropped rather than sent as it was written.
        retry = [r for r in rows if r.provider_message_id]
        if retry:
            events = (
                await db.execute(
                    text(_EVENT_ROWS_SQL), {"ids": [r.alert_event_id for r in retry]}
                )
            ).all()
            dropped = await unwanted_events(db, events)
            spoiled = {r.provider_message_id for r in retry if r.alert_event_id in dropped}
            if spoiled:
                gone = [r for r in retry if r.provider_message_id in spoiled]
                for r in gone:
                    reason = dropped.get(r.alert_event_id, REASON_STALE)
                    await self._set(db, [r.id], "suppressed", reason)
                    out.reasons[reason] = out.reasons.get(reason, 0) + 1
                out.suppressed += len(gone)
                retry = [r for r in retry if r.provider_message_id not in spoiled]
        if retry:
            await self._resend(db, retry, address, out)
        fresh = [r for r in rows if not r.provider_message_id]
        if fresh:
            immediate = "|burst:" in key or "|quiet:" in key
            await self._send_fresh(db, fresh, address, out, settings, immediate=immediate)
        await db.commit()

    async def _deliver(
        self, db: AsyncSession, batch_id: Any, address: str, subject: str, html: str, body: str
    ) -> bool:
        if self._attempts:
            await asyncio.sleep(_RESEND_MIN_INTERVAL_S)
        self._attempts += 1
        return await _send_alert_email(
            get_settings(),
            address,
            subject,
            html,
            body,
            idempotency_key=f"stategov-alerts/{batch_id}",
        )

    async def _finish(
        self, db: AsyncSession, ids: list, batch_id: Any, ok: bool, out: DrainResult
    ) -> None:
        if ok:
            await db.execute(
                text(
                    "UPDATE alert_email_batches SET sent_at = now() "
                    "WHERE id = :id AND sent_at IS NULL"
                ),
                {"id": batch_id},
            )
            await self._set(db, ids, "sent")
            out.sent += len(ids)
            out.messages += 1
        else:
            await self._set(db, ids, "failed", "send_failed")
            out.failed += len(ids)

    async def _resend(self, db: AsyncSession, rows: list, address: str, out: DrainResult) -> None:
        by_batch: dict[str, list] = {}
        for r in rows:
            by_batch.setdefault(r.provider_message_id, []).append(r.id)
        for batch_id, ids in by_batch.items():
            batch = (
                await db.execute(
                    text("SELECT * FROM alert_email_batches WHERE id::text = :id"), {"id": batch_id}
                )
            ).first()
            if batch is None:
                await self._set(db, ids, "failed", "batch_missing", attempt=True)
                out.failed += len(ids)
                continue
            if batch.sent_at is not None:
                await self._set(db, ids, "sent")
                out.sent += len(ids)
                continue
            await self._set(db, ids, "sending", attempt=True)
            await db.commit()
            ok = await self._deliver(
                db, batch.id, batch.recipient, batch.subject, batch.html_body, batch.text_body
            )
            await self._finish(db, ids, batch.id, ok, out)

    async def _send_fresh(
        self,
        db: AsyncSession,
        rows: list,
        address: str,
        out: DrainResult,
        settings: Any,
        *,
        immediate: bool = False,
    ) -> None:
        event_ids = [r.alert_event_id for r in rows]
        held = set(
            (
                await db.execute(
                    text(
                        "SELECT event_id FROM alert_email_receipts "
                        "WHERE recipient = :r AND event_id = ANY(:ids)"
                    ),
                    {"r": address, "ids": event_ids},
                )
            ).scalars()
        )
        cancelled = set(
            (
                await db.execute(
                    text(
                        "SELECT event_id FROM alert_email_cancellations WHERE event_id = ANY(:ids)"
                    ),
                    {"ids": event_ids},
                )
            ).scalars()
        )
        skip_held = [r.id for r in rows if r.alert_event_id in held]
        skip_cancelled = [
            r.id for r in rows if r.alert_event_id in cancelled and r.alert_event_id not in held
        ]
        for ids, reason in (
            (skip_held, REASON_ALREADY_DISPATCHED),
            (skip_cancelled, REASON_CANCELLED),
        ):
            if ids:
                await self._set(db, ids, "suppressed", reason)
                out.suppressed += len(ids)
                out.reasons[reason] = out.reasons.get(reason, 0) + len(ids)
        live = [
            r for r in rows if r.alert_event_id not in held and r.alert_event_id not in cancelled
        ]
        if not live:
            return
        event_rows = {
            row.id: row
            for row in (
                await db.execute(text(_EVENT_ROWS_SQL), {"ids": [r.alert_event_id for r in live]})
            ).all()
        }
        # A bill hidden since routing, or a watch-list add that no longer
        # stands, is dropped before anything is rendered.
        dropped = await unwanted_events(db, event_rows.values())
        for reason in sorted(set(dropped.values())):
            ids = [r.id for r in live if dropped.get(r.alert_event_id) == reason]
            await self._set(db, ids, "suppressed", reason)
            out.suppressed += len(ids)
            out.reasons[reason] = out.reasons.get(reason, 0) + len(ids)
        live = [r for r in live if r.alert_event_id not in dropped]
        if not live:
            return
        triage = await load_amendment_triage(db, list(event_rows.values()))
        items: list[dict] = []
        kept: list = []
        stale: list = []
        for r in live:
            event_row = event_rows.get(r.alert_event_id)
            item = (
                _normalize_or_skip(event_row, triage.get(r.alert_event_id))
                if event_row is not None
                else None
            )
            if item is None:
                stale.append(r.id)
            else:
                items.append(item)
                kept.append(r)
        if stale:
            await self._set(db, stale, "suppressed", REASON_STALE)
            out.suppressed += len(stale)
            out.reasons[REASON_STALE] = out.reasons.get(REASON_STALE, 0) + len(stale)
        if not kept:
            return
        try:
            rendered = _render_digest(items, address)
        except Exception:
            logger.exception("notification router: digest rendering failed; no message queued")
            await self._set(db, [r.id for r in kept], "failed", "render_failed", attempt=True)
            out.failed += len(kept)
            return
        ids = [r.id for r in kept]
        if rendered is None:
            await self._set(db, ids, "suppressed", REASON_RENDER_EMPTY)
            out.suppressed += len(ids)
            return
        subject, html, body = rendered
        if immediate:
            # A burst on one bill: its subject names the top milestone and the rest.
            bills = [getattr(event_rows[r.alert_event_id], "bill_id", None) for r in kept]
            collapsed = burst_subject(items, bills)
            if collapsed:
                html = html.replace(
                    f"<title>{_esc(subject)}</title>", f"<title>{_esc(collapsed)}</title>", 1
                )
                subject = collapsed
        # Persist the message and its receipts before Resend is contacted, so a
        # retry sends the same body under the same idempotency key.
        batch_id = await db.scalar(
            text(
                "INSERT INTO alert_email_batches (recipient, subject, html_body, text_body) "
                "VALUES (:r, :s, :h, :t) RETURNING id"
            ),
            {"r": address, "s": subject, "h": html, "t": body},
        )
        for r in kept:
            await db.execute(
                text(
                    "INSERT INTO alert_email_receipts (event_id, recipient, batch_id) "
                    "VALUES (:e, :r, :b) ON CONFLICT DO NOTHING"
                ),
                {"e": r.alert_event_id, "r": address, "b": batch_id},
            )
        await self._set(db, ids, "sending", batch_id=batch_id, attempt=True)
        await db.commit()
        ok = await self._deliver(db, batch_id, address, subject, html, body)
        await self._finish(db, ids, batch_id, ok, out)


# ── SMS and push ──────────────────────────────────────────────────────────

SMS_MAX_CHARS = 320
SMS_FOOTER = " Reply STOP to opt out."
PUSH_BODY_MAX = 178
_URL_MAX = 120


def _one_line(value: str) -> str:
    return " ".join((value or "").split())


def _clip(value: str, room: int) -> str:
    value = _one_line(value)
    if room <= 1:
        return ""
    if len(value) <= room:
        return value
    return value[: room - 1].rstrip(" ;:,") + "…"


def _app_url() -> str:
    return get_settings().web_base_url.rstrip("/")


# Which alert names a burst on one bill, highest signal first. A floor
# sequence (amendment filed, vote, status change) reads as its vote.
SIGNAL_RANK: tuple[str, ...] = (
    "vote_recorded",
    "status_changed",
    "important_action",
    "amendment_filed",
    "fiscal_impact_posted",
    "hearing_scheduled",
    "agenda_changed",
    "document_added",
)
_RANK = {event_type: i for i, event_type in enumerate(SIGNAL_RANK)}


@dataclass(frozen=True)
class AlertLine:
    """One line of a batch summary: a headline, its link, and the alerts it stands for."""

    headline: str
    url: str | None = None
    bill: str | None = None  # alerts with the same bill collapse into one line
    event_type: str | None = None
    more: int = 0  # other alerts on the same bill folded into this line

    @property
    def count(self) -> int:
        return 1 + self.more


def _signal(line: AlertLine) -> int:
    return _RANK.get(line.event_type or "", len(SIGNAL_RANK))


def _more_text(more: int) -> str:
    if more <= 0:
        return ""
    return f" + {more} more update" + ("s" if more > 1 else "")


def collapse_lines(lines: Iterable[AlertLine]) -> list[AlertLine]:
    """Fold every alert about one bill into the line of its highest-signal alert.

    Alerts about no bill stay one line each. Lines keep the order the bill (or
    alert) first appeared in; between equally ranked alerts the earlier wins.
    """
    groups: dict[Any, list[AlertLine]] = {}
    for i, line in enumerate(lines):
        groups.setdefault(line.bill if line.bill else ("solo", i), []).append(line)
    out: list[AlertLine] = []
    for group in groups.values():
        top = min(group, key=_signal)
        more = sum(line.count for line in group) - 1
        url = top.url or next((line.url for line in group if line.url), None)
        out.append(AlertLine(top.headline, url, top.bill, top.event_type, more))
    return out


def _as_line(value: AlertLine | Sequence[Any]) -> AlertLine:
    if isinstance(value, AlertLine):
        return value
    return AlertLine(str(value[0]), value[1] if len(value) > 1 else None)


def _summary(lines: list[AlertLine], room: int) -> str:
    """The lines as one run of text within `room` characters.

    A single line keeps its "+ N more updates" whole and clips the headline;
    several lines run together, each with its own count, clipped at the end.
    """
    if len(lines) == 1:
        suffix = _more_text(lines[0].more)
        return _clip(lines[0].headline, room - len(suffix)) + suffix
    return _clip("; ".join(_one_line(x.headline) + _more_text(x.more) for x in lines), room)


def render_sms(
    lines: Sequence[AlertLine | tuple[str, str | None]], fallback_url: str | None = None
) -> str:
    """One text for a batch: what happened, one link, the STOP line. At most 320 characters.

    `lines` are AlertLines, or (headline, app link) pairs, per event, oldest
    first. Alerts on the same bill collapse into the line of the
    highest-signal one ("HB1001: House vote passed 88-5 + 3 more updates").
    One line reads as its own headline; several read as a count of alerts and
    the headlines run together, clipped, with the link to the bill when they
    all name one (else the app).
    """
    fallback = fallback_url or _app_url()
    items = collapse_lines(_as_line(x) for x in lines)
    if not items:
        return _clip(f"StateGov: new alerts. {fallback}{SMS_FOOTER}", SMS_MAX_CHARS)
    urls = {x.url for x in items if x.url}
    if len(items) == 1:
        prefix = "StateGov: "
        link = items[0].url or fallback
    else:
        prefix = f"StateGov: {sum(x.count for x in items)} updates. "
        link = next(iter(urls)) if len(urls) == 1 else fallback
    if len(link) > _URL_MAX:
        link = fallback
    room = SMS_MAX_CHARS - len(prefix) - len(" ") - len(link) - len(SMS_FOOTER)
    return f"{prefix}{_summary(items, room)} {link}{SMS_FOOTER}"


def render_push(lines: Sequence[AlertLine | tuple[str, str | None]]) -> tuple[str, str, str]:
    """(title, body, url) for one push notification covering a batch."""
    items = collapse_lines(_as_line(x) for x in lines)
    urls = {x.url for x in items if x.url}
    title = "StateGov" if len(items) <= 1 else f"StateGov: {sum(x.count for x in items)} updates"
    body = _summary(items, PUSH_BODY_MAX) if items else ""
    url = next(iter(urls)) if len(urls) == 1 else _app_url()
    return title, body, url


def burst_subject(items: list[dict], bills: list[Any]) -> str | None:
    """The subject of an immediate email whose alerts are all about one bill.

    None unless there are several alerts and they share a bill: then the
    highest-signal alert names it, "+ N more updates" counts the rest.
    """
    if len(items) < 2 or len(bills) != len(items) or None in bills or len(set(bills)) != 1:
        return None
    lines = [
        AlertLine(
            str(item.get("short_headline") or item.get("headline") or ""),
            bill=str(bill),
            event_type=item.get("event_type"),
        )
        for item, bill in zip(items, bills, strict=True)
    ]
    (top,) = collapse_lines(lines)
    if not top.headline:
        return None
    suffix = _more_text(top.more)
    return _clip(top.headline, 160 - len(suffix)) + suffix


async def _batch_lines(
    db: AsyncSession, rows: list, out: DrainResult, set_status: Any
) -> tuple[list[AlertLine], list]:
    """One AlertLine per live event of a batch, and the delivery rows they came from.

    Cancelled events and facts that no longer hold are suppressed here, the
    same way the email adapter drops them.
    """
    event_ids = [r.alert_event_id for r in rows]
    cancelled = set(
        (
            await db.execute(
                text("SELECT event_id FROM alert_email_cancellations WHERE event_id = ANY(:ids)"),
                {"ids": event_ids},
            )
        ).scalars()
    )
    gone = [r.id for r in rows if r.alert_event_id in cancelled]
    if gone:
        await set_status(db, gone, "suppressed", REASON_CANCELLED)
        out.suppressed += len(gone)
        out.reasons[REASON_CANCELLED] = out.reasons.get(REASON_CANCELLED, 0) + len(gone)
    live = [r for r in rows if r.alert_event_id not in cancelled]
    if not live:
        return [], []
    events = {
        row.id: row
        for row in (
            await db.execute(text(_EVENT_ROWS_SQL), {"ids": [r.alert_event_id for r in live]})
        ).all()
    }
    dropped = await unwanted_events(db, events.values())
    for reason in sorted(set(dropped.values())):
        ids = [r.id for r in live if dropped.get(r.alert_event_id) == reason]
        await set_status(db, ids, "suppressed", reason)
        out.suppressed += len(ids)
        out.reasons[reason] = out.reasons.get(reason, 0) + len(ids)
    live = [r for r in live if r.alert_event_id not in dropped]
    triage = await load_amendment_triage(db, list(events.values()))
    lines: list[AlertLine] = []
    kept: list = []
    stale: list = []
    for r in live:
        event = events.get(r.alert_event_id)
        item = _normalize_or_skip(event, triage.get(r.alert_event_id)) if event is not None else None
        headline = _one_line(str((item or {}).get("headline") or ""))
        if item is None or not headline:
            stale.append(r.id)
            continue
        link = _bill_app_url(event) if getattr(event, "bill_number", None) else ""
        bill = getattr(event, "bill_id", None)
        lines.append(
            AlertLine(
                headline,
                link or None,
                str(bill) if bill is not None else None,
                getattr(event, "event_type", None),
            )
        )
        kept.append(r)
    if stale:
        await set_status(db, stale, "suppressed", REASON_STALE)
        out.suppressed += len(stale)
        out.reasons[REASON_STALE] = out.reasons.get(REASON_STALE, 0) + len(stale)
    return lines, kept


class _LedgerAdapter:
    """Shared drain loop for the SMS and push adapters."""

    channel = ""
    only_types: list[str] | None = None

    async def _set(
        self,
        db: AsyncSession,
        ids: list,
        status: str,
        reason: str | None = None,
        *,
        provider_id: str | None = None,
        attempt: bool = False,
    ) -> None:
        if not ids:
            return
        sets = ["status = :status", "last_error = :reason"]
        params: dict[str, Any] = {"ids": ids, "status": status, "reason": reason}
        if status == "sent":
            sets.append("sent_at = now()")
        if provider_id is not None:
            sets.append("provider_message_id = :pid")
            params["pid"] = provider_id
        if attempt:
            sets.append("attempt_count = attempt_count + 1")
        await db.execute(
            text(f"UPDATE notification_deliveries SET {', '.join(sets)} WHERE id = ANY(:ids)"),
            params,
        )

    async def _suppress(self, db: AsyncSession, ids: list, reason: str, out: DrainResult) -> None:
        await self._set(db, ids, "suppressed", reason)
        out.suppressed += len(ids)
        out.reasons[reason] = out.reasons.get(reason, 0) + len(ids)

    async def _quarantine(self, db: AsyncSession, now: datetime, out: DrainResult) -> None:
        result = await db.execute(
            text(
                f"""
                UPDATE notification_deliveries SET status = 'quarantined'
                WHERE channel = :ch AND (
                    (status = 'failed' AND attempt_count >= {_MAX_ATTEMPTS})
                    OR (status = 'sending'
                        AND scheduled_for < CAST(:now AS timestamptz) - interval '{_STUCK_SENDING}')
                )
                """
            ),
            {"ch": self.channel, "now": now},
        )
        out.quarantined += result.rowcount or 0
        if result.rowcount:
            logger.error(
                "notification router: %d %s deliveries quarantined; inspect, never replay",
                result.rowcount,
                self.channel,
            )
        await db.commit()

    async def _due_rows(self, db: AsyncSession, key: str, now: datetime) -> list:
        return (
            await db.execute(
                text(
                    """
                    SELECT d.id, d.alert_event_id, d.user_id, d.tenant_key, u.clerk_user_id
                    FROM notification_deliveries d
                    LEFT JOIN users u ON u.id = d.user_id
                    WHERE d.batch_key = :key AND d.channel = :ch
                      AND d.status IN ('pending', 'failed')
                      AND d.scheduled_for <= :now
                      """
                    + _ONLY_TYPES_SQL
                    + """
                    ORDER BY d.created_at, d.id
                    FOR UPDATE OF d SKIP LOCKED
                    """
                ),
                {"key": key, "ch": self.channel, "now": now, "only": self.only_types},
            )
        ).all()

    async def drain(self, db: AsyncSession, now: datetime | None = None) -> DrainResult:
        now = now or _now()
        out = DrainResult()
        await self._quarantine(db, now, out)
        keys = list(
            (
                await db.execute(
                    text(
                        "SELECT d.batch_key FROM notification_deliveries d "
                        "WHERE d.channel = :ch AND d.status IN ('pending', 'failed') "
                        "AND d.scheduled_for <= :now AND d.batch_key IS NOT NULL"
                        + _ONLY_TYPES_SQL
                        + " GROUP BY d.batch_key ORDER BY min(d.scheduled_for) LIMIT :limit"
                    ),
                    {
                        "ch": self.channel,
                        "now": now,
                        "limit": _DRAIN_LIMIT,
                        "only": self.only_types,
                    },
                )
            ).scalars()
        )
        for key in keys:
            try:
                rows = await self._due_rows(db, key, now)
                if rows:
                    await self._send_batch(db, rows, now, out)
                await db.commit()
            except Exception:
                logger.exception("notification router: %s batch %s failed", self.channel, key)
                await db.rollback()
        return out

    async def _send_batch(
        self, db: AsyncSession, rows: list, now: datetime, out: DrainResult
    ) -> None:  # pragma: no cover - abstract
        raise NotImplementedError


class SmsAdapter(_LedgerAdapter):
    """Texts each due batch as one message, under TCPA consent and the daily cap."""

    channel = "sms"

    def __init__(self, sender: SmsSender | None = None) -> None:
        self._sender = sender or send_sms

    async def _send_batch(
        self, db: AsyncSession, rows: list, now: datetime, out: DrainResult
    ) -> None:
        # The plan again at send time: a downgrade after routing stops the text.
        rows, denied, deferred = await plan_filter(rows, "sms")
        if denied:
            await self._suppress(db, [r.id for r in denied], REASON_PLAN, out)
        if deferred:
            logger.warning(
                "notification router: plan lookup unavailable, %d SMS deliveries wait",
                len(deferred),
            )
        if not rows:
            return
        ids = [r.id for r in rows]
        user_id = rows[0].user_id
        sms = (
            (
                await db.execute(
                    text(
                        "SELECT phone_e164, verified_at, opted_in_at, opted_out_at "
                        "FROM user_sms_channels WHERE user_id = :uid"
                    ),
                    {"uid": user_id},
                )
            )
            .mappings()
            .first()
            if user_id is not None
            else None
        )
        # Consent again at send time: a STOP that landed after routing wins.
        if sms is not None and sms["opted_out_at"] is not None:
            await self._suppress(db, ids, "sms_opted_out", out)
            return
        if (
            sms is None
            or not sms["phone_e164"]
            or sms["verified_at"] is None
            or sms["opted_in_at"] is None
        ):
            await self._suppress(db, ids, "no_verified_phone", out)
            return
        lines, kept = await _batch_lines(db, rows, out, self._set)
        if not kept:
            return
        kept_ids = [r.id for r in kept]
        if not await claim_sms_slot(db, user_id, now):
            await self._suppress(db, kept_ids, REASON_SMS_CAP, out)
            logger.warning("notification router: daily SMS cap reached for one account")
            return
        body = render_sms(lines)
        await self._set(db, kept_ids, "sending", attempt=True)
        await db.commit()
        result = await self._sender(sms["phone_e164"], body)
        if result.opted_out:
            await record_carrier_opt_out(db, sms["phone_e164"])
            await self._suppress(db, kept_ids, "sms_opted_out", out)
        elif result.ok:
            provider_id = result.provider_id or ("dry_run" if result.dry_run else None)
            await self._set(db, kept_ids, "sent", provider_id=provider_id)
            out.sent += len(kept_ids)
            out.messages += 1
        else:
            await self._set(db, kept_ids, "failed", result.error or "send_failed")
            out.failed += len(kept_ids)


class PushAdapter(_LedgerAdapter):
    """Sends each due batch to every active device; drops devices the provider says are gone."""

    channel = "push"

    def __init__(self, transport: PushTransport | None = None) -> None:
        self._transport = transport or ExpoPushTransport()

    async def _send_batch(
        self, db: AsyncSession, rows: list, now: datetime, out: DrainResult
    ) -> None:
        ids = [r.id for r in rows]
        user_id = rows[0].user_id
        devices = (
            (
                await db.execute(
                    text(
                        "SELECT id, platform, token FROM notification_devices "
                        "WHERE user_id = :uid AND active ORDER BY created_at, id"
                    ),
                    {"uid": user_id},
                )
            ).all()
            if user_id is not None
            else []
        )
        if not devices:
            await self._suppress(db, ids, "no_push_device", out)
            return
        lines, kept = await _batch_lines(db, rows, out, self._set)
        if not kept:
            return
        kept_ids = [r.id for r in kept]
        title, body, url = render_push(lines)
        messages = [
            PushMessage(
                device_id=d.id, platform=d.platform, token=d.token, title=title, body=body, url=url
            )
            for d in devices
        ]
        await self._set(db, kept_ids, "sending", attempt=True)
        await db.commit()
        results = await self._transport(messages)
        invalid = [m.device_id for m, r in zip(messages, results, strict=False) if r.invalid_token]
        if invalid:
            await db.execute(
                text(
                    "UPDATE notification_devices SET active = FALSE, invalidated_at = :now, "
                    "updated_at = :now WHERE id = ANY(:ids) AND active"
                ),
                {"ids": invalid, "now": now},
            )
            out.devices_invalidated += len(invalid)
        delivered = [r for r in results if r.ok]
        if delivered:
            await self._set(db, kept_ids, "sent", provider_id=delivered[0].provider_id)
            out.sent += len(kept_ids)
            out.messages += 1
        elif len(invalid) == len(messages):
            await self._suppress(db, kept_ids, "no_push_device", out)
        else:
            error = next((r.error for r in results if r.error), None) or "send_failed"
            await self._set(db, kept_ids, "failed", error)
            out.failed += len(kept_ids)


# ── Entry point ───────────────────────────────────────────────────────────


@dataclass
class RouterPass:
    routed: RouteResult
    in_app: int
    email: DrainResult
    sms: DrainResult = field(default_factory=DrainResult)
    push: DrainResult = field(default_factory=DrainResult)


async def run_notification_router(
    db: AsyncSession, now: datetime | None = None, *, force: bool = False
) -> RouterPass | None:
    """One router pass plus one drain per adapter. A no-op unless the flag is on."""
    settings = get_settings()
    if not (force or settings.alert_router_enabled):
        return None
    return await _router_pass(db, now, only_types=None)


async def run_policy_alert_router(db: AsyncSession, now: datetime | None = None) -> RouterPass:
    """The slice of the router that is always on: route the policy-routed
    types (a bill added to a watch list, every new bill filed) and drain what
    is due. Independent of ALERT_ROUTER_ENABLED, because nothing else delivers
    them. Rows of any other type are neither routed nor drained here."""
    return await _router_pass(db, now, only_types=POLICY_ROUTED_EVENT_TYPES)


async def _router_pass(
    db: AsyncSession, now: datetime | None, *, only_types: Sequence[str] | None
) -> RouterPass:
    settings = get_settings()
    routed = await route_pending_events(db, now, only_types=only_types)
    # The drains are narrowed the same way as the routing: a pass for some
    # types never sends a row of another type that happens to be due.
    in_app = await InAppAdapter(only_types).drain(db, now)
    if not settings.resend_api_key or not settings.email_link_secret:
        logger.error("notification router: email disabled; Resend key or link signing key missing")
        email = DrainResult()
    else:
        email = await EmailAdapter(only_types).drain(db, now)
    sms, push = DrainResult(), DrainResult()
    if twilio_configured():
        texts = SmsAdapter()
        texts.only_types = _only(only_types)
        sms = await texts.drain(db, now)
    if settings.alert_push_enabled:
        pushes = PushAdapter()
        pushes.only_types = _only(only_types)
        push = await pushes.drain(db, now)
    return RouterPass(routed, in_app, email, sms, push)


__all__ = [
    "EXTERNAL_EVENT_TYPES",
    "HOT_BILL_IMMEDIATE_TYPES",
    "ROUTED_CHANNELS",
    "SIGNAL_RANK",
    "AlertLine",
    "EmailAdapter",
    "InAppAdapter",
    "PushAdapter",
    "SmsAdapter",
    "batch_key_for",
    "burst_subject",
    "collapse_lines",
    "delivery_key",
    "hot_bill_key",
    "render_push",
    "render_sms",
    "route_pending_events",
    "run_notification_router",
    "run_policy_alert_router",
    "unwanted_events",
]
