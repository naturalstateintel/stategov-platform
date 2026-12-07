"""Arkansas vote thresholds for one bill: the votes it needs to pass.

Pure: callers pass in what they already read about the bill, and nothing here
touches the database. `GET /api/bills/{bill_id}` (api/bills.py) gathers the
inputs and attaches the result as `vote_thresholds`.

Denominators are the elected constitutional seats, House 100 and Senate 35.
Vacancies never lower a threshold: the Arkansas Constitution counts members
elected, not members serving.

What is decided here and what is only flagged:

- The base threshold is a simple majority (Art. 5, § 22), raised to three
  fourths when the bill is an appropriation (Amend. 19 / Art. 5, § 39). An
  appropriation that may fall in a constitutional carve-out (education,
  highways, state debt) keeps the three-fourths base with a note saying so;
  only a person can rule it exempt.
- The emergency clause is a separate roll call at two thirds (Art. 5, § 1,
  as amended by Amend. 7). It is reported on its own, never folded into the
  base threshold.
- A tax-rate increase (Art. 5, § 38) and a fiscal-session introduction
  resolution (Art. 5, § 5, as amended by Amend. 86) are advisory cues: they
  depend on facts a text match cannot prove, so they never move the base.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterable
from typing import Literal

from pydantic import BaseModel, Field

HOUSE_SEATS = 100
SENATE_SEATS = 35

ThresholdKind = Literal["simple_majority", "three_fourths", "two_thirds"]


def seats_needed(kind: ThresholdKind, seats: int) -> int:
    """Votes needed out of `seats` elected members."""
    if kind == "simple_majority":
        return seats // 2 + 1
    num, den = (3, 4) if kind == "three_fourths" else (2, 3)
    return -(-seats * num // den)  # ceiling


def _pair(kind: ThresholdKind) -> tuple[int, int]:
    return seats_needed(kind, HOUSE_SEATS), seats_needed(kind, SENATE_SEATS)


SIMPLE_MAJORITY_CITATION = "Ark. Const. Art. 5, § 22"
APPROPRIATION_CITATION = "Ark. Const. Amend. 19; Art. 5, § 39"
TAX_INCREASE_CITATION = "Ark. Const. Art. 5, § 38"
EMERGENCY_CITATION = "Ark. Const. Art. 5, § 1 (Amend. 7)"
FISCAL_SESSION_CITATION = "Ark. Const. Art. 5, § 5 (Amend. 86)"


class Threshold(BaseModel):
    kind: ThresholdKind
    house: int
    senate: int
    citation: str
    note: str


class EmergencyClause(BaseModel):
    present: bool
    # False when no extracted bill text was available to check, so `present`
    # is unknown rather than a confirmed no.
    text_checked: bool
    kind: Literal["two_thirds"] = "two_thirds"
    house: int = Field(default_factory=lambda: _pair("two_thirds")[0])
    senate: int = Field(default_factory=lambda: _pair("two_thirds")[1])
    citation: str = EMERGENCY_CITATION
    note: str = "Separate roll call required for emergency clause"


class AdvisoryCue(BaseModel):
    code: Literal["appropriation_carve_out", "tax_rate_increase", "fiscal_session_introduction"]
    kind: ThresholdKind
    house: int
    senate: int
    citation: str
    note: str


class CommitteeThreshold(BaseModel):
    committee_id: uuid.UUID
    name: str
    total_members: int
    # None when the roster holds nobody yet: no number beats a wrong one.
    majority: int | None
    is_joint: bool
    house_members: int
    senate_members: int
    house_majority: int | None = None
    senate_majority: int | None = None


class VoteThresholds(BaseModel):
    house_seats: int = HOUSE_SEATS
    senate_seats: int = SENATE_SEATS
    is_appropriation: bool
    base: Threshold
    emergency_clause: EmergencyClause
    advisory_cues: list[AdvisoryCue] = Field(default_factory=list)
    committee: CommitteeThreshold | None = None


# Bill titles like "AN ACT FOR THE DEPARTMENT OF ... APPROPRIATION FOR THE
# 2025-2026 FISCAL YEAR." and "AN ACT TO MAKE AN APPROPRIATION ...".
_APPROP_TITLE = re.compile(
    r"^AN ACT (?:FOR THE .+ (?:RE)?APPROPRIATION\b|TO MAKE AN? (?:RE)?APPROPRIATION\b)",
    re.IGNORECASE | re.DOTALL,
)
# Appropriation section headers in the bill body ("SECTION 2. APPROPRIATION -
# OPERATIONS."). Case-sensitive on purpose: the headers are upper case, and
# narrative mentions of an appropriation are not.
_APPROP_SECTION = re.compile(r"SECTION \d+\.\s*(?:RE)?APPROPRIATION")
_CARVE_OUT_WORDS = re.compile(
    r"\b(?:education|school|schools|universit(?:y|ies)|college|highways?|roads?|"
    r"debt|bonds?|bonded)\b",
    re.IGNORECASE,
)
_CARVE_OUT_SUBJECTS = {"k-12-education", "higher-education", "transportation"}
_EMERGENCY = re.compile(
    r"\bEMERGENCY CLAUSE\b"
    r"|emergency is (?:hereby )?declared to exist"
    r"|immediately necessary for the preservation of the public peace,? health,? and safety",
    re.IGNORECASE,
)
_TAX_INCREASE = re.compile(
    r"\b(?:increase|increases|increasing|raise|raises|raising)\b[^.]{0,80}\b(?:tax|taxes|rate|rates)\b"
    r"|\b(?:tax|rate)\b[^.]{0,40}\b(?:increase|increased)\b",
    re.IGNORECASE,
)


def _squash(s: str | None) -> str:
    return re.sub(r"\s+", " ", s or "").strip()


def is_appropriation(title: str | None, subjects: Iterable[str], text: str | None) -> bool:
    if "appropriations" in set(subjects or ()):
        return True
    if _APPROP_TITLE.search(_squash(title)):
        return True
    return bool(text and _APPROP_SECTION.search(_squash(text)))


def has_emergency_clause(text: str | None) -> bool:
    return bool(text and _EMERGENCY.search(_squash(text)))


def committee_threshold(
    committee_id: uuid.UUID,
    name: str,
    chamber: str | None,
    house_members: int,
    senate_members: int,
    other_members: int = 0,
) -> CommitteeThreshold:
    """Majority of a committee's live roster. A joint committee also gets
    each chamber's own majority."""
    total = house_members + senate_members + other_members
    is_joint = (chamber or "").upper() == "J" or (house_members > 0 and senate_members > 0)
    return CommitteeThreshold(
        committee_id=committee_id,
        name=name,
        total_members=total,
        majority=total // 2 + 1 if total else None,
        is_joint=is_joint,
        house_members=house_members,
        senate_members=senate_members,
        house_majority=house_members // 2 + 1 if is_joint and house_members else None,
        senate_majority=senate_members // 2 + 1 if is_joint and senate_members else None,
    )


