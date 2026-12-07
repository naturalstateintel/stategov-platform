"""Unit tests for the golden diff engine and the capability contract (no database)."""

from __future__ import annotations

import copy
import hashlib
import json

import httpx

from legtrack_platform.docket import contract

from . import harness

PLACE = {
    "zip": "71913",
    "name": "Hot Springs",
    "jurisdictions": [
        {"id": "j-city", "level": "city", "name": "City of Hot Springs", "share_of_zip": 0.106},
        {"id": "j-garland", "level": "county", "name": "Garland County", "share_of_zip": 0.776},
    ],
    "bodies": [
        {
            "id": "b-qc",
            "level": "county",
            "kind": "quorum_court",
            "name": "Garland County Quorum Court",
            "jurisdiction_name": "Garland County",
            "coverage": {"status": "live"},
        }
    ],
}
HOT_SPRING = {"id": "j-hsc", "level": "county", "name": "Hot Spring County", "share_of_zip": 0.224}


def _ex(key: str, body: dict) -> dict:
    raw = json.dumps(body).encode()
    method, _, rest = key.partition(" ")
    return {
        "request": {"method": method, "path": rest, "params": None, "json": None},
        "key": key,
        "status": 200,
        "headers": {"content-type": "application/json", "cache-control": None},
        "body_sha256": hashlib.sha256(raw).hexdigest(),
        "body": raw.decode(),
    }


def _resp(body: dict) -> httpx.Response:
    return httpx.Response(
        200, content=json.dumps(body).encode(), headers={"content-type": "application/json"}
    )


def _judge(zip_code: str, old: dict, new: dict):
    key = f"GET /api/docket/places/{zip_code}"
    return harness.judge(_ex(key, old), _resp(new), zip_code, harness.load_rules())


def test_identical_bytes_pass():
    v = _judge("71913", PLACE, PLACE)
    assert v.problems == [] and v.approved == []


def test_hot_spring_county_is_approved_for_71913():
    new = copy.deepcopy(PLACE)
    new["jurisdictions"].append(HOT_SPRING)
    v = _judge("71913", PLACE, new)
    assert v.problems == []
    assert [r for r, _ in v.approved] == ["gov-71913-jurisdiction"]


def test_an_add_ahead_of_an_existing_element_of_its_level_fails():
    """Even an approved add must land after the existing elements of its level."""
    new = copy.deepcopy(PLACE)
    new["jurisdictions"].insert(1, HOT_SPRING)  # ahead of Garland County
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("placement: added ahead of ['j-garland']") for p in v.problems)

    city = {"id": "j-new", "level": "city", "name": "City of Somewhere", "share_of_zip": 0.0}
    new = copy.deepcopy(PLACE)
    new["jurisdictions"].insert(1, city)  # after the existing city, ahead of a county: fine
    assert not [p for p in _judge("71913", PLACE, new).problems if p.startswith("placement:")]
    new = copy.deepcopy(PLACE)
    new["jurisdictions"].insert(0, city)  # ahead of the existing city: the first city moves
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("placement: added ahead of ['j-city']") for p in v.problems)


def test_the_same_addition_fails_for_another_zip():
    old = {**copy.deepcopy(PLACE), "zip": "72801"}
    new = copy.deepcopy(old)
    new["jurisdictions"].append(HOT_SPRING)
    v = _judge("72801", old, new)
    assert any(p.startswith("unapproved: add jurisdictions[j-hsc]") for p in v.problems)


def test_a_dropped_body_fails():
    new = copy.deepcopy(PLACE)
    new["bodies"] = []
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("unapproved: remove bodies[b-qc]") for p in v.problems)


def test_a_changed_share_fails():
    new = copy.deepcopy(PLACE)
    new["jurisdictions"][1]["share_of_zip"] = 0.5
    v = _judge("71913", PLACE, new)
    assert any("share_of_zip" in p for p in v.problems)


def test_a_reorder_fails():
    new = copy.deepcopy(PLACE)
    new["jurisdictions"].reverse()
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("unapproved: reorder") for p in v.problems)


def test_a_new_key_is_a_shape_change_even_for_71913():
    new = copy.deepcopy(PLACE)
    new["governments"] = []
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("shape: key_added governments") for p in v.problems)


def test_a_renamed_key_fails():
    new = copy.deepcopy(PLACE)
    new["bodies"][0]["jurisdiction"] = new["bodies"][0].pop("jurisdiction_name")
    v = _judge("71913", PLACE, new)
    assert any("key_removed" in p for p in v.problems)
    assert any("key_added" in p for p in v.problems)


def test_a_type_change_fails():
    new = copy.deepcopy(PLACE)
    new["jurisdictions"][0]["share_of_zip"] = "0.106"
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("shape: type") for p in v.problems)


def test_null_to_value_is_a_value_change():
    d = harness.diff({"a": None}, {"a": "x"})
    assert [x.op for x in d] == ["change"]


def test_a_new_level_fails_the_enum_guard_even_when_approved():
    new = copy.deepcopy(PLACE)
    new["jurisdictions"].append({**HOT_SPRING, "level": "town", "name": "Hot Spring County"})
    v = _judge("71913", PLACE, new)
    assert any(p.startswith("enum: jurisdictions[].level = 'town'") for p in v.problems)


def test_a_new_coverage_state_fails_the_enum_guard():
    new = copy.deepcopy(PLACE)
    new["bodies"][0]["coverage"]["status"] = "partial"
    v = _judge("71913", PLACE, new)
    assert any("bodies[].coverage.status = 'partial'" in p for p in v.problems)


def test_a_summary_change_is_approved_everywhere():
    old = {"items": [{"id": "i1", "title": "Old words", "plain_method": "as_posted"}]}
    new = {"items": [{"id": "i1", "title": "New words", "plain_method": "ai_from_source"}]}
    key = "GET /api/docket/meetings/m1"
    v = harness.judge(_ex(key, old), _resp(new), "shared", harness.load_rules())
    assert v.problems == []
    assert sorted(r for r, _ in v.approved) == ["summary-item-method", "summary-item-title"]


def test_a_new_summary_method_is_not_approved():
    old = {"items": [{"id": "i1", "title": "Words", "plain_method": "as_posted"}]}
    new = {"items": [{"id": "i1", "title": "Words", "plain_method": "llm_v2"}]}
    v = harness.judge(
        _ex("GET /api/docket/meetings/m1", old), _resp(new), "shared", harness.load_rules()
    )
    assert any("plain_method" in p for p in v.problems)


def test_a_status_change_fails():
    v = harness.judge(
        _ex("GET /api/docket/places/71913", PLACE),
        httpx.Response(500, content=b"{}", headers={"content-type": "application/json"}),
        "71913",
        harness.load_rules(),
    )
    assert any(p.startswith("status 200 -> 500") for p in v.problems)


def test_capability_header_parsing():
    h = {contract.CAPABILITY_HEADER: "Levels-V2, coverage-v2 future-thing"}
    assert contract.client_capabilities(h) == {contract.LEVELS_V2, contract.COVERAGE_V2}
    assert contract.client_capabilities({}) == frozenset()
    assert contract.client_capabilities({"x-square-capabilities": "resolved-v1"}) == {
        contract.RESOLVED_V1
    }


def test_legacy_level_mapping():
    assert contract.legacy_level("town") == "city"
    assert contract.legacy_level("school_district") == "schools"
    assert contract.legacy_level("water_system") is None
    for level in contract.LEGACY_LEVELS:
        assert contract.legacy_level(level) == level
