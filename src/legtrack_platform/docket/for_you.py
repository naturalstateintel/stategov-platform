"""The "what it means for you" line: a per-home or per-person dollar figure, as printed.

The line is the source's own sentence, never a computed or estimated number.
A sentence qualifies only when it has a dollar amount tied to a household or a
person, for example "residential customers ... will be charged $14.11 per
month" or "$19 a year per home". Amounts per $1,000 of assessed value, per
ton, per unit and the like are not about one home, so they never qualify.
Most items have no such sentence, and then the answer is None.
"""

from __future__ import annotations

import re

_UNIT = (
    r"(?:home(?:owner)?s?|houses?|households?|residences?|residents?|persons?|people|capita"
    r"|taxpayers?|(?:residential\s+)?(?:customers?|accounts?|users?)|property\s+owners?)"
)
_MONEY = r"\$\s?\d[\d,]*(?:\.\d{1,2})?"
_PERIOD = r"(?:(?:per|a|each|every)\s+(?:month|year|quarter)|monthly|annually|yearly)"

# "$19 a year per home", "$2.50 per month per household", "$500 per household"
_PER_UNIT = re.compile(
    rf"{_MONEY}(?:\s+{_PERIOD})?\s+(?:per|for\s+(?:each|every|the\s+average|an?\s+average)"
    rf"|each|a)\s+(?:average\s+)?{_UNIT}\b",
    re.I,
)
# "residential customers ... will be charged $14.11 per month"
_UNIT_PAYS = re.compile(
    rf"\b{_UNIT}\b[^.;]{{0,80}}?\b(?:charged|pay|pays|billed|bill|cost|costs|increase|increases)"
    rf"\b[^.;]{{0,40}}?{_MONEY}\s+{_PERIOD}",
    re.I,
)
_SENTENCE = re.compile(r"[^.!?]*(?:\.(?=\d)[^.!?]*)*[.!?]?")
MAX_CHARS = 280


def _sentences(text: str):
    flat = " ".join(text.split())
    for m in _SENTENCE.finditer(flat):
        s = m.group(0).strip()
        if s:
            yield s


def find(text: str | None) -> str | None:
    """The first sentence that states a per-home or per-person dollar figure, as written."""
    if not text:
        return None
    for s in _sentences(text):
        if _PER_UNIT.search(s) or _UNIT_PAYS.search(s):
            return s if len(s) <= MAX_CHARS else None
    return None


def for_you(candidates: list[tuple[str | None, str | None]]) -> dict | None:
    """``candidates``: (text, source_id) pairs in order of preference."""
    for text, source_id in candidates:
        if not source_id:
            continue
        hit = find(text)
        if hit:
            return {"text": hit, "source_id": source_id}
    return None
