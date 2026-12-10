"""Email-only subscribers: the one place that reads and writes the model.

An email-only subscriber is an address that receives alerts with no app
account (FR73). Identity and delivery preferences live in `email_subscribers`;
what they watch lives in `tenant_watch_subscriptions` under a reserved
`tenant_key` of `sub:<id>`.

Everything that touches either half goes through this module, so the two can
never drift: a caller cannot create a subscriber without its key, cannot write
a watch row under someone else's key, and cannot store a cadence value the SQL
CASE branches would read as zero hours.

Why the split, and why it is not a hack
---------------------------------------
`tenant_watch_subscriptions` is the alert engine's targeting spine (D13) and
its `tenant_key` is opaque TEXT, deliberately not a foreign key. Eleven
emitters in `workers/alert_events.py` fan out over it. Reusing it means a
subscriber is targeted by every emitter that exists today and by every emitter
added tomorrow, with no duplicated emission SQL to keep in step. The
alternative, a parallel set of subscriber-only watch tables, would have meant
copying that SQL and maintaining two versions of the no-backfill rules that
took the longest to get right.

The reserved prefix is what keeps the two populations apart. App tenant keys
come from the StateGov app's own ids and are replaced wholesale by
`PUT /api/tenants/{key}/watch-subscriptions`; nothing there ever writes a
`sub:` key, and the database enforces the prefix with a CHECK constraint.

The two existing recipient paths are untouched by construction, not by
convention: both INNER JOIN `tenant_watch_settings`, and a subscriber never
gets a row in that table. Their events are invisible to those passes.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .email_links import normalize_email

# The reserved tenant_key namespace. Enforced by a CHECK constraint on
# email_subscribers.tenant_key, so a key that does not carry it cannot be
# stored, and by `_assert_subscriber_key` on every watch write below.
SUBSCRIBER_TENANT_PREFIX = "sub:"

# `off` is a cadence value, not a separate opt-out flag. Folding the two into
# one field is the point: a per-type allowlist alongside a per-type cadence map
# gives two fields that can disagree about whether a type is on.
CADENCE_OFF = "off"
SUBSCRIBER_CADENCES = (CADENCE_OFF, "immediate", "daily", "weekly")

# Which jurisdiction a subscriber's watch rows are scoped to. Single-state
# today, exactly as the app's own sync is; when a second state ships this
# becomes a column on email_subscribers rather than a constant.
DEFAULT_JURISDICTION = "AR"

# ── Bounds on anything an anonymous caller can send ───────────────────────
# The signup route is public, unauthenticated and writes JSONB. Without caps it
# is a free write-amplification primitive: one small POST becomes an unbounded
# document on our disk and, worse, an unbounded array the topic emitter unrolls
# against every bill on every poll. So every list is bounded, and a payload
# that exceeds a bound is REJECTED rather than truncated. Truncating would
# store something the person did not ask for and show it back to them at
# confirmation as though they had.
#
# The committee cap sits above the whole roster on purpose. The picker offers
# "add all" per chamber and the live snapshot carries 84 committees, so a cap
# at the roster size would reject a legitimate power user in a normal session
# and a bigger one the moment a session seats more.
MAX_WATCH_COMMITTEES = 150
# The picker's own cap is 25 terms at 60 characters. The server's is the same
# count with slack on length: a client-side truncation must never be the thing
# that decides whether a save succeeds.
MAX_WATCH_TERMS = 25
MAX_WATCH_TERM_LENGTH = 120
# Free-text provenance ("stategov.io/alerts"). Truncated rather than rejected,
# because it is our own metadata and not one of the person's choices: throwing
# away someone's committees over a long source string would be absurd.
MAX_SOURCE_LENGTH = 64


def subscriber_tenant_key(subscriber_id: uuid.UUID | str) -> str:
    return f"{SUBSCRIBER_TENANT_PREFIX}{subscriber_id}"


def _assert_subscriber_key(tenant_key: str) -> str:
    """Refuse to write watch rows under anything but a subscriber's own key.

    A bug that passed an app tenant key here would silently rewrite a paying
    tenant's watchlist, which the emitters would then act on. Cheap assertion,
    expensive failure.
    """
    if not tenant_key.startswith(SUBSCRIBER_TENANT_PREFIX):
        raise ValueError(f"not a subscriber tenant key: {tenant_key!r}")
    return tenant_key


# ── Default preferences ───────────────────────────────────────────────────
# The six plain-English rows from the alerts product plan, expanded back into
# the engine's event types. A subscriber who changes nothing still gets a good
# product: one roundup most mornings, plus a heads-up the moment a hearing
# moves or their topics come up.
#
# `document_*` defaults to off because document churn is the highest-volume,
# lowest-signal row and a stranger's first impression should not be it.
#
# This is the DEFAULT, applied at signup. It is not a fallback: once a row
# exists, a missing key reads as `off`, never as this map. Otherwise adding an
# event type later would silently switch it on for every existing subscriber.
DEFAULT_EVENT_CADENCES: dict[str, str] = {
    # An agenda is posted or changes
    "agenda_published": "daily",
    "agenda_revised": "daily",
    "agenda_changed": "daily",
    # A hearing gets scheduled or moves
    "hearing_scheduled": "immediate",
    # Documents show up or change
    "document_added": CADENCE_OFF,
    "document_removed": CADENCE_OFF,
    "document_revised": CADENCE_OFF,
    "fiscal_impact_posted": CADENCE_OFF,
    # A bill actually moves. recommended_for_study rides this row: it is the
    # interim-study equivalent of a status change, and it has no row of its own
    # in the six-row collapse.
    "status_changed": "daily",
    "important_action": "daily",
    "vote_recorded": "daily",
    "recommended_for_study": "daily",
    # An amendment is filed
    "amendment_filed": "daily",
    "agenda_amendment": "daily",
    # Someone brings up a topic you care about
    "topic_match": "immediate",
    # Account-only alerts (alert_policy.POLICY_ROUTED_EVENT_TYPES): an
    # email-only subscriber has no organization watch lists and never opted in
    # to every bill filed, so both start, and stay, off.
    "watchlist_bill_added": CADENCE_OFF,
    "new_bill_filed": CADENCE_OFF,
}


def validate_event_cadences(mapping: dict[str, Any]) -> dict[str, str]:
    """A cadence map that is safe to store, or ValueError.

    Two rules, both load-bearing:

    - every KEY must be a subscribable event type, so a preference can never
      turn on the clerk firehose (`action_added` / `version_added`) that the
      notifier's allowlists exclude on purpose;
    - every VALUE must be one of `SUBSCRIBER_CADENCES`. An unrecognised cadence
      is read by the SQL CASE branches as zero hours, which means "always due"
      and silently converts a weekly subscriber to per-poll mail.

    Keys explicitly set to `off` are DROPPED rather than stored. A missing key
    already reads as off, so keeping it would be two encodings of one state.
    """
    # Imported here rather than at module scope: notifier imports nothing from
    # this module, but api/email_prefs.py imports both, and a top-level import
    # would put this module inside that cycle.
    from .workers.notifier import SUBSCRIBABLE_EVENT_TYPES

    cleaned: dict[str, str] = {}
    for event_type, cadence in mapping.items():
        if event_type not in SUBSCRIBABLE_EVENT_TYPES:
            raise ValueError(f"unknown event type: {event_type!r}")
        if cadence not in SUBSCRIBER_CADENCES:
            raise ValueError(f"unknown cadence: {cadence!r}")
        if cadence == CADENCE_OFF:
            continue
        cleaned[event_type] = cadence
    return cleaned


def clean_watch_terms(terms: list[Any]) -> list[str]:
    """Watch terms that are safe to store, or ValueError.

    Lowercased for the same reason `set_topic_terms` lowercases: every matcher
    compares against a lowercased title, so a capitalised term would simply
    never fire, which is the worst kind of failure: silent, and
    indistinguishable from "nothing came up this week".

    Deduplicated and sorted so the same set of terms stores identically
    whatever order they arrived in, and so re-saving an unchanged list is a
    no-op rather than a rewrite.

    Raises rather than truncating past the caps. See the note on
    `MAX_WATCH_TERMS`.
    """
    cleaned: set[str] = set()
    for raw in terms:
        if not isinstance(raw, str):
            raise ValueError(f"term is not a string: {raw!r}")
        term = raw.strip().lower()
        if not term:
            # Blank lines are how a textarea encodes "nothing here", not an
            # error. The picker sends them, and so does a person who hits
            # return twice.
            continue
        if len(term) > MAX_WATCH_TERM_LENGTH:
            raise ValueError(f"term too long: {len(term)} characters")
        cleaned.add(term)
    if len(cleaned) > MAX_WATCH_TERMS:
        raise ValueError(f"too many terms: {len(cleaned)}")
    return sorted(cleaned)


def clean_committee_ids(raw_ids: list[Any]) -> list[uuid.UUID]:
    """Committee ids that are safe to store, or ValueError.

    Well-formedness only. Whether the committee EXISTS is checked separately,
    and deliberately later: a signup payload is written now and applied when
    the confirmation link is clicked, which may be days later and on the other
    side of a session roll that seated new committee rows.
    """
    parsed: list[uuid.UUID] = []
    seen: set[uuid.UUID] = set()
    for raw in raw_ids:
        if isinstance(raw, uuid.UUID):
            committee_id = raw
        elif isinstance(raw, str):
            try:
                committee_id = uuid.UUID(raw.strip())
            except ValueError:
                raise ValueError(f"not a committee id: {raw!r}") from None
        else:
            raise ValueError(f"not a committee id: {raw!r}")
        if committee_id in seen:
            continue
        seen.add(committee_id)
        parsed.append(committee_id)
    if len(parsed) > MAX_WATCH_COMMITTEES:
        raise ValueError(f"too many committees: {len(parsed)}")
    return parsed


def build_pending_preferences(
    *,
    cadences: dict[str, str] | None,
    committee_ids: list[Any],
    topic_terms: list[Any],
    exclusions: list[Any],
    source: str = "",
) -> dict[str, Any]:
    """A signup payload that is safe to stash, or ValueError.

    Everything an anonymous caller sent, validated and bounded, in the shape
    `apply_pending_preferences` reads back. Validation happens HERE, at the
    door, rather than at confirmation time: a payload that cannot be applied
    must never be stored, because the confirmation click is the one interaction
    in this flow that has to work.

    All or nothing. One bad committee id rejects the whole payload rather than
    landing a partial subscription, matching the preferences page, which has
    always refused to half-apply a save. A partial write here would be
    invisible: the person would see a confirmation page missing something they
    picked, with no way to tell whether we dropped it or they forgot it.

    `cadences=None` means the caller sent no loudness rows at all, which is
    different from sending six `off` rows. The first keeps the signup defaults;
    the second is a deliberate "send me nothing yet" and stores an empty map.
    """
    payload: dict[str, Any] = {
        "committees": [str(c) for c in clean_committee_ids(committee_ids)],
        "topic_terms": clean_watch_terms(topic_terms),
        "exclusions": clean_watch_terms(exclusions),
    }
    if cadences is not None:
        # The same validator the preferences page and the API path use, so a
        # signup and a preferences save cannot disagree about what a valid
        # choice is. Unknown event type or unknown cadence: ValueError, and
        # nothing is stored.
        payload["event_cadences"] = validate_event_cadences(cadences)
    if source:
        payload["source"] = str(source)[:MAX_SOURCE_LENGTH]
    return payload


# ── The legacy scalar projection ──────────────────────────────────────────
# `users` carried a scalar `email_cadence` plus a flat `email_event_types`
# allowlist until migration 0044 gave it the map above. `PATCH /api/me/
# preferences` still speaks that older pair, because the StateGov app and the
# mobile client both send it and neither is versioned with this service. These
# two functions are the ONLY place the old shape is translated, so the API can
# keep its contract while exactly one storage model exists underneath.
#
# `legacy_to_cadences` is the same rule migration 0044's backfill applies, and
# a test pins the two together.

# Loudest first. Used only to break a tie when projecting a mixed map down to
# one scalar: reporting the louder of two equally-common cadences fails toward
# describing the noisier half of someone's inbox, which is the half they would
# notice being wrong.
CADENCE_LOUDNESS = ("immediate", "daily", "weekly")


def legacy_to_cadences(cadence: str, event_types: list[str] | None) -> dict[str, str]:
    """The map that means exactly what a scalar cadence + allowlist meant.

    `event_types is None` is the old "every emailable type", so it expands to
    every subscribable type. An empty list really did mean "none" and stays
    empty. Same rule as migration 0044's backfill.

    A list with status_changed also gets important_action, which was split
    out of "the bill moved" after the scalar pair was retired. A client that
    still sends the pair has never heard of it; migration 20261028b gives
    migrated rows the same.

    "Every type" stops short of the policy-routed types
    (alert_policy.POLICY_ROUTED_EVENT_TYPES): they did not exist when the pair
    was retired, and the old NULL must never switch on every bill filed. A
    list that names one still turns it on; a list that leaves them out is not
    turning them off, so the caller keeps what is stored (api/me.py).
    """
    from .alert_policy import POLICY_ROUTED_EVENT_TYPES
    from .workers.notifier import SUBSCRIBABLE_EVENT_TYPES

    enabled = (
        [t for t in SUBSCRIBABLE_EVENT_TYPES if t not in POLICY_ROUTED_EVENT_TYPES]
        if event_types is None
        else [t for t in event_types if t in SUBSCRIBABLE_EVENT_TYPES]
    )
    if "status_changed" in enabled and "important_action" not in enabled:
        enabled.append("important_action")
    if "document_added" in enabled and "fiscal_impact_posted" not in enabled:
        enabled.append("fiscal_impact_posted")
    return {t: cadence for t in enabled}


def cadences_to_legacy(mapping: dict[str, str]) -> tuple[str, list[str]]:
    """A cadence map projected back onto the old `(cadence, event_types)` pair.

    LOSSY, and unavoidably so: the whole point of the map is that two types can
    have different cadences, and one scalar cannot say that. The scalar is the
    most common cadence among the types that are ON, ties broken by loudness.
    The list is every type that is on, which is exact.

    So a client that GETs the legacy pair and PATCHes it straight back will
    FLATTEN a mixed map to one cadence. That is the honest cost of keeping the
    old contract alive, it is why `email_event_cadences` is returned alongside,
    and it is why the two cannot be sent in the same PATCH.

    Returns `('immediate', [])` for an all-off map: no type is on, so there is
    no cadence in use, and `immediate` is the value a fresh row carries.
    """
    on = [c for c in mapping.values() if c != CADENCE_OFF]
    if not on:
        return "immediate", []

    def _rank(cadence: str) -> tuple[int, int]:
        # A value outside the enum cannot reach the database (CHECK
        # constraint), but this runs on a page-render path, so it sorts last
        # rather than raising.
        loudness = (
            CADENCE_LOUDNESS.index(cadence)
            if cadence in CADENCE_LOUDNESS
            else len(CADENCE_LOUDNESS)
        )
        return on.count(cadence), -loudness

    scalar = max(set(on), key=_rank)
    return scalar, sorted(t for t, c in mapping.items() if c != CADENCE_OFF)


# ── Reads ─────────────────────────────────────────────────────────────────

_SELECT_COLUMNS = (
    "id, email, tenant_key, confirmed_at, confirmation_sent_at, "
    "event_cadences, last_digest_at, pending_preferences, created_at"
)


async def get_subscriber(db: AsyncSession, email: str) -> dict | None:
    """The subscriber behind an address, or None. Never raises on absence:
    an address with no subscriber row is the normal case for a `users`
    recipient and for a literal tenant address."""
    row = (
        await db.execute(
            text(
                f"SELECT {_SELECT_COLUMNS} FROM email_subscribers "
                "WHERE lower(email) = :email LIMIT 1"
            ),
            {"email": normalize_email(email)},
        )
    ).first()
    return None if row is None else dict(row._mapping)


async def get_watches(db: AsyncSession, tenant_key: str) -> dict[str, Any]:
    """A subscriber's committees, topic terms and exclusions, from the spine.

    Returns `{"committee_ids": [...], "topic_terms": [...],
    "exclude_terms": [...]}`. Reading through the same table the emitters read
    means the preferences page can never show a selection the engine is not
    actually acting on.
    """
    _assert_subscriber_key(tenant_key)
    rows = (
        await db.execute(
            text(
                "SELECT item_type, committee_id, topic_terms, exclude_terms "
                "FROM tenant_watch_subscriptions WHERE tenant_key = :tk"
            ),
            {"tk": tenant_key},
        )
    ).all()
    committee_ids = [r.committee_id for r in rows if r.item_type == "committee"]
    terms: list[str] = []
    excluded: list[str] = []
    for r in rows:
        if r.item_type != "topic":
            continue
        if r.topic_terms:
            terms.extend(t for t in r.topic_terms if isinstance(t, str))
        if r.exclude_terms:
            excluded.extend(t for t in r.exclude_terms if isinstance(t, str))
    return {
        "committee_ids": committee_ids,
        "topic_terms": terms,
        "exclude_terms": excluded,
    }


# ── Writes ────────────────────────────────────────────────────────────────


async def create_subscriber(
    db: AsyncSession,
    email: str,
    *,
    event_cadences: dict[str, str] | None = None,
) -> dict:
    """Get or create the subscriber for an address. Idempotent, never commits.

    Idempotent because the public signup surface must be safe to re-submit: a
    second signup for an existing address returns the existing row and changes
    nothing, rather than resetting somebody's carefully-chosen preferences or
    (worse) un-confirming them. Changing preferences is what the preferences
    page is for.
    """
    normalized = normalize_email(email)
    existing = await get_subscriber(db, normalized)
    if existing is not None:
        return existing

    subscriber_id = uuid.uuid4()
    cadences = validate_event_cadences(
        DEFAULT_EVENT_CADENCES if event_cadences is None else event_cadences
    )
    row = (
        await db.execute(
            text(
                f"INSERT INTO email_subscribers "
                f"(id, email, tenant_key, event_cadences) "
                f"VALUES (:id, :email, :tk, CAST(:cadences AS jsonb)) "
                f"RETURNING {_SELECT_COLUMNS}"
            ),
            {
                "id": subscriber_id,
                "email": normalized,
                "tk": subscriber_tenant_key(subscriber_id),
                "cadences": json.dumps(cadences),
            },
        )
    ).first()
    return dict(row._mapping)


async def mark_confirmation_sent(db: AsyncSession, subscriber_id: uuid.UUID) -> None:
    await db.execute(
        text(
            "UPDATE email_subscribers SET confirmation_sent_at = now(), "
            "updated_at = now() WHERE id = :id"
        ),
        {"id": subscriber_id},
    )


async def confirm_subscriber(db: AsyncSession, email: str) -> bool:
    """Mark an address confirmed. Returns whether a subscriber row existed.

    Idempotent, and deliberately keeps the ORIGINAL `confirmed_at`: a second
    click on the same link should not rewrite the date we would quote in a
    consent question.
    """
    result = await db.execute(
        text(
            "UPDATE email_subscribers SET confirmed_at = coalesce(confirmed_at, now()), "
            "updated_at = now() WHERE lower(email) = :email"
        ),
        {"email": normalize_email(email)},
    )
    return (result.rowcount or 0) > 0


async def set_event_cadences(
    db: AsyncSession, subscriber_id: uuid.UUID, mapping: dict[str, str]
) -> None:
    """Replace the whole cadence map. Validated first; nothing partial is
    written, so a rejected value leaves every other preference as it was."""
    cleaned = validate_event_cadences(mapping)
    await db.execute(
        text(
            "UPDATE email_subscribers SET event_cadences = CAST(:cadences AS jsonb), "
            "updated_at = now() WHERE id = :id"
        ),
        {"cadences": json.dumps(cleaned), "id": subscriber_id},
    )


async def set_committees(
    db: AsyncSession, tenant_key: str, committee_ids: list[uuid.UUID]
) -> None:
    """Replace a subscriber's committee watches, by difference.

    Rows the subscriber already had are LEFT ALONE rather than deleted and
    re-inserted. `tenant_watch_subscriptions.created_at` is the no-backfill
    anchor every emitter reads ("only fire for things detected after the watch
    existed"), so churning it on an unrelated edit would move that line and
    re-open a window on already-seen meetings.
    """
    _assert_subscriber_key(tenant_key)
    wanted = {c for c in committee_ids}
    current = {
        r.committee_id
        for r in (
            await db.execute(
                text(
                    "SELECT committee_id FROM tenant_watch_subscriptions "
                    "WHERE tenant_key = :tk AND item_type = 'committee'"
                ),
                {"tk": tenant_key},
            )
        ).all()
    }
    removed = current - wanted
    if removed:
        await db.execute(
            text(
                "DELETE FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND item_type = 'committee' "
                "  AND committee_id = ANY(:ids)"
            ),
            {"tk": tenant_key, "ids": list(removed)},
        )
    for committee_id in sorted(wanted - current, key=str):
        await db.execute(
            text(
                "INSERT INTO tenant_watch_subscriptions "
                "(id, tenant_key, item_type, jurisdiction, committee_id) "
                "VALUES (:id, :tk, 'committee', :j, :cid)"
            ),
            {
                "id": uuid.uuid4(),
                "tk": tenant_key,
                "j": DEFAULT_JURISDICTION,
                "cid": committee_id,
            },
        )


async def set_topic_terms(
    db: AsyncSession,
    tenant_key: str,
    terms: list[str],
    exclude_terms: list[str] | None = None,
) -> None:
    """Replace a subscriber's topic terms and exclusions, as ONE `topic` row.

    Terms are lowercased because the matchers compare against a lowercased
    title. Matching itself is case-insensitive and word-bounded (see
    `_term_matches` in `workers/alert_events.py`), so a stray capital is no
    longer fatal, but the stored form stays lowercase so that a term set
    dedupes and compares as one canonical thing. Exclusions are matched the
    same way and are therefore lowercased by the same rule.

    No minimum length is enforced. The short terms in production are real
    domain acronyms — `ems`, `mac`, `pbm`, `psc`, `cpa`, `row`, `340b` — and a
    length floor would silently delete a paying subscriber's actual subject.

    One row rather than one per term, so `created_at` (the no-backfill anchor)
    stays put when a term is added, and adding a term therefore does not replay
    the historical backlog for the terms already there.

    Both lists are replaced together because both come from one form. The row
    is deleted only when BOTH are empty: an exclusion with no topic terms
    filters nothing today, but discarding it would silently forget a choice the
    person made and would show them an empty box next time they looked.
    """
    _assert_subscriber_key(tenant_key)
    cleaned = sorted({t.strip().lower() for t in terms if t and t.strip()})
    excluded = sorted(
        {t.strip().lower() for t in (exclude_terms or []) if t and t.strip()}
    )
    if not cleaned and not excluded:
        await db.execute(
            text(
                "DELETE FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND item_type = 'topic'"
            ),
            {"tk": tenant_key},
        )
        return
    existing = (
        await db.execute(
            text(
                "SELECT id FROM tenant_watch_subscriptions "
                "WHERE tenant_key = :tk AND item_type = 'topic' LIMIT 1"
            ),
            {"tk": tenant_key},
        )
    ).first()
    if existing is None:
        await db.execute(
            text(
                "INSERT INTO tenant_watch_subscriptions "
                "(id, tenant_key, item_type, jurisdiction, topic_terms, "
                " exclude_terms) "
                "VALUES (:id, :tk, 'topic', :j, CAST(:terms AS jsonb), "
                "        CAST(:excluded AS jsonb))"
            ),
            {
                "id": uuid.uuid4(),
                "tk": tenant_key,
                "j": DEFAULT_JURISDICTION,
                "terms": json.dumps(cleaned),
                "excluded": json.dumps(excluded),
            },
        )
        return
    await db.execute(
        text(
            "UPDATE tenant_watch_subscriptions "
            "SET topic_terms = CAST(:terms AS jsonb), "
            "    exclude_terms = CAST(:excluded AS jsonb), updated_at = now() "
            "WHERE id = :id"
        ),
        {
            "terms": json.dumps(cleaned),
            "excluded": json.dumps(excluded),
            "id": existing.id,
        },
    )


# ── Pending preferences: stashed at signup, applied at confirmation ───────


async def set_pending_preferences(
    db: AsyncSession, subscriber_id: uuid.UUID, payload: dict[str, Any] | None
) -> None:
    """Stash (or clear) what a brand-new address asked for at signup.

    Only ever called for an address that had no subscriber row a moment ago.
    An existing subscriber's pending payload is never overwritten and their
    live preferences are never touched, because the caller cannot prove the
    person sending the form owns the mailbox.
    """
    await db.execute(
        text(
            "UPDATE email_subscribers "
            "SET pending_preferences = CAST(:payload AS jsonb), updated_at = now() "
            "WHERE id = :id"
        ),
        {
            "payload": None if payload is None else json.dumps(payload),
            "id": subscriber_id,
        },
    )


async def apply_pending_preferences(db: AsyncSession, subscriber: dict) -> bool:
    """Apply a stashed signup payload, then clear it. Never commits.

    Called from the confirmation POST and nowhere else: clicking that link is
    the only proof the person owns the mailbox, and therefore the only moment
    a payload typed into a public form may take effect.

    Cleared after applying, so a second click on the same link (a person
    clicking twice, a provider retrying) cannot re-apply an old payload over
    preferences the person has since changed on the preferences page.

    Committees that no longer exist are DROPPED rather than failing the apply.
    A signup can sit unconfirmed across a session roll, which seats new
    committee rows with new ids, and refusing the whole apply over one stale id
    would throw away every other choice they made. What lands is exactly what
    the confirmation page then renders back, so nothing is claimed that did not
    happen.

    Returns whether anything was applied.
    """
    payload = subscriber.get("pending_preferences")
    if not payload:
        return False

    tenant_key = subscriber["tenant_key"]
    cadences = payload.get("event_cadences")
    if cadences is not None:
        # Re-validated on the way out as well as on the way in. The column is
        # JSONB and this value has been sitting in the database since signup;
        # validating once at each boundary is cheap next to storing a cadence
        # the notifier's SQL would read as "always due".
        await set_event_cadences(db, subscriber["id"], cadences)

    wanted = [uuid.UUID(c) for c in payload.get("committees", [])]
    if wanted:
        known = (
            await db.execute(
                text("SELECT id FROM committees WHERE id = ANY(:ids)"),
                {"ids": wanted},
            )
        ).scalars().all()
        wanted = [c for c in wanted if c in set(known)]
    await set_committees(db, tenant_key, wanted)
    await set_topic_terms(
        db,
        tenant_key,
        payload.get("topic_terms", []),
        payload.get("exclusions", []),
    )
    await set_pending_preferences(db, subscriber["id"], None)
    return True
