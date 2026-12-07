"""Unit tests for the LegiScan dataset pure-mapping helpers (Mississippi).

No network, no DB — in-memory ZIPs + plain dicts in, row dicts out. Mirrors
test_ms_legiscan_ingester.py. The DB round-trip lives in
test_ms_jurisdiction_ingest.py.
"""

from __future__ import annotations

import io
import json
import uuid
import zipfile
from datetime import date, datetime
from zoneinfo import ZoneInfo

from legtrack_platform.workers.ms_legiscan_dataset import (
    VOTE_POSITION,
    action_rows,
    bill_core_row,
    classify_dataset_entry,
    derive_ms_disposition,
    measure_number,
    member_vote_rows,
    parse_dataset_zip,
    roll_call_header_row,
    select_dataset_sessions,
    sponsor_rows,
)

_MS_TZ = ZoneInfo("America/Chicago")


def _zip_of(files: dict[str, object]) -> zipfile.ZipFile:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        for name, payload in files.items():
            data = payload if isinstance(payload, (str, bytes)) else json.dumps(payload)
            zf.writestr(name, data)
    buf.seek(0)
    return zipfile.ZipFile(buf)


# ---------------------------------------------------------------------------
# ZIP walking
# ---------------------------------------------------------------------------


def test_classify_dataset_entry_by_parent_folder() -> None:
    assert classify_dataset_entry("MS/2025-2025_Regular_Session/bill/HB1.json") == "bill"
    assert classify_dataset_entry("MS/x/people/123.json") == "people"
    assert classify_dataset_entry("MS/x/vote/456.json") == "vote"
    # Session-name segments containing a kind word must not misclassify —
    # these are .json fixtures, so they exercise the FOLDER logic, not the
    # extension check.
    assert classify_dataset_entry("MS/2025_bills_session/people/1.json") == "people"
    assert classify_dataset_entry("MS/vote_session/notes.json") is None
    assert classify_dataset_entry("MS/bill_session/readme.txt") is None
    assert classify_dataset_entry("MS/2025/hash.md5") is None
    assert classify_dataset_entry("bill/loose.json") == "bill"


def test_parse_dataset_zip_unwraps_envelopes_and_filters_kinds() -> None:
    zf = _zip_of(
        {
            "MS/s/bill/HB1.json": {"bill": {"bill_id": 1, "number": "HB1"}},
            "MS/s/people/9.json": {"person": {"people_id": 9}},
            "MS/s/vote/5.json": {"roll_call": {"roll_call_id": 5}},
        }
    )
    all_kinds = sorted(k for k, _ in parse_dataset_zip(zf))
    assert all_kinds == ["bill", "people", "vote"]
    bills = [p for k, p in parse_dataset_zip(zf, kinds=("bill",))]
    assert bills == [{"bill_id": 1, "number": "HB1"}]


def test_parse_dataset_zip_skips_corrupt_members() -> None:
    zf = _zip_of(
        {
            "MS/s/bill/BAD.json": "{not json",
            "MS/s/bill/WRONG.json": {"unexpected": {"bill_id": 2}},
            "MS/s/bill/GOOD.json": {"bill": {"bill_id": 3, "number": "SB1"}},
        }
    )
    got = [p for _, p in parse_dataset_zip(zf, kinds=("bill",))]
    assert got == [{"bill_id": 3, "number": "SB1"}]


# ---------------------------------------------------------------------------
# Disposition matrix
# ---------------------------------------------------------------------------


def test_derive_ms_disposition_matrix() -> None:
    # Structured statuses win outright.
    assert derive_ms_disposition(5, "anything", False) == "vetoed"
    assert derive_ms_disposition(4, "anything", True) == "enacted"
    # Failed splits on the action text.
    assert derive_ms_disposition(6, "Died In Committee", False) == "died_in_committee"
    assert derive_ms_disposition(6, "Failed", False) == "died_at_sine_die"
    # Enrolled stays pending even post-adjournment (awaiting governor).
    assert derive_ms_disposition(3, "Enrolled", True) == "pending"
    # Introduced/Engrossed in a sine-die session: dead, split on text.
    assert derive_ms_disposition(1, "Died In Committee", True) == "died_in_committee"
    assert derive_ms_disposition(2, "Referred To Rules", True) == "died_at_sine_die"
    # Live session: still pending.
    assert derive_ms_disposition(1, "Referred", False) == "pending"
    assert derive_ms_disposition(None, None, False) == "pending"


# ---------------------------------------------------------------------------
# Bills
# ---------------------------------------------------------------------------

_BILL = {
    "bill_id": 1857678,
    "bill_number": "HB1",
    "title": "An act",
    "status": 4,
    "change_hash": "abc",
    "session": {"sine_die": 1},
    "history": [
        {"date": "2025-01-07", "action": "Introduced", "chamber": "H"},
        {"date": "2025-01-07", "action": "Referred to Cmte", "chamber": "H"},
        {"date": "2025-03-02", "action": "Approved by Governor", "chamber": "S"},
    ],
}


def test_bill_core_row_full_fidelity_fields() -> None:
    sid = uuid.uuid4()
    row = bill_core_row(sid, _BILL)
    assert row["session_id"] == sid
    assert (row["bill_id"], row["chamber"], row["bill_type"], row["bill_number"]) == (
        "HB1",
        "H",
        "HB",
        1,
    )
    assert row["status"] == "Approved by Governor"  # latest action text verbatim
    assert row["introduced_date"] == date(2025, 1, 7)
    assert row["last_action_date"] == datetime(2025, 3, 2, tzinfo=_MS_TZ)
    assert row["disposition"] == "enacted"  # status 4 wins


