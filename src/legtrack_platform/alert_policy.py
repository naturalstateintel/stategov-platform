"""Unified alert policy: one pure resolver for every channel and every caller.

docs/specs/unified-alert-control.md. Nothing in this module touches the
database or the network; the API (api/alert_policy.py) and the delivery
router (workers/notification_router.py) load rows, call into here, and act on
the answer. Keeping it pure is what lets the precedence and consent rules be
tested exhaustively without fixtures.

Domain
------
- 9 categories: the first six plain-English rows of
  `api/email_prefs.ALERT_ROWS`, `team`, and two added in wave 106Q,
  `watchlist_additions` (a teammate put a bill on an organization watch list)
  and `new_bills` (every bill filed, opt-in only: off in every preset and in
  the system default). Every `alert_events.event_type` the codebase can emit
  belongs to exactly one category (`EVENT_TYPE_CATEGORY`, guarded by a test).
- 4 channels: `in_app`, `email`, `sms`, `push`. `in_app` allows only
  `off | immediate`; the rest also allow `digest`.
- One digest schedule per policy (not per cell).

Precedence per (category, channel) cell, and for the digest schedule as a unit
-----------------------------------------------------------------------------
1. org cell locked            -> org cadence,    source `org_locked`,   locked
2. member cell admin-locked   -> member cadence, source `admin_locked`, locked
3. member cell set            -> member cadence, source `admin_set` | `user_override`
4. org cell set               -> org cadence,    source `org_default`
5. otherwise                  -> system default (Daily Brief), `system_default`

Consent and legal gates sit on top and are never overridable: a resolved cell
keeps its cadence and lock, but reports `deliverable: false` and a
`blocked_reason` when the channel cannot lawfully or physically deliver.

Stored shapes
-------------
org_alert_policies.rules       {cat: {ch: {"cadence": str, "locked": bool}}}
org_alert_policies.digest_schedule   schedule object + "locked": bool ({} = unset)
user_alert_policies.rules      {cat: {ch: {"cadence": str, "set_by": "user"|"admin",
                                           "locked_by_admin": bool}}}
user_alert_policies.digest_schedule  schedule object + "set_by" (NULL = inherit)
user_alert_policies.digest_schedule_locked_by_admin  bool
"""

from __future__ import annotations

import copy
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

# ── Categories ────────────────────────────────────────────────────────────

CATEGORIES: tuple[tuple[str, str], ...] = (
    ("agendas", "Agendas"),
    ("hearings", "Hearings"),
    ("bill_moves", "Bill movement"),
    ("amendments", "Amendments"),
    ("documents", "Documents"),
    ("topics", "Watchlist topics"),
    ("team", "Team & reviews"),
    ("watchlist_additions", "New bills on your watch lists"),
    ("new_bills", "Every new bill filed"),
)
CATEGORY_KEYS: tuple[str, ...] = tuple(k for k, _ in CATEGORIES)

# Every event type, by category. The first types of each of the six legacy
# rows are exactly `email_prefs.ALERT_ROWS` (a test asserts it); the rest are
# the other values `alert_events.event_type` can carry, filed where a person
# would look for them. The bill-action firehose (`action_added`,
# `version_added`, ...) is filed for in-app completeness; the router never
# sends it to an external channel (see notification_router.EXTERNAL_EVENT_TYPES).
CATEGORY_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "agendas": ("agenda_published", "agenda_revised", "agenda_changed", "agenda_posted"),
    "hearings": ("hearing_scheduled",),
    "bill_moves": (
        "status_changed",
        "important_action",
        "vote_recorded",
        "recommended_for_study",
        "action_added",
        "committee_referred",
        "sponsor_changed",
        "refile_detected",
    ),
    "amendments": ("amendment_filed", "agenda_amendment", "amendment_status_changed"),
    "documents": (
        "document_added",
        "document_removed",
        "document_revised",
        "fiscal_impact_posted",
        "version_added",
    ),
    "topics": ("topic_match",),
    "team": ("review_comment", "guest_review_comment", "review_nudge"),
    "watchlist_additions": ("watchlist_bill_added",),
    "new_bills": ("new_bill_filed",),
}

# Categories that are off until someone turns them on: off in every preset and
# in the system default, on every channel. Nothing here may ever be switched on
# by a default, a preset or a legacy "every type" expansion.
OPT_IN_CATEGORIES: tuple[str, ...] = ("new_bills",)
OPT_IN_EVENT_TYPES: tuple[str, ...] = tuple(
    t for cat in OPT_IN_CATEGORIES for t in CATEGORY_EVENT_TYPES[cat]
)

# Event types delivered only through the notification ledger
# (workers/notification_router.py), whatever ALERT_ROUTER_ENABLED says: who
# hears about them is decided by this policy, not by a follow. The legacy
# notifier passes leave them alone.
POLICY_ROUTED_EVENT_TYPES: tuple[str, ...] = ("watchlist_bill_added", "new_bill_filed")

# `alert_events.tenant_key` of a `new_bill_filed` row. The table keys every
# event to a user or a tenant; a filing belongs to neither, so its one row per
# bill carries this fixed key, which no organization or person can hold.
NEW_BILLS_TENANT_KEY = "broadcast:new_bills"

# The legacy rows (`email_prefs.ALERT_ROWS`), category -> event types that
# `users.email_event_cadences` / `email_subscribers.event_cadences` carry.
LEGACY_ROW_EVENT_TYPES: dict[str, tuple[str, ...]] = {
    "agendas": ("agenda_published", "agenda_revised", "agenda_changed"),
    "hearings": ("hearing_scheduled",),
    "documents": ("document_added", "document_removed", "document_revised", "fiscal_impact_posted"),
    "bill_moves": ("status_changed", "important_action", "vote_recorded", "recommended_for_study"),
    "amendments": ("amendment_filed", "agenda_amendment"),
    "topics": ("topic_match",),
    "watchlist_additions": ("watchlist_bill_added",),
    "new_bills": ("new_bill_filed",),
}

# Rows added after the legacy map shipped. A map that predates them holds no
# key for their types, and that means "never chosen" (the system default
# applies), not "off" as it does for the six original rows.
POST_LEGACY_ROWS: tuple[str, ...] = ("watchlist_additions", "new_bills")

