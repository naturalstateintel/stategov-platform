"""Filter ArkLeg IT training and developer test placeholder meetings.

ArkLeg occasionally publishes staff test meetings into the live FTP feed
(e.g. ``location = "IT Training Room"`` or ``description = "... KIRTI TESTING"``,
in addition to far-future sentinels > 1 year out). Real legislative hearings
are never held in an IT Training Room and never end in a trailing TESTING tag.
"""

from __future__ import annotations

import re
from typing import Any

from sqlalchemy import and_, func, not_

_TRAINING_LOC_RE = re.compile(r"\b(?:it\s+training|training\s+room)\b", re.IGNORECASE)
_TEST_DESC_RE = re.compile(r"(?:^|[\s-])(?:kirti\s+)?testing\s*$", re.IGNORECASE)


def is_placeholder_meeting(location: str | None, description: str | None) -> bool:
    """True for ArkLeg IT training or staff test placeholder meetings."""
    if location and _TRAINING_LOC_RE.search(location):
        return True
    return bool(description and _TEST_DESC_RE.search(description.strip()))


def real_meeting_sql(alias: str = "sm") -> str:
    """Postgres SQL predicate: True for real meetings, False for ArkLeg test placeholders."""
    a = alias
    return (
        f"(COALESCE({a}.location, \x27\x27) !~* \x27\\m(it\\s+training|training\\s+room)\\M\x27 "
        f"AND COALESCE(btrim({a}.description), \x27\x27) !~* \x27(^|[[:space:]-])(kirti[[:space:]]+)?testing$\x27)"
    )


def real_meeting_clause(model: Any) -> Any:
    """SQLAlchemy WHERE clause matching real_meeting_sql() (NULL-safe)."""
    loc = func.coalesce(model.location, "")
    desc = func.coalesce(func.btrim(model.description), "")
    return and_(
        not_(loc.op("~*")(r"\m(it\s+training|training\s+room)\M")),
        not_(desc.op("~*")(r"(^|[[:space:]-])(kirti[[:space:]]+)?testing$")),
    )