def test_bill_core_row_same_day_tie_takes_file_order_and_empty_history() -> None:
    bill = dict(_BILL, status=1, history=_BILL["history"][:2], session={"sine_die": 0})
    row = bill_core_row(uuid.uuid4(), bill)
    assert row["status"] == "Referred to Cmte"  # later file entry wins the tie
    assert row["disposition"] == "pending"

    bare = bill_core_row(uuid.uuid4(), {"bill_number": "SB7", "history": []})
    assert bare["status"] is None
    # Keys must always be present (multi-row VALUES needs homogeneous dicts).
    assert bare["introduced_date"] is None and bare["last_action_date"] is None
    assert bare["disposition"] == "pending"


def test_action_rows_sequence_stability_and_no_rcs() -> None:
    bid = uuid.uuid4()
    rows = action_rows(bid, _BILL)
    assert [r["sequence"] for r in rows] == [0, 1, 0]  # same-day collision bumps
    assert rows[0]["action_date"] == datetime(2025, 1, 7, tzinfo=_MS_TZ)
    assert all(r["arkleg_rcs"] is None for r in rows)  # AR vote discovery stays away
    assert all(r["action_code"] is None for r in rows)
    assert rows[2]["action_description"] == "Approved by Governor"
    # Deterministic across re-runs — the natural key the UPSERT relies on.
    assert rows == action_rows(bid, _BILL)


def test_sponsor_rows_type_map_resolution_and_dedupe() -> None:
    bid = uuid.uuid4()
    lid_a, lid_b = uuid.uuid4(), uuid.uuid4()
    index = {"111": lid_a, "222": lid_b}
    sponsors = [
        {"people_id": 111, "sponsor_type_id": 1},
        {"people_id": 222, "sponsor_type_id": 2},
        {"people_id": 222, "sponsor_type_id": 2},  # duplicate person
        {"people_id": 999, "sponsor_type_id": 1},  # unresolved
        {"sponsor_type_id": 1},  # no people_id at all
    ]
    rows, unresolved = sponsor_rows(bid, sponsors, index)
    assert [(r["legislator_id"], r["sponsor_type"]) for r in rows] == [
        (lid_a, "primary"),
        (lid_b, "cosponsor"),
    ]
    assert unresolved == ["999"]


# ---------------------------------------------------------------------------
# Roll calls
# ---------------------------------------------------------------------------

_VOTE = {
    "roll_call_id": 868467,
    "bill_id": 1857678,
    "date": "2025-02-05",
    "desc": "Passed As Amended",
    "yea": 100,
    "nay": 15,
    "nv": 4,
    "absent": 3,
    "total": 122,
    "passed": 1,
    "chamber": "H",
    "votes": [
        {"people_id": 111, "vote_id": 1},
        {"people_id": 222, "vote_id": 2},
        {"people_id": 333, "vote_id": 3},
        {"people_id": 444, "vote_id": 4},
        {"people_id": 555, "vote_id": 9},  # unknown code → skipped
        {"people_id": 111, "vote_id": 1},  # duplicate person → first wins
    ],
}


def test_roll_call_header_row_field_mapping() -> None:
    bid = uuid.uuid4()
    header = roll_call_header_row(bid, "HB1", _VOTE)
    assert header is not None
    assert header["arkleg_rcs"] == "868467"  # LegiScan roll_call_id, NOT NULL key
    assert header["chamber"] == "H"
    assert header["vote_date"] == datetime(2025, 2, 5, tzinfo=_MS_TZ)
    assert header["motion"] == "Passed As Amended"
    assert (header["yeas"], header["nays"]) == (100, 15)
    assert (header["present"], header["non_voting"], header["excused"]) == (0, 4, 3)
    assert header["source_url"] == "https://legiscan.com/MS/rollcall/HB1/id/868467"
    # No roll_call_id → nothing stable to key on.
    assert roll_call_header_row(bid, "HB1", {"date": "2025-02-05"}) is None


def test_member_vote_rows_position_map_and_skips() -> None:
    lids = {str(p): uuid.uuid4() for p in (111, 222, 333, 444)}
    rows, skipped = member_vote_rows(_VOTE["votes"], lids)
    assert [(r["legislator_id"], r["position"]) for r in rows] == [
        (lids["111"], "Y"),
        (lids["222"], "N"),
        (lids["333"], "NV"),
        (lids["444"], "E"),  # LegiScan 'absent' rides our E slot for MS
    ]
    assert skipped == ["555"]
    assert VOTE_POSITION == {1: "Y", 2: "N", 3: "NV", 4: "E"}

    # Unresolved people are skipped + reported, never faked.
    rows, skipped = member_vote_rows([{"people_id": 777, "vote_id": 1}], {})
    assert rows == [] and skipped == ["777"]


# ---------------------------------------------------------------------------
# Dataset selection
# ---------------------------------------------------------------------------


def test_select_dataset_sessions_floor_and_order() -> None:
    datasets = [
        {"session_id": 3, "year_start": 2026},
        {"session_id": 1, "year_start": 2023},
        {"session_id": 2, "year_start": 2025},
    ]
    got = select_dataset_sessions(datasets, 2025)
    assert [d["session_id"] for d in got] == [2, 3]  # 2023 dropped, oldest first
    assert select_dataset_sessions(datasets, 2030) == []


def test_measure_number_uses_bill_number_field() -> None:
    """getBill/dataset payloads carry the measure as `bill_number` (verified
    against a real MS dataset 2026-06-10) — reading `number` (a masterlist-only
    field) silently dropped every bill on the first live backfill."""
    assert measure_number({"bill_number": "HB1"}) == "HB1"
    assert measure_number({"number": "SB2"}) == "SB2"  # masterlist fallback
    assert measure_number({"bill_number": " HB3 ", "number": "X"}) == "HB3"
    assert measure_number({}) == ""