EVENT_TYPE_CATEGORY: dict[str, str] = {
    event_type: category
    for category, event_types in CATEGORY_EVENT_TYPES.items()
    for event_type in event_types
}


def category_for(event_type: str) -> str | None:
    return EVENT_TYPE_CATEGORY.get(event_type)


# ── Channels and cadences ─────────────────────────────────────────────────

CHANNELS: tuple[tuple[str, str], ...] = (
    ("in_app", "In-app"),
    ("email", "Email"),
    ("sms", "Text (SMS)"),
    ("push", "Push"),
)
CHANNEL_KEYS: tuple[str, ...] = tuple(k for k, _ in CHANNELS)
EXTERNAL_CHANNELS: tuple[str, ...] = ("email", "sms", "push")

OFF, IMMEDIATE, DIGEST = "off", "immediate", "digest"
CHANNEL_CADENCES: dict[str, tuple[str, ...]] = {
    "in_app": (OFF, IMMEDIATE),
    "email": (OFF, IMMEDIATE, DIGEST),
    "sms": (OFF, IMMEDIATE, DIGEST),
    "push": (OFF, IMMEDIATE, DIGEST),
}

SOURCES = (
    "org_locked",
    "admin_locked",
    "admin_set",
    "user_override",
    "org_default",
    "system_default",
)

BLOCK_EMAIL_SUPPRESSED = "email_suppressed"
BLOCK_NO_VERIFIED_PHONE = "no_verified_phone"
BLOCK_SMS_OPTED_OUT = "sms_opted_out"
BLOCK_NO_PUSH_DEVICE = "no_push_device"
# Account state rather than compliance, but just as binding: an account with no
# address, or with the legacy `users.email_enabled` master switch off, is never
# emailed by the notifier today and must not start being emailed by the router.
BLOCK_NO_EMAIL_ADDRESS = "no_email_address"
BLOCK_EMAIL_DISABLED = "email_disabled"
# The recipient's plan does not include the channel (entitlements alerts_email /
# alerts_sms). In-app alerts are on every plan.
BLOCK_PLAN_REQUIRED = "plan_required"


# ── Digest schedule ───────────────────────────────────────────────────────

FREQUENCIES = ("hourly", "twice_daily", "daily", "weekly")
SCHEDULE_KEYS = ("frequency", "times", "weekday", "timezone", "quiet_hours")
QUIET_KEYS = ("enabled", "start", "end")
_HHMM = re.compile(r"^([01]\d|2[0-3]):([0-5]\d)$")

SYSTEM_DEFAULT_SCHEDULE: dict[str, Any] = {
    "frequency": "daily",
    "times": ["07:30"],
    "weekday": 1,
    "timezone": "America/Chicago",
    "quiet_hours": {"enabled": False, "start": "21:00", "end": "07:00"},
}


class PolicyError(ValueError):
    """A request that names something that does not exist or is not allowed (422)."""

    def __init__(self, path: str, message: str) -> None:
        super().__init__(f"{path}: {message}")
        self.path = path
        self.message = message


# The plan feature each paid channel needs (entitlements.KEYS).
CHANNEL_FEATURES: dict[str, str] = {"email": "alerts_email", "sms": "alerts_sms"}


class PlanError(Exception):
    """A write that turns on a channel the member's plan lacks (403 feature_not_entitled)."""

    def __init__(self, feature: str, paths: list[str]) -> None:
        super().__init__("feature_not_entitled")
        self.feature = feature
        self.paths = sorted(set(paths))


class LockedError(Exception):
    """A write that touches locked cells or a locked schedule (403)."""

    def __init__(self, paths: list[str]) -> None:
        super().__init__("rule_locked_by_org")
        self.paths = sorted(set(paths))


def _check_hhmm(value: Any, path: str) -> str:
    if not isinstance(value, str) or not _HHMM.match(value):
        raise PolicyError(path, "must be a 24-hour HH:MM time")
    return value


def _check_timezone(value: Any, path: str) -> str:
    if not isinstance(value, str) or not value or len(value) > 64:
        raise PolicyError(path, "must be an IANA timezone name")
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError) as exc:
        raise PolicyError(path, "must be an IANA timezone name") from exc
    return value


def validate_schedule(raw: Any, path: str = "digest_schedule") -> dict[str, Any]:
    """A complete, normalized schedule, or PolicyError. Extra keys are refused."""
    if not isinstance(raw, dict):
        raise PolicyError(path, "must be an object")
    unknown = set(raw) - set(SCHEDULE_KEYS)
    if unknown:
        raise PolicyError(f"{path}.{sorted(unknown)[0]}", "unknown field")
    frequency = raw.get("frequency")
    if frequency not in FREQUENCIES:
        raise PolicyError(f"{path}.frequency", f"must be one of {', '.join(FREQUENCIES)}")
    times = raw.get("times")
    if not isinstance(times, list):
        raise PolicyError(f"{path}.times", "must be a list of HH:MM times")
    times = [_check_hhmm(t, f"{path}.times[{i}]") for i, t in enumerate(times)]
    need = {"twice_daily": 2, "daily": 1, "weekly": 1}.get(frequency)
    if need is not None and len(times) != need:
        raise PolicyError(f"{path}.times", f"{frequency} needs exactly {need} time(s)")
    if frequency == "twice_daily" and times[0] == times[1]:
        raise PolicyError(f"{path}.times", "twice_daily needs two different times")
    weekday = raw.get("weekday")
    if isinstance(weekday, bool) or not isinstance(weekday, int) or not 1 <= weekday <= 7:
        raise PolicyError(f"{path}.weekday", "must be 1 (Monday) to 7 (Sunday)")
    timezone = _check_timezone(raw.get("timezone"), f"{path}.timezone")
    quiet = raw.get("quiet_hours")
    if not isinstance(quiet, dict):
        raise PolicyError(f"{path}.quiet_hours", "must be an object")
    unknown = set(quiet) - set(QUIET_KEYS)
    if unknown:
        raise PolicyError(f"{path}.quiet_hours.{sorted(unknown)[0]}", "unknown field")
    if not isinstance(quiet.get("enabled"), bool):
        raise PolicyError(f"{path}.quiet_hours.enabled", "must be true or false")
    start = _check_hhmm(quiet.get("start"), f"{path}.quiet_hours.start")
    end = _check_hhmm(quiet.get("end"), f"{path}.quiet_hours.end")
    if quiet["enabled"] and start == end:
        raise PolicyError(f"{path}.quiet_hours", "start and end must differ")
    return {
        "frequency": frequency,
        "times": sorted(times),
        "weekday": weekday,
        "timezone": timezone,
        "quiet_hours": {"enabled": quiet["enabled"], "start": start, "end": end},
    }


