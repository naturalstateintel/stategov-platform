"""Pure mapping helpers for the LegiScan bulk-dataset path (Mississippi).

Everything here is network-free and DB-free — `zipfile`/`json` in, plain row
dicts out — mirroring the `parse_master_list` / `version_rows` style so unit
tests need no fixtures beyond an in-memory ZIP. The orchestration (HTTP,
transactions, watermarks) lives in `ms_legiscan_ingester`.

A LegiScan dataset ZIP (getDatasetList → getDataset) is one weekly archive per
session, laid out as::

    MS/<session_name>/bill/HB1.json      == the getBill payload   {"bill": ...}
    MS/<session_name>/people/1234.json   == the getPerson payload {"person": ...}
    MS/<session_name>/vote/56789.json    == the getRollCall payload {"roll_call": ...}

Bill FULL TEXTS are not in datasets — `texts[]` carries metadata + state_link
only, which is exactly what `bill_versions` stores (MS links out; full-text
extraction is deliberately AR-only this milestone, see
`settings.version_text_jurisdictions`).
"""

from __future__ import annotations

import json
import re
import zipfile
import zlib
from collections.abc import Iterator
from datetime import date, datetime
from typing import Any
from zoneinfo import ZoneInfo

from ..bill_outcome import is_author_withdrawal
from .legiscan_versions_ingester import _parse_legiscan_date

# LegiScan history/vote dates are date-only. Anchor them at midnight CENTRAL
# (Mississippi is entirely America/Chicago, same as AR's _AR_TZ convention) —
# anchoring at UTC would render every MS date a day early in the product's
# Central-time formatter. This choice is baked into the (bill_id, action_date,
# sequence) natural key, so it must not change after the first ingest.
_MS_TZ = ZoneInfo("America/Chicago")

# LegiScan getRollCall `vote_id` -> our legislator_votes.position
# (CHECK constraint: Y / N / P / NV / E). LegiScan has no "present" concept;
# its 4=Absent maps onto our 'E' slot — for MS rows, **'E' means absent**, not
# excused (LegiScan doesn't distinguish). Kept distinct from 3=NV so the two
# assertions aren't collapsed. Caucus/discipline math only reads Y/N, so the
# label choice never feeds derived analytics.
VOTE_POSITION = {1: "Y", 2: "N", 3: "NV", 4: "E"}

# LegiScan bill `status` ids (v1.91): 1=Introduced 2=Engrossed 3=Enrolled
# 4=Passed 5=Vetoed 6=Failed.
_STATUS_PASSED = 4
_STATUS_VETOED = 5
_STATUS_FAILED = 6
_STATUS_ENROLLED = 3


# ---------------------------------------------------------------------------
# ZIP walking
# ---------------------------------------------------------------------------


def classify_dataset_entry(name: str) -> str | None:
    """Map a ZIP member path to its payload kind ('bill'|'people'|'vote').

    Classification is by the immediate parent directory, so session-name
    segments containing words like "bill" can't misclassify.
    """
    parts = [p for p in name.split("/") if p]
    if len(parts) < 2 or not name.endswith(".json"):
        return None
    folder = parts[-2].lower()
    if folder in ("bill", "people", "vote"):
        return folder
    return None


def parse_dataset_zip(
    zf: zipfile.ZipFile, kinds: tuple[str, ...] = ("bill", "people", "vote")
) -> Iterator[tuple[str, dict[str, Any]]]:
    """Yield (kind, unwrapped payload) for each JSON member, streaming.

    Unwraps the per-file envelope ({"bill": ...} / {"person": ...} /
    {"roll_call": ...}). Unreadable or shape-less members are skipped, never
    raised — one corrupt file must not sink a 4k-bill ingest (hide-not-fake:
    the bill simply re-selects next cycle because its hash never advances).
    """
    envelope_key = {"bill": "bill", "people": "person", "vote": "roll_call"}
    for name in zf.namelist():
        kind = classify_dataset_entry(name)
        if kind is None or kind not in kinds:
            continue
        try:
            with zf.open(name) as fh:
                data = json.load(fh)
        # ValueError covers JSONDecodeError AND UnicodeDecodeError (mangled
        # bytes raise the latter, which is NOT a JSONDecodeError subclass);
        # zlib.error covers member decompression failures.
        except (ValueError, OSError, zipfile.BadZipFile, zlib.error):
            continue
        payload = data.get(envelope_key[kind]) if isinstance(data, dict) else None
        if isinstance(payload, dict):
            yield kind, payload


