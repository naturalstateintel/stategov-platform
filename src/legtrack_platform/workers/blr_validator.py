"""Deterministic validation of ArkLeg (BLR) chamber actions before publication.

ZERO language models. Each bill's chronological action history is replayed
through a small Arkansas legislative state machine (where the bill sits, whether
it is in committee, which chambers passed it, whether it reached a terminal
state, which amendments exist). An incoming action that contradicts that state
is a suspect clerk entry (typically a typo'd bill number on the floor journal):

- BLR-01 chamber possession: a floor vote or committee action in chamber X
  while the bill sits in the other chamber.
- BLR-02 floor-from-committee leap: a third-reading pass/fail while the bill is
  still in committee, with no intervening return, withdrawal or rules
  suspension.
- BLR-03 vote math: a recorded roll call whose total exceeds the chamber
  (Senate 35, House 100) or whose tally contradicts the action text (passed
  below a simple majority, failed with a three-quarters supermajority).
- BLR-04 terminal resurrection: an action after enactment, withdrawal or death
  that is not an expunge, reconsideration, veto, override or recall.
- BLR-05 enactment without passage in both chambers.
- BLR-06 phantom amendment: the action names an amendment the amendments feed
  does not have for that bill. One poll of grace before quarantine, because the
  amendments file can lag the actions file.
- BLR-07 temporal sanity: dated before the bill was introduced (less one day)
  or after tomorrow (America/Chicago).

BLR-08 (metadata mutation) lives in `guard_bill_metadata`, called from
`_ingest_bills`. BLR-09 (targeted correction versus truncation) lives in
`action_completeness.py`.

Shadow mode is the default: findings are always recorded as anomalies, but
rows are withheld from rollups, timelines and alerts only when
BLR_QUARANTINE_ENABLED is on. Operators release or withhold individual rows
with the `approve_quarantined` and `suppress_action` editorial overlays.

Backtest (read only): `python -m legtrack_platform.workers.blr_validator --backtest`.
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings

logger = logging.getLogger(__name__)

AR_TZ = ZoneInfo("America/Chicago")
ANOMALY_RULE = "blr_action_quarantine"
METADATA_RULE = "blr_metadata_guard"

# Statuses a bill_actions row can carry. Only VISIBLE rows feed rollups,
# timelines and alerts.
CLEAN, QUARANTINED, SUPPRESSED, APPROVED = "clean", "quarantined", "suppressed", "approved"
VISIBLE_STATUSES = (CLEAN, APPROVED)

# Quarantine ledger statuses (bill_action_quarantine.status).
GRACE, FLAGGED, HELD, RECONCILED, CLEARED = "grace", "flagged", "quarantined", "reconciled", "cleared"
OPEN_LEDGER = (GRACE, FLAGGED, HELD)

CHAMBER_SIZE = {"H": 100, "S": 35}
# Simple majority, two-thirds, three-quarters of the elected membership.
THRESHOLDS = {"H": (51, 67, 75), "S": (18, 24, 27)}
CHAMBER_NAME = {"H": "House", "S": "Senate"}

# ---------------------------------------------------------------------------
# Action classification. ArkLeg codes are reused across chambers and the Z1
# catch-all covers unrelated motions, so classify on the text.
# ---------------------------------------------------------------------------

_RECOVERY = re.compile(r"expunge|reconsider|reconsidera|veto|override|recall|as requested", re.I)
_RECEIVED = re.compile(r"\breceived from the (house|senate)\b", re.I)
_RETURNED_FROM = re.compile(r"\breturned from (?:the )?(house|senate)\b", re.I)
_RETURNED_TO = re.compile(r"\breturned to (?:the )?(house|senate)\b", re.I)
_TRANSMITTED_TO = re.compile(r"\btransmitted to the (house|senate)\b", re.I)
_FROM_GOVERNOR = re.compile(r"\bfrom (?:the )?governor\b", re.I)
_HOLD = re.compile(r"\bhold \S+ in the (house|senate)\b.*motion carried", re.I)
_CARRIED = re.compile(r"motion carried", re.I)
_RETURN_PASSED = re.compile(r"\breturned (?P<dir>to|from) (?:the )?(?P<ch>house|senate) as (?:passed|adopted|concurred)", re.I)
_TERMINAL_FOLLOWUP = re.compile(
    r"recommended for study in the interim|sine die|\bdied\b|\bis now act\b"
    r"|delivered to the secretary of state|received unanimous support",
    re.I,
)
_REFERRED = re.compile(
    r"\b(?:re-?referred|referred|transfers?) to (?:the )?(?P<target>.*)$|recommended for study in the interim",
    re.I,
)
_TO_CALENDAR = re.compile(r"\bcalendar\b", re.I)
_LEAVES_COMMITTEE = re.compile(
    r"returned by (?:the )?committee|withdrawn from committee|from committee\. motion carried"
    r"|placed on (?:the )?(?:second|2nd) reading|placed on the calendar|^rules suspended"
    r"|committee of the whole|extract",
    re.I,
)
_THIRD_READING = re.compile(r"\bread (?:the )?third time\b", re.I)
_PASSED = re.compile(r"\b(?:passed|concurred in|adopted)\b", re.I)
_FAILED = re.compile(r"\bfail(?:ed)?\b", re.I)
_ADOPTED_RESOLUTION = re.compile(r"^(?:read and adopted|read the third time and adopted)", re.I)
_TO_GOVERNOR = re.compile(
    r"delivered to (?:the )?governor|transmitted to the governor|delivered to the secretary of state"
    r"|approved by the governor|signed by the governor|\bis now act\b|\bbecomes? act\b|\bbecame act\b",
    re.I,
)
_ENACTED = re.compile(r"\bis now act\b|\bbecomes? act\b|\bbecame act\b|delivered to the secretary of state", re.I)
_WITHDRAWN = re.compile(r"withdrawn by (?:the )?author", re.I)
_DIED = re.compile(r"\bdied\b|sine die adjournment", re.I)
_VETOED = re.compile(r"(?<!line-item )\bvetoed\b", re.I)
_AMENDMENT_REF = re.compile(
    r"(?:(?P<chamber>house|senate)\s+)?amendment(?:s)?\s*(?:no\.?|#)?\s*(?P<nums>\d+(?:\s*(?:,|&|and)\s*\d+)*)"
    r"|as amended,?\s*(?:#|amendment\s*#?)?\s*(?P<nums2>\d+(?:\s*(?:,|&|and)\s*\d+)*)"
    r"|(?:do pass as amended|concur in (?P<chamber3>house|senate) amendments?)\s*(?:#|no\.?)?\s*(?P<nums3>\d+(?:\s*(?:,|&|and)\s*\d+)*)",
    re.I,
)
_NUMBER = re.compile(r"\d+")


def _named_chamber(word: str) -> str:
    return "H" if word.lower() == "house" else "S"


def _other(chamber: str) -> str:
    return "S" if chamber == "H" else "H"


@dataclass(frozen=True)
class Tags:
    """What an action does, from its text and acting chamber."""

    moves_to: str | None = None  # chamber the bill now sits in
    # "Returned to the House as passed" on a Senate row. Clerks also post this
    # wording when the bill comes BACK from the named chamber, so the state
    # machine resolves it against which chamber passed the bill last.
    returned_to: str | None = None
    refers: bool = False  # sent to a committee
    to_calendar: bool = False  # referred or transferred to a calendar
    leaves_committee: bool = False
    third_reading: bool = False
    floor_passed: bool = False
    floor_failed: bool = False
    adopted_resolution: bool = False
    to_governor: bool = False
    enacted: bool = False
    withdrawn: bool = False
    died: bool = False
    vetoed: bool = False
    recovery: bool = False
    terminal_followup: bool = False
    committee_action: bool = False
    passes: tuple[str, ...] = ()
    # (owner chamber, number, loose). A loose reference ("as amended # 1" in
    # a return message) may name either chamber's amendment.
    amendments: tuple[tuple[str, str, bool], ...] = ()


def classify(description: str | None, chamber: str | None) -> Tags:
    d = " ".join((description or "").split())
    tags: dict[str, Any] = {}
    governor = bool(_FROM_GOVERNOR.search(d))
    if m := _RECEIVED.search(d):
        tags["moves_to"] = chamber or _other(_named_chamber(m.group(1)))
    elif m := _RETURNED_TO.search(d):
        if chamber and _named_chamber(m.group(1)) != chamber and _RETURN_PASSED.search(d):
            tags["returned_to"] = _named_chamber(m.group(1))
        else:
            tags["moves_to"] = _named_chamber(m.group(1))
    elif (m := _RETURNED_FROM.search(d)) and not re.search(r"returned by", d, re.I):
        tags["moves_to"] = chamber or _other(_named_chamber(m.group(1)))
    elif m := _TRANSMITTED_TO.search(d):
        tags["moves_to"] = _named_chamber(m.group(1))
    if governor and chamber:
        tags["moves_to"] = chamber
    if m := _HOLD.search(d):
        tags["moves_to"] = _named_chamber(m.group(1))
    elif _RECOVERY.search(d) and _CARRIED.search(d) and chamber:
        # A carried expunge or reconsideration puts the bill back before the
        # chamber that took it.
        tags["moves_to"] = chamber
    if (m := _REFERRED.search(d)) and not re.search(r"returned by", d, re.I):
        target = m.group("target") or ""
        if _TO_CALENDAR.search(target) and not re.search(r"committee", target, re.I):
            tags["to_calendar"] = True
        else:
            tags["refers"] = True
    if _LEAVES_COMMITTEE.search(d):
        tags["leaves_committee"] = True
    if _THIRD_READING.search(d):
        tags["third_reading"] = True
        if _FAILED.search(d):
            tags["floor_failed"] = True
        elif _PASSED.search(d):
            tags["floor_passed"] = True
    if _ADOPTED_RESOLUTION.search(d):
        tags["adopted_resolution"] = True
    if _TO_GOVERNOR.search(d) and not governor:
        tags["to_governor"] = True
    if _ENACTED.search(d):
        tags["enacted"] = True
    if _WITHDRAWN.search(d):
        tags["withdrawn"] = True
    if _DIED.search(d) and not re.search(r"\bnot\b", d, re.I):
        tags["died"] = True
    if _VETOED.search(d):
        tags["vetoed"] = True
    if _RECOVERY.search(d):
        tags["recovery"] = True
    if _TERMINAL_FOLLOWUP.search(d):
        tags["terminal_followup"] = True
    passes: list[str] = []
    if chamber and (
        (tags.get("third_reading") and tags.get("floor_passed"))
        or tags.get("adopted_resolution")
        or re.search(r"\bconcurred in\b", d, re.I)
    ):
        passes.append(chamber)
    if (m := _RETURN_PASSED.search(d)) and m.group("dir").lower() == "from":
        passes.append(_named_chamber(m.group("ch")))
    tags["passes"] = tuple(dict.fromkeys(passes))
    if tags.get("refers") or re.search(r"returned by (?:the )?committee", d, re.I):
        tags["committee_action"] = True
    refs: list[tuple[str, str, bool]] = []
    # "Returned from Senate as passed, as amended # 1" names Senate amendments
    # on a House row. "Returned to the House as passed as amended # 1" on a
    # Senate row names Senate amendments.
    returned_from = _RETURNED_FROM.search(d)
    default_owner = _named_chamber(returned_from.group(1)) if returned_from else chamber
    for m in _AMENDMENT_REF.finditer(d):
        named = m.group("chamber") or m.group("chamber3")
        nums = m.group("nums") or m.group("nums2") or m.group("nums3") or ""
        owner = _named_chamber(named) if named else default_owner
        if owner is None:
            continue
        loose = bool(m.group("nums2"))
        refs.extend((owner, n.lstrip("0") or "0", loose) for n in _NUMBER.findall(nums))
    tags["amendments"] = tuple(dict.fromkeys(refs))
    return Tags(**tags)


# ---------------------------------------------------------------------------
# State machine
# ---------------------------------------------------------------------------


@dataclass
class BillState:
    location_chamber: str
    stage: str = "filed"
    in_committee: bool = False
    terminal_state: str | None = None
    passed_house: bool = False
    passed_senate: bool = False
    last_passed: str | None = None
    known_amendments: frozenset[tuple[str, str]] = frozenset()

    def snapshot(self) -> dict[str, Any]:
        return {
            "location_chamber": self.location_chamber,
            "stage": self.stage,
            "in_committee": self.in_committee,
            "terminal_state": self.terminal_state,
            "passed_house": self.passed_house,
            "passed_senate": self.passed_senate,
            "known_amendments": sorted(f"{c}{n}" for c, n in self.known_amendments),
        }

    def passed(self, chamber: str) -> None:
        self.last_passed = chamber
        if chamber == "H":
            self.passed_house = True
        elif chamber == "S":
            self.passed_senate = True


@dataclass(frozen=True)
class BillInfo:
    id: Any
    measure: str  # "SB10"
    session_code: str
    chamber: str  # originating chamber
    bill_type: str  # B, R, CR, JR, MR, CMR
    introduced_date: date | None = None


@dataclass(frozen=True)
class Vote:
    yeas: int
    nays: int
    present: int = 0
    non_voting: int = 0
    excused: int = 0

    @property
    def total(self) -> int:
        return self.yeas + self.nays + self.present + self.non_voting + self.excused


@dataclass
class Finding:
    rule: str
    detail: str
    action: Mapping[str, Any]
    prior_state: dict[str, Any]
    candidate_bills: list[str] = field(default_factory=list)
    grace: bool = False


def single_chamber(bill: BillInfo) -> bool:
    """Simple and memorial resolutions are decided by one chamber."""
    return bill.bill_type in ("R", "MR")


def _sort_key(row: Mapping[str, Any]) -> tuple:
    return (row["action_date"], row.get("sequence") or 0)


def _local_day(stamp: datetime) -> date:
    if stamp.tzinfo is None:
        stamp = stamp.replace(tzinfo=UTC)
    return stamp.astimezone(AR_TZ).date()


def check_action(
    bill: BillInfo,
    state: BillState,
    row: Mapping[str, Any],
    tags: Tags,
    *,
    vote: Vote | None,
    now: datetime,
) -> tuple[str, str] | None:
    """Return (rule, detail) for the first rule the action breaks, else None."""
    chamber = row.get("chamber")
    stamp = row["action_date"]
    # BLR-07 first: a row dated outside the bill's life says nothing reliable.
    if bill.introduced_date and _local_day(stamp) < bill.introduced_date - timedelta(days=1):
        return "BLR-07", f"dated {_local_day(stamp)} before introduction on {bill.introduced_date}"
    if stamp > now + timedelta(days=1):
        return "BLR-07", f"dated {stamp.isoformat()} more than a day in the future"
    floor_vote = tags.third_reading and (tags.floor_passed or tags.floor_failed)
    if state.terminal_state and not tags.recovery and not tags.terminal_followup:
        return "BLR-04", f"action after the bill {state.terminal_state}"
    if (
        chamber in ("H", "S")
        and tags.moves_to is None
        and tags.returned_to is None
        and (floor_vote or tags.committee_action)
        and chamber != state.location_chamber
    ):
        return "BLR-01", (
            f"{CHAMBER_NAME[chamber]} {'floor vote' if floor_vote else 'committee action'} "
            f"while the bill is in the {CHAMBER_NAME[state.location_chamber]}"
        )
    if floor_vote and state.in_committee and not tags.leaves_committee:
        return "BLR-02", "third reading while the bill is still in committee"
    if vote is not None and chamber in CHAMBER_SIZE:
        size = CHAMBER_SIZE[chamber]
        majority, _two_thirds, three_quarters = THRESHOLDS[chamber]
        if vote.total > size:
            return "BLR-03", f"roll call totals {vote.total}, above the {size}-member {CHAMBER_NAME[chamber]}"
        if tags.floor_passed and vote.yeas < majority:
            return "BLR-03", f"passed with {vote.yeas} yeas, below the {majority}-vote majority"
        if tags.floor_failed and vote.yeas >= three_quarters:
            return "BLR-03", f"failed with {vote.yeas} yeas, at or above three quarters ({three_quarters})"
    if tags.to_governor and not single_chamber(bill) and not (state.passed_house and state.passed_senate):
        missing = [CHAMBER_NAME[c] for c, ok in (("H", state.passed_house), ("S", state.passed_senate)) if not ok]
        return "BLR-05", f"sent toward enactment without passage in the {' and '.join(missing)}"
    numbers = {n for _c, n in state.known_amendments}
    phantom = [
        f"{c}{n}" for c, n, loose in tags.amendments
        if (n not in numbers if loose else (c, n) not in state.known_amendments)
    ]
    if phantom:
        return "BLR-06", f"references amendment {', '.join(phantom)} not in the amendments feed"
    return None


def apply_action(bill: BillInfo, state: BillState, row: Mapping[str, Any], tags: Tags) -> None:
    chamber = row.get("chamber") or state.location_chamber
    moves_to = tags.moves_to
    if tags.returned_to:
        # The named chamber just passed it: this row is the receipt echo.
        moves_to = chamber if state.last_passed == tags.returned_to else tags.returned_to
    if moves_to:
        tags = replace(tags, moves_to=moves_to)
    if tags.moves_to:
        if tags.moves_to != state.location_chamber:
            state.in_committee = False
        state.location_chamber = tags.moves_to
        state.stage = f"in_{CHAMBER_NAME[tags.moves_to].lower()}"
    if tags.to_calendar or tags.leaves_committee:
        state.in_committee = False
        state.stage = "calendar"
    if tags.refers:
        state.in_committee = True
        state.stage = "committee"
    for passed_in in tags.passes:
        state.passed(passed_in)
    if tags.third_reading and tags.floor_passed:
        state.in_committee = False
        state.stage = f"passed_{CHAMBER_NAME.get(chamber, chamber).lower()}"
    if tags.adopted_resolution and single_chamber(bill):
        state.terminal_state = "enacted"
    if tags.recovery and state.terminal_state in ("withdrawn", "died", "failed"):
        state.terminal_state = None
    if tags.vetoed:
        state.terminal_state = "vetoed"
    if tags.enacted and state.terminal_state == "vetoed" and not tags.recovery:
        pass  # a vetoed bill is filed with the Secretary of State, not enacted
    elif tags.enacted:
        state.terminal_state = "enacted"
        state.stage = "enacted"
    elif tags.withdrawn:
        state.terminal_state = "withdrawn"
    elif tags.died:
        state.terminal_state = "died"
    if tags.recovery and state.terminal_state == "vetoed" and re.search(r"override", row.get("action_description") or "", re.I):
        state.terminal_state = None


def initial_state(bill: BillInfo, amendments: Iterable[tuple[str, str]]) -> BillState:
    return BillState(location_chamber=bill.chamber or "H", known_amendments=frozenset(amendments))


@dataclass
class Replay:
    findings: dict[Any, Finding]
    states: list[tuple[datetime, BillState]]


def replay_bill(
    bill: BillInfo,
    actions: Sequence[Mapping[str, Any]],
    *,
    amendments: Iterable[tuple[str, str]] = (),
    votes: Mapping[tuple[str, str], Vote] | None = None,
    now: datetime | None = None,
    approved: frozenset = frozenset(),
    suppressed: frozenset = frozenset(),
    stop_before: datetime | None = None,
) -> Replay:
    """Replay one bill. Findings are keyed by action id (or list index).

    A suspect action does not change the state, so a typo'd vote cannot make
    the wrong bill look passed. Approved actions are applied and never
    flagged; suppressed actions are skipped.
    """
    now = now or datetime.now(UTC)
    votes = votes or {}
    state = initial_state(bill, amendments)
    findings: dict[Any, Finding] = {}
    history: list[tuple[datetime, BillState]] = []
    for index, row in enumerate(sorted(actions, key=_sort_key)):
        if stop_before is not None and row["action_date"] >= stop_before:
            break
        key = row.get("id", index)
        if key in suppressed:
            continue
        tags = classify(row.get("action_description"), row.get("chamber"))
        vote = votes.get((row.get("chamber") or "", row.get("arkleg_rcs") or "")) if row.get("arkleg_rcs") else None
        verdict = None if key in approved else check_action(bill, state, row, tags, vote=vote, now=now)
        if verdict is not None:
            rule, detail = verdict
            findings[key] = Finding(rule, detail, row, state.snapshot())
            continue
        apply_action(bill, state, row, tags)
        history.append((row["action_date"], replace(state)))
    return Replay(findings, history)


# ---------------------------------------------------------------------------
# Candidate bills: "SB10" for a vote that belongs to "SB100".
# ---------------------------------------------------------------------------

CANDIDATE_LIMIT = 5
_MEASURE = re.compile(r"^(?P<prefix>[A-Z]+)(?P<number>\d+)$")


def _edit_distance_one(a: str, b: str) -> bool:
    if a == b or abs(len(a) - len(b)) > 1:
        return False
    if len(a) == len(b):
        return sum(x != y for x, y in zip(a, b, strict=True)) == 1
    short, long_ = (a, b) if len(a) < len(b) else (b, a)
    return any(long_[:i] + long_[i + 1 :] == short for i in range(len(long_)))


def similar_measures(measure: str, measures: Iterable[str]) -> list[str]:
    m = _MEASURE.match(measure or "")
    if not m:
        return []
    out = []
    for other in measures:
        o = _MEASURE.match(other)
        if o and o.group("prefix") == m.group("prefix") and _edit_distance_one(m.group("number"), o.group("number")):
            out.append(other)
    return sorted(out, key=lambda s: (len(s), s))


def candidate_bills(
    finding: Finding,
    bill: BillInfo,
    session_bills: Mapping[str, BillInfo],
    actions_by_bill: Mapping[Any, Sequence[Mapping[str, Any]]],
    amendments_by_bill: Mapping[Any, Iterable[tuple[str, str]]],
    *,
    now: datetime,
) -> list[str]:
    """Similar bill numbers whose own state accepts the suspect action.

    A candidate must sit where the action says, and must not already carry an
    equivalent action (same code and chamber) that local day: the bill the
    clerk meant is the one missing this row.
    """
    row = finding.action
    tags = classify(row.get("action_description"), row.get("chamber"))
    day = _local_day(row["action_date"])
    out = []
    for measure in similar_measures(bill.measure, session_bills):
        other = session_bills[measure]
        own = actions_by_bill.get(other.id, ())
        if any(
            a.get("action_code") == row.get("action_code") and a.get("chamber") == row.get("chamber")
            and _local_day(a["action_date"]) == day
            for a in own
        ):
            continue
        prior = replay_bill(
            other,
            own,
            amendments=amendments_by_bill.get(other.id, ()),
            now=now,
            stop_before=row["action_date"],
        )
        state = prior.states[-1][1] if prior.states else initial_state(other, amendments_by_bill.get(other.id, ()))
        verdict = check_action(other, state, row, tags, vote=None, now=now)
        if verdict is None:
            out.append(measure)
    return out[:CANDIDATE_LIMIT]


# ---------------------------------------------------------------------------
# Session-level validation (pure)
# ---------------------------------------------------------------------------


def validate(
    bills: Mapping[Any, BillInfo],
    actions: Sequence[Mapping[str, Any]],
    *,
    amendments_by_bill: Mapping[Any, Iterable[tuple[str, str]]] | None = None,
    votes_by_bill: Mapping[Any, Mapping[tuple[str, str], Vote]] | None = None,
    now: datetime | None = None,
    approved: frozenset = frozenset(),
    suppressed: frozenset = frozenset(),
) -> dict[Any, Finding]:
    """Validate every action. Returns findings keyed by action id."""
    now = now or datetime.now(UTC)
    amendments_by_bill = amendments_by_bill or {}
    votes_by_bill = votes_by_bill or {}
    by_bill: dict[Any, list[Mapping[str, Any]]] = defaultdict(list)
    for row in actions:
        by_bill[row["bill_id"]].append(row)
    by_session: dict[str, dict[str, BillInfo]] = defaultdict(dict)
    for info in bills.values():
        by_session[info.session_code][info.measure] = info
    findings: dict[Any, Finding] = {}
    for bill_id, rows in by_bill.items():
        bill = bills.get(bill_id)
        if bill is None:
            continue
        result = replay_bill(
            bill, rows,
            amendments=amendments_by_bill.get(bill_id, ()),
            votes=votes_by_bill.get(bill_id),
            now=now, approved=approved, suppressed=suppressed,
        )
        for key, finding in result.findings.items():
            if finding.rule in ("BLR-01", "BLR-02"):
                finding.candidate_bills = candidate_bills(
                    finding, bill, by_session[bill.session_code], by_bill, amendments_by_bill, now=now,
                )
            findings[key] = finding
    return findings


# ---------------------------------------------------------------------------
# DB integration
# ---------------------------------------------------------------------------


def _jsonable(value: Any) -> Any:
    return json.loads(json.dumps(value, default=str))


def suspect_row(bill: BillInfo, row: Mapping[str, Any]) -> dict[str, Any]:
    return _jsonable({
        "action_id": row.get("id"),
        "bill": bill.measure,
        "session": bill.session_code,
        "action_date": row.get("action_date"),
        "chamber": row.get("chamber"),
        "action_code": row.get("action_code"),
        "action_description": row.get("action_description"),
        "arkleg_rcs": row.get("arkleg_rcs"),
    })


async def load_context(db: AsyncSession, session_ids: Sequence[Any]) -> tuple[
    dict[Any, BillInfo], dict[Any, set[tuple[str, str]]], dict[Any, dict[tuple[str, str], Vote]]
]:
    params = {"sids": list(session_ids)}
    bills = {
        r["id"]: BillInfo(r["id"], r["bill_id"], r["code"], r["chamber"], r["bill_type"], r["introduced_date"])
        for r in (await db.execute(text("""
            SELECT b.id, b.bill_id, s.code, b.chamber, b.bill_type, b.introduced_date
            FROM bills b JOIN sessions s ON s.id = b.session_id
            WHERE s.id = ANY(CAST(:sids AS uuid[]))
        """), params)).mappings()
    }
    amendments: dict[Any, set[tuple[str, str]]] = defaultdict(set)
    for r in (await db.execute(text("""
        SELECT a.bill_id, a.chamber, a.amendment_number FROM amendments a
        JOIN bills b ON b.id = a.bill_id WHERE b.session_id = ANY(CAST(:sids AS uuid[]))
    """), params)).mappings():
        if r["chamber"]:
            amendments[r["bill_id"]].add((r["chamber"], str(r["amendment_number"]).lstrip("0") or "0"))
    votes: dict[Any, dict[tuple[str, str], Vote]] = defaultdict(dict)
    for r in (await db.execute(text("""
        SELECT r.bill_id, r.chamber, r.arkleg_rcs, r.yeas, r.nays, r.present, r.non_voting, r.excused
        FROM roll_call_votes r JOIN bills b ON b.id = r.bill_id
        WHERE b.session_id = ANY(CAST(:sids AS uuid[]))
    """), params)).mappings():
        votes[r["bill_id"]][(r["chamber"], r["arkleg_rcs"])] = Vote(
            r["yeas"], r["nays"], r["present"], r["non_voting"], r["excused"]
        )
    return bills, amendments, votes


async def moderation(db: AsyncSession, action_ids: Sequence[Any]) -> tuple[frozenset, frozenset]:
    """Active `approve_quarantined` and `suppress_action` overlays by action id."""
    if not action_ids:
        return frozenset(), frozenset()
    rows = (await db.execute(text("""
        SELECT target_id, overlay_kind FROM editorial_overlays
        WHERE target_type = 'bill_action' AND status = 'active'
          AND overlay_kind IN ('approve_quarantined','suppress_action')
          AND (expires_at IS NULL OR expires_at > now())
          AND target_id = ANY(CAST(:ids AS uuid[]))
    """), {"ids": list(action_ids)})).all()
    approved = frozenset(t for t, k in rows if k == "approve_quarantined")
    suppressed = frozenset(t for t, k in rows if k == "suppress_action")
    return approved, suppressed


def quarantine_enabled() -> bool:
    return bool(get_settings().blr_quarantine_enabled)


async def validate_incoming(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    session_ids: Sequence[Any],
    *,
    now: datetime | None = None,
) -> list[dict[str, Any]]:
    """Stamp `validation_status` on every incoming row and keep the ledger.

    Runs after action identity reuse (rows carry their UUIDs) and before the
    insert, the status/disposition rollups and alert emission. Always records
    findings; withholds rows only when BLR_QUARANTINE_ENABLED.
    """
    now = now or datetime.now(UTC)
    live = quarantine_enabled()
    bills, amendments, votes = await load_context(db, session_ids)
    ids = [row["id"] for row in rows]
    approved, suppressed = await moderation(db, ids)
    findings = validate(
        bills, rows, amendments_by_bill=amendments, votes_by_bill=votes,
        now=now, approved=approved, suppressed=suppressed,
    )
    ledger = {
        r["action_id"]: r
        for r in (await db.execute(text("""
            SELECT q.* FROM bill_action_quarantine q JOIN bills b ON b.id = q.bill_id
            WHERE b.session_id = ANY(CAST(:sids AS uuid[])) AND q.status IN ('grace','flagged','quarantined')
        """), {"sids": list(session_ids)})).mappings()
    }
    present = set(ids)
    stamped = []
    counts: Counter[str] = Counter()
    for row in rows:
        status = CLEAN
        key = row["id"]
        if key in suppressed:
            status = SUPPRESSED
        elif key in approved:
            status = APPROVED
        elif (finding := findings.get(key)) is not None:
            prior = ledger.get(key)
            in_grace = finding.rule == "BLR-06" and prior is None
            ledger_status = GRACE if in_grace else (HELD if live else FLAGGED)
            counts[finding.rule] += 1
            await _record(db, bills[row["bill_id"]], finding, ledger_status, prior, now=now)
            if ledger_status == HELD:
                status = QUARANTINED
        stamped.append({**row, "validation_status": status})
    # Ledger rows whose action vanished from the feed were corrected at the
    # source (auto-reconciled). Rows still present but no longer suspect
    # (the amendment arrived, the history was fixed) are cleared.
    vanished = [k for k in ledger if k not in present]
    released = [k for k in ledger if k in present and k in approved]
    withheld = [k for k in ledger if k in present and k in suppressed]
    cleared = [k for k in ledger if k in present and k not in findings and k not in approved and k not in suppressed]
    if vanished:
        await resolve(db, vanished, RECONCILED, "row no longer in the source feed", now=now)
    if released:
        await resolve(db, released, APPROVED, "approve_quarantined overlay", now=now)
    if withheld:
        await resolve(db, withheld, SUPPRESSED, "suppress_action overlay", now=now)
    if cleared:
        await resolve(db, cleared, CLEARED, "row no longer breaks a rule", now=now)
    if counts or vanished or cleared:
        logger.warning(
            "blr_validator: %s findings=%s reconciled=%d cleared=%d",
            "live" if live else "shadow", dict(sorted(counts.items())), len(vanished), len(cleared),
        )
    return stamped


async def _record(
    db: AsyncSession, bill: BillInfo, finding: Finding, status: str, prior: Mapping | None, *, now: datetime,
) -> None:
    row = finding.action
    suspect = suspect_row(bill, row)
    if prior is not None:
        await db.execute(text("""
            UPDATE bill_action_quarantine SET status = :status, polls_seen = polls_seen + 1,
                last_seen_at = :now, rule = :rule, detail = :detail
            WHERE action_id = :id AND status IN ('grace','flagged','quarantined')
        """), {"status": status, "now": now, "rule": finding.rule, "detail": finding.detail, "id": row["id"]})
        if prior["status"] != GRACE or status == GRACE:
            return
    anomaly_id = None
    if status != GRACE:
        anomaly_id = await db.scalar(text("""
            INSERT INTO anomalies (jurisdiction, rule, payload)
            VALUES ('AR', :rule, CAST(:payload AS jsonb)) RETURNING id
        """), {"rule": ANOMALY_RULE, "payload": json.dumps(_jsonable({
            "blr_rule": finding.rule,
            "detail": finding.detail,
            "mode": "live" if status == HELD else "shadow",
            # The anomaly feed resolves payload bill_id as a measure number.
            "bill_id": bill.measure,
            "bill_uuid": bill.id,
            "session": bill.session_code,
            "suspect_row": suspect,
            "prior_state": finding.prior_state,
            "candidate_bills": finding.candidate_bills,
        }))})
    if prior is not None:
        await db.execute(text(
            "UPDATE bill_action_quarantine SET anomaly_id = :aid WHERE action_id = :id AND status IN ('grace','flagged','quarantined')"
        ), {"aid": anomaly_id, "id": row["id"]})
        return
    await db.execute(text("""
        INSERT INTO bill_action_quarantine
            (action_id, bill_id, rule, detail, status, suspect_row, prior_state, candidate_bills,
             anomaly_id, first_seen_at, last_seen_at)
        VALUES (:id, :bill, :rule, :detail, :status, CAST(:suspect AS jsonb), CAST(:prior AS jsonb),
                CAST(:candidates AS jsonb), :aid, :now, :now)
    """), {
        "id": row["id"], "bill": bill.id, "rule": finding.rule, "detail": finding.detail,
        "status": status, "suspect": json.dumps(suspect), "prior": json.dumps(_jsonable(finding.prior_state)),
        "candidates": json.dumps(finding.candidate_bills), "aid": anomaly_id, "now": now,
    })


async def resolve(db: AsyncSession, action_ids: Sequence[Any], status: str, why: str, *, now: datetime) -> None:
    """Close open ledger rows. Used for auto-reconciliation after a source fix."""
    if not action_ids:
        return
    await db.execute(text("""
        UPDATE bill_action_quarantine SET status = :status, resolution = :why, resolved_at = :now
        WHERE action_id = ANY(CAST(:ids AS uuid[])) AND status IN ('grace','flagged','quarantined')
    """), {"status": status, "why": why, "now": now, "ids": list(action_ids)})


async def restamp_bills(db: AsyncSession, bill_ids: Sequence[Any]) -> None:
    """Recompute validation_status from overlays and the open ledger.

    Used when an operator acts between polls (between sessions the actions
    file is empty, so no poll would ever restamp).
    """
    await db.execute(text("""
        UPDATE bill_actions ba SET validation_status = CASE
            WHEN EXISTS (SELECT 1 FROM editorial_overlays o WHERE o.target_id = ba.id
                AND o.target_type = 'bill_action' AND o.overlay_kind = 'suppress_action'
                AND o.status = 'active' AND (o.expires_at IS NULL OR o.expires_at > now()))
                THEN 'suppressed'
            WHEN EXISTS (SELECT 1 FROM editorial_overlays o WHERE o.target_id = ba.id
                AND o.target_type = 'bill_action' AND o.overlay_kind = 'approve_quarantined'
                AND o.status = 'active' AND (o.expires_at IS NULL OR o.expires_at > now()))
                THEN 'approved'
            WHEN EXISTS (SELECT 1 FROM bill_action_quarantine q WHERE q.action_id = ba.id
                AND q.status = 'quarantined')
                THEN 'quarantined'
            ELSE 'clean' END
        WHERE ba.bill_id = ANY(CAST(:ids AS uuid[]))
    """), {"ids": list(bill_ids)})


async def refresh_rollups(db: AsyncSession, bill_ids: Sequence[Any]) -> None:
    """Re-derive bills.status, last_action_date and disposition for AR bills."""
    from .arkleg_ingester import _refresh_bill_disposition, _refresh_bill_status

    session_ids = list((await db.execute(text("""
        SELECT DISTINCT b.session_id FROM bills b JOIN sessions s ON s.id = b.session_id
        WHERE b.id = ANY(CAST(:ids AS uuid[])) AND s.jurisdiction = 'AR'
    """), {"ids": list(bill_ids)})).scalars())
    if not session_ids:
        return
    # The latest-action rollup is an inner join: clear bills left with no
    # visible action first.
    await db.execute(text("""
        UPDATE bills b SET status = NULL, last_action_date = NULL
        WHERE b.id = ANY(CAST(:ids AS uuid[]))
          AND NOT EXISTS (SELECT 1 FROM bill_actions ba WHERE ba.bill_id = b.id
                          AND ba.validation_status IN ('clean','approved'))
    """), {"ids": list(bill_ids)})
    await _refresh_bill_status(db, session_ids=session_ids)
    await _refresh_bill_disposition(db, session_ids=session_ids)


async def apply_moderation(db: AsyncSession, kind: str, target_type: str, target_id: Any) -> None:
    """Make a suppress/approve overlay (or its revocation) take effect now."""
    if kind not in ("suppress_action", "approve_quarantined") or target_type != "bill_action":
        return
    bill_id = await db.scalar(text("SELECT bill_id FROM bill_actions WHERE id = :id"), {"id": target_id})
    if bill_id is None:
        return
    now = datetime.now(UTC)
    status = await db.scalar(text("""
        SELECT overlay_kind FROM editorial_overlays WHERE target_id = :id AND target_type = 'bill_action'
          AND overlay_kind IN ('suppress_action','approve_quarantined') AND status = 'active'
          AND (expires_at IS NULL OR expires_at > now())
        ORDER BY overlay_kind = 'suppress_action' DESC LIMIT 1
    """), {"id": target_id})
    if status == "suppress_action":
        await resolve(db, [target_id], SUPPRESSED, "suppress_action overlay", now=now)
    elif status == "approve_quarantined":
        await resolve(db, [target_id], APPROVED, "approve_quarantined overlay", now=now)
    await restamp_bills(db, [bill_id])
    await refresh_rollups(db, [bill_id])


async def open_quarantined_ids(db: AsyncSession, action_ids: Sequence[Any]) -> set[Any]:
    """Which of these actions are currently quarantined or flagged."""
    if not action_ids:
        return set()
    return set((await db.execute(text("""
        SELECT action_id FROM bill_action_quarantine
        WHERE action_id = ANY(CAST(:ids AS uuid[])) AND status IN ('grace','flagged','quarantined')
    """), {"ids": list(action_ids)})).scalars())


# ---------------------------------------------------------------------------
# BLR-08: bill metadata mutation guard (called from _ingest_bills)
# ---------------------------------------------------------------------------

SHRINK_LIMIT = 0.70


def metadata_mutation(
    prior: Mapping[str, Any], incoming: Mapping[str, Any], *, amended: bool,
) -> list[str]:
    """Return the fields to keep from `prior`, with the reasons logged by the caller."""
    keep = []
    for name in ("title", "subtitle"):
        old = (prior.get(name) or "").strip()
        new = (incoming.get(name) or "").strip()
        gutted = not amended and len(new) < len(old) * (1 - SHRINK_LIMIT)
        if old and (not new or gutted):
            keep.append(name)
    for name in ("chamber", "bill_type"):
        if prior.get(name) and incoming.get(name) != prior.get(name):
            keep.append(name)
    return keep


async def guard_bill_metadata(db: AsyncSession, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Preserve the prior clean title, subtitle, chamber and bill type.

    An emptied title, a title cut by more than 70% without an amendment or
    engrossment, or a changed chamber or bill type is a feed defect, not a
    legislative event. Warn, record an anomaly, keep the prior value.
    """
    if not rows:
        return rows
    keys = [(r["session_id"], r["bill_id"]) for r in rows]
    prior = {
        (r["session_id"], r["bill_id"]): r
        for r in (await db.execute(text("""
            SELECT b.id, b.session_id, b.bill_id, b.title, b.subtitle, b.chamber, b.bill_type,
                   EXISTS (SELECT 1 FROM amendments a WHERE a.bill_id = b.id)
                   OR EXISTS (SELECT 1 FROM bill_actions ba WHERE ba.bill_id = b.id
                              AND ba.action_description ~* 'engross|amend') AS amended
            FROM bills b
            WHERE (b.session_id, b.bill_id) IN (SELECT * FROM unnest(CAST(:sids AS uuid[]), CAST(:bids AS text[])))
        """), {"sids": [k[0] for k in keys], "bids": [k[1] for k in keys]})).mappings()
    }
    out = []
    for row in rows:
        old = prior.get((row["session_id"], row["bill_id"]))
        if old is None:
            out.append(row)
            continue
        keep = metadata_mutation(old, row, amended=bool(old["amended"]))
        if not keep:
            out.append(row)
            continue
        logger.warning("blr_validator: BLR-08 %s keeps prior %s", row["bill_id"], ", ".join(keep))
        await db.execute(text("""
            INSERT INTO anomalies (jurisdiction, rule, payload) VALUES ('AR', :rule, CAST(:payload AS jsonb))
        """), {"rule": METADATA_RULE, "payload": json.dumps(_jsonable({
            "blr_rule": "BLR-08",
            "bill_id": row["bill_id"],
            "bill_uuid": old["id"],
            "kept_fields": keep,
            "prior": {k: old[k] for k in keep},
            "incoming": {k: row.get(k) for k in keep},
            "evidence_key": hashlib.sha256(json.dumps(_jsonable(
                [old["id"], {k: row.get(k) for k in keep}]), sort_keys=True).encode()).hexdigest(),
        }))})
        out.append({**row, **{k: old[k] for k in keep}})
    return out