def schedule_body(stored: Any) -> dict[str, Any] | None:
    """The schedule part of a stored schedule document, or None if it holds none."""
    if not isinstance(stored, dict) or "frequency" not in stored:
        return None
    try:
        return validate_schedule({k: stored[k] for k in SCHEDULE_KEYS if k in stored})
    except PolicyError:
        # A stored schedule that no longer validates (hand-edited, or an old
        # shape) reads as unset rather than breaking resolution.
        return None


def merge_schedule(
    base: dict[str, Any], patch: Any, path: str = "digest_schedule"
) -> dict[str, Any]:
    """`patch` (partial, may carry `locked`/`set_by`) laid over a complete `base`, validated."""
    if not isinstance(patch, dict):
        raise PolicyError(path, "must be an object or null")
    body = {k: v for k, v in patch.items() if k not in ("locked", "set_by")}
    if not body:
        return copy.deepcopy(base)
    merged = copy.deepcopy(base)
    for key, value in body.items():
        if key == "quiet_hours" and isinstance(value, dict):
            merged["quiet_hours"] = {**merged.get("quiet_hours", {}), **value}
        else:
            merged[key] = value
    return validate_schedule(merged, path)


# ── Presets ───────────────────────────────────────────────────────────────

PRESET_KEYS = ("session_live", "daily_brief", "quiet")
_LIVE_CATS = ("agendas", "hearings", "bill_moves", "amendments", "team")
_BRIEF_NOW = ("hearings", "team")
_BRIEF_DIGEST = ("agendas", "bill_moves", "amendments", "topics")


def _preset(name: str) -> dict[str, dict[str, str]]:
    """The cells a preset writes. Cells it leaves out are left alone."""
    out: dict[str, dict[str, str]] = {}
    if name == "session_live":
        for cat in _LIVE_CATS:
            out[cat] = {"in_app": IMMEDIATE, "email": IMMEDIATE, "push": IMMEDIATE}
        out["topics"] = {"in_app": IMMEDIATE, "email": DIGEST, "push": OFF}
        out["documents"] = {"in_app": OFF, "email": OFF, "push": OFF}
        out["watchlist_additions"] = {"in_app": IMMEDIATE, "email": IMMEDIATE, "push": OFF}
    elif name == "daily_brief":
        for cat in _BRIEF_NOW:
            out[cat] = {"in_app": IMMEDIATE, "email": IMMEDIATE, "sms": OFF, "push": OFF}
        for cat in (*_BRIEF_DIGEST, "watchlist_additions"):
            out[cat] = {"in_app": IMMEDIATE, "email": DIGEST, "sms": OFF, "push": OFF}
        out["documents"] = {"in_app": OFF, "email": OFF, "sms": OFF, "push": OFF}
    elif name == "quiet":
        for cat in CATEGORY_KEYS:
            out[cat] = {"in_app": IMMEDIATE, "email": OFF, "sms": OFF, "push": OFF}
    else:
        raise PolicyError("preset", f"must be one of {', '.join(PRESET_KEYS)}")
    # Every preset writes the opt-in categories off on every channel, in-app
    # included: choosing a preset is never a way to start hearing about every
    # bill filed.
    for cat in OPT_IN_CATEGORIES:
        out[cat] = dict.fromkeys(CHANNEL_KEYS, OFF)
    return out


PRESETS: dict[str, dict[str, dict[str, str]]] = {name: _preset(name) for name in PRESET_KEYS}

# System baseline: Daily Brief, every cell filled. One exception: a teammate
# adding a bill to a watch list is told right away by email, not held for the
# digest, until a preset or a person says otherwise (a plan without email
# alerts still resolves to off, see resolve_alert_policy).
SYSTEM_DEFAULT_RULES: dict[str, dict[str, str]] = {
    cat: {ch: PRESETS["daily_brief"].get(cat, {}).get(ch, OFF) for ch in CHANNEL_KEYS}
    for cat in CATEGORY_KEYS
}
SYSTEM_DEFAULT_RULES["watchlist_additions"]["email"] = IMMEDIATE


def check_cadence(category: Any, channel: Any, cadence: Any, path: str | None = None) -> None:
    path = path or f"rules.{category}.{channel}"
    if category not in CATEGORY_KEYS:
        raise PolicyError(f"rules.{category}", "unknown category")
    if channel not in CHANNEL_KEYS:
        raise PolicyError(f"rules.{category}.{channel}", "unknown channel")
    if cadence not in CHANNEL_CADENCES[channel]:
        raise PolicyError(
            path, f"must be one of {', '.join(CHANNEL_CADENCES[channel])} on {channel}"
        )


# ── Consent ───────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class ConsentState:
    """What the channels can lawfully and physically deliver to one recipient."""

    email_present: bool = True
    email_suppressed: bool = False
    email_enabled: bool = True
    phone_present: bool = False
    phone_verified: bool = False
    sms_opted_in: bool = False
    sms_opted_out: bool = False
    push_device_count: int = 0
    # The plan gates: False when the recipient's plan lacks alerts_email / alerts_sms.
    email_entitled: bool = True
    sms_entitled: bool = True


def channel_block(channel: str, consent: ConsentState) -> str | None:
    """Why `channel` cannot deliver, or None. Compliance reasons win over the plan,
    and the plan wins over account state."""
    if channel == "email":
        if not consent.email_present:
            return BLOCK_NO_EMAIL_ADDRESS
        if consent.email_suppressed:
            return BLOCK_EMAIL_SUPPRESSED
        if not consent.email_entitled:
            return BLOCK_PLAN_REQUIRED
        if not consent.email_enabled:
            return BLOCK_EMAIL_DISABLED
        return None
    if channel == "sms":
        if consent.sms_opted_out:
            return BLOCK_SMS_OPTED_OUT
        if not consent.sms_entitled:
            return BLOCK_PLAN_REQUIRED
        if not (consent.phone_present and consent.phone_verified and consent.sms_opted_in):
            return BLOCK_NO_VERIFIED_PHONE
        return None
    if channel == "push":
        return None if consent.push_device_count > 0 else BLOCK_NO_PUSH_DEVICE
    return None