# ---------------------------------------------------------------------------
# Bills
# ---------------------------------------------------------------------------

# These two lived in ms_legiscan_ingester originally; they moved here so the
# layering is one-way (orchestrator imports pure module, never the reverse).
# The ingester re-exports them, so existing imports/tests are unaffected.

_MEASURE_RE = re.compile(r"^\s*([A-Za-z]+)\s*0*(\d+)\s*$")


def parse_measure_number(number: str) -> tuple[str, str, int]:
    """Split a LegiScan bill `number` into (chamber, bill_type, bill_number).

    Mirrors how the AR feed stores bills (chamber 'H'/'S', bill_type the alpha
    prefix like 'HB'/'SCR', bill_number an int):

        "HB1"   -> ("H", "HB",  1)
        "SB23"  -> ("S", "SB",  23)
        "HCR101"-> ("H", "HCR", 101)
        "SJR4"  -> ("S", "SJR", 4)

    Unparseable input degrades safely (chamber '', the cleaned token as
    bill_type, number 0) rather than raising — bill_type/bill_number are NOT
    NULL, so we must always yield writable values (hide-not-fake: a bad parse
    still records the measure, it just can't be chamber-filtered).
    """
    m = _MEASURE_RE.match(number or "")
    if not m:
        token = (number or "").strip().upper()
        return "", (token[:8] or "?"), 0
    alpha = m.group(1).upper()
    chamber = alpha[0] if alpha and alpha[0] in ("H", "S") else ""
    return chamber, alpha[:8], int(m.group(2))


def bill_row(session_id: Any, number: str, title: str | None) -> dict[str, Any]:
    """Map a LegiScan measure into a `bills` upsert row (bill_id = measure no.)."""
    chamber, bill_type, bill_number = parse_measure_number(number)
    return {
        "session_id": session_id,
        "bill_id": str(number).strip(),
        "chamber": chamber,
        "bill_type": bill_type,
        "bill_number": bill_number,
        "title": (title or None),
    }


def measure_number(bill: dict[str, Any]) -> str:
    """The measure string ('HB1') from a getBill/dataset payload.

    getBill payloads (and therefore dataset bill files) carry it as
    `bill_number` — verified against a real MS dataset 2026-06-10; `number`
    exists only in getMasterListRaw entries. Fallback kept for safety.
    """
    return str(bill.get("bill_number") or bill.get("number") or "").strip()


def _history_entries(bill: dict[str, Any]) -> list[tuple[date, dict[str, Any]]]:
    """(parsed_date, entry) for each dated history item, preserving file order."""
    out: list[tuple[date, dict[str, Any]]] = []
    for h in bill.get("history") or []:
        d = _parse_legiscan_date(h.get("date"))
        if d is not None:
            out.append((d, h))
    return out


def derive_ms_disposition(
    status_id: int | None, last_action_text: str | None, sine_die: bool
) -> str:
    """LegiScan status → our coarse disposition enum (see Bill.disposition).

    The AR deriver keyword-matches ArkLeg phrasing; MS instead trusts
    LegiScan's structured `status` and falls back to the action text only to
    split Failed/sine-die deaths:

      5 Vetoed     -> vetoed
      4 Passed     -> enacted
      6 Failed     -> died_in_committee if the last action says so, else
                      died_at_sine_die
      3 Enrolled   -> pending (awaiting governor even post-adjournment; a
                      later dataset refresh flips it to 4/5)
      1/2 + "Withdrawn by author" as the last action -> withdrawn
      1/2 + sine_die -> the same died_* split (MS marks deadline deaths with
                      "Died In Committee" actions; everything else still
                      pending at adjournment died at sine die)
      otherwise    -> pending
    """
    txt = (last_action_text or "").lower()
    died = "died in committee" in txt
    status = int(status_id or 0)
    if status == _STATUS_VETOED:
        return "vetoed"
    if status == _STATUS_PASSED:
        return "enacted"
    if status == _STATUS_FAILED:
        return "died_in_committee" if died else "died_at_sine_die"
    if status == _STATUS_ENROLLED:
        return "pending"
    # LegiScan has no "withdrawn" status: a bill its author pulled stays
    # Introduced/Engrossed there. The action text says it (bill_outcome).
    if is_author_withdrawal(last_action_text):
        return "withdrawn"
    if sine_die:
        return "died_in_committee" if died else "died_at_sine_die"
    return "pending"


