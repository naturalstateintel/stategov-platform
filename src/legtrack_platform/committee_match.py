"""Match a committee meeting to the bills currently referred to that committee.

Mississippi publishes a committee meeting schedule but no per-meeting bill
docket. The closest real signal for "what's before this committee" is the set
of bills whose CURRENT committee is the one meeting — derivable from the
"Referred To <Committee>" actions we already store in `bill_actions` (no extra
ingestion). The latest such action per bill is its current committee (a bill
re-referred from X to Y is in Y); a same-day double-referral
("Referred To Education;Appropriations A") puts it in both.

This is NOT a posted agenda — the UI must label it "bills in this committee",
never a docket. These pure helpers are committee-name parsing/normalisation;
the DB query lives in the hearings API.
"""

from __future__ import annotations

import re

_REFERRED_RE = re.compile(r"^\s*referred to\s+(.*)$", re.IGNORECASE)


def committees_from_referral(action_description: str | None) -> list[str]:
    """Committee name(s) named by a 'Referred To …' action. Empty for any
    other action text. Multiple committees are ';'-separated in the source."""
    if not action_description:
        return []
    m = _REFERRED_RE.match(action_description)
    if not m:
        return []
    return [c.strip() for c in m.group(1).split(";") if c.strip()]


def normalize_committee(name: str | None) -> str:
    """Loose key for matching a schedule committee name to a referral committee
    name across MS's two sources. Lowercases, drops punctuation and the noise
    words 'committee'/'division'/'the', collapses whitespace — so
    'Judiciary, Division B' and 'Judiciary B' resolve equal."""
    if not name:
        return ""
    s = re.sub(r"[,.]", " ", name.lower())
    s = re.sub(r"\b(committee|division|the)\b", " ", s)
    return re.sub(r"\s+", " ", s).strip()


def referral_matches(meeting_committee: str | None, action_description: str | None) -> bool:
    """True when the meeting's committee is one of the action's referral
    committees (normalised)."""
    target = normalize_committee(meeting_committee)
    if not target:
        return False
    return target in {normalize_committee(c) for c in committees_from_referral(action_description)}
