"""Unit tests for the LegiScan version ingester's pure parse/plan helpers.

No network, no DB — these cover the logic that maps LegiScan payloads into
bill_versions rows and decides which bills to re-fetch.
"""

from __future__ import annotations

import uuid
from datetime import date

from legtrack_platform.workers.legiscan_versions_ingester import (
    _parse_legiscan_date,
    _session_is_special,
    match_legiscan_session,
    parse_master_list,
    plan_work,
    version_rows,
)


def test_parse_legiscan_date_handles_blanks_and_zero() -> None:
    assert _parse_legiscan_date("2025-03-10") == date(2025, 3, 10)
    assert _parse_legiscan_date("") is None
    assert _parse_legiscan_date(None) is None
    assert _parse_legiscan_date("0000-00-00") is None
    assert _parse_legiscan_date("not-a-date") is None


def test_session_is_special() -> None:
    # Special/extraordinary sessions carry an 'S' in the code suffix.
    assert _session_is_special("2026S1") is True
    assert _session_is_special("2025S2") is True
    # Regular and fiscal sessions are NOT special (LegiScan special=0), even
    # though our session_type buckets fiscal under 'extraordinary'.
    assert _session_is_special("2025R") is False
    assert _session_is_special("2026F") is False


def test_match_legiscan_session_unambiguous_regular() -> None:
    sessions = [
        {"session_id": 2162, "year_start": 2025, "special": 0},
        {"session_id": 2242, "year_start": 2026, "special": 0},
        {"session_id": 2261, "year_start": 2026, "special": 1},
    ]
    # 2025 regular → exactly one match.
    assert match_legiscan_session(2025, False, sessions) == 2162
    # 2026 special → exactly one match.
    assert match_legiscan_session(2026, True, sessions) == 2261


def test_match_legiscan_session_ambiguous_returns_none() -> None:
    sessions = [
        {"session_id": 1, "year_start": 2016, "special": 1},
        {"session_id": 2, "year_start": 2016, "special": 1},
    ]
    # Two special sessions in a year → don't guess.
    assert match_legiscan_session(2016, True, sessions) is None
    # No match at all.
    assert match_legiscan_session(2030, False, sessions) is None


def test_parse_master_list_skips_session_key() -> None:
    payload = {
        "status": "OK",
        "masterlist": {
            "session": {"session_id": 2162, "session_name": "2025 Regular"},
            "0": {"bill_id": 1996248, "number": "HB1717", "change_hash": "abc"},
            "1": {"bill_id": 1996249, "number": "SB1", "change_hash": "def"},
            # Malformed entry — skipped, not crashed.
            "2": {"number": "HB2", "change_hash": "x"},
        },
    }
    entries = parse_master_list(payload)
    assert {e["number"] for e in entries} == {"HB1717", "SB1"}
    hb = next(e for e in entries if e["number"] == "HB1717")
    assert hb == {"legiscan_bill_id": 1996248, "number": "HB1717", "change_hash": "abc"}


def test_version_rows_prefers_state_link_and_dedups() -> None:
    bid = uuid.uuid4()
    texts = [
        {
            "doc_id": 3161166,
            "date": "2025-03-10",
            "type": "Draft",
            "url": "https://legiscan.com/AR/text/HB1717/id/3161166",
            "state_link": "https://www.arkleg.state.ar.us/Bills/2025R/Public/HB1717.pdf",
        },
        # No state_link → falls back to url.
        {"doc_id": 3219104, "date": "", "type": "Chaptered", "url": "https://legiscan.com/x"},
        # Duplicate doc_id → dropped.
        {"doc_id": 3161166, "date": "2025-03-10", "type": "Draft"},
    ]
    rows = version_rows(bid, texts)
    assert len(rows) == 2
    draft = rows[0]
    assert draft["bill_id"] == bid
    assert draft["doc_id"] == 3161166
    assert draft["version_label"] == "Draft"
    assert draft["pdf_url"].endswith("HB1717.pdf")  # state_link wins
    assert draft["filed_date"] == date(2025, 3, 10)
    chaptered = rows[1]
    assert chaptered["pdf_url"] == "https://legiscan.com/x"  # url fallback
    assert chaptered["filed_date"] is None


def test_version_rows_skips_missing_doc_id_and_labels_blank() -> None:
    bid = uuid.uuid4()
    rows = version_rows(bid, [{"type": "Introduced"}, {"doc_id": 5, "type": ""}])
    assert len(rows) == 1
    assert rows[0]["doc_id"] == 5
    assert rows[0]["version_label"] == "Version"  # blank type → safe default


def test_plan_work_selects_mapped_and_changed_only() -> None:
    bid_hb = uuid.uuid4()
    measure_map = {"HB1": bid_hb}  # SB9 is NOT ingested yet
    stored = {1001: "hash-old"}  # HB1 last synced at an older hash
    entries = [
        # mapped + changed → work
        {"legiscan_bill_id": 1001, "number": "HB1", "change_hash": "hash-new"},
        # not yet ingested → skipped_no_bill, never faked
        {"legiscan_bill_id": 1002, "number": "SB9", "change_hash": "h2"},
    ]
    work, sightings, skipped_no_bill, unchanged = plan_work(
        entries, measure_map, stored, legiscan_session_id=2162
    )
    assert [w["number"] for w in work] == ["HB1"]
    assert work[0]["bill_id"] == bid_hb
    assert skipped_no_bill == 1
    assert unchanged == 0
    # A sighting row is recorded for EVERY masterlist bill (mapped or not).
    assert len(sightings) == 2
    sb9 = next(s for s in sightings if s["legiscan_bill_id"] == 1002)
    assert sb9["bill_id"] is None  # unmapped → linked to no bill, hidden
    assert sb9["change_hash"] is None  # never advanced in Pass A


def test_plan_work_skips_unchanged_mapped_bill() -> None:
    bid = uuid.uuid4()
    measure_map = {"HB1": bid}
    stored = {1001: "same-hash"}
    entries = [{"legiscan_bill_id": 1001, "number": "HB1", "change_hash": "same-hash"}]
    work, _sightings, skipped_no_bill, unchanged = plan_work(
        entries, measure_map, stored, legiscan_session_id=2162
    )
    assert work == []
    assert unchanged == 1
    assert skipped_no_bill == 0


def test_plan_work_treats_never_synced_as_changed() -> None:
    bid = uuid.uuid4()
    measure_map = {"HB1": bid}
    stored: dict[int, str] = {}  # no prior sync
    entries = [{"legiscan_bill_id": 1001, "number": "HB1", "change_hash": "h"}]
    work, _s, _sk, unchanged = plan_work(
        entries, measure_map, stored, legiscan_session_id=2162
    )
    assert len(work) == 1
    assert unchanged == 0
