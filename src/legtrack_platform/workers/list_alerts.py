"""Alert settings per follow group, applied at send time.

A firm's watch list (one follow group) can alert on every update (no row, or
mode 'all'), only on chosen stages ('stages'), or never ('off'). Any mode but
'off' can also be narrowed to bills whose title or subtitle names one of the
firm's campuses as whole words, minus any excluded name ("Arkansas State
University" but not "Arkansas State University - Beebe").

Each alert event belongs to one follow (`subscription_item_id`), so a bill on
two lists yields one event per list: an 'off' list drops its own copy and the
other list's copy still goes out. That is the "alerts when either list allows
it" rule, with no cross-list lookup.

The campus match reads only the bill's recorded title and subtitle. It never
reads bill text and never claims a bill concerns a campus beyond those words.
Events with no bill (committee agendas, meeting documents) are not narrowed by
campus; their stage rule still applies.

Spec: specs/campus-reports-and-list-alerts.md (2026-11-06).
"""

from __future__ import annotations

import re
import uuid
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

MODES = ("all", "stages", "off")

# Stage choices a list can keep, and the event types each one covers.
STAGE_EVENTS: dict[str, tuple[str, ...]] = {
    "hearing": ("hearing_scheduled", "agenda_changed", "agenda_published", "agenda_revised"),
    "amended": ("amendment_filed", "agenda_amendment"),
    "floor_vote": ("vote_recorded",),
    "final": ("status_changed",),
    "new_filing": ("topic_match",),
}
# important_action events, by the kind action_signals gave them.
STAGE_ACTION_KINDS: dict[str, tuple[str, ...]] = {
    "amended": ("amendment_adopted",),
    "floor_vote": ("failed", "vote_expunged"),
    "final": ("withdrawn",),
}
STAGES = tuple(STAGE_EVENTS)

MAX_NAMES = 30
MAX_NAME_LENGTH = 120

_DASH = re.compile(r"\s*[-\u2010-\u2015]\s*")
_SPACE = re.compile(r"\s+")


def _normal(value: str) -> str:
    """One form for names and titles: dashes spaced the same way, single spaces."""
    return _SPACE.sub(" ", _DASH.sub(" - ", value)).strip().lower()


def clean_names(raw: list[str] | None) -> list[str]:
    """Trimmed, de-duplicated names, in the order given."""
    out: list[str] = []
    seen: set[str] = set()
    for name in raw or []:
        n = _SPACE.sub(" ", (name or "").strip())
        if n and n.lower() not in seen and len(n) <= MAX_NAME_LENGTH:
            seen.add(n.lower())
            out.append(n)
    return out[:MAX_NAMES]


def names_in(haystack: str, names: list[str]) -> list[str]:
    """The names that occur in `haystack` as whole words, case-insensitive."""
    hay = _normal(haystack)
    found = []
    for name in names:
        n = _normal(name)
        if n and re.search(rf"(?<![a-z0-9]){re.escape(n)}(?![a-z0-9])", hay):
            found.append(name)
    return found


def campus_allows(title: str | None, subtitle: str | None, campuses: list[str], excluded: list[str]) -> bool:
    """True when no campuses are set, or the bill names one and no excluded name."""
    if not campuses:
        return True
    hay = f"{title or ''}\n{subtitle or ''}"
    if excluded and names_in(hay, excluded):
        # An excluded name blocks only when no listed campus remains once the
        # excluded words are taken out ("ASU" and "ASU - Beebe" both named).
        stripped = _normal(hay)
        for name in excluded:
            stripped = re.sub(rf"(?<![a-z0-9]){re.escape(_normal(name))}(?![a-z0-9])", " ", stripped)
        return bool(names_in(stripped, campuses))
    return bool(names_in(hay, campuses))


def stage_of(event_type: str, payload: dict | None) -> str | None:
    """The stage an event belongs to, or None when it is in no stage."""
    if event_type == "important_action":
        kind = (payload or {}).get("kind")
        for stage, kinds in STAGE_ACTION_KINDS.items():
            if kind in kinds:
                return stage
        return None
    for stage, types in STAGE_EVENTS.items():
        if event_type in types:
            return stage
    return None


def list_allows(
    setting: dict[str, Any],
    event_type: str,
    payload: dict | None,
    *,
    has_bill: bool,
    title: str | None,
    subtitle: str | None,
) -> bool:
    mode = setting.get("mode") or "all"
    if mode == "off":
        return False
    if mode == "stages" and stage_of(event_type, payload) not in set(setting.get("stages") or []):
        return False
    if has_bill:
        return campus_allows(title, subtitle, list(setting.get("campuses") or []), list(setting.get("excluded") or []))
    return True


class ListAlertGate:
    """Per-pass cache: one lookup per owner, one per (follow, bill)."""

    def __init__(self) -> None:
        self._owners: dict[str, bool] = {}
        self._rows: dict[tuple[Any, Any], Any] = {}

    async def allows(self, db: AsyncSession, row: Any) -> bool:
        owner = getattr(row, "tenant_key", None)
        item = getattr(row, "subscription_item_id", None)
        if not owner or item is None:
            return True
        if owner not in self._owners:
            found = (
                await db.execute(
                    text("SELECT 1 FROM tenant_watch_group_alerts WHERE tenant_key = :tk LIMIT 1"),
                    {"tk": owner},
                )
            ).first()
            self._owners[owner] = found is not None
        if not self._owners[owner]:
            return True
        bill = getattr(row, "bill_id", None)
        key = (item, bill)
        if key not in self._rows:
            self._rows[key] = (
                await db.execute(
                    text(
                        """
                        SELECT ga.mode, ga.stages, ga.campuses, ga.excluded,
                               b.title AS bill_title, b.subtitle AS bill_subtitle
                        FROM tenant_watch_subscriptions s
                        JOIN tenant_watch_group_alerts ga
                          ON ga.tenant_key = s.tenant_key AND ga.watchlist_id = s.watchlist_id
                        LEFT JOIN bills b ON b.id = :bill
                        WHERE s.id = :item
                        """
                    ),
                    {"item": item, "bill": bill if isinstance(bill, uuid.UUID) or bill is None else uuid.UUID(str(bill))},
                )
            ).first()
        found = self._rows[key]
        if found is None:
            # The follow has no group setting (or is gone): today's behavior.
            return True
        payload = getattr(row, "payload", None)
        return list_allows(
            {"mode": found.mode, "stages": found.stages, "campuses": found.campuses, "excluded": found.excluded},
            row.event_type,
            payload if isinstance(payload, dict) else None,
            has_bill=bill is not None,
            title=found.bill_title,
            subtitle=found.bill_subtitle,
        )
