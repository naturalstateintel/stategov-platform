"""What The Docket covers: the zips, their governments, bodies and map layers.

The registry lives in reviewed YAML files next to this module, one per county
(``pope.yaml``) plus ``_state.yaml``. This module loads and validates them at
import time and exposes the same names the hand-coded registry had
(``PLACES``, ``JURISDICTIONS``, ``BODIES``, ``APPOINTED``, ``SEAT_OWNERS``,
``LAYERS``), so every consumer reads the files without knowing it. A file that
fails validation stops the import: nothing runs on a half-read registry.

``ingest.ensure_registry`` writes the files into the ``local_*`` tables at the
start of every ingest run. Authoring guide: ``docs/docket-registry-yaml.md``.

This is configuration, not data. It names the bodies and where their public
records live. Every fact (members, meetings, votes, shapes) is read from those
sources by the collectors and stored with a source link.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

from .schema import (
    SEAT_LAYER_ATTRS,
    Body,
    Jurisdiction,
    RegistryError,
    RegistryFile,
    load_dir,
)

__all__ = [
    "APPOINTED",
    "AR_GIS",
    "AR_GIS_PUBLISHER",
    "BODIES",
    "CENSUS_PUBLISHER",
    "CITYCORP_PUBLISHER",
    "CITY_PUBLISHER",
    "CITY_YT",
    "COUNTY_PUBLISHER",
    "COVERED_ZIPS",
    "FILES",
    "GARLAND_PUBLISHER",
    "HOT_SPRINGS_PUBLISHER",
    "HOT_SPRINGS_YT",
    "JURISDICTIONS",
    "LAYERS",
    "MIN_SHARE",
    "PLACES",
    "POPE_YT",
    "REGISTRY_DIR",
    "SCHOOLS_PUBLISHER",
    "SEAT_LAYERS",
    "SEAT_OWNERS",
    "STATE_PUBLISHER",
    "TIGER",
    "BodyDef",
    "JurisdictionDef",
    "LayerDef",
    "PlaceDef",
    "RegistryError",
    "body_entries",
    "jurisdiction_entries",
    "seat_body",
]

# DOCKET_REGISTRY_DIR points the loader at another directory (tests only).
REGISTRY_DIR = Path(os.environ.get("DOCKET_REGISTRY_DIR") or Path(__file__).resolve().parent)

FILES: dict[str, RegistryFile] = load_dir(REGISTRY_DIR)


@dataclass(frozen=True)
class PlaceDef:
    zip: str
    name: str
    county: str


@dataclass(frozen=True)
class JurisdictionDef:
    slug: str
    level: str
    name: str
    geoid: str | None
    boundary_layer: str | None  # layer whose feature is this jurisdiction's outline


@dataclass(frozen=True)
class BodyDef:
    slug: str
    jurisdiction: str
    level: str
    kind: str
    name: str
    short_name: str
    website_url: str | None
    video_channel_url: str | None
    seat_layer: str | None
    coverage: dict = field(default_factory=dict)


def jurisdiction_entries(
    files: dict[str, RegistryFile] | None = None, *, enabled_only: bool = True
) -> list[tuple[str, RegistryFile, Jurisdiction]]:
    """(file name, file, jurisdiction) in registry order."""
    out = []
    for name, f in (files or FILES).items():
        for j in f.jurisdictions:
            if j.enabled or not enabled_only:
                out.append((name, f, j))
    return out


def body_entries(
    files: dict[str, RegistryFile] | None = None, *, enabled_only: bool = True
) -> list[tuple[str, RegistryFile, Body]]:
    """(file name, file, body) in registry order.

    Bodies with ``legacy_order`` come first in that order (the order the
    hand-coded registry listed them), then the rest by file and position.
    """
    rows = []
    for fi, (name, f) in enumerate((files or FILES).items()):
        for bi, b in enumerate(f.bodies):
            if b.enabled or not enabled_only:
                rows.append(((b.legacy_order is None, b.legacy_order or 0, fi, bi), name, f, b))
    rows.sort(key=lambda r: r[0])
    return [(name, f, b) for _, name, f, b in rows]


# Covered zips. Contract section 1: other zips return 404 zip_not_covered.
PLACES: list[PlaceDef] = [
    PlaceDef(p.zip, p.name, f.county.name)
    for f in FILES.values()
    if f.county is not None
    for p in f.places
    if p.enabled
]
COVERED_ZIPS: dict[str, str] = {p.zip: p.name for p in PLACES}
# A government counts for a zip when at least this share of the zip is inside
# it. Below this the overlap is an edge sliver from simplified outlines.
# (The coverage rule, not registry content; WS3 replaces it.)
MIN_SHARE = 0.01

JURISDICTIONS: list[JurisdictionDef] = [
    JurisdictionDef(j.slug, j.level, j.name, j.geoid, j.boundary_layer)
    for _, _, j in jurisdiction_entries()
]

BODIES: list[BodyDef] = [
    BodyDef(
        b.slug,
        b.jurisdiction,
        b.level,
        b.kind,
        b.name,
        b.short_name,
        b.website_url,
        b.video_channel_url,
        b.seat_layer,
        b.coverage.served(),
    )
    for _, _, b in body_entries()
]

# Bodies whose members are appointed, not elected, with where that is published.
# Every other body in the registry is elected.
APPOINTED: dict[str, dict[str, str]] = {
    b.slug: {"how": b.appointed.how, "source_url": b.appointed.source_url}
    for _, _, b in body_entries()
    if b.appointed is not None
}


def _channel_id(slug: str) -> str:
    url = next(b.video_channel_url for b in BODIES if b.slug == slug)
    if not url or "/channel/" not in url:
        raise RegistryError(f"{slug} has no YouTube channel url")
    return url.rsplit("/channel/", 1)[1]


# YouTube channel ids the collectors read (from the bodies' video_channel_url).
CITY_YT = _channel_id("russellville-city-council")
POPE_YT = _channel_id("pope-quorum-court")
HOT_SPRINGS_YT = _channel_id("hot-springs-board")

# Publisher names the collectors stamp on source documents. Collector
# settings, not registry content; WS7 moves them onto the body sources.
CITY_PUBLISHER = "City of Russellville"
COUNTY_PUBLISHER = "Pope County"
SCHOOLS_PUBLISHER = "Russellville School District"
CITYCORP_PUBLISHER = "City Corporation"
HOT_SPRINGS_PUBLISHER = "City of Hot Springs"
GARLAND_PUBLISHER = "Garland County"
STATE_PUBLISHER = "Arkansas General Assembly"
CENSUS_PUBLISHER = "U.S. Census Bureau"
AR_GIS_PUBLISHER = "Arkansas GIS Office"


# Which body holds the seats in each district layer, by the feature attribute
# that names the government (city, county or school district). Built from each
# body's seat_layer and seat_key, in registry order of the governments.
def _seat_owners() -> dict[str, tuple[str | None, dict[str, str]]]:
    bodies = body_entries()
    owners: dict[str, tuple[str | None, dict[str, str]]] = {}
    for layer, attr in SEAT_LAYER_ATTRS.items():
        by_key: dict[str, str] = {}
        for _, _, j in jurisdiction_entries():
            for _, _, b in bodies:
                if b.jurisdiction == j.slug and b.seat_layer == layer:
                    by_key[b.seat_key or ""] = b.slug
        owners[layer] = (attr, by_key)
    return owners


SEAT_OWNERS: dict[str, tuple[str | None, dict[str, str]]] = _seat_owners()
SEAT_LAYERS = list(SEAT_OWNERS)


def seat_body(layer: str, props: dict | None) -> str | None:
    """Slug of the body whose seat a district feature is, from its attributes."""
    attr, owners = SEAT_OWNERS.get(layer, (None, {}))
    if attr is None:
        return owners.get("")
    lower = {k.lower(): v for k, v in (props or {}).items()}
    return owners.get(str(lower.get(attr) or ""))


TIGER = "https://tigerweb.geo.census.gov/arcgis/rest/services/TIGERweb"
AR_GIS = "https://gis.arkansas.gov/arcgis/rest/services/FEATURESERVICES/Boundaries/MapServer"


def _in(field_name: str, values) -> str:
    return f"{field_name} IN ({', '.join(repr(str(v)) for v in values)})"


def _geoids(layer: str) -> str:
    return _in("GEOID", [j.geoid for j in JURISDICTIONS if j.boundary_layer == layer])


@dataclass(frozen=True)
class LayerDef:
    layer: str
    url: str  # ArcGIS layer query endpoint
    where: str
    publisher: str
    number_field: str | None
    label_field: str | None
    label_format: str  # used when label_field is None
    # Attributes joined with "-" make the feature's key. Ward and district
    # numbers repeat across cities and counties, so those keys name both.
    key_fields: tuple[str, ...]
    by_zip_extent: bool = False  # restrict to features crossing the zip's bounding box
    title: str = ""


# Map layers: where each outline and district layer is read from. The where
# clauses name the registry's governments, so a new government's outline is
# read once its jurisdiction is enabled.
LAYERS: list[LayerDef] = [
    LayerDef(
        "zcta",
        f"{TIGER}/PUMA_TAD_TAZ_UGA_ZCTA/MapServer/1/query",
        "ZCTA5='{zip}'",
        CENSUS_PUBLISHER,
        None,
        None,
        "ZIP Code {key}",
        ("ZCTA5",),
        title="Census ZIP Code Tabulation Area {zip}",
    ),
    LayerDef(
        "city",
        f"{TIGER}/tigerWMS_Current/MapServer/28/query",
        _geoids("city"),
        CENSUS_PUBLISHER,
        None,
        "NAME",
        "",
        ("GEOID",),
        title="Census place boundaries",
    ),
    LayerDef(
        "county",
        f"{TIGER}/tigerWMS_Current/MapServer/82/query",
        _geoids("county"),
        CENSUS_PUBLISHER,
        None,
        "NAME",
        "",
        ("GEOID",),
        title="Census county boundaries",
    ),
    LayerDef(
        "school_district",
        f"{TIGER}/tigerWMS_Current/MapServer/14/query",
        _geoids("school_district"),
        CENSUS_PUBLISHER,
        None,
        "NAME",
        "",
        ("GEOID",),
        title="Census unified school district boundaries",
    ),
    LayerDef(
        "state_house",
        f"{TIGER}/tigerWMS_Current/MapServer/58/query",
        "STATE='05'",
        CENSUS_PUBLISHER,
        "BASENAME",
        None,
        "House District {number}",
        ("GEOID",),
        by_zip_extent=True,
        title="Census state House districts (Arkansas)",
    ),
    LayerDef(
        "state_senate",
        f"{TIGER}/tigerWMS_Current/MapServer/56/query",
        "STATE='05'",
        CENSUS_PUBLISHER,
        "BASENAME",
        None,
        "Senate District {number}",
        ("GEOID",),
        by_zip_extent=True,
        title="Census state Senate districts (Arkansas)",
    ),
    LayerDef(
        "city_ward",
        f"{AR_GIS}/50/query",
        _in("city_name", SEAT_OWNERS["city_ward"][1]),
        AR_GIS_PUBLISHER,
        "ward_code",
        "ward",
        "",
        ("city_fips", "ward_code"),
        title="City wards",
    ),
    LayerDef(
        "jp_district",
        f"{AR_GIS}/19/query",
        _in("county", SEAT_OWNERS["jp_district"][1]),
        AR_GIS_PUBLISHER,
        "district",
        None,
        "District {number}",
        ("fips", "district"),
        title="Justice of the peace districts",
    ),
    LayerDef(
        "school_zone",
        f"{AR_GIS}/32/query",
        _in("unified", SEAT_OWNERS["school_zone"][1]),
        AR_GIS_PUBLISHER,
        "zone",
        None,
        "Zone {number}",
        ("unified", "zone"),
        title="School board zones",
    ),
]