def bill_core_row(session_uuid: Any, bill: dict[str, Any]) -> dict[str, Any]:
    """Full-fidelity `bills` upsert row from a dataset getBill payload.

    Extends the masterlist-era `bill_row` (number/title parse) with the fields
    AR gets from its rollups: `status` = the latest history action text
    verbatim (AR convention), `introduced_date` = earliest history date,
    `last_action_date` = latest history date (midnight Central — LegiScan history
    is date-only), and `disposition` via `derive_ms_disposition` (sine_die
    read from the bill's own session block).
    """
    row = bill_row(session_uuid, measure_number(bill), bill.get("title"))
    history = _history_entries(bill)
    # Always emit every key (None when unknown): a multi-row INSERT ... VALUES
    # needs homogeneous dicts, and the upsert's excluded[] references need the
    # columns present.
    row["introduced_date"] = None
    row["last_action_date"] = None
    last_text: str | None = None
    if history:
        dates = [d for d, _ in history]
        row["introduced_date"] = min(dates)
        last_date = max(dates)
        row["last_action_date"] = datetime(
            last_date.year, last_date.month, last_date.day, tzinfo=_MS_TZ
        )
        # Latest action = max date, file order breaking same-day ties (history
        # files are chronological).
        for d, h in history:
            if d == last_date:
                last_text = (h.get("action") or "").strip() or last_text
    row["status"] = last_text
    sine_die = bool((bill.get("session") or {}).get("sine_die"))
    row["disposition"] = derive_ms_disposition(bill.get("status"), last_text, sine_die)
    return row


def action_rows(our_bill_id: Any, bill: dict[str, Any]) -> list[dict[str, Any]]:
    """`bill_actions` rows from a bill's history[].

    - `action_date` is midnight Central (LegiScan history is date-only).
    - `sequence` disambiguates same-day actions by file order — deterministic
      across re-runs, so the (bill_id, action_date, sequence) natural key is
      STABLE and the orchestrator can UPSERT instead of DELETE+INSERT. Row
      UUIDs surviving a refresh is load-bearing: the action_added alert
      dedupes on the row UUID, so churned UUIDs would re-emit a tracked
      bill's whole history every weekly dataset pull.
    - `arkleg_rcs` is always NULL: the AR vote ingester discovers work via
      `bill_actions.arkleg_rcs IS NOT NULL`, and that path must never pick up
      MS bills (MS votes arrive from the dataset's vote files instead).
    """
    rows: list[dict[str, Any]] = []
    seen: set[tuple[datetime, int]] = set()
    for d, h in _history_entries(bill):
        action_dt = datetime(d.year, d.month, d.day, tzinfo=_MS_TZ)
        seq = 0
        while (action_dt, seq) in seen:
            seq += 1
        seen.add((action_dt, seq))
        rows.append(
            {
                "bill_id": our_bill_id,
                "action_date": action_dt,
                "chamber": (h.get("chamber") or "").strip() or None,
                "action_code": None,
                "action_description": (h.get("action") or "").strip() or None,
                "sequence": seq,
                "arkleg_rcs": None,
            }
        )
    return rows