# ── Resolution ────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class EffectiveCell:
    cadence: str
    source: str
    locked: bool
    deliverable: bool
    blocked_reason: str | None

    def to_dict(self) -> dict[str, Any]:
        return {
            "cadence": self.cadence,
            "source": self.source,
            "locked": self.locked,
            "deliverable": self.deliverable,
            "blocked_reason": self.blocked_reason,
        }


@dataclass(frozen=True)
class EffectiveAlertPolicy:
    rules: dict[str, dict[str, EffectiveCell]]
    digest_schedule: dict[str, Any]
    digest_schedule_source: str
    digest_schedule_locked: bool
    channel_blocks: dict[str, str | None] = field(default_factory=dict)

    def cell(self, category: str, channel: str) -> EffectiveCell:
        return self.rules[category][channel]

    def cadence_for_event(self, event_type: str, channel: str) -> str:
        category = category_for(event_type)
        return OFF if category is None else self.rules[category][channel].cadence

    def locked_count(self) -> int:
        cells = sum(c.locked for row in self.rules.values() for c in row.values())
        return cells + int(self.digest_schedule_locked)

    def to_dict(self) -> dict[str, Any]:
        return {
            "rules": {
                cat: {ch: self.rules[cat][ch].to_dict() for ch in CHANNEL_KEYS}
                for cat in CATEGORY_KEYS
            },
            "digest_schedule": {
                **copy.deepcopy(self.digest_schedule),
                "source": self.digest_schedule_source,
                "locked": self.digest_schedule_locked,
            },
        }


def _org_cell(org_rules: dict, category: str, channel: str) -> tuple[str | None, bool]:
    cell = (org_rules.get(category) or {}).get(channel)
    if not isinstance(cell, dict):
        return None, False
    cadence = cell.get("cadence")
    if cadence not in CHANNEL_CADENCES[channel]:
        return None, False
    return cadence, bool(cell.get("locked"))


def _member_cell(member_rules: dict, category: str, channel: str) -> tuple[str | None, bool, str]:
    cell = (member_rules.get(category) or {}).get(channel)
    if not isinstance(cell, dict):
        return None, False, "user"
    cadence = cell.get("cadence")
    if cadence not in CHANNEL_CADENCES[channel]:
        return None, False, "user"
    set_by = "admin" if cell.get("set_by") == "admin" else "user"
    return cadence, bool(cell.get("locked_by_admin")), set_by


def _rules_of(doc: Any) -> dict:
    rules = doc.get("rules") if isinstance(doc, dict) else None
    return rules if isinstance(rules, dict) else {}


def resolve_alert_policy(
    org_policy: dict | None,
    member_policy: dict | None,
    consent_state: ConsentState | None,
) -> EffectiveAlertPolicy:
    """The effective policy for one recipient. Pure: same inputs, same answer.

    `org_policy`: {"rules", "digest_schedule"} as stored on org_alert_policies,
    or None outside an organization. `member_policy`: {"rules",
    "digest_schedule", "digest_schedule_locked_by_admin"} as stored on
    user_alert_policies, or None. `consent_state`: the gates; None means no
    channel is gated (used for previews of org defaults).
    """
    org_rules = _rules_of(org_policy)
    member_rules = _rules_of(member_policy)
    consent = consent_state
    blocks = {
        ch: (channel_block(ch, consent) if consent is not None else None) for ch in CHANNEL_KEYS
    }

    rules: dict[str, dict[str, EffectiveCell]] = {}
    for cat in CATEGORY_KEYS:
        row: dict[str, EffectiveCell] = {}
        for ch in CHANNEL_KEYS:
            org_cadence, org_locked = _org_cell(org_rules, cat, ch)
            m_cadence, m_locked, m_set_by = _member_cell(member_rules, cat, ch)
            if org_cadence is not None and org_locked:
                cadence, source, locked = org_cadence, "org_locked", True
            elif m_cadence is not None and m_locked:
                cadence, source, locked = m_cadence, "admin_locked", True
            elif m_cadence is not None:
                cadence = m_cadence
                source = "admin_set" if m_set_by == "admin" else "user_override"
                locked = False
            elif org_cadence is not None:
                cadence, source, locked = org_cadence, "org_default", False
            else:
                cadence, source, locked = SYSTEM_DEFAULT_RULES[cat][ch], "system_default", False
            blocked = blocks[ch]
            if blocked == BLOCK_PLAN_REQUIRED and source == "system_default":
                # A plan without the channel starts with it off. A cadence someone
                # chose stays on record (and comes back with the plan) but is
                # still not deliverable.
                cadence = OFF
            row[ch] = EffectiveCell(
                cadence=cadence,
                source=source,
                locked=locked,
                deliverable=blocked is None and cadence != OFF,
                blocked_reason=blocked,
            )
        rules[cat] = row

    org_sched_doc = (org_policy or {}).get("digest_schedule") if org_policy else None
    org_sched = schedule_body(org_sched_doc)
    org_sched_locked = bool(isinstance(org_sched_doc, dict) and org_sched_doc.get("locked"))
    m_sched_doc = (member_policy or {}).get("digest_schedule") if member_policy else None
    m_sched = schedule_body(m_sched_doc)
    m_sched_locked = bool((member_policy or {}).get("digest_schedule_locked_by_admin"))
    if org_sched is not None and org_sched_locked:
        schedule, s_source, s_locked = org_sched, "org_locked", True
    elif m_sched is not None and m_sched_locked:
        schedule, s_source, s_locked = m_sched, "admin_locked", True
    elif m_sched is not None:
        admin = isinstance(m_sched_doc, dict) and m_sched_doc.get("set_by") == "admin"
        schedule, s_source, s_locked = m_sched, "admin_set" if admin else "user_override", False
    elif org_sched is not None:
        schedule, s_source, s_locked = org_sched, "org_default", False
    else:
        schedule, s_source, s_locked = (
            copy.deepcopy(SYSTEM_DEFAULT_SCHEDULE),
            "system_default",
            False,
        )

    return EffectiveAlertPolicy(
        rules=rules,
        digest_schedule=schedule,
        digest_schedule_source=s_source,
        digest_schedule_locked=s_locked,
        channel_blocks=blocks,
    )


# ── Patches ───────────────────────────────────────────────────────────────

