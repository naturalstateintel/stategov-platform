"""The Docket's coverage registry: places, bodies and map layers agree."""

from __future__ import annotations

from legtrack_platform.docket import boundaries
from legtrack_platform.docket.registry import (
    BODIES,
    COVERED_ZIPS,
    JURISDICTIONS,
    LAYERS,
    PLACES,
    SEAT_OWNERS,
    seat_body,
)


def _layer(name: str):
    return next(x for x in LAYERS if x.layer == name)


def test_registry_is_consistent():
    jurs = {j.slug for j in JURISDICTIONS}
    bodies = {b.slug for b in BODIES}
    assert len(jurs) == len(JURISDICTIONS)
    assert len(bodies) == len(BODIES)
    assert all(b.jurisdiction in jurs for b in BODIES)
    assert len(COVERED_ZIPS) == len(PLACES)
    for layer, (_, owners) in SEAT_OWNERS.items():
        for slug in owners.values():
            assert slug in bodies, (layer, slug)
            body = next(b for b in BODIES if b.slug == slug)
            # A body that holds district seats names that layer.
            assert body.seat_layer in (None, layer)


def test_seat_body_reads_the_owning_government():
    assert seat_body("city_ward", {"city_name": "Russellville"}) == "russellville-city-council"
    assert seat_body("city_ward", {"CITY_NAME": "Hot Springs"}) == "hot-springs-board"
    assert seat_body("jp_district", {"county": "Garland"}) == "garland-quorum-court"
    assert seat_body("school_zone", {"unified": "12060"}) == "rsd-school-board"
    assert seat_body("state_house", {"GEOID": "05053"}) == "ar-house"
    assert seat_body("city_ward", {"city_name": "Conway"}) is None
    assert seat_body("city_ward", None) is None


def test_layer_where_clauses_name_every_area():
    assert "'Hot Springs'" in _layer("city_ward").where
    assert "'Mississippi'" in _layer("jp_district").where
    assert "'0533400'" in _layer("city").where
    assert "'05051'" in _layer("county").where
    assert "'0507890'" in _layer("school_district").where


def test_ward_and_district_keys_name_their_government():
    key, number, label = boundaries.feature_fields(
        _layer("city_ward"),
        {"city_name": "Hot Springs", "city_fips": "33400", "ward": "Ward 3", "ward_code": "W3"},
    )
    assert (key, number, label) == ("33400-W3", "3", "Ward 3")
    key, number, label = boundaries.feature_fields(
        _layer("jp_district"), {"county": "Garland", "fips": "051", "district": "10"}
    )
    assert (key, number, label) == ("051-10", "10", "District 10")
    key, _, _ = boundaries.feature_fields(_layer("school_zone"), {"unified": "12060", "zone": "4"})
    assert key == "12060-4"
    # A feature missing part of its key is skipped, not merged with another.
    key, _, _ = boundaries.feature_fields(_layer("city_ward"), {"ward_code": "W3"})
    assert key == ""
