"""Unit tests for the Mississippi LegiScan ingester's pure helpers.

No network, no DB — these cover the logic that turns LegiScan session/bill
payloads into `sessions` / `bills` / `bill_versions` rows scoped to MS, and the
inverted planner that *creates* new measures (vs the AR ingester, which skips
measures it hasn't already ArkLeg-ingested). Mirrors test_legiscan_ingester.py.
"""

from __future__ import annotations

import uuid

from legtrack_platform.workers.ms_legiscan_ingester import (
    _chamber_from_role,
    bill_row,
    derive_session_row,
    legislator_row,
    parse_measure_number,
    people_rows,
    plan_ms_work,
    select_target_sessions,
)


def test_parse_measure_number_chamber_type_and_number() -> None:
    assert parse_measure_number("HB1") == ("H", "HB", 1)
    assert parse_measure_number("SB23") == ("S", "SB", 23)
    assert parse_measure_number("HCR101") == ("H", "HCR", 101)
    assert parse_measure_number("SJR4") == ("S", "SJR", 4)
    # Leading zeros + surrounding space tolerated.
    assert parse_measure_number(" HB 007 ") == ("H", "HB", 7)


def test_parse_measure_number_degrades_safely() -> None:
    # Unparseable -> chamber '', cleaned token as bill_type, number 0 (the
    # NOT NULL columns still get writable values; hide-not-fake).
    assert parse_measure_number("weird") == ("", "WEIRD", 0)
    assert parse_measure_number("") == ("", "?", 0)
    # An unknown chamber letter parses the number but leaves chamber blank.
    assert parse_measure_number("XB5") == ("", "XB", 5)


def test_select_target_sessions_prefers_recent_regular() -> None:
    sessions = [
        {"session_id": 1, "year_start": 2024, "special": 0},
        {"session_id": 2, "year_start": 2026, "special": 0},
        {"session_id": 3, "year_start": 2026, "special": 1},
    ]
    # Default limit=1 → the most recent, regular winning the 2026 tie.
    picked = select_target_sessions(sessions)
    assert [s["session_id"] for s in picked] == [2]
    # Larger limit keeps the (year desc, regular-before-special) order.
    picked5 = select_target_sessions(sessions, limit=5)
    assert [s["session_id"] for s in picked5] == [2, 3, 1]
    # limit 0 → nothing (used by callers that disable backfill).
    assert select_target_sessions(sessions, limit=0) == []


def test_derive_session_row_regular_and_special_codes() -> None:
    reg = derive_session_row(
        {"session_id": 10, "year_start": 2026, "special": 0}, "MS"
    )
    assert reg == {
        "jurisdiction": "MS",
        "code": "2026R",
        "year": 2026,
        "session_type": "regular",
        "name": "2026 Regular Session",
    }
    # Specials carry the session_id so two same-year specials don't collide on
    # the (jurisdiction, code) unique key.
    spec = derive_session_row(
        {"session_id": 77, "year_start": 2026, "special": 1, "session_name": "First Extraordinary"},
        "MS",
    )
    assert spec["code"] == "2026S77"
    assert spec["session_type"] == "extraordinary"
    assert spec["name"] == "First Extraordinary"  # LegiScan name preferred


def test_bill_row_shape() -> None:
    sid = uuid.uuid4()
    row = bill_row(sid, "SB12", "An act to do a thing")
    assert row == {
        "session_id": sid,
        "bill_id": "SB12",
        "chamber": "S",
        "bill_type": "SB",
        "bill_number": 12,
        "title": "An act to do a thing",
    }
    # Blank title coerced to None (column is nullable; '' would be a lie).
    assert bill_row(sid, "HB9", "")["title"] is None


def test_plan_ms_work_creates_new_and_changed_only() -> None:
    """MS inverts the AR planner: unmapped measures are CREATED, not skipped.
    Only a measure whose change_hash already matches the watermark is skipped.
    """
    entries = [
        {"legiscan_bill_id": 1, "number": "HB1", "change_hash": "new"},      # changed
        {"legiscan_bill_id": 2, "number": "SB1", "change_hash": "same"},     # unchanged
        {"legiscan_bill_id": 3, "number": "HB2", "change_hash": "fresh"},    # never synced
    ]
    stored = {1: "old", 2: "same"}  # bill 3 has no watermark row at all
    work, unchanged = plan_ms_work(entries, stored)
    assert [w["legiscan_bill_id"] for w in work] == [1, 3]
    assert unchanged == 1