ACTOR_USER = "user"
ACTOR_ADMIN = "admin"


def _iter_rule_patch(rules: Any) -> list[tuple[str, str, Any]]:
    if not isinstance(rules, dict):
        raise PolicyError("rules", "must be an object")
    out = []
    for cat, row in rules.items():
        if cat not in CATEGORY_KEYS:
            raise PolicyError(f"rules.{cat}", "unknown category")
        if not isinstance(row, dict):
            raise PolicyError(f"rules.{cat}", "must be an object")
        for ch, value in row.items():
            if ch not in CHANNEL_KEYS:
                raise PolicyError(f"rules.{cat}.{ch}", "unknown channel")
            out.append((cat, ch, value))
    return out


def _cell_value(
    cat: str, ch: str, value: Any, *, allow_lock: bool
) -> tuple[str | None, bool | None, bool]:
    """(cadence or None, lock flag or None, cleared) from one patched cell value."""
    path = f"rules.{cat}.{ch}"
    if value is None:
        return None, None, True
    if isinstance(value, str):
        check_cadence(cat, ch, value)
        return value, None, False
    if isinstance(value, dict):
        unknown = set(value) - {"cadence", "locked"}
        if unknown:
            raise PolicyError(f"{path}.{sorted(unknown)[0]}", "unknown field")
        if "locked" in value and not allow_lock:
            raise PolicyError(f"{path}.locked", "only an organization admin can lock a rule")
        lock = value.get("locked")
        if lock is not None and not isinstance(lock, bool):
            raise PolicyError(f"{path}.locked", "must be true or false")
        cadence = value.get("cadence")
        if cadence is not None:
            check_cadence(cat, ch, cadence)
        if cadence is None and lock is None:
            raise PolicyError(path, "needs a cadence or a locked flag")
        return cadence, lock, False
    raise PolicyError(path, "must be a cadence, an object, or null")


def is_empty_patch(patch: dict) -> bool:
    return not any(
        k in patch and (k != "reset" or patch[k])
        for k in ("rules", "digest_schedule", "preset", "reset")
    )


def apply_member_patch(
    member_doc: dict | None,
    org_policy: dict | None,
    patch: dict,
    *,
    actor: str,
    unentitled: frozenset[str] | set[str] = frozenset(),
) -> dict:
    """The member document after `patch`, or LockedError / PolicyError / PlanError. Pure.

    `unentitled` names the channels the member's plan lacks (CHANNEL_FEATURES).
    A rule that sets one of them to anything but off is refused with PlanError;
    a preset writes them as off instead, so a preset always applies.

    `actor` is `user` (the member, PATCH /me/alert-policy) or `admin` (an org
    admin, PATCH /org/members/{id}/alert-policy). A member can touch nothing
    locked; an admin can touch member-level admin locks but never org locks.
    Locked paths are collected over the whole patch and refused together, so
    nothing is half-applied.
    """
    if is_empty_patch(patch):
        raise PolicyError("body", "empty patch")
    doc = {
        "rules": copy.deepcopy(_rules_of(member_doc)),
        "digest_schedule": copy.deepcopy((member_doc or {}).get("digest_schedule")),
        "digest_schedule_locked_by_admin": bool(
            (member_doc or {}).get("digest_schedule_locked_by_admin")
        ),
    }
    before = resolve_alert_policy(org_policy, doc, None)
    locked_paths: list[str] = []

    def cell_locked(cat: str, ch: str) -> bool:
        cell = before.cell(cat, ch)
        if actor == ACTOR_ADMIN:
            return cell.source == "org_locked"
        return cell.locked

    def schedule_locked() -> bool:
        if actor == ACTOR_ADMIN:
            return before.digest_schedule_source == "org_locked"
        return before.digest_schedule_locked

    # Validate everything first.
    rule_edits = (
        [
            (cat, ch, *_cell_value(cat, ch, value, allow_lock=actor == ACTOR_ADMIN))
            for cat, ch, value in _iter_rule_patch(patch["rules"])
        ]
        if "rules" in patch
        else []
    )
    preset = patch.get("preset")
    if preset is not None and preset not in PRESETS:
        raise PolicyError("preset", f"must be one of {', '.join(PRESET_KEYS)}")
    reset = patch.get("reset", False)
    if not isinstance(reset, bool):
        raise PolicyError("reset", "must be true or false")
    sched_patch_present = "digest_schedule" in patch
    sched_patch = patch.get("digest_schedule")
    sched_lock: bool | None = None
    if sched_patch_present and sched_patch is not None:
        if not isinstance(sched_patch, dict):
            raise PolicyError("digest_schedule", "must be an object or null")
        if "locked" in sched_patch:
            if actor != ACTOR_ADMIN:
                raise PolicyError("digest_schedule.locked", "only an organization admin can lock")
            if not isinstance(sched_patch["locked"], bool):
                raise PolicyError("digest_schedule.locked", "must be true or false")
            sched_lock = sched_patch["locked"]
        if "set_by" in sched_patch:
            raise PolicyError("digest_schedule.set_by", "unknown field")

    plan_paths: dict[str, list[str]] = {}
    for cat, ch, cadence, _lock, _cleared in rule_edits:
        if ch in unentitled and cadence is not None and cadence != OFF:
            plan_paths.setdefault(CHANNEL_FEATURES.get(ch, ch), []).append(f"rules.{cat}.{ch}")
    if plan_paths:
        feature = sorted(plan_paths)[0]
        raise PlanError(feature, plan_paths[feature])
    for cat, ch, _cadence, _lock, _cleared in rule_edits:
        if cell_locked(cat, ch):
            locked_paths.append(f"rules.{cat}.{ch}")
    if sched_patch_present and schedule_locked():
        locked_paths.append("digest_schedule")
    if locked_paths:
        raise LockedError(locked_paths)

    set_by = ACTOR_ADMIN if actor == ACTOR_ADMIN else ACTOR_USER

    if reset:
        if actor == ACTOR_ADMIN:
            doc["rules"] = {}
            doc["digest_schedule"] = None
            doc["digest_schedule_locked_by_admin"] = False
        else:
            # A member's reset keeps what an admin locked for them.
            kept: dict[str, dict] = {}
            for cat, row in doc["rules"].items():
                for ch, cell in (row or {}).items():
                    if isinstance(cell, dict) and cell.get("locked_by_admin"):
                        kept.setdefault(cat, {})[ch] = cell
            doc["rules"] = kept
            if not doc["digest_schedule_locked_by_admin"]:
                doc["digest_schedule"] = None

    if preset is not None:
        current = resolve_alert_policy(org_policy, doc, None)
        for cat, row in PRESETS[preset].items():
            for ch, cadence in row.items():
                if current.cell(cat, ch).locked:
                    continue
                doc["rules"].setdefault(cat, {})[ch] = {
                    "cadence": OFF if ch in unentitled else cadence,
                    "set_by": set_by,
                    "locked_by_admin": False,
                }

    for cat, ch, cadence, lock, cleared in rule_edits:
        row = doc["rules"].setdefault(cat, {})
        existing = row.get(ch) if isinstance(row.get(ch), dict) else None
        if cleared:
            row.pop(ch, None)
        else:
            if cadence is None:
                # Lock-only edit: lock whatever this member currently gets.
                cadence = (existing or {}).get("cadence") or resolve_alert_policy(
                    org_policy, doc, None
                ).cell(cat, ch).cadence
            locked = (
                bool(lock) if lock is not None else bool((existing or {}).get("locked_by_admin"))
            )
            row[ch] = {"cadence": cadence, "set_by": set_by, "locked_by_admin": locked}
        if not row:
            doc["rules"].pop(cat, None)

    if sched_patch_present:
        if sched_patch is None:
            doc["digest_schedule"] = None
            doc["digest_schedule_locked_by_admin"] = False
        else:
            base = resolve_alert_policy(org_policy, doc, None).digest_schedule
            merged = merge_schedule(base, sched_patch)
            if set(sched_patch) - {"locked"}:
                doc["digest_schedule"] = {**merged, "set_by": set_by}
            elif sched_lock and schedule_body(doc["digest_schedule"]) is None:
                # Lock-only edit with nothing stored: lock what they get now.
                doc["digest_schedule"] = {**merged, "set_by": set_by}
            if sched_lock is not None:
                doc["digest_schedule_locked_by_admin"] = sched_lock

    # Drop empty rows so "no overrides" is always `{}`.
    doc["rules"] = {cat: row for cat, row in doc["rules"].items() if row}
    return doc


