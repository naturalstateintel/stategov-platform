"""The records desk's input to the freshness ledger (critic finding 12).

The stale and dark rule lives in one place, ``docket.ledger`` (written out in
``docs/docket-health.md``). This module does not judge freshness. It turns a
body's request rows into the ``ledger.RecordsFeed`` the ledger judges, so a
records-fed body is measured by what its answered requests cover
(``coverage_through``) and by the open request's ``response_due_on``, never by
``last_new_doc_at``.

Asks and replies. Only an ask (T1, T2, T6, T7) is a request the clerk owes us
an answer to. A follow-up or thank-you (T3, T4, T5) replies to an ask through
``parent_request_id``; the ask and its replies form one chain. A reply never
opens a request, never moves the due date and never resets the clock: a nudge
does not restart the 3 working days, and a thank-you is not owed an answer. An
answer recorded anywhere in the chain (on the ask, or on a reply the clerk
answered in the thread) closes the ask. A reply whose chain does not lead back
to an ask among the body's rows is ignored.

How the rows map to the feed:

- ``cadence_days``: from the body's tier. Tier A 30 days, Tier B 91, Tier C
  (on demand) None. A body whose tier is not set is treated as on demand: no
  standing schedule was promised, so it is stale only while a request is past
  due.
- ``covering_through``: the latest ``coverage_through`` of an answered chain
  (the ask's own, or an answered reply's when the ask has none). Only
  ``fulfilled`` and ``no_records`` move it (a written "no records" is an
  answer). ``partial`` and ``not_yet_approved`` do not, since dates are still
  missing.
- ``last_request_sent_at`` and ``response_due_on``: the latest sent ask, and
  its due date (stored, or sent date plus 3 working days, Ark. Code Ann.
  25-19-105(e)).
- ``last_response_at``: when the latest ask is still out (``sent`` or
  ``acknowledged``, and no reply in its chain carries an answer), the newest
  answer that came in before it was sent, so the ledger sees it as open. When
  the latest ask is closed in any way, the time of its answer (on the ask or on
  the reply that carries it), or its send time if it closed without one
  (withdrawn), so the ledger does not see an open request that is not there.

Holidays: Arkansas state and local office holidays are not modelled (the list
is not verified here). Business days skip weekends only, so a due date can
come out a day early around a holiday.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date, datetime, timedelta

from ..ledger import RecordsFeed
from ..parsing import CHICAGO
from .models import OPEN_STATES
from .templates import REPLY_TEMPLATES

ANSWERED_STATES = ("fulfilled", "no_records")
# The clerk answered in some way: records, part of them, "not approved yet",
# "none", or a denial. On a reply, any of these (or a stored responded_at)
# closes the chain's ask. ``withdrawn`` and ``closed`` on a reply are our own
# bookkeeping, not an answer.
RESPONSE_STATES = ("fulfilled", "partial", "not_yet_approved", "no_records", "denied")
STATUTORY_WORKING_DAYS = 3
TIER_CADENCE_DAYS: dict[str, int | None] = {"A": 30, "B": 91, "C": None}


def add_business_days(start: date, days: int, holidays: Iterable[date] = ()) -> date:
    """The date ``days`` working days after ``start`` (weekends and the given
    holidays skipped). ``start`` itself is day 0."""
    if days < 0:
        raise ValueError("days must be >= 0")
    off = set(holidays)
    d = start
    left = days
    while left:
        d += timedelta(days=1)
        if d.weekday() < 5 and d not in off:
            left -= 1
    return d


def response_due_on(sent_on: date, holidays: Iterable[date] = ()) -> date:
    """Sent date plus 3 working days."""
    return add_business_days(sent_on, STATUTORY_WORKING_DAYS, holidays)


@dataclass(frozen=True)
class RequestFacts:
    """The fields the feed reads from one ``docket_records.requests`` row.

    ``template`` None reads as an ask. A reply (T3, T4, T5) counts only when
    ``parent_request_id`` leads, through other rows' ``id``, to an ask."""

    state: str
    coverage_through: date | None = None
    sent_at: datetime | None = None
    response_due_on: date | None = None
    responded_at: datetime | None = None
    template: str | None = None
    id: uuid.UUID | None = None
    parent_request_id: uuid.UUID | None = None

    @property
    def is_reply(self) -> bool:
        return self.template in REPLY_TEMPLATES


