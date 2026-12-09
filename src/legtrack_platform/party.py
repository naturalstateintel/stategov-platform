"""One party letter for every legislator the API serves.

The roster stores what its source printed: ArkLeg's legislator file gives a
letter ("R", "D"), other sources a word ("Republican", "Democratic Party") or
lower case. The app labels members with the letter, so every payload carries
`party_code(raw)`: "R", "D", "I", "L", "G", or the first letter of any other
party's name; None when the record has none.
"""

from __future__ import annotations

import re

_WORDS = {
    "R": "R", "REP": "R", "REPUBLICAN": "R", "GOP": "R",
    "D": "D", "DEM": "D", "DEMOCRAT": "D", "DEMOCRATIC": "D",
    "I": "I", "IND": "I", "INDEPENDENT": "I", "NPA": "I", "NONPARTISAN": "I",
    "NO PARTY": "I", "NO PARTY AFFILIATION": "I", "UNAFFILIATED": "I",
    "L": "L", "LIB": "L", "LIBERTARIAN": "L",
    "G": "G", "GRN": "G", "GREEN": "G",
}


def party_code(raw: str | None) -> str | None:
    if raw is None:
        return None
    word = re.sub(r"[^A-Z ]", "", str(raw).upper())
    word = re.sub(r"\s+", " ", word).strip()
    word = re.sub(r" PARTY$", "", word)
    if not word:
        return None
    if word in _WORDS:
        return _WORDS[word]
    return word[0]