def apply_org_patch(org_doc: dict | None, patch: dict) -> dict:
    """The org document after `patch` (org owner/admin only), or PolicyError. Pure."""
    if is_empty_patch(patch):
        raise PolicyError("body", "empty patch")
    doc = {
        "rules": copy.deepcopy(_rules_of(org_doc)),
        "digest_schedule": copy.deepcopy((org_doc or {}).get("digest_schedule") or {}),
    }
    rule_edits = (
        [
            (cat, ch, *_cell_value(cat, ch, value, allow_lock=True))
            for cat, ch, value in _iter_rule_patch(patch["rules"])
        ]
        if "rules" in patch
        else []
    )
    preset = patch.get("preset")
    if preset is not None and preset not in PRESETS:
        raise PolicyError("preset", f"must be one of {', '.join(PRESET_KEYS)}")
    reset = patch.get("reset", False)
    if not isinstance(reset, bool):
        raise PolicyError("reset", "must be true or false")
    sched_present = "digest_schedule" in patch
    sched_patch = patch.get("digest_schedule")
    if sched_present and sched_patch is not None:
        if not isinstance(sched_patch, dict):
            raise PolicyError("digest_schedule", "must be an object or null")
        if "locked" in sched_patch and not isinstance(sched_patch["locked"], bool):
            raise PolicyError("digest_schedule.locked", "must be true or false")
        if "set_by" in sched_patch:
            raise PolicyError("digest_schedule.set_by", "unknown field")

    if reset:
        doc = {"rules": {}, "digest_schedule": {}}
    if preset is not None:
        for cat, row in PRESETS[preset].items():
            for ch, cadence in row.items():
                existing = (doc["rules"].get(cat) or {}).get(ch)
                if isinstance(existing, dict) and existing.get("locked"):
                    continue
                doc["rules"].setdefault(cat, {})[ch] = {"cadence": cadence, "locked": False}
    for cat, ch, cadence, lock, cleared in rule_edits:
        row = doc["rules"].setdefault(cat, {})
        existing = row.get(ch) if isinstance(row.get(ch), dict) else None
        if cleared:
            row.pop(ch, None)
        else:
            if cadence is None:
                cadence = (existing or {}).get("cadence") or SYSTEM_DEFAULT_RULES[cat][ch]
            locked = bool(lock) if lock is not None else bool((existing or {}).get("locked"))
            row[ch] = {"cadence": cadence, "locked": locked}
        if not row:
            doc["rules"].pop(cat, None)
    if sched_present:
        if sched_patch is None:
            doc["digest_schedule"] = {}
        else:
            base = schedule_body(doc["digest_schedule"]) or copy.deepcopy(SYSTEM_DEFAULT_SCHEDULE)
            merged = merge_schedule(base, sched_patch)
            lock = sched_patch.get(
                "locked",
                bool(
                    isinstance(doc["digest_schedule"], dict)
                    and doc["digest_schedule"].get("locked")
                ),
            )
            doc["digest_schedule"] = {**merged, "locked": bool(lock)}
    doc["rules"] = {cat: row for cat, row in doc["rules"].items() if row}
    return doc


def _flatten(value: Any, prefix: str, out: dict[str, Any]) -> None:
    if isinstance(value, dict) and value:
        for key in sorted(value):
            _flatten(value[key], f"{prefix}.{key}" if prefix else str(key), out)
    elif isinstance(value, dict):
        return
    else:
        out[prefix] = value


def diff_paths(before: dict, after: dict) -> list[dict[str, Any]]:
    """Changed leaf paths between two stored documents, each with before/after."""
    a: dict[str, Any] = {}
    b: dict[str, Any] = {}
    _flatten(before, "", a)
    _flatten(after, "", b)
    return [
        {"path": path, "before": a.get(path), "after": b.get(path)}
        for path in sorted(set(a) | set(b))
        if a.get(path) != b.get(path)
    ]


# ── Legacy email preferences (users.email_event_cadences) ─────────────────