def test_plan_ms_work_treats_blank_hash_as_changed() -> None:
    # A stored-but-blank hash never short-circuits (matches AR's `and chash`).
    entries = [{"legiscan_bill_id": 1, "number": "HB1", "change_hash": ""}]
    work, unchanged = plan_ms_work(entries, {1: ""})
    assert len(work) == 1
    assert unchanged == 0


def test_chamber_from_role_matches_ar_convention() -> None:
    # AR stores 'S'/'H' (arkleg_ingester._chamber_from_member_type) — match it.
    assert _chamber_from_role("Sen") == "S"
    assert _chamber_from_role("Senator") == "S"
    assert _chamber_from_role("Rep") == "H"
    assert _chamber_from_role("Representative") == "H"
    assert _chamber_from_role("") is None


def test_legislator_row_maps_legiscan_person() -> None:
    person = {
        "people_id": 12345, "name": "Jane Q. Smith", "first_name": "Jane",
        "last_name": "Smith", "party": "R", "role": "Sen", "district": "SD-10",
    }
    row = legislator_row(person)
    assert row == {
        "jurisdiction": "MS",
        "arkleg_member_id": "12345",  # people_id reused as the generic member id
        "first_name": "Jane",
        "last_name": "Smith",
        "full_name": "Jane Q. Smith",
        "chamber": "S",
        "party": "R",
        "district": "SD-10",
        "sponsor_name": None,
    }


def test_people_rows_dedups_and_skips_missing_id() -> None:
    people = [
        {"people_id": 1, "name": "A", "role": "Rep"},
        {"people_id": 1, "name": "A dup", "role": "Rep"},  # dup people_id -> dropped
        {"name": "No Id", "role": "Sen"},                  # no people_id -> skipped
        {"people_id": 2, "name": "B", "role": "Sen"},
    ]
    rows = people_rows(people)
    assert [r["arkleg_member_id"] for r in rows] == ["1", "2"]
    assert rows[1]["chamber"] == "S"


def test_ms_ingest_config_defaults_are_safe() -> None:
    """The deploy-safety property — 'MS code paths are inert in prod after a
    push' — rests entirely on these config DEFAULTS (every kill-switch test
    stubs get_settings, so a flipped default would pass the whole suite)."""
    from legtrack_platform.config import Settings

    assert Settings.model_fields["ms_ingest_enabled"].default is False
    assert Settings.model_fields["ms_ingest_mode"].default == "dataset"
    assert Settings.model_fields["ms_dataset_year_floor"].default == 2025


def test_masterlist_hash_namespace_keeps_modes_from_trusting_each_other() -> None:
    """Masterlist watermarks are stored 'ml:'-prefixed in the SHARED
    legiscan_bill_sync.change_hash. A bare (dataset-written) hash must read
    as CHANGED to masterlist mode and vice versa — otherwise an in-session
    masterlist run (bills+versions only) would make dataset mode skip those
    bills' actions/sponsors/status forever."""
    from legtrack_platform.workers.ms_legiscan_ingester import (
        MASTERLIST_HASH_PREFIX,
        plan_ms_work,
    )

    prefixed = [
        {
            "legiscan_bill_id": 1,
            "number": "HB1",
            "change_hash": MASTERLIST_HASH_PREFIX + "abc",
        }
    ]
    # Dataset-written bare hash → masterlist re-fetches.
    work, unchanged = plan_ms_work(prefixed, {1: "abc"})
    assert (len(work), unchanged) == (1, 0)
    # Masterlist's own prefixed hash → steady-state skip.
    work, unchanged = plan_ms_work(prefixed, {1: MASTERLIST_HASH_PREFIX + "abc"})
    assert (len(work), unchanged) == (0, 1)
    # And the dataset side: a bare dataset hash never equals a prefixed one.
    assert MASTERLIST_HASH_PREFIX + "abc" != "abc"
