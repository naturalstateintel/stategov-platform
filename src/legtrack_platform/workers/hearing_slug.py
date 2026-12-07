"""Deterministic slug for a hearing on `(meeting_date, committee)`.

Both platform and VPS derive slugs through this function. As long as
the inputs agree (date in AR-local time, committee's canonical name as
known to BLR), the outputs match — that's the join key used by step
(c) of the media↔platform hearing join (see
`docs/media-platform-join-design.md`).

VPS-side derivation is in step (e). Until that lands, this is the
authoritative implementation; step (e) ports it or shares it via a
package, with a test that pins them together.
"""

from __future__ import annotations

import re
from datetime import datetime
from zoneinfo import ZoneInfo

AR_TZ = ZoneInfo("America/Chicago")

_SLUG_SUB = re.compile(r"[^a-z0-9]+")


def slugify_committee_name(name: str) -> str:
    """Lowercase + collapse non-alphanumeric runs to single hyphen + strip.

    `ARKANSAS LEGISLATIVE COUNCIL-EXECUTIVE SUBCOMMITTEE` →
    `arkansas-legislative-council-executive-subcommittee`.

    Lossy by design — `&`, `.`, `,`, repeated spaces, leading/trailing
    punctuation all collapse to a clean kebab-case form.
    """
    return _SLUG_SUB.sub("-", name.lower()).strip("-")


def arkleg_hearing_slug(meeting_date: datetime, committee_name: str) -> str:
    """`YYYY-MM-DD-<slugified-name>` using AR-local (CT) date.

    `meeting_date` is timezone-aware (the ingester parses with TZ). If
    a naive datetime sneaks in, it is treated as UTC then converted —
    paranoid default; callers should always pass aware datetimes.
    """
    if meeting_date.tzinfo is None:
        meeting_date = meeting_date.replace(tzinfo=ZoneInfo("UTC"))
    local_date = meeting_date.astimezone(AR_TZ).date().isoformat()
    return f"{local_date}-{slugify_committee_name(committee_name)}"