def legacy_category_cadence(cadences: dict | None, category: str) -> str:
    """One legacy row's email cadence in the unified vocabulary.

    The FIRST type of the row decides, exactly as `email_prefs._row_cadence`
    does. `daily` and `weekly` both become `digest`; a missing key is `off`
    (for a POST_LEGACY_ROWS row the caller decides what a missing key means,
    see `legacy_email_rules`).
    """
    types = LEGACY_ROW_EVENT_TYPES[category]
    raw = (cadences or {}).get(types[0], OFF)
    if raw == IMMEDIATE:
        return IMMEDIATE
    if raw in ("daily", "weekly"):
        return DIGEST
    return OFF


def legacy_email_rules(cadences: dict | None) -> dict[str, dict[str, dict]]:
    """The legacy rows as member email overrides (set by the user).

    A row added after the legacy map shipped (POST_LEGACY_ROWS) is an override
    only when the map names its type; a map that predates the row leaves it to
    the system default.
    """
    return {
        cat: {
            "email": {
                "cadence": legacy_category_cadence(cadences, cat),
                "set_by": ACTOR_USER,
                "locked_by_admin": False,
            }
        }
        for cat, types in LEGACY_ROW_EVENT_TYPES.items()
        if cat not in POST_LEGACY_ROWS or types[0] in (cadences or {})
    }


def legacy_cadences_with(
    cadences: dict | None, category: str, cadence: str, frequency: str
) -> dict[str, str]:
    """`cadences` with one legacy row rewritten from a unified email cadence."""
    out = dict(cadences or {})
    for event_type in LEGACY_ROW_EVENT_TYPES[category]:
        if cadence == OFF:
            out.pop(event_type, None)
        elif cadence == IMMEDIATE:
            out[event_type] = IMMEDIATE
        else:
            out[event_type] = "weekly" if frequency == "weekly" else "daily"
    return out


# ── Scheduling ────────────────────────────────────────────────────────────

IMMEDIATE_COALESCE = timedelta(seconds=60)
# Watch-list additions (`watchlist_bill_added`) arrive in human triage bursts
# over 15-45 minutes. Holding email on a wider dedicated window collapses a
# session into one email without delaying urgent hearings, votes, or hot bills.
WATCHLIST_COALESCE = timedelta(minutes=45)


def _parse_hhmm(value: str) -> time:
    hours, minutes = value.split(":")
    return time(int(hours), int(minutes))


def _local(day: date, at: time, tz: ZoneInfo) -> datetime:
    return datetime.combine(day, at, tzinfo=tz)


def next_digest_at(schedule: dict[str, Any], now: datetime) -> datetime:
    """The next digest send strictly after `now`, in UTC, on the schedule's local clock."""
    tz = ZoneInfo(schedule["timezone"])
    local_now = now.astimezone(tz)
    frequency = schedule["frequency"]
    if frequency == "hourly":
        # Whole UTC hours line up with local whole hours everywhere this
        # product ships; step in UTC so a DST change cannot repeat or skip one.
        top = now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
        return top + timedelta(hours=1)
    times = [_parse_hhmm(t) for t in schedule["times"]]
    candidates: list[datetime] = []
    for offset in range(0, 9):
        day = local_now.date() + timedelta(days=offset)
        if frequency == "weekly" and day.isoweekday() != schedule["weekday"]:
            continue
        for at in times:
            when = _local(day, at, tz)
            if when > local_now:
                candidates.append(when)
        if candidates:
            break
    return min(candidates).astimezone(UTC)


def digest_slot_at(schedule: dict[str, Any], now: datetime) -> datetime | None:
    """The latest digest slot today at or before `now`, in UTC, or None when none has come yet.

    "Today" is the schedule's local day. Hourly slots are the top of each
    hour; a weekly schedule has a slot only on its weekday. The org-mail
    digest pass (org_mail/evening.py) sends once per slot.
    """
    tz = ZoneInfo(schedule["timezone"])
    local_now = now.astimezone(tz)
    frequency = schedule["frequency"]
    if frequency == "hourly":
        return now.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    if frequency == "weekly" and local_now.isoweekday() != schedule["weekday"]:
        return None
    day = local_now.date()
    slots = [_local(day, _parse_hhmm(t), tz) for t in schedule["times"]]
    past = [s for s in slots if s <= local_now]
    return max(past).astimezone(UTC) if past else None


def quiet_hours_release(schedule: dict[str, Any], now: datetime) -> datetime | None:
    """When the quiet window holding `now` ends (UTC), or None outside quiet hours."""
    quiet = schedule.get("quiet_hours") or {}
    if not quiet.get("enabled"):
        return None
    tz = ZoneInfo(schedule["timezone"])
    local_now = now.astimezone(tz)
    start, end = _parse_hhmm(quiet["start"]), _parse_hhmm(quiet["end"])
    clock = local_now.time().replace(tzinfo=None)
    # A window that crosses midnight (21:00-07:00) is inside when after start OR before end.
    inside = start <= clock < end if start < end else (clock >= start or clock < end)
    if not inside:
        return None
    day = local_now.date()
    release = _local(day, end, tz)
    if release <= local_now:
        release = _local(day + timedelta(days=1), end, tz)
    return release.astimezone(UTC)


def quiet_release_all(schedules: Iterable[dict[str, Any]], when: datetime) -> datetime | None:
    """When every quiet window holding `when` has ended (UTC), or None when none holds it.

    Several schedules can each have a say (a member's own and an
    organization's, see `resolve_personal_scoped_policy`). Leaving one quiet
    window can land inside another, so the release is pushed forward until no
    schedule holds it. Each schedule is read on its own clock (its `timezone`).
    """
    held = [s for s in schedules if (s.get("quiet_hours") or {}).get("enabled")]
    release: datetime | None = None
    at = when
    # Every pass moves `at` forward to the end of a window; a handful of
    # schedules settle in a few passes, and the bound keeps a set of windows
    # that between them cover the whole day from looping.
    for _ in range(4 * len(held) + 1):
        later = [r for r in (quiet_hours_release(s, at) for s in held) if r is not None]
        if not later:
            break
        at = release = max(later)
    return release


