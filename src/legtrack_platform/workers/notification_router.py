"""Unified notification router (docs/specs/unified-alert-control.md, Wave A).

Two steps, both behind `ALERT_ROUTER_ENABLED` (off by default):

1. `route_pending_events` reads `alert_events` inside the dispatch floor that
   have not been routed yet and that are this router's to deliver (see "Which
   events" below), works out who should hear about each one, resolves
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

Which events (wave 108, workers/alert_router_cutover.py): every event has one
sender. The policy-routed types below are always this router's. Any other type
is this router's only when it was created inside a router window
(`alert_router_windows`, opened by the first poll with ALERT_ROUTER_ENABLED on
and closed by the first poll with it off) and the legacy notifier has not
touched the row; the legacy passes select only what is outside every window
and not in this ledger. So turning the flag on routes nothing that already
existed, and the two senders never mail the same event.

Underneath that, both still write the same receipts table, keyed (event,
recipient), and each skips a pair the other already holds. The provider
idempotency key is the batch id in the legacy format, so if the legacy pass
ever re-sent one of this router's unsent batches, Resend would drop the copy.

Who is told, for the types the legacy notifier used to mail: an account an
event belongs to; every active member of an organization (`org_member_roles`,
excluding outside reviewers, walled-off `org_restricted_users`, and lists a
scoped member in `org_member_list_scope` was not granted in
`watch_list_viewer_grants`, falling back to `notify_clerk_user_ids` only when
the organization has no synced roster rows), on their policy there; for
non-organization tenants, `notify_clerk_user_ids`; and the addresses on
`notify_emails` that are no account's (and not walled off), by email on the
tenant's own cadence. A member who muted the bill (one tap,
`org_bill_alert_mutes`) keeps only the in-app row. ALERT_EMAIL_ONLY_TO is
honored at send time.

An event that is a person's own (`tenant_key IS NULL`, or their `user:`
tenant) has no workspace to take a policy from. For someone in no
organization it is their personal policy. For an organization member it is
`alert_policy.resolve_personal_scoped_policy`: the settings they saved most
recently (personal or in an organization they belong to), capped by every lock
their organizations set, held by every one of those workspaces' quiet hours.

Quiet hours are enforced twice: when a delivery is scheduled, and again when
its batch falls due (`_quiet_hold`), because a batch is sent by the first poll
after it is due and quiet hours can be switched on in between.

   - `SmsAdapter` (Wave 3) texts each due batch as one message of at most 320
     characters with a link into the app. Consent is checked again at send
     time (verified number, opted in, no STOP), and a slot under every text
     limit (sms_limits.py) is claimed before Twilio is called; a batch over a
     limit is suppressed, never queued. A batch is marked `sending` before the call and
     is never retried from that state (Twilio has no idempotency key), so a
     crash can lose a text but never send one twice. A send Twilio never
     answered is quarantined for the same reason. A text more than
     SMS_MAX_LATE past due is suppressed, so nothing held while texting was off
     goes out in a flood when it comes on.
   - `PushAdapter` (Wave 3) sends each due batch to every active device in
     `notification_devices`. A provider receipt that says a token is gone
     deactivates that device (`active = FALSE`, `invalidated_at`), and the
     account's push readiness drops back to `no_push_device` once none is left.

Both new adapters run only when their provider is set up: SMS with Twilio
configured and SMS_SEND_TO naming someone, push with ALERT_PUSH_ENABLED. Until
then their rows stay pending. SMS_SEND_TO is honored at send time.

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
     (off unless they turn it on), a bill alert gets an `sms` row only when the bill is one of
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
import unicodedata
import uuid
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_policy import (
    BLOCK_PLAN_REQUIRED,
    CATEGORY_KEYS,
    CHANNEL_FEATURES,
    DIGEST,
    IMMEDIATE,
    NEW_BILLS_TENANT_KEY,
    OFF,
    POLICY_ROUTED_EVENT_TYPES,
    SYSTEM_DEFAULT_SCHEDULE,
    WATCHLIST_COALESCE,
    ConsentState,
    EffectiveAlertPolicy,
    WorkspaceVoice,
    category_for,
    quiet_release_all,
    resolve_alert_policy,
    resolve_personal_scoped_policy,
    schedule_body,
    scheduled_for,
)
from ..alert_transports import (
    ExpoPushTransport,
    PushMessage,
    PushTransport,
    SmsSender,
    send_sms,
    sms_allowed,
    sms_live,
)
from ..api.alert_channels import record_carrier_opt_out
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
from ..sms_limits import claim_sms_slot, tell_owner
from ..sms_org_hold import person_held, workspace_held
from . import watchlist_additions
from .alert_router_cutover import ROUTER_OWNED_SQL, UNROUTED_SQL, open_window
from .list_alerts import ListAlertGate
from .live_bill_pings import NOT_WALLED_SQL, ORG_ACTIVE_MEMBER_SQL
from .notifier import (
    _LEGACY_PASS_EVENT_TYPES,
    _RESEND_MIN_INTERVAL_S,
    HOT_BILL_IMMEDIATE_TYPES,
    LIVE_ONLY_EVENT_TYPES,
    SUBSCRIBABLE_EVENT_TYPES,
    _alert_email_allowed,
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

# The cutover guard (wave 108). Inside a router window the legacy notifier
# selects nothing, so every type it can mail must be one this router can mail:
# categorized (or it is marked `uncategorized` and dropped) and external (or it
# never leaves the app). Checked at import, so a type added to the legacy
# lists without a category fails the deploy instead of silently losing mail.
_UNCOVERED_LEGACY_TYPES = sorted(
    t
    for t in _LEGACY_PASS_EVENT_TYPES
    if category_for(t) is None or t not in EXTERNAL_EVENT_TYPES
)
if _UNCOVERED_LEGACY_TYPES:
    raise RuntimeError(
        "the notification router cannot deliver these legacy notifier event types: "
        f"{_UNCOVERED_LEGACY_TYPES}"
    )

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
REASON_SMS_LATE = "sms_too_late"
# An organization this person belongs to, or the row's own, is still held from
# texts (sms_org_hold.py).
REASON_SMS_ORG_HOLD = "sms_org_hold"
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
# ALERT_EMAIL_ONLY_TO is set and does not list the address (the legacy
# notifier retires such a row unsent; this is the same gate).
REASON_NOT_ALLOWLISTED = "not_allowlisted"

# The recipient key of an address on a tenant's notify list that is no
# account's (`tenant_watch_settings.notify_emails`): `addr:<address>`.
_LITERAL_PREFIX = "addr:"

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
    # Other schedules whose quiet hours also hold this recipient's external
    # deliveries (alert_policy.resolve_personal_scoped_policy).
    also_quiet: tuple[dict, ...] = ()
    clerk_user_id: str | None = None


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
    # Deliveries put back because they fell due inside quiet hours.
    held: int = 0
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
        self._saved: dict[tuple[uuid.UUID, str | None], datetime | None] = {}
        self._orgs: dict[uuid.UUID, tuple[str, ...]] = {}
        self._scoped: dict[uuid.UUID, tuple[EffectiveAlertPolicy, tuple[dict, ...]]] = {}
        self._mutes: dict[tuple[str, str], tuple[frozenset[str], frozenset[str]]] = {}
        self._org_members: dict[str, tuple[bool, tuple[tuple[str, str | None], ...]]] = {}
        self._org_walled: dict[str, tuple[frozenset[str], frozenset[str]]] = {}
        self._org_scoped: dict[str, dict[str, frozenset[str]]] = {}
        self.new_bill_audience: list[_Recipient] | None = None

    async def sms_allows_bill(
        self, db: AsyncSession, user_id: uuid.UUID, tenant_key: str | None, bill_key: str | None
    ) -> bool:
        """The Hot Bills SMS gate for one bill alert.

        True when the account texts every bill (hot_bills_only FALSE) or the bill
        is pinned in this workspace. An account with no SMS row reads as the
        default, every bill.
        """
        if user_id not in self._hot_only:
            value = await db.scalar(
                text("SELECT hot_bills_only FROM user_sms_channels WHERE user_id = :uid"),
                {"uid": user_id},
            )
            self._hot_only[user_id] = bool(value)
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
            # Only rows the member saved themselves count as the member's most-recent save
            # for personal-scoped (tenant_key IS NULL) resolution; an org admin edit still
            # caps via org/admin locks without taking over personal alert settings.
            member_saved = row is not None and (
                row.get("updated_by") is None or row.get("updated_by") == account.id
            )
            self._saved[key] = row["updated_at"] if member_saved else None
        return self._policies[key]

    async def memberships(self, db: AsyncSession, account: _Account) -> tuple[str, ...]:
        """The organizations (`org:<id>`) this account actively belongs to, sorted.

        A member row that is not an outside reviewer's, in an organization that
        has not walled the person off. Nothing else gives an organization a say
        over someone's personal alerts: not a policy row left behind in an
        organization they have since left, not a notify list that names them.
        """
        if account.id not in self._orgs:
            found: tuple[str, ...] = ()
            if account.clerk_user_id:
                rows = await db.execute(
                    text(
                        """
                        SELECT 'org:' || r.org_id
                          FROM org_member_roles r
                         WHERE r.user_id = :clerk AND r.role <> 'outside_reviewer'
                           AND NOT EXISTS (
                               SELECT 1 FROM org_restricted_users ru
                                WHERE ru.clerk_org_id = r.org_id
                                  AND (ru.clerk_user_id = r.user_id
                                       OR lower(ru.email) = lower(CAST(:email AS text))))
                         ORDER BY 1
                        """
                    ),
                    {"clerk": account.clerk_user_id, "email": account.email},
                )
                found = tuple(rows.scalars())
            self._orgs[account.id] = found
        return self._orgs[account.id]

    async def _voice(
        self, db: AsyncSession, account: _Account, tenant_key: str | None
    ) -> WorkspaceVoice:
        policy = await self.policy(db, account, tenant_key)
        return WorkspaceVoice(tenant_key, policy, self._saved[(account.id, tenant_key)])

    async def personal_scoped(
        self, db: AsyncSession, account: _Account
    ) -> tuple[EffectiveAlertPolicy, tuple[dict, ...]]:
        """The policy for an event that is this person's own (no tenant, or their
        `user:` tenant), and the other schedules whose quiet hours hold it.

        Outside any organization that is the personal policy. For a member it
        is `alert_policy.resolve_personal_scoped_policy` over the personal
        workspace and every organization they actively belong to.
        """
        if account.id not in self._scoped:
            personal = await self._voice(db, account, None)
            orgs = [
                await self._voice(db, account, tenant_key)
                for tenant_key in await self.memberships(db, account)
            ]
            self._scoped[account.id] = resolve_personal_scoped_policy(personal, orgs)
        return self._scoped[account.id]

    async def literal_policy(
        self, db: AsyncSession, tenant_key: str, notify_cadence: str | None, address: str
    ) -> EffectiveAlertPolicy:
        """The policy of an address on a tenant's notify list that is no account's.

        Email only, on the tenant's own cadence (`notify_cadence`), as the
        legacy notifier sends it. In an organization the organization's locks
        cap it and the organization's digest schedule (with its quiet hours)
        times it, when it has set one.
        """
        org = await load_org_policy(db, tenant_key)
        cadence, schedule = _subscriber_policy(notify_cadence or IMMEDIATE)
        org_has_schedule = schedule_body((org or {}).get("digest_schedule")) is not None
        consent = ConsentState(
            email_present=True,
            email_suppressed=await is_suppressed(db, address),
            email_enabled=True,
        )
        consent = await with_plan(consent, None, tenant_key, unknown_allows=True)
        doc = {
            "rules": {
                cat: {"email": {"cadence": cadence, "set_by": "user"}} for cat in CATEGORY_KEYS
            },
            "digest_schedule": None if org_has_schedule else schedule,
            "digest_schedule_locked_by_admin": False,
        }
        return resolve_alert_policy(org, doc, consent)

    async def org_members(
        self, db: AsyncSession, org_id: str
    ) -> tuple[bool, tuple[tuple[str, str | None], ...]]:
        """(has_roster, active_members) from `org_member_roles` for `org_id`.

        `has_roster` is True when `org_member_roles` has at least one row for
        `org_id` (even if every row is an `outside_reviewer`). Active members
        exclude `outside_reviewer` and are returned as `(clerk_user_id, email)`
        pairs in sorted user_id order. When `has_roster` is False (e.g. a
        synthetic org with no synced roster yet), the caller falls back to
        `tenant_watch_settings.notify_clerk_user_ids`.
        """
        if org_id not in self._org_members:
            rows = (
                await db.execute(
                    text(
                        "SELECT user_id, role, email FROM org_member_roles "
                        "WHERE org_id = :org ORDER BY user_id"
                    ),
                    {"org": org_id},
                )
            ).all()
            active = tuple(
                (r.user_id, r.email if isinstance(r.email, str) else None)
                for r in rows
                if isinstance(r.user_id, str) and r.user_id and r.role != "outside_reviewer"
            )
            self._org_members[org_id] = (bool(rows), active)
        return self._org_members[org_id]

    async def org_walled(
        self, db: AsyncSession, org_id: str
    ) -> tuple[frozenset[str], frozenset[str]]:
        """(clerk_user_ids, normalized_emails) walled off from `org_id`
        (`org_restricted_users`). A row naming only a clerk_user_id also walls
        off every known email for that account (`users.email`,
        `org_member_roles.email`) so literal `notify_emails` cannot bypass the
        wall."""
        if org_id not in self._org_walled:
            rows = (
                await db.execute(
                    text(
                        """
                        SELECT r.clerk_user_id, r.email, u.email, omr.email
                          FROM org_restricted_users r
                          LEFT JOIN users u ON u.clerk_user_id = r.clerk_user_id
                          LEFT JOIN org_member_roles omr
                            ON omr.org_id = r.clerk_org_id AND omr.user_id = r.clerk_user_id
                         WHERE r.clerk_org_id = :org
                        """
                    ),
                    {"org": org_id},
                )
            ).all()
            ids = frozenset(r[0] for r in rows if isinstance(r[0], str) and r[0])
            emails = frozenset(
                normalize_email(e)
                for r in rows
                for e in (r[1], r[2], r[3])
                if isinstance(e, str) and e.strip()
            )
            self._org_walled[org_id] = (ids, emails)
        return self._org_walled[org_id]

    async def org_scoped_lists(
        self, db: AsyncSession, org_id: str
    ) -> dict[str, frozenset[str]]:
        """Scoped members in `org_id` (`org_member_list_scope.scoped = true`)
        mapped to their granted list ids (`watch_list_viewer_grants`).

        Applied regardless of stored `org_member_roles.role` (fail closed),
        matching `workers/live_bill_pings.py` and `workers/watchlist_additions.py`.
        """
        if org_id not in self._org_scoped:
            rows = (
                await db.execute(
                    text(
                        """
                        SELECT s.user_id,
                               coalesce(
                                   array_agg(g.list_id) FILTER (WHERE g.list_id IS NOT NULL),
                                   '{}'
                               ) AS lists
                          FROM org_member_list_scope s
                          LEFT JOIN watch_list_viewer_grants g
                            ON g.org_id = s.org_id AND g.user_id = s.user_id
                         WHERE s.org_id = :org AND s.scoped
                         GROUP BY s.user_id
                        """
                    ),
                    {"org": org_id},
                )
            ).all()
            self._org_scoped[org_id] = {
                r.user_id: frozenset(r.lists or ())
                for r in rows
                if isinstance(r.user_id, str) and r.user_id
            }
        return self._org_scoped[org_id]

    async def muted(
        self, db: AsyncSession, workspace: str, bill_key: str
    ) -> tuple[frozenset[str], frozenset[str]]:
        """Who muted this bill in this workspace (`org_bill_alert_mutes`):
        (Clerk user ids, their lowercased addresses)."""
        key = (workspace, bill_key.upper())
        if key not in self._mutes:
            rows = (
                await db.execute(
                    text(
                        "SELECT m.user_id, lower(u.email) AS email FROM org_bill_alert_mutes m "
                        "LEFT JOIN users u ON u.clerk_user_id = m.user_id "
                        "WHERE m.tenant_key = :tk AND upper(m.bill_key) = :k"
                    ),
                    {"tk": key[0], "k": key[1]},
                )
            ).all()
            self._mutes[key] = (
                frozenset(r.user_id for r in rows if r.user_id),
                frozenset(r.email.strip() for r in rows if r.email),
            )
        return self._mutes[key]

    async def quiet_schedules(
        self, db: AsyncSession, user_id: uuid.UUID | None, tenant_key: str | None
    ) -> tuple[dict, ...]:
        """The schedules whose quiet hours hold a delivery to this recipient in
        this workspace. Read again when a batch falls due (the adapters), so
        quiet hours switched on after routing still hold it."""
        org_key = tenant_key if (tenant_key or "").startswith("org:") else None
        if user_id is None:
            org = await load_org_policy(db, org_key)
            body = schedule_body((org or {}).get("digest_schedule"))
            return (body,) if body is not None else ()
        account = await self.account(db, user_id=user_id)
        if account is None:
            return ()
        if org_key is not None:
            return ((await self.policy(db, account, org_key)).digest_schedule,)
        policy, also_quiet = await self.personal_scoped(db, account)
        return (policy.digest_schedule, *also_quiet)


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
        # The person's own event (a bill they track, a committee they follow):
        # no tenant, so no single workspace's policy is the obvious one.
        account = await cache.account(db, user_id=event.user_id)
        if account:
            out.append(await _personal_recipient(db, cache, account))
        return await _apply_mutes(db, event, cache, out)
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
    if not tenant_key:
        return out
    # A tenant's event: an organization's (`org:`), one person's (`user:`), or
    # an integration's own tenant id.
    if not await gate.allows(db, event):
        return out
    settings_row = (
        await db.execute(
            text(
                "SELECT notify_emails, notify_clerk_user_ids, notify_event_types, "
                "notify_cadence, superseded_at FROM tenant_watch_settings "
                "WHERE tenant_key = :tk"
            ),
            {"tk": tenant_key},
        )
    ).first()
    if settings_row is not None and settings_row.superseded_at is not None:
        return out
    in_org = tenant_key.startswith("org:")
    external_ok = (
        _type_allowed(settings_row.notify_event_types, event.event_type)
        if settings_row is not None
        else in_org
    )
    taken: set[str] = set()
    walled_ids: frozenset[str] = frozenset()
    walled_emails: frozenset[str] = frozenset()
    if tenant_key.startswith("user:"):
        account = await cache.account(db, clerk_id=tenant_key[5:])
        if account:
            out.append(await _personal_recipient(db, cache, account))
            taken.add(normalize_email(account.email or ""))
    elif in_org:
        org_id = tenant_key[4:]
        walled_ids, walled_emails = await cache.org_walled(db, org_id)
        scoped_lists = await cache.org_scoped_lists(db, org_id)
        has_roster, roster_members = await cache.org_members(db, org_id)
        if has_roster:
            members: list[tuple[str, str | None]] = list(roster_members)
        elif settings_row is not None:
            members = [
                (c, None)
                for c in sorted(
                    {
                        c
                        for c in (settings_row.notify_clerk_user_ids or [])
                        if isinstance(c, str) and c
                    }
                )
            ]
        else:
            members = []
        watchlist_id = getattr(event, "watchlist_id", None)
        for clerk_id, roster_email in members:
            if clerk_id in walled_ids:
                continue
            scoped_blocked = clerk_id in scoped_lists and (
                watchlist_id is None or watchlist_id not in scoped_lists[clerk_id]
            )
            account = await cache.account(db, clerk_id=clerk_id)
            if scoped_blocked:
                for raw in (account.email if account else None, roster_email):
                    norm = normalize_email(raw or "")
                    if norm:
                        taken.add(norm)
                continue
            if account is None:
                continue
            email_norm = normalize_email(account.email or "")
            if email_norm:
                taken.add(email_norm)
            if email_norm and email_norm in walled_emails:
                continue
            # The member's policy in THIS organization, and no other's.
            member = _Recipient(
                f"user:{account.id}",
                account.id,
                None,
                await cache.policy(db, account, tenant_key),
                ROUTED_CHANNELS,
                tenant_key,
                clerk_user_id=account.clerk_user_id,
            )
            if not external_ok:
                member.channels = ("in_app",)
            out.append(member)
    elif settings_row is not None:
        clerk_ids = sorted(
            {c for c in (settings_row.notify_clerk_user_ids or []) if isinstance(c, str) and c}
        )
        for clerk_id in clerk_ids:
            account = await cache.account(db, clerk_id=clerk_id)
            if account is None:
                continue
            taken.add(normalize_email(account.email or ""))
            member = await _personal_recipient(db, cache, account)
            if not external_ok:
                member.channels = ("in_app",)
            out.append(member)
    # Addresses on the notify list that are no account's. The legacy notifier
    # mails them on the tenant's cadence; so does this, by email only.
    if settings_row is not None and external_ok:
        for raw_address in settings_row.notify_emails or []:
            if not isinstance(raw_address, str) or not raw_address.strip():
                continue
            address = normalize_email(raw_address)
            # `|` separates the parts of a batch key, where the address is kept.
            if address in taken or address in walled_emails or "|" in address:
                continue
            taken.add(address)
            out.append(
                _Recipient(
                    f"{_LITERAL_PREFIX}{address}",
                    None,
                    None,
                    await cache.literal_policy(
                        db, tenant_key, settings_row.notify_cadence, address
                    ),
                    ("email",),
                    tenant_key if in_org else None,
                )
            )
    return await _apply_mutes(db, event, cache, out)


async def _personal_recipient(
    db: AsyncSession, cache: _PolicyCache, account: _Account
) -> _Recipient:
    """One account, for an event that is the person's own."""
    policy, also_quiet = await cache.personal_scoped(db, account)
    return _Recipient(
        f"user:{account.id}",
        account.id,
        None,
        policy,
        also_quiet=also_quiet,
        clerk_user_id=account.clerk_user_id,
    )