# ---------------------------------------------------------------------------
# Backtest CLI (read only)
# ---------------------------------------------------------------------------

BACKTEST_SESSIONS = ("2025R", "2026F", "2026S1")


async def backtest(db: AsyncSession, sessions: Sequence[str], *, now: datetime | None = None) -> dict[str, Any]:
    """Validate stored history without writing. Returns a report."""
    await db.execute(text("SET TRANSACTION READ ONLY"))
    sids = list((await db.execute(text(
        "SELECT id FROM sessions WHERE jurisdiction = 'AR' AND code = ANY(CAST(:codes AS text[]))"
    ), {"codes": list(sessions)})).scalars())
    bills, amendments, votes = await load_context(db, sids)
    rows = [dict(r) for r in (await db.execute(text("""
        SELECT ba.id, ba.bill_id, ba.action_date, ba.chamber, ba.action_code, ba.action_description,
               ba.sequence, ba.arkleg_rcs
        FROM bill_actions ba JOIN bills b ON b.id = ba.bill_id
        WHERE b.session_id = ANY(CAST(:sids AS uuid[]))
    """), {"sids": sids})).mappings()]
    findings = validate(bills, rows, amendments_by_bill=amendments, votes_by_bill=votes, now=now)
    return report(bills, rows, findings)


