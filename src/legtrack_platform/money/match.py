"""Legislator -> Arkansas Watch Candidate filer resolution (pure).

Ported from the legacy app (stategov-app `arkansas-watch-api.ts`,
`pickCandidateFiler`), which resolved 134/134 sitting members on 2026-07-13.
The rules are unchanged: last name must match exactly after suffix stripping,
first-name rules decide confidence, extra same-name filers are COUNTED as
alternates and never merged, and no match means the surface hides
(hide-not-fake). Aggregation is strictly by the Watch API's filer_id.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Any, Literal

Confidence = Literal["exact", "partial"]

# Well-established hypocorisms only. A nickname this table can't derive stays
# unmatched rather than guessed. Verified against the live roster 2026-07-13.
NICKNAMES: dict[str, str] = {
    "ABBY": "ABIGAIL",
    "ANDY": "ANDREW",
    "BECKY": "REBECCA",
    "BEN": "BENJAMIN",
    "BETH": "ELIZABETH",
    "BILL": "WILLIAM",
    "BILLY": "WILLIAM",
    "BOB": "ROBERT",
    "BOBBY": "ROBERT",
    "CATHY": "CATHERINE",
    "CHRIS": "CHRISTOPHER",
    "CHUCK": "CHARLES",
    "DAN": "DANIEL",
    "DANNY": "DANIEL",
    "DAVE": "DAVID",
    "DEB": "DEBORAH",
    "DEBBIE": "DEBORAH",
    "DICK": "RICHARD",
    "DON": "DONALD",
    "DONNIE": "DONALD",
    "ED": "EDWARD",
    "EDDIE": "EDWARD",
    "GREG": "GREGORY",
    "JEFF": "JEFFREY",
    "JIM": "JAMES",
    "JIMMY": "JAMES",
    "JOE": "JOSEPH",
    "JOEY": "JOSEPH",
    "KATE": "KATHERINE",
    "KATHY": "KATHERINE",
    "KATIE": "KATHERINE",
    "KEN": "KENNETH",
    "KENNY": "KENNETH",
    "LARRY": "LAWRENCE",
    "LIZ": "ELIZABETH",
    "MATT": "MATTHEW",
    "MEG": "MARGARET",
    "MIKE": "MICHAEL",
    "MINDY": "MELINDA",
    "MISSY": "MELISSA",
    "NICK": "NICHOLAS",
    "PEGGY": "MARGARET",
    "RICK": "RICHARD",
    "RICKY": "RICHARD",
    "ROB": "ROBERT",
    "RON": "RONALD",
    "RONNIE": "RONALD",
    "STEVE": "STEVEN",
    "SUE": "SUSAN",
    "TED": "THEODORE",
    "TOM": "THOMAS",
    "TOMMY": "THOMAS",
    "TONY": "ANTHONY",
    "ZACK": "ZACHARY",
    "ZAC": "ZACHARY",
}

# Members who file under a legal first name the nickname table can't derive,
# keyed "FIRST LAST" in roster form. Every entry was verified against public
# records (LegiStorm bios, the SoS disclosure portal, Wikipedia) on 2026-07-13.
GOES_BY: dict[str, str] = {
    "JIMMY HICKEY": "MILTON",
    "BEN GILMORE": "LEWIS",
    "RICKY HILL": "HIRAM",
    "DWIGHT TOSH": "CRANDALL",
    "HOPE DUKE": "KIMBERLY",
    "CLARKE TUCKER": "EVERETT",
    "BLAKE JOHNSON": "LOWELL",
    "RICHARD WOMACK": "WILLIAM",
}

_SUFFIX = re.compile(r"[,.]?\s+(JR|SR|II|III|IV|V)\.?\s*$", re.IGNORECASE)


def norm(s: str | None) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^A-Z ]", "", (s or "").upper())).strip()


def strip_name_suffix(last: str | None) -> str:
    """'Hickey, Jr' / 'Beaty, Jr.' / 'Smith III' -> the real surname."""
    return re.sub(r",\s*$", "", _SUFFIX.sub("", last or "")).strip()


def _canonical_first(token: str) -> str:
    return NICKNAMES.get(token, token)


@dataclass(frozen=True)
class FilerMatch:
    filer: dict[str, Any]
    confidence: Confidence
    alternates: int


def pick_candidate_filer(
    filers: list[dict[str, Any]], first_name: str | None, last_name: str | None
) -> FilerMatch | None:
    last = norm(strip_name_suffix(last_name))
    r_tokens = [t for t in norm(first_name).split(" ") if t]
    first = r_tokens[0] if r_tokens else ""
    if not last:
        return None
    goes_by = GOES_BY.get(f"{first} {last}")

    scored: list[tuple[dict[str, Any], Confidence]] = []
    for f in filers:
        if f.get("filer_type") != "Candidate":
            continue
        if norm(strip_name_suffix(f.get("last_name"))) != last:
            continue
        f_tokens = [t for t in norm(f.get("first_name")).split(" ") if t]
        ffirst = f_tokens[0] if f_tokens else ""
        if not ffirst or not first:
            continue
        confidence: Confidence | None = None
        if (
            ffirst in (first, goes_by)
            or (len(first) >= 3 and first in f_tokens)
            or (len(ffirst) >= 3 and ffirst in r_tokens)
        ):
            confidence = "exact"
        elif (
            (len(first) >= 3 and (ffirst.startswith(first) or first.startswith(ffirst)))
            or _canonical_first(first) == _canonical_first(ffirst)
            or (len(first) <= 2 and ffirst[0] == first[0])
        ):
            confidence = "partial"
        if confidence:
            scored.append((f, confidence))

    if not scored:
        return None
    scored.sort(
        key=lambda m: (
            0 if m[1] == "exact" else 1,
            -(m[0].get("total_contributions") or 0),
        )
    )
    best, confidence = scored[0]
    return FilerMatch(filer=best, confidence=confidence, alternates=len(scored) - 1)