async def _apply_mutes(
    db: AsyncSession, event: Any, cache: _PolicyCache, recipients: list[_Recipient]
) -> list[_Recipient]:
    """Drop what a one-tap bill mute silences (`org_bill_alert_mutes`).

    A mute is one person's, in one workspace: the event's tenant for a tenant
    event, their own (`user:<clerk id>`) for an event that is theirs. Someone
    who muted the bill there hears nothing of it outside the app, exactly as
    the legacy notifier treats them; the in-app row stays. An address on the
    notify list that is a muting member's is dropped as well.
    """
    bill_key = getattr(event, "bill_key", None)
    if not bill_key or not recipients:
        return recipients
    out: list[_Recipient] = []
    for recipient in recipients:
        if recipient.key.startswith(_LITERAL_PREFIX):
            _ids, emails = await cache.muted(db, event.tenant_key, bill_key)
            if recipient.key[len(_LITERAL_PREFIX) :] in emails:
                continue
        elif recipient.clerk_user_id:
            workspace = event.tenant_key or f"user:{recipient.clerk_user_id}"
            ids, _emails = await cache.muted(db, workspace, bill_key)
            if recipient.clerk_user_id in ids:
                recipient.channels = tuple(ch for ch in recipient.channels if ch == "in_app")
        out.append(recipient)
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
    db: AsyncSession, recipient: str, channel: str, now: datetime, *, prefix: str = "burst:"
) -> tuple[datetime, str] | None:
    """The burst window still open for this recipient, channel, and burst kind."""
    row = (
        await db.execute(
            text(
                "SELECT batch_key, scheduled_for FROM notification_deliveries "
                "WHERE starts_with(batch_key, :prefix) AND channel = :ch AND status = 'pending' "
                "AND scheduled_for > :now ORDER BY scheduled_for DESC LIMIT 1"
            ),
            {
                "prefix": batch_key_for(recipient, channel, prefix),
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
    """Write ledger rows for every unrouted event this router owns. Commits.

    An event is routed only inside the dispatch floor, and only when it is this
    router's to deliver (workers/alert_router_cutover.py): a policy-routed
    type always, any other type only when it was created inside a router
    window and the legacy notifier has not touched it. With no window ever
    opened, nothing but the policy-routed types is routed, whatever the caller
    asks for.

    `only_types` narrows the pass further to those event types; None does not
    narrow it.
    """
    now = now or _now()
    result = RouteResult()
    locked = await db.scalar(text(f"SELECT pg_try_advisory_xact_lock({_ROUTE_LOCK})"))
    if not locked:
        return result
    events = (
        await db.execute(
            text(
                f"""
                SELECT e.id, e.user_id, e.tenant_key, e.event_type, e.bill_id, e.payload,
                       e.subscription_item_id, e.created_at, b.disposition,
                       s.code || ':' || b.bill_id AS bill_key,
                       (e.bill_id IS NOT NULL AND bill_is_hidden(e.bill_id)) AS bill_hidden,
                       CASE
                           WHEN ws.id IS NOT NULL THEN coalesce(ws.watchlist_id, 'default')
                           ELSE NULL
                       END AS watchlist_id
                FROM alert_events e
                LEFT JOIN bills b ON b.id = e.bill_id
                LEFT JOIN sessions s ON s.id = b.session_id
                LEFT JOIN tenant_watch_subscriptions ws ON ws.id = e.subscription_item_id
                WHERE {UNROUTED_SQL}
                  -- The cutover boundary: a policy-routed type is always this
                  -- router's; any other type only inside a router window, and
                  -- never once the legacy notifier has touched the row.
                  AND (e.event_type = ANY(CAST(:policy_types AS text[])) OR {ROUTER_OWNED_SQL})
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
                "policy_types": list(POLICY_ROUTED_EVENT_TYPES),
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
                wl_email_burst = (
                    event.event_type == watchlist_additions.EVENT_TYPE
                    and channel == "email"
                    and cadence == IMMEDIATE
                )
                burst_prefix = "wl_burst:" if wl_email_burst else "burst:"
                holds = (recipient.policy.digest_schedule, *recipient.also_quiet)
                joined: tuple[datetime, str] | None = None
                if (
                    cadence == IMMEDIATE
                    and channel != "in_app"
                    and quiet_release_all(holds, now) is None
                ):
                    found = await _open_burst(
                        db, recipient.key, channel, now, prefix=burst_prefix
                    )
                    if found and quiet_release_all(holds, found[0]) is None:
                        joined = found
                if joined is not None:
                    when, batch = joined
                else:
                    when, tag = scheduled_for(
                        cadence,
                        channel,
                        recipient.policy.digest_schedule,
                        now,
                        also_quiet=recipient.also_quiet,
                        coalesce=WATCHLIST_COALESCE if wl_email_burst else None,
                    )
                    if tag == "burst":
                        batch = batch_key_for(
                            recipient.key, channel, f"{burst_prefix}{when.isoformat()}"
                        )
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
    cannot get email by subscribing its own address. A row for an address on a
    tenant's notify list (`literal`) checks the workspace that owns the list.
    """
    feature = CHANNEL_FEATURES[channel]
    known: dict[tuple[str | None, str | None], bool | None] = {}
    kept: list = []
    denied: list = []
    deferred: list = []
    for r in rows:
        if r.user_id is None and getattr(r, "literal", False):
            # An address on a tenant's notify list: the plan of the workspace
            # that owns the list, as the legacy notifier checks it. A tenant
            # key naming no organization or person has no plan behind it.
            parties = workspace_parties(r.tenant_key, None)
            if parties not in known:
                known[parties] = await workspace_feature(r.tenant_key, None, feature)
            answer = known[parties]
            (kept if answer is True else denied if answer is False else deferred).append(r)
            continue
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


def _literal_address(batch_key: str) -> str | None:
    """The address a batch for a notify-list address is going to, from its key
    (`addr:<address>|email|<tag>`), or None for any other batch."""
    if not batch_key.startswith(_LITERAL_PREFIX):
        return None
    return batch_key[len(_LITERAL_PREFIX) :].split("|", 1)[0] or None


async def _quiet_hold(
    db: AsyncSession, cache: _PolicyCache, rows: list, key: str, now: datetime
) -> datetime | None:
    """Put a due batch back when `now` is inside the recipient's quiet hours.

    Routing already schedules around quiet hours, but a batch is sent by the
    first poll after it falls due, which can be minutes later, and quiet hours
    can be switched on after routing. So they are read again here, for every
    workspace the batch's rows came from, and a batch that would leave inside
    them is rescheduled to when they end. A held burst is re-keyed as a
    quiet-hours batch so it leaves as one message with anything else held for
    the same moment. Returns the new due time, or None when nothing holds it.
    """
    schedules: list[dict] = []
    seen: set[tuple[Any, Any]] = set()
    for r in rows:
        pair = (r.user_id, r.tenant_key)
        if pair in seen:
            continue
        seen.add(pair)
        schedules.extend(await cache.quiet_schedules(db, r.user_id, r.tenant_key))
    release = quiet_release_all(schedules, now)
    if release is None:
        return None
    new_key = key
    recipient, _, rest = key.partition("|")
    channel, _, tag = rest.partition("|")
    if tag.startswith(("burst:", "wl_burst:")):
        new_key = batch_key_for(recipient, channel, f"quiet:{release.isoformat()}")
    await db.execute(
        text(
            "UPDATE notification_deliveries SET scheduled_for = :release, batch_key = :key "
            "WHERE id = ANY(:ids)"
        ),
        {"release": release, "key": new_key, "ids": [r.id for r in rows]},
    )
    return release


class EmailAdapter:
    """Sends each due email batch as one message through the existing template."""

    channel = "email"

    def __init__(self, only_types: Sequence[str] | None = None) -> None:
        self._attempts = 0
        self.only_types = _only(only_types)
        self._cache = _PolicyCache()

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
        self._cache = _PolicyCache()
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
                           (d.user_id IS NULL AND d.subscriber_id IS NULL) AS literal,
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
        address = (
            normalize_email(rows[0].address) if rows[0].address else _literal_address(key)
        )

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
        elif not _alert_email_allowed(settings, address):
            # ALERT_EMAIL_ONLY_TO, the same allowlist the legacy notifier honors.
            reason = REASON_NOT_ALLOWLISTED
        if reason:
            await self._set(db, ids, "suppressed", reason)
            out.suppressed += len(ids)
            out.reasons[reason] = out.reasons.get(reason, 0) + len(ids)
            await db.commit()
            return

        # Quiet hours, read again now that the batch is due: nothing leaves
        # inside them, whenever it was scheduled.
        if await _quiet_hold(db, self._cache, rows, key, now) is not None:
            out.held += len(rows)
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
            immediate = "|burst:" in key or "|wl_burst:" in key or "|quiet:" in key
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
# A text this far past due is news no longer worth a buzz; the app still has it.
SMS_MAX_LATE = timedelta(hours=2)
PUSH_BODY_MAX = 178
_URL_MAX = 120


def _one_line(value: str) -> str:
    return " ".join((value or "").split())


# Characters every phone gets in the plain GSM-7 alphabet. One character outside
# it (a curly quote, a dash, an ellipsis) turns the whole text into UCS-2, which
# cuts a segment from 153 characters to 67 and more than doubles what we pay.
_GSM7 = frozenset(
    "@£$¥èéùìòÇ\nØø\rÅåΔ_ΦΓΛΩΠΨΣΘΞÆæßÉ !\"#¤%&'()*+,-./0123456789:;<=>?¡"
    "ABCDEFGHIJKLMNOPQRSTUVWXYZÄÖÑÜ§¿abcdefghijklmnopqrstuvwxyzäöñüà^{}\\[~]|€"
)
_GSM7_SWAPS = str.maketrans(
    {
        "\u2018": "'", "\u2019": "'", "\u201c": '"', "\u201d": '"', "\u2013": "-", "\u2014": "-",
        "\u2026": "...", "\u2022": "-", "\u00b7": "-", "\u2192": "to", "\u00a0": " ",
    }
)  # fmt: skip


def _gsm7(value: str) -> str:
    out: list[str] = []
    for ch in value.translate(_GSM7_SWAPS):
        if ch in _GSM7:
            out.append(ch)
        else:
            plain = unicodedata.normalize("NFKD", ch).encode("ascii", "ignore").decode()
            out.append(plain)
    return "".join(out)


def sms_segments(body: str) -> int:
    """How many segments the carriers bill for this text."""
    if set(body) <= _GSM7:
        size, one, part = len(body) + sum(ch in "^{}\\[~]|€" for ch in body), 160, 153
    else:
        size, one, part = len(body.encode("utf-16-le")) // 2, 70, 67
    return 1 if size <= one else -(-size // part)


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
    first. The text keeps to GSM-7. Alerts on the same bill collapse into the line of the
    highest-signal one ("HB1001: House vote passed 88-5 + 3 more updates").
    One line reads as its own headline; several read as a count of alerts and
    the headlines run together, clipped, with the link to the bill when they
    all name one (else the app).
    """
    fallback = fallback_url or _app_url()
    items = [
        replace(x, headline=_gsm7(x.headline))
        for x in collapse_lines(_as_line(x) for x in lines)
    ]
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
    # Two characters spare: a clipped summary's "…" goes out as "...".
    room = SMS_MAX_CHARS - len(prefix) - len(" ") - len(link) - len(SMS_FOOTER) - 2
    return f"{prefix}{_gsm7(_summary(items, room))} {link}{SMS_FOOTER}"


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
    _cache: _PolicyCache | None = None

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
                    SELECT d.id, d.alert_event_id, d.user_id, d.tenant_key, d.scheduled_for,
                           u.clerk_user_id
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
        self._cache = _PolicyCache()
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
                rows = await self._fresh(db, await self._due_rows(db, key, now), now, out)
                if rows and await _quiet_hold(db, self._cache, rows, key, now) is not None:
                    # Due inside quiet hours: put back until they end.
                    out.held += len(rows)
                elif rows:
                    await self._send_batch(db, rows, now, out)
                await db.commit()
            except Exception:
                logger.exception("notification router: %s batch %s failed", self.channel, key)
                await db.rollback()
        return out

    async def _fresh(self, db: AsyncSession, rows: list, now: datetime, out: DrainResult) -> list:
        """The rows still worth sending. Runs before quiet hours can give a row a new due time."""
        return rows

    async def _send_batch(
        self, db: AsyncSession, rows: list, now: datetime, out: DrainResult
    ) -> None:  # pragma: no cover - abstract
        raise NotImplementedError


class SmsAdapter(_LedgerAdapter):
    """Texts each due batch as one message, under TCPA consent and the text limits."""

    channel = "sms"

    def __init__(self, sender: SmsSender | None = None) -> None:
        self._sender = sender or send_sms

    async def _fresh(self, db: AsyncSession, rows: list, now: datetime, out: DrainResult) -> list:
        late = [r.id for r in rows if r.scheduled_for < now - SMS_MAX_LATE]
        if late:
            await self._suppress(db, late, REASON_SMS_LATE, out)
        return [r for r in rows if r.scheduled_for >= now - SMS_MAX_LATE]

    async def _send_batch(
        self, db: AsyncSession, rows: list, now: datetime, out: DrainResult
    ) -> None:
        # A batch is one person's but may mix workspaces: each row answers for its
        # own, then the person for every organization they belong to.
        held = await person_held(db, rows[0].clerk_user_id)
        stop = [r.id for r in rows if held or workspace_held(r.tenant_key)]
        if stop:
            await self._suppress(db, stop, REASON_SMS_ORG_HOLD, out)
            rows = [r for r in rows if r.id not in stop]
        if held is None and rows:
            logger.warning(
                "notification router: memberships unavailable, %d SMS deliveries wait", len(rows)
            )
            return
        if not rows:
            return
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
        if not sms_allowed(sms["phone_e164"]):
            await self._suppress(db, ids, REASON_NOT_ALLOWLISTED, out)
            return
        lines, kept = await _batch_lines(db, rows, out, self._set)
        if not kept:
            return
        kept_ids = [r.id for r in kept]
        body = render_sms(lines)
        refused = await claim_sms_slot(
            db, user_id, now, alert=True, segments=sms_segments(body)
        )
        if refused:
            await self._suppress(db, kept_ids, refused, out)
            logger.warning("notification router: a text was not sent (%s)", refused)
            return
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
        elif result.uncertain:
            await self._set(db, kept_ids, "quarantined", result.error or "send_uncertain")
            out.quarantined += len(kept_ids)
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


async def run_router_if_owned(db: AsyncSession, now: datetime | None = None) -> RouterPass | None:
    """One full router pass when a router window is open, else nothing.

    For a service that emits alert events but does not own the
    ALERT_ROUTER_ENABLED switch (the vote ingester). It reads the window the
    ArkLeg ingester opened, so its events are delivered right away by whichever
    sender owns them: this pass inside a window, its legacy notifier call
    outside one. Routing is serialized across services by the route lock and
    the adapters lock row by row, so two services running it never send twice.
    """
    if await open_window(db) is None:
        await db.rollback()
        return None
    return await _router_pass(db, now, only_types=None)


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
    if sms_live():
        texts = SmsAdapter()
        texts.only_types = _only(only_types)
        sms = await texts.drain(db, now)
        try:
            await tell_owner(db, now or _now())
        except Exception:
            logger.exception("notification router: SMS usage notice failed")
            await db.rollback()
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
    "run_router_if_owned",
    "sms_segments",
    "unwanted_events",
]