def report(bills: Mapping[Any, BillInfo], rows: Sequence[Mapping[str, Any]], findings: Mapping[Any, Finding]) -> dict[str, Any]:
    per_session: Counter[str] = Counter(bills[r["bill_id"]].session_code for r in rows if r["bill_id"] in bills)
    flagged_session: Counter[str] = Counter()
    by_rule: Counter[str] = Counter()
    examples: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for finding in findings.values():
        bill = bills[finding.action["bill_id"]]
        flagged_session[bill.session_code] += 1
        by_rule[finding.rule] += 1
        if len(examples[finding.rule]) < 50:
            examples[finding.rule].append({
                **suspect_row(bill, finding.action), "detail": finding.detail,
                "candidate_bills": finding.candidate_bills,
            })
    total = len(rows)
    return {
        "actions": total,
        "flagged": len(findings),
        "flag_rate": round(len(findings) / total, 5) if total else 0.0,
        "by_session": {s: {"actions": n, "flagged": flagged_session[s]} for s, n in sorted(per_session.items())},
        "by_rule": dict(sorted(by_rule.items())),
        "examples": dict(examples),
    }


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="blr_validator")
    parser.add_argument("--backtest", action="store_true", help="read-only dry run over stored actions")
    parser.add_argument("--sessions", default=",".join(BACKTEST_SESSIONS))
    args = parser.parse_args(argv)
    if not args.backtest:
        parser.error("only --backtest is supported from the command line")
    from ..db import session_scope

    async def run() -> dict[str, Any]:
        async with session_scope() as db:
            result = await backtest(db, [s.strip() for s in args.sessions.split(",") if s.strip()])
            await db.rollback()
            return result

    print(json.dumps(asyncio.run(run()), indent=2, default=str))


if __name__ == "__main__":
    main()
