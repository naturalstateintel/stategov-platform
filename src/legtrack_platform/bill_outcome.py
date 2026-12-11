"""One coarse answer to "where does this bill stand": open, law or dead.

`bills.disposition` carries the reason (enacted, vetoed, withdrawn, died in
committee, died at sine die, pending). Every reader that sorts bills into
moving, passed and dead needs the same mapping, and a reader that keeps its own
copy forgets a reason sooner or later: a withdrawn bill then shows as moving.
The API returns `outcome` beside `disposition` so no reader has to map it.

The withdrawal rule lives here too, as two patterns that Python and Postgres
both read (`~*`), so the ingester's SQL and the tests agree by construction:

- a bill its author or sponsor withdrew is dead;
- unless a later action revives it (re-referred, read, amended, passed ...).
"""

from __future__ import annotations

import re
from collections.abc import Iterable

OPEN, LAW, DEAD = "open", "law", "dead"

DEAD_DISPOSITIONS = ("vetoed", "died_in_committee", "died_at_sine_die", "withdrawn")
DISPOSITIONS = ("pending", "enacted", *DEAD_DISPOSITIONS)

# Written for both `re` and Postgres ARE: no lookarounds, no \b.
WITHDRAWAL_PATTERN = (
    r"withdrawn\s+by\s+(the\s+)?(author|sponsor)|withdrawn\s+from\s+further\s+consideration"
)
# What brings a withdrawn bill back. Anything else after the withdrawal (a
# notification, the sine die sweep) leaves it withdrawn.
REVIVAL_PATTERN = (
    r"re-?referred|referred\s+to|read\s+(the\s+)?(first|second|third)\s+time|amend|passed"
    r"|adopted|concurred|placed\s+on|returned\s+by\s+the\s+committee|do\s+pass|engrossed"
    r"|enrolled|transmitted|delivered\s+to|expunge|reconsider|recalled|signed\s+by"
    r"|approved\s+by|is\s+now\s+act|becomes?\s+act|became\s+act"
)

_WITHDRAWAL = re.compile(WITHDRAWAL_PATTERN, re.I)
_REVIVAL = re.compile(REVIVAL_PATTERN, re.I)


def outcome_of(disposition: str | None) -> str:
    """open | law | dead for a `bills.disposition` value."""
    if disposition == "enacted":
        return LAW
    return DEAD if disposition in DEAD_DISPOSITIONS else OPEN


def outcome_sql(column: str) -> str:
    """The same mapping as a SQL CASE over a disposition column."""
    dead = ", ".join(f"'{d}'" for d in DEAD_DISPOSITIONS)
    return (
        f"CASE WHEN {column} = 'enacted' THEN '{LAW}' "
        f"WHEN {column} IN ({dead}) THEN '{DEAD}' ELSE '{OPEN}' END"
    )


def is_author_withdrawal(description: str | None) -> bool:
    return bool(description and _WITHDRAWAL.search(description))


def is_revival(description: str | None) -> bool:
    return bool(description and _REVIVAL.search(description))


def withdrawn_for_good(descriptions: Iterable[str | None]) -> bool:
    """Whether an action history, oldest first, ends withdrawn.

    True when the last author withdrawal has no revival after it."""
    withdrawn = False
    for description in descriptions:
        if is_author_withdrawal(description):
            withdrawn = True
        elif withdrawn and is_revival(description):
            withdrawn = False
    return withdrawn