def sponsor_rows(
    our_bill_id: Any,
    sponsors: list[dict[str, Any]],
    people_index: dict[str, Any],
) -> tuple[list[dict[str, Any]], list[str]]:
    """`bill_sponsors` rows from a bill's sponsors[].

    `sponsor_type_id` 1 (Primary) -> 'primary', everything else (2=Co, 3=Joint)
    -> 'cosponsor' — exactly the AR value set, so sponsor-keyed joins (e.g. the
    voted_against_own_bill detector's sponsor_type='primary') work unchanged
    for MS. `people_index` maps str(people_id) -> legislator UUID; unresolved
    people are returned for logging, never faked.
    """
    rows: list[dict[str, Any]] = []
    unresolved: list[str] = []
    seen: set[Any] = set()
    for s in sponsors:
        pid = str(s.get("people_id") or "").strip()
        if not pid:
            continue
        lid = people_index.get(pid)
        if lid is None:
            unresolved.append(pid)
            continue
        if lid in seen:
            continue
        seen.add(lid)
        sponsor_type = (
            "primary" if int(s.get("sponsor_type_id") or 0) == 1 else "cosponsor"
        )
        rows.append(
            {
                "bill_id": our_bill_id,
                "legislator_id": lid,
                "sponsor_type": sponsor_type,
            }
        )
    return rows, unresolved


# ---------------------------------------------------------------------------
# Roll calls
# ---------------------------------------------------------------------------


def roll_call_header_row(
    our_bill_id: Any, bill_number: str, vote: dict[str, Any], state: str = "MS"
) -> dict[str, Any] | None:
    """`roll_call_votes` header from a dataset getRollCall payload.

    `arkleg_rcs` (NOT NULL, part of the natural key) holds the LegiScan
    `roll_call_id` — globally unique at LegiScan, so (bill_id, chamber, rcs)
    holds. `source_url` links to legiscan.com for provenance (MS has no ArkLeg
    equivalent; `state` selects the /MS/ vs /AR/ rollcall path). Header
    `excused` carries LegiScan's `absent` count — see VOTE_POSITION for the
    labeling caveat. Returns None when roll_call_id is missing (nothing stable
    to key on).
    """
    rcid = vote.get("roll_call_id")
    if rcid is None:
        return None
    rcid = int(rcid)
    d = _parse_legiscan_date(vote.get("date"))
    return {
        "bill_id": our_bill_id,
        "chamber": (str(vote.get("chamber") or "").strip() or "?")[:8],
        "arkleg_rcs": str(rcid),
        "vote_date": (
            datetime(d.year, d.month, d.day, tzinfo=_MS_TZ) if d else None
        ),
        "motion": (vote.get("desc") or "").strip() or None,
        "yeas": int(vote.get("yea") or 0),
        "nays": int(vote.get("nay") or 0),
        "present": 0,
        "non_voting": int(vote.get("nv") or 0),
        "excused": int(vote.get("absent") or 0),
        "source_url": f"https://legiscan.com/{state}/rollcall/{bill_number}/id/{rcid}",
    }


def member_vote_rows(
    votes: list[dict[str, Any]], people_index: dict[str, Any]
) -> tuple[list[dict[str, Any]], list[str]]:
    """Per-member rows (sans vote_id FK, which the orchestrator stamps after
    the header insert). Unknown `vote_id` codes and unresolved people are
    skipped with their people_ids returned for logging; duplicate legislators
    keep the first row (mirrors AR `_persist_vote`).
    """
    rows: list[dict[str, Any]] = []
    skipped: list[str] = []
    seen: set[Any] = set()
    for v in votes:
        pid = str(v.get("people_id") or "").strip()
        position = VOTE_POSITION.get(v.get("vote_id"))
        if not pid or position is None:
            skipped.append(pid or "?")
            continue
        lid = people_index.get(pid)
        if lid is None:
            skipped.append(pid)
            continue
        if lid in seen:
            continue
        seen.add(lid)
        rows.append({"legislator_id": lid, "position": position})
    return rows, skipped


# ---------------------------------------------------------------------------
# Dataset selection
# ---------------------------------------------------------------------------


def select_dataset_sessions(
    datasetlist: list[dict[str, Any]], year_floor: int
) -> list[dict[str, Any]]:
    """Datasets worth syncing: year_start >= floor, oldest first.

    With floor 2025 this captures the locked MS backfill scope (2025R +
    2025 1st Special + 2026R) and picks up 2027R automatically when LegiScan
    publishes it. Oldest-first so a partial run leaves the freshest session
    for the next cycle's retry rather than the stalest.
    """
    eligible = [
        d for d in datasetlist if int(d.get("year_start") or 0) >= year_floor
    ]
    return sorted(eligible, key=lambda d: int(d.get("year_start") or 0))