def scheduled_for(
    cadence: str,
    channel: str,
    schedule: dict[str, Any],
    now: datetime,
    *,
    also_quiet: Sequence[dict[str, Any]] = (),
    coalesce: timedelta | None = None,
) -> tuple[datetime, str]:
    """(when, window tag) a delivery of `cadence` on `channel` falls due.

    In-app is never held. Nothing external is due inside quiet hours:

    - an immediate delivery waits the burst window (`IMMEDIATE_COALESCE`, or
      `coalesce` when a wider per-type window is passed), and when now or
      the end of that window is inside quiet hours it waits until they end;
    - a digest waits for the next slot, and a slot that falls inside quiet
      hours (an hourly digest overnight, say) waits until they end too.

    Quiet hours are those of `schedule` plus every schedule in `also_quiet`,
    each on its own timezone.
    """
    holds = (schedule, *also_quiet)
    if cadence == DIGEST:
        when = next_digest_at(schedule, now)
        if channel != "in_app":
            when = quiet_release_all(holds, when) or when
        return when, f"digest:{when.isoformat()}"
    if channel == "in_app":
        return now, "now"
    burst = now + (IMMEDIATE_COALESCE if coalesce is None else coalesce)
    release = quiet_release_all(holds, now) or quiet_release_all(holds, burst)
    if release is not None:
        return release, f"quiet:{release.isoformat()}"
    return burst, "burst"


# ── Personal-scoped events for an organization member ─────────────────────

_LOUDNESS = {OFF: 0, DIGEST: 1, IMMEDIATE: 2}


@dataclass(frozen=True)
class WorkspaceVoice:
    """One workspace's say over a member's alerts.

    `tenant_key` is None for the personal workspace, `org:<id>` for an
    organization the member actively belongs to. `policy` is the member's
    effective policy there. `saved_at` is when the member's own policy row in
    that workspace was last saved, None when they have no row there.
    """

    tenant_key: str | None
    policy: EffectiveAlertPolicy
    saved_at: datetime | None = None


def resolve_personal_scoped_policy(
    personal: WorkspaceVoice, orgs: Sequence[WorkspaceVoice]
) -> tuple[EffectiveAlertPolicy, tuple[dict[str, Any], ...]]:
    """The policy for an event that belongs to a person, not to a workspace.

    A bill someone tracks or a committee they follow emits events with no
    tenant (`alert_events.tenant_key IS NULL`). Routing those on the personal
    policy alone ignores what the person set up inside their organization,
    which is where most members keep their alert settings. This says which
    settings apply. Pure: same inputs, same answer.

    Returns (policy, extra quiet schedules). `orgs` must hold only the
    organizations the person actively belongs to; the caller decides that, and
    nothing here reads any other organization.

    Not a member of any organization: the personal policy, unchanged.

    Otherwise, per (category, channel) cell:

    1. The settings the person saved most recently win. Among the workspaces
       where they have a policy row of their own (personal or any of their
       organizations), the one saved last supplies every cell. A tie goes to
       the personal workspace, then to the lowest organization key.
    2. With no row of their own anywhere, nobody has chosen: the cell is the
       quietest of their organizations' effective cells (off, then digest,
       then immediate; a tie goes to the lowest organization key). Email is
       also no louder than the legacy per-type map, when the map speaks for
       the category, so a default never mails more than the account's
       existing email preferences allow.
    3. Locks always apply and only ever quieten. Every cell an organization
       locked (for everyone, or an admin for this member) caps the result: a
       locked cadence quieter than (or equal to) the cell replaces it and the
       cell reports locked. A lock is never dropped because another workspace
       supplied the cell, and never makes a personal alert louder.

    Digest schedule: an organization's locked schedule wins (the lowest key
    when several lock one); otherwise the schedule of the workspace that
    supplied the cells in rule 1; otherwise the lowest-keyed organization's.

    Quiet hours: every workspace's quiet hours hold an external delivery, not
    only the chosen schedule's. The schedules returned second are the others
    with quiet hours on; pass them to `scheduled_for(also_quiet=...)`.

    Consent and plan gates are the personal ones: the event is the person's,
    so their own account decides what can be delivered.
    """
    orgs = sorted(orgs, key=lambda v: v.tenant_key or "")
    if not orgs:
        return personal.policy, ()

    saved = [v for v in (personal, *orgs) if v.saved_at is not None]
    chosen: WorkspaceVoice | None = None
    if saved:
        chosen = min(
            saved,
            key=lambda v: (
                -v.saved_at.timestamp(),  # type: ignore[union-attr]
                v.tenant_key is not None,
                v.tenant_key or "",
            ),
        )

    blocks = personal.policy.channel_blocks
    rules: dict[str, dict[str, EffectiveCell]] = {}
    for cat in CATEGORY_KEYS:
        row: dict[str, EffectiveCell] = {}
        for ch in CHANNEL_KEYS:
            if chosen is not None:
                base = chosen.policy.cell(cat, ch)
                cadence, source, locked = base.cadence, base.source, base.locked
            else:
                cells = [v.policy.cell(cat, ch) for v in orgs]
                mine = personal.policy.cell(cat, ch)
                if ch == "email" and mine.source != "system_default":
                    # The legacy per-type map, read as the personal email row.
                    cells.append(mine)
                base = min(cells, key=lambda c: _LOUDNESS[c.cadence])
                cadence, source, locked = base.cadence, base.source, base.locked
            for voice in orgs:
                cell = voice.policy.cell(cat, ch)
                if cell.locked and _LOUDNESS[cell.cadence] <= _LOUDNESS[cadence]:
                    if cell.cadence != cadence or not locked:
                        source = cell.source
                    cadence, locked = cell.cadence, True
            blocked = blocks.get(ch)
            row[ch] = EffectiveCell(
                cadence=cadence,
                source=source,
                locked=locked,
                deliverable=blocked is None and cadence != OFF,
                blocked_reason=blocked,
            )
        rules[cat] = row

    locking = next((v for v in orgs if v.policy.digest_schedule_locked), None)
    schedule_voice = locking or chosen or orgs[0]
    schedule = schedule_voice.policy.digest_schedule
    also_quiet = tuple(
        v.policy.digest_schedule
        for v in (personal, *orgs)
        if v is not schedule_voice
        and (v.policy.digest_schedule.get("quiet_hours") or {}).get("enabled")
    )
    return (
        EffectiveAlertPolicy(
            rules=rules,
            digest_schedule=copy.deepcopy(schedule),
            digest_schedule_source=schedule_voice.policy.digest_schedule_source,
            digest_schedule_locked=schedule_voice.policy.digest_schedule_locked,
            channel_blocks=dict(blocks),
        ),
        also_quiet,
    )