def compute_vote_thresholds(
    *,
    title: str | None,
    subtitle: str | None = None,
    subjects: Iterable[str] = (),
    text: str | None = None,
    session_type: str | None = None,
    code_titles: Iterable[str] = (),
    committee: CommitteeThreshold | None = None,
) -> VoteThresholds:
    """Every threshold that applies to one Arkansas bill.

    `text` is the latest trusted version's extracted text, or None when there
    is none. `code_titles` are the A.C.A. titles the bill cites ("26").
    """
    subjects = [s for s in subjects or () if isinstance(s, str)]
    approp = is_appropriation(title, subjects, text)
    cues: list[AdvisoryCue] = []

    if approp:
        h, s = _pair("three_fourths")
        carve_out = bool(set(subjects) & _CARVE_OUT_SUBJECTS) or bool(
            _CARVE_OUT_WORDS.search(f"{_squash(title)} {_squash(subtitle)}")
        )
        note = "Appropriation: 3/4 supermajority (75/27)"
        if carve_out:
            note += " unless exempt education, highway, or debt appropriation"
            sh, ss = _pair("simple_majority")
            cues.append(
                AdvisoryCue(
                    code="appropriation_carve_out",
                    kind="simple_majority",
                    house=sh,
                    senate=ss,
                    citation=APPROPRIATION_CITATION,
                    note="May be an exempt education, highway, or debt appropriation, "
                    "which needs only a simple majority (51/18)",
                )
            )
        base = Threshold(
            kind="three_fourths", house=h, senate=s, citation=APPROPRIATION_CITATION, note=note
        )
    else:
        h, s = _pair("simple_majority")
        base = Threshold(
            kind="simple_majority",
            house=h,
            senate=s,
            citation=SIMPLE_MAJORITY_CITATION,
            note="Simple majority of elected members (51/18)",
        )

    if "26" in {str(t).strip() for t in code_titles or ()}:
        haystack = f"{_squash(title)} {_squash(subtitle)} {_squash(text)}"
        if _TAX_INCREASE.search(haystack):
            h, s = _pair("three_fourths")
            cues.append(
                AdvisoryCue(
                    code="tax_rate_increase",
                    kind="three_fourths",
                    house=h,
                    senate=s,
                    citation=TAX_INCREASE_CITATION,
                    note="Amends A.C.A. Title 26 and may raise an existing tax rate: "
                    "3/4 supermajority (75/27) unless an exception applies",
                )
            )

    if (session_type or "").lower() == "fiscal" and not approp:
        h, s = _pair("two_thirds")
        cues.append(
            AdvisoryCue(
                code="fiscal_session_introduction",
                kind="two_thirds",
                house=h,
                senate=s,
                citation=FISCAL_SESSION_CITATION,
                note="Fiscal session: a non-appropriation bill needs a 2/3 (67/24) "
                "resolution in each house before introduction",
            )
        )

    return VoteThresholds(
        is_appropriation=approp,
        base=base,
        emergency_clause=EmergencyClause(
            present=has_emergency_clause(text), text_checked=bool(text and text.strip())
        ),
        advisory_cues=cues,
        committee=committee,
    )