def cadence_days(tier: str | None) -> int | None:
    if tier is None:
        return None
    if tier not in TIER_CADENCE_DAYS:
        raise ValueError(f"unknown tier {tier!r}")
    return TIER_CADENCE_DAYS[tier]


@dataclass(frozen=True)
class _Chain:
    ask: RequestFacts
    replies: tuple[RequestFacts, ...]

    @property
    def answered(self) -> bool:
        """Records (or a written "none") came back for this ask."""
        return self.ask.state in ANSWERED_STATES or any(
            r.state in ANSWERED_STATES for r in self.replies
        )

    @property
    def coverage_through(self) -> date | None:
        if not self.answered:
            return None
        if self.ask.coverage_through is not None:
            return self.ask.coverage_through
        return max(
            (
                r.coverage_through
                for r in self.replies
                if r.state in ANSWERED_STATES and r.coverage_through
            ),
            default=None,
        )

    def answer_times(self) -> list[datetime]:
        """When the clerk answered somewhere in the chain (empty while the ask
        is still out). A closed ask without a stored answer time closes at its
        send time."""
        times: list[datetime] = []
        if self.ask.state not in OPEN_STATES:
            t = self.ask.responded_at or self.ask.sent_at
            if t is not None:
                times.append(t)
        for r in self.replies:
            if r.state in RESPONSE_STATES or r.responded_at is not None:
                t = r.responded_at or r.sent_at
                if t is not None:
                    times.append(t)
        return times


def _chains(reqs: list[RequestFacts]) -> list[_Chain]:
    by_id = {r.id: r for r in reqs if r.id is not None}

    def ask_of(r: RequestFacts) -> RequestFacts | None:
        seen: set[uuid.UUID] = set()
        while r.is_reply:
            pid = r.parent_request_id
            if pid is None or pid in seen or pid not in by_id:
                return None
            seen.add(pid)
            r = by_id[pid]
        return r

    asks = [r for r in reqs if not r.is_reply]
    replies: dict[int, list[RequestFacts]] = {id(a): [] for a in asks}
    for r in reqs:
        if r.is_reply and (a := ask_of(r)) is not None:
            replies[id(a)].append(r)
    return [_Chain(a, tuple(replies[id(a)])) for a in asks]


def records_feed(
    requests: Iterable[RequestFacts], tier: str | None, holidays: Iterable[date] = ()
) -> RecordsFeed:
    """The ledger's records feed for one body, from its requests only."""
    chains = _chains(list(requests))
    cadence = cadence_days(tier)
    covered = max(
        (c.coverage_through for c in chains if c.coverage_through is not None), default=None
    )
    sent = [c for c in chains if c.ask.sent_at is not None]
    if not sent:
        return RecordsFeed(cadence_days=cadence, covering_through=covered)
    latest = max(sent, key=lambda c: c.ask.sent_at)  # type: ignore[arg-type, return-value]
    sent_at = latest.ask.sent_at
    assert sent_at is not None
    due = latest.ask.response_due_on or response_due_on(
        sent_at.astimezone(CHICAGO).date(), tuple(holidays)
    )
    closed_at = latest.answer_times()
    if not closed_at:
        earlier = [t for c in chains if c is not latest for t in c.answer_times() if t < sent_at]
        last_response = max(earlier, default=None)
    else:
        last_response = max([*closed_at, sent_at])
    return RecordsFeed(
        cadence_days=cadence,
        covering_through=covered,
        last_request_sent_at=sent_at,
        response_due_on=due,
        last_response_at=last_response,
    )
