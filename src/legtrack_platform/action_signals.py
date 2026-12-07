"""Read meaning out of ArkLeg bill-action text.

ArkLeg's action codes are not enough to tell what happened: the catch-all code
Z1 carries everything from "Objection Withdrawn" to "Motion to Expunge the Vote
by which SB615 failed". So the decisions below are made on the action text,
with the code only as a hint. Everything here is pure (no DB), so the alert
emitter, the email renderer, the amendment-status derivation and the SB615
replay all read an action the same way.

Two jobs:

* `classify_important_action` picks out the handful of actions a follower
  wants an email about (a failed vote, an expunged vote, a re-referral, ...)
  and gives each a plain-English label. Everything else stays in the
  `action_added` history and never emails.
* `amendment_refs` / `classify_amendment_action` tie an action to the
  amendments it names, chamber included, so House Amendment 1 and Senate
  Amendment 1 on the same bill stay separate.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --------------------------------------------------------------------------
# Important actions
# --------------------------------------------------------------------------

# The kinds a follower can be emailed about, in the order they are checked.
# The first match wins, so an action is reported once, under its most
# specific kind.
IMPORTANT_ACTION_KINDS = (
    "vote_expunged",
    "failed",
    "re_referred",
    "rules_suspended",
    "amendment_adopted",
    "engrossed",
    "placed_on_calendar",
    "withdrawn",
)


@dataclass(frozen=True)
class ImportantAction:
    kind: str
    # Short, plain-English description of what happened, e.g.
    # "Failed in the Senate". Used after "SB615: " in the email headline.
    label: str


def _chamber_word(chamber: str | None) -> str:
    return {"H": "House", "S": "Senate"}.get((chamber or "").upper(), "")


def _in_chamber(chamber: str | None) -> str:
    word = _chamber_word(chamber)
    return f" in the {word}" if word else ""


def _clean(text: str) -> str:
    return re.sub(r"\s+", " ", text or "").strip()


def _title_committee(name: str) -> str:
    """ArkLeg shouts committee names; keep them as written, minus the noise."""
    name = _clean(name).rstrip(".")
    name = re.sub(r"^the committee on\s+", "", name, flags=re.IGNORECASE)
    return name


_EXPUNGE_RE = re.compile(r"\bexpunge", re.IGNORECASE)
_MOTION_FAILED_RE = re.compile(r"\bmotion\s+failed\b|\bthe motion failed\b", re.IGNORECASE)
_EMERGENCY_RE = re.compile(r"emergency clause", re.IGNORECASE)

# A bill's floor or committee vote going the wrong way. Each of these is the
# vote itself, not an echo of it on the other chamber's journal.
_FAILED_RES = (
    re.compile(r"\bthird time and failed\b", re.IGNORECASE),
    re.compile(r"\bupon sounding of the ballot\b.*\bfailed\b", re.IGNORECASE),
    re.compile(r"\bemergency clause failed\b", re.IGNORECASE),
    re.compile(r"^\s*read and failed of adoption\b", re.IGNORECASE),
    re.compile(r"\bthird time and failed of adoption\b", re.IGNORECASE),
)
_DO_NOT_PASS_RE = re.compile(r"\bdo not pass\b", re.IGNORECASE)
# Motions whose failure matters to a follower. A failed clincher or a roll
# call request is procedure, not news.
_FAILED_MOTION_RE = re.compile(
    r"^\s*motion to (extract|reconsider|suspend)\b.*\bmotion failed\b", re.IGNORECASE
)
_RECONSIDER_FAILED_RE = re.compile(
    r"^\s*upon motion,?\s*reconsiderat\w*\s+failed", re.IGNORECASE
)

_REREFERRED_RE = re.compile(
    r"^\s*re-?referred to\s+(?:the committee on\s+)?(?P<to>.+)$", re.IGNORECASE
)
_TRANSFER_RE = re.compile(
    r"\btransfer(?:s|red)?\s+to\s+(?:the\s+)?(?:committee on\s+)?(?P<to>.+)$",
    re.IGNORECASE,
)
_RULES_SUSPENDED_RE = re.compile(r"^\s*rules suspended\.?\s*$", re.IGNORECASE)

_AMENDMENT_WORD_RE = re.compile(r"\bamendments?\b", re.IGNORECASE)
_ADOPTED_RE = re.compile(r"\badopted\b", re.IGNORECASE)
_CONCURRED_RE = re.compile(r"\bconcurred in\b", re.IGNORECASE)
_COMMITTEE_REPORT_RE = re.compile(r"^\s*returned by the committee\b", re.IGNORECASE)

_ENGROSSED_RE = re.compile(
    r"^\s*(reported correctly engrossed|ordered engrossed)\b", re.IGNORECASE
)

_CALENDAR_RE = re.compile(r"\bplaced on (?:the )?calendar\b", re.IGNORECASE)
_TO_CALENDAR_RE = re.compile(r"\btransfer(?:s|red)? to (?:the )?calendar\b", re.IGNORECASE)
_WITHDRAWN_TO_CALENDAR_RE = re.compile(
    r"^\s*withdrawn from committee and placed on (?:the )?calendar", re.IGNORECASE
)
_WITHDRAWN_FOR_AMENDMENT_RE = re.compile(
    r"^\s*withdrawn from committee and placed on \w+ reading for (?:the )?purpose of amendment",
    re.IGNORECASE,
)
_AMENDMENT_WITHDRAWN_RE = re.compile(
    r"^\s*amendment\s*(?:no\.?|#)?\s*(?P<n>[\d ,&and]+?)\s*(?:was|were)\s+withdrawn",
    re.IGNORECASE,
)


def classify_important_action(
    description: str | None, chamber: str | None = None
) -> ImportantAction | None:
    """The important-action kind and label for one ArkLeg action, or None.

    `chamber` is the acting chamber from bill_actions ("H" / "S"). Returns
    None for routine actions (first readings, referrals on introduction,
    "REPORTED CORRECTLY ENROLLED", ...), which stay out of email.
    """
    text = _clean(description or "")
    if not text:
        return None
    low = text.lower()

    # 1. Expunged votes. Checked first because the text also says "failed".
    if _EXPUNGE_RE.search(text):
        if _MOTION_FAILED_RE.search(text):
            return ImportantAction("vote_expunged", "Motion to expunge the vote failed")
        if _EMERGENCY_RE.search(text):
            return ImportantAction("vote_expunged", "Emergency clause vote expunged")
        if "failed" in low:
            return ImportantAction(
                "vote_expunged",
                "Failed vote expunged, so the bill can be voted on again",
            )
        if "passed" in low:
            return ImportantAction("vote_expunged", "Passing vote expunged")
        return ImportantAction("vote_expunged", "Vote expunged")

    # 2. Failed votes and failed motions.
    if _DO_NOT_PASS_RE.search(text) and _COMMITTEE_REPORT_RE.search(text):
        return ImportantAction("failed", "Committee recommends do not pass")
    if not _AMENDMENT_WORD_RE.search(text):
        if any(r.search(text) for r in _FAILED_RES):
            if _EMERGENCY_RE.search(text):
                return ImportantAction(
                    "failed", f"Emergency clause failed{_in_chamber(chamber)}"
                )
            return ImportantAction("failed", f"Failed{_in_chamber(chamber)}")
        m = _FAILED_MOTION_RE.search(text)
        if m:
            what = {
                "extract": "Motion to pull the bill out of committee failed",
                "reconsider": "Motion to reconsider failed",
                "suspend": "Motion to suspend the rules failed",
            }[m.group(1).lower()]
            return ImportantAction("failed", what)
        if _RECONSIDER_FAILED_RE.search(text):
            return ImportantAction("failed", "Motion to reconsider failed")
    elif "failed of adoption" in low and not _COMMITTEE_REPORT_RE.search(text):
        refs = amendment_refs(text, chamber)
        if refs:
            return ImportantAction("failed", _amendments_label(refs, "failed"))

    # 3. Re-referred / moved to another committee.
    m = _REREFERRED_RE.search(text)
    if m:
        dest = _title_committee(m.group("to"))
        if dest.lower() in ("calendar", "the calendar"):
            return ImportantAction("placed_on_calendar", _calendar_label(chamber))
        return ImportantAction("re_referred", f"Re-referred to {dest}")
    if not _TO_CALENDAR_RE.search(text):
        m = _TRANSFER_RE.search(text)
        if m and re.search(r"committee", text, re.IGNORECASE):
            dest = _title_committee(m.group("to"))
            return ImportantAction("re_referred", f"Moved to {dest}")

    # 4. Rules suspended, as a standalone floor action. The phrase inside a
    #    first-reading action ("Read the first time, rules suspended, ...") is
    #    routine and does not count.
    if _RULES_SUSPENDED_RE.match(text):
        return ImportantAction("rules_suspended", f"Rules suspended{_in_chamber(chamber)}")

    # 5. Amendment adopted on the floor (or concurred in by the other chamber).
    #    A committee's "do pass as amended" is a recommendation, not adoption.
    if _AMENDMENT_WORD_RE.search(text) and not _COMMITTEE_REPORT_RE.search(text):
        refs = amendment_refs(text, chamber)
        if refs and _ADOPTED_RE.search(text) and "failed" not in low:
            return ImportantAction("amendment_adopted", _amendments_label(refs, "adopted"))
        if refs and _CONCURRED_RE.search(text):
            return ImportantAction(
                "amendment_adopted",
                _amendments_label(refs, f"concurred in{_by_chamber(chamber)}"),
            )

    # 6. Engrossed: the adopted amendments are written into the bill text.
    if _ENGROSSED_RE.match(text):
        return ImportantAction(
            "engrossed", "Engrossed: amended bill text is ready"
        )

    # 7. Placed on the calendar.
    if _WITHDRAWN_TO_CALENDAR_RE.match(text):
        return ImportantAction(
            "placed_on_calendar", "Pulled from committee and placed on the calendar"
        )
    if _CALENDAR_RE.search(text) or _TO_CALENDAR_RE.search(text):
        if low.startswith("died on"):
            return None  # the death notice is status_changed's job
        return ImportantAction("placed_on_calendar", _calendar_label(chamber))

    # 8. Withdrawn (to be amended, or an amendment withdrawn). A bill withdrawn
    #    by its author is already emailed as a status change.
    if _WITHDRAWN_FOR_AMENDMENT_RE.match(text):
        return ImportantAction("withdrawn", "Pulled from committee to be amended")
    if _AMENDMENT_WITHDRAWN_RE.match(text):
        refs = amendment_refs(text, chamber)
        if refs:
            return ImportantAction("withdrawn", _amendments_label(refs, "withdrawn"))
    return None


def _calendar_label(chamber: str | None) -> str:
    word = _chamber_word(chamber)
    return f"Placed on the {word} calendar" if word else "Placed on the calendar"


def _by_chamber(chamber: str | None) -> str:
    word = _chamber_word(chamber)
    return f" by the {word}" if word else ""


def _amendments_label(refs: list[tuple[str | None, str]], verb: str) -> str:
    """'Senate Amendment 2 adopted', 'House Amendments 1 and 2 adopted'."""
    chambers = {c for c, _ in refs}
    numbers = [n for _, n in refs]
    prefix = ""
    if len(chambers) == 1:
        word = _chamber_word(next(iter(chambers)))
        prefix = f"{word} " if word else ""
    noun = "Amendment" if len(numbers) == 1 else "Amendments"
    nums = numbers[0] if len(numbers) == 1 else ", ".join(numbers[:-1]) + f" and {numbers[-1]}"
    return f"{prefix}{noun} {nums} {verb}"


# --------------------------------------------------------------------------
# Amendment references and lifecycle
# --------------------------------------------------------------------------

# "Amendment # 1", "Amendment No. 1 & 2", "Senate Amendment No. 1, 2 & 3",
# "House Amendment #2". The number list stops at the first non-number word.
_AMENDMENT_LIST_RE = re.compile(
    r"\b(?:(?P<chamber>senate|house)\s+)?amendments?\s*(?:no\.?|#)?\s*"
    r"(?P<nums>\d+(?:\s*(?:,|&|and)\s*\d+)*)",
    re.IGNORECASE,
)


def amendment_refs(
    description: str | None, action_chamber: str | None
) -> list[tuple[str | None, str]]:
    """Every (chamber, number) amendment an action names, in order.

    ArkLeg numbers amendments per chamber. An action names the other
    chamber's amendment explicitly ("Senate amendment # 1 read and concurred
    in" on the House journal); a bare "Amendment # 1" is the acting chamber's
    own. Numbers come back without leading zeros.
    """
    out: list[tuple[str | None, str]] = []
    acting = (action_chamber or "").upper()[:1] or None
    for m in _AMENDMENT_LIST_RE.finditer(description or ""):
        named = m.group("chamber")
        chamber = named[0].upper() if named else acting
        for n in re.findall(r"\d+", m.group("nums")):
            ref = (chamber, n.lstrip("0") or "0")
            if ref not in out:
                out.append(ref)
    return out


def classify_amendment_action(description: str | None) -> str | None:
    """The amendment-lifecycle status an action implies, or None.

    One of 'recommended', 'adopted', 'rejected', 'withdrawn'. 'recommended'
    is a committee reporting the bill "do pass as amended": the chamber has
    not adopted the amendment yet (SB615 2025R: committee report Apr 3, floor
    adoption Apr 7).
    """
    d = _clean(description or "").lower()
    if not d:
        return None
    # The bill being pulled from committee "for purpose of amendment" says
    # nothing about the amendment itself.
    if d.startswith("withdrawn from committee"):
        return None
    if "failed of adoption" in d or "not adopted" in d or "rejected" in d:
        return "rejected"
    if "do pass as amended" in d:
        return "recommended"
    # A committee recommending the full chamber concur in the other chamber's
    # amendment changes nothing yet.
    if _COMMITTEE_REPORT_RE.search(d):
        return None
    if "adopted" in d or "concurred in" in d:
        return "adopted"
    if "withdrawn" in d:
        return "withdrawn"
    return None
