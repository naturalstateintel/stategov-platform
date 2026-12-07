"""Schema for the registry YAML files (``docket/registry/*.yaml``).

One file per county (``pope.yaml``) plus ``_state.yaml`` for the state
government. A file names the county's covered zips, its governments
(jurisdictions) and their bodies, and where each body's records live.

Validation is strict on purpose: an unknown key, a misspelled county, a body
without a government, a source on an unknown adapter or a body that claims
coverage with nothing collecting it all fail the load, and the loader refuses
to write anything. The authoring guide is ``docs/docket-registry-yaml.md``.

This is configuration, not data. Facts (members, meetings, votes, outlines)
are read from the sources by the collectors and stored with a source link.
"""

from __future__ import annotations

import re
from datetime import date
from pathlib import Path
from typing import Literal

import yaml
from pydantic import BaseModel, ConfigDict, Field, ValidationError, field_validator, model_validator

from ..contract import LEGACY_BODY_KINDS, LEGACY_LEVELS, legacy_level
from .counties import AR_COUNTIES, county_slug

SCHEMA_VERSION = 1

SLUG = r"^[a-z0-9]+(?:-[a-z0-9]+)*$"
ZIP = r"^\d{5}$"
URL = r"^https?://[^\s]+$"
UUID = r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

# Layers whose features are a government's outline (registry.LAYERS).
OUTLINE_LAYERS = ("city", "county", "school_district")
# Layers whose features are a body's seats, and the feature attribute that
# names the government holding them (None: the layer has one owner).
SEAT_LAYER_ATTRS: dict[str, str | None] = {
    "city_ward": "city_name",
    "jp_district": "county",
    "school_zone": "unified",
    "state_house": None,
    "state_senate": None,
}

# Coverage states a file may declare (plan 3.4). "request_sent" and
# "cant_reach" are measured by the records desk and the freshness ledger, so
# they live in the database, not in a reviewed file. "none_here" is a place
# state, not a body state.
CoverageState = Literal["live", "records_request", "not_yet", "nothing_online", "unknown"]
# How the body's records reach us (plan 2.2). None: not known yet.
RecordsMode = Literal["online", "request", "both", "none"]
# Plan 1.2: Tier A gets full ingest, Tier B gets the directory line, roster and
# records requests on a slower cycle. None for bodies the tiers do not cover
# (the state House and Senate).
Tier = Literal["A", "B"]
# Plan 2.6: records-request cycle. A monthly, B quarterly, C on demand.
RequestTier = Literal["A", "B", "C"]
Meets = Literal["weekly", "twice_monthly", "monthly", "bimonthly", "quarterly", "irregular"]
# Expected days between regular meetings, for the freshness ledger (plan 2.7).
CADENCE_DAYS: dict[str, int | None] = {
    "weekly": 7,
    "twice_monthly": 14,
    "monthly": 31,
    "bimonthly": 62,
    "quarterly": 92,
    "irregular": None,
}
SourceRole = Literal[
    "agenda", "minutes", "packet", "journal", "roster", "video", "participation", "votes"
]
# Discovery adapters (plan 2.3 build order). A source names the adapter that
# should read it once the adapter exists; None when no general adapter fits
# (a site-specific collector reads it today).
ADAPTERS = frozenset(
    {
        "thrillshare",
        "cis_arkansas",
        "smartsites",
        "agendacenter",
        "civicclerk",
        "simbli",
        "diligent",
        "boarddocs",
        "boardbook",
        "legistar",
        "granicus",
        "municode",
        "laserfiche",
        "mwgw",
        "pdf_list",
        "youtube",
        "swagit",
        "cablecast",
        "records_request",
    }
)
# Publishing platforms seen so far. Extend this list in the same change that
# first uses a new one, so a typo cannot slip through.
PLATFORMS = frozenset(
    {
        "apptegy",
        "arkleg",
        "boardbook",
        "boarddocs",
        "cablecast",
        "cis_arkansas",
        "civicclerk",
        "civicplus",
        "diligent",
        "facebook",
        "finalsite",
        "granicus",
        "laserfiche",
        "legistar",
        "municode",
        "mwgw",
        "revize",
        "sharepoint",
        "simbli",
        "smartsites",
        "squarespace",
        "stategov_hosted",
        "swagit",
        "wix",
        "wordpress",
        "youtube",
    }
)


class RegistryError(ValueError):
    """A registry file failed validation. Nothing was loaded."""


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, str_strip_whitespace=False)


class County(_Strict):
    name: str
    fips: str = Field(pattern=r"^05\d{3}$")

    @model_validator(mode="after")
    def _known(self) -> County:
        if AR_COUNTIES.get(self.fips) != self.name:
            raise ValueError(
                f"county {self.name!r} / {self.fips} is not an Arkansas county "
                "(names and FIPS codes from the Census TIGER 2026 county file)"
            )
        return self


class Place(_Strict):
    zip: str = Field(pattern=ZIP)
    name: str = Field(min_length=1)
    enabled: bool


class Contact(_Strict):
    """A government office's published contact. Office details only, no names."""

    office: str = Field(min_length=1)
    email: str | None = None
    phone: str | None = None
    url: str | None = Field(default=None, pattern=URL)
    source_url: str = Field(pattern=URL)


class Jurisdiction(_Strict):
    slug: str = Field(pattern=SLUG, max_length=64)
    # What the app groups it under (closed set; contract.LEGACY_LEVELS).
    level: str
    # The kind of government (contract.LEGACY_LEVEL_FOR keys).
    kind: Literal[
        "city",
        "town",
        "county",
        "school_district",
        "charter",
        "water_system",
        "special_district",
        "state",
    ]
    name: str = Field(min_length=1, max_length=160)
    geoid: str | None = Field(default=None, pattern=r"^\d{2,16}$")
    boundary_layer: Literal["city", "county", "school_district"] | None = None
    # The government's id in the geography spine (geo_spine_data,
    # governments.csv.gz, column id), which ties the entry to the spine's
    # names, codes and status. Unique across files.
    spine_id: str | None = Field(default=None, pattern=UUID)
    # Census class code (CLASSFP), as the TIGER file gives it. None when the
    # file has none (school districts) or it has not been looked up.
    census_class: str | None = Field(default=None, pattern=r"^[A-Z]\d$")
    census_class_source: str | None = None
    # Defaults to the file's county. Set it only to say a government belongs
    # to a different county than the file it is listed in.
    county_fips: str | None = Field(default=None, pattern=r"^05\d{3}$")
    public_contact: Contact | None = None
    enabled: bool

    @model_validator(mode="after")
    def _consistent(self) -> Jurisdiction:
        if self.level not in LEGACY_LEVELS:
            raise ValueError(
                f"level {self.level!r} is not one the app knows ({sorted(LEGACY_LEVELS)}); "
                "a new level needs the levels-v2 capability first (docs/docket-contract.md)"
            )
        if legacy_level(self.kind) != self.level:
            raise ValueError(f"kind {self.kind!r} does not belong under level {self.level!r}")
        if self.boundary_layer and not self.geoid:
            raise ValueError("boundary_layer needs a geoid (the feature's GEOID)")
        if self.census_class and not self.census_class_source:
            raise ValueError("census_class needs census_class_source (the file it came from)")
        return self


class Coverage(_Strict):
    """Served as ``body.coverage`` exactly as written (contract section 2)."""

    agendas: bool
    minutes: bool
    named_votes: bool
    video: bool
    note: str | None
    votes_note: str | None = None

    @field_validator("votes_note")
    @classmethod
    def _votes_note_text(cls, v: str | None) -> str | None:
        if v is not None and not v.strip():
            raise ValueError("votes_note must say something, or be left out")
        return v

    def served(self) -> dict:
        out = {
            "agendas": self.agendas,
            "minutes": self.minutes,
            "named_votes": self.named_votes,
            "video": self.video,
            "note": self.note,
        }
        if self.votes_note is not None:
            out["votes_note"] = self.votes_note
        return out

    @property
    def claims_any(self) -> bool:
        return self.agendas or self.minutes or self.named_votes or self.video


class CoverageOverride(_Strict):
    """A human-set state that wins over the measured one until it expires."""

    state: CoverageState
    reason: str = Field(min_length=10)
    expires_on: date


class Cadence(_Strict):
    """When the body meets, as a source states it. Never guessed."""

    meets: Meets
    # The schedule as published, word for word.
    schedule: str | None = None
    source_url: str = Field(pattern=URL)

    @property
    def expected_days(self) -> int | None:
        return CADENCE_DAYS[self.meets]

    def stored(self) -> dict:
        """The ``local_bodies.cadence`` value: the YAML fields plus expected_days."""
        out = self.model_dump(mode="json", exclude_none=True)
        out["expected_days"] = self.expected_days
        return out


class Custodian(_Strict):
    """Who answers records requests for a body fed by them (plan 2.6).

    An office, never a person: provenance says "provided by the Pope County
    Clerk", and the person changes after an election. Contact fields stay
    null until a published source gives them.
    """

    office: str = Field(min_length=1)
    request_tier: RequestTier
    channel: Literal["email", "portal", "phone", "mail", "in_person"] | None = None
    email: str | None = None
    phone: str | None = None
    portal_url: str | None = Field(default=None, pattern=URL)
    source_url: str | None = Field(default=None, pattern=URL)

    @model_validator(mode="after")
    def _sourced(self) -> Custodian:
        if (self.email or self.phone or self.portal_url) and not self.source_url:
            raise ValueError("custodian contact details need source_url (where they are published)")
        return self


class Source(_Strict):
    """One place a body's records are read from."""

    key: str = Field(pattern=r"^[a-z0-9_]+$", max_length=48)
    roles: list[SourceRole] = Field(min_length=1)
    platform: str | None = None
    adapter: str | None = None
    url: str = Field(pattern=URL)
    # Adapter settings: category, section and folder ids, URL patterns.
    config: dict = Field(default_factory=dict)
    # The ingest step that reads this source today (``ingest --only <step>``),
    # or "platform:<worker>" for data the platform API ingests. None: nothing
    # reads it yet.
    collector: str | None = None
    # Whether the source scheduler (WS4) may check it. The legacy collectors
    # above run regardless; nothing reads this flag yet.
    enabled: bool = False

    @field_validator("platform")
    @classmethod
    def _platform(cls, v: str | None) -> str | None:
        if v is not None and v not in PLATFORMS:
            raise ValueError(f"unknown platform {v!r}; add it to schema.PLATFORMS first")
        return v

    @field_validator("adapter")
    @classmethod
    def _adapter(cls, v: str | None) -> str | None:
        if v is not None and v not in ADAPTERS:
            raise ValueError(f"unknown adapter {v!r} (known: {sorted(ADAPTERS)})")
        return v

    @field_validator("roles")
    @classmethod
    def _unique_roles(cls, v: list[str]) -> list[str]:
        if len(set(v)) != len(v):
            raise ValueError("roles repeat")
        return v


class Appointed(_Strict):
    how: str = Field(min_length=1)
    source_url: str = Field(pattern=URL)


class Body(_Strict):
    slug: str = Field(pattern=SLUG, max_length=64)
    jurisdiction: str = Field(pattern=SLUG)
    level: str
    kind: str
    name: str = Field(min_length=1, max_length=160)
    short_name: str = Field(min_length=1, max_length=64)
    website_url: str | None = Field(default=None, pattern=URL)
    video_channel_url: str | None = Field(default=None, pattern=URL)
    seat_layer: str | None = None
    # Value of the seat layer's owner attribute that marks this body's seats
    # (the city name for wards, the county name for JP districts, the 5-digit
    # unified district code for school zones, "" for the state chambers).
    seat_key: str | None = None
    appointed: Appointed | None = None
    enabled: bool
    tier: Tier | None
    records_mode: RecordsMode | None
    coverage_state: CoverageState
    coverage: Coverage
    coverage_override: CoverageOverride | None = None
    cadence: Cadence | None = None
    custodian: Custodian | None = None
    sources: list[Source] = Field(default_factory=list)
    # Pins the order of the 30 bodies the hand-coded registry listed on
    # 2026-10-26. Never set it on a new body.
    legacy_order: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def _consistent(self) -> Body:
        if self.level not in LEGACY_LEVELS:
            raise ValueError(f"level {self.level!r} is not one the app knows")
        if self.kind not in LEGACY_BODY_KINDS:
            raise ValueError(
                f"kind {self.kind!r} is not one the app knows ({sorted(LEGACY_BODY_KINDS)}); "
                "a new body kind needs a contract change first (docs/docket-contract.md)"
            )
        if self.seat_layer is not None and self.seat_layer not in SEAT_LAYER_ATTRS:
            raise ValueError(f"unknown seat_layer {self.seat_layer!r}")
        if (self.seat_layer is None) != (self.seat_key is None):
            raise ValueError("seat_layer and seat_key go together")
        if self.seat_layer is not None:
            attr = SEAT_LAYER_ATTRS[self.seat_layer]
            if attr is None and self.seat_key != "":
                raise ValueError(f"{self.seat_layer} has one owner; seat_key must be ''")
            if attr is not None and not self.seat_key:
                raise ValueError(f"{self.seat_layer} needs the {attr} value as seat_key")
            if self.seat_layer == "school_zone" and not re.fullmatch(r"\d{5}", self.seat_key or ""):
                raise ValueError("school_zone seat_key is the 5-digit unified district code")
        keys = [s.key for s in self.sources]
        if len(set(keys)) != len(keys):
            raise ValueError("source keys repeat")
        collected = [s for s in self.sources if s.collector]
        st = self.coverage_state
        if st in ("not_yet", "nothing_online", "unknown"):
            if self.coverage.claims_any:
                raise ValueError(
                    f"coverage_state {st!r} cannot claim agendas, minutes, votes or video"
                )
            if collected:
                raise ValueError(f"coverage_state {st!r} but a source names a collector")
        if st == "live" and not collected:
            raise ValueError("coverage_state 'live' needs a source with a collector")
        if st == "records_request":
            if self.custodian is None:
                raise ValueError("coverage_state 'records_request' needs a custodian")
            if not any(s.adapter == "records_request" for s in self.sources):
                raise ValueError("coverage_state 'records_request' needs a records_request source")
            if self.records_mode not in ("request", "both"):
                raise ValueError(
                    "coverage_state 'records_request' needs records_mode request or both"
                )
        if self.records_mode in ("request", "both") and self.custodian is None:
            raise ValueError(f"records_mode {self.records_mode!r} needs a custodian")
        if st == "nothing_online" and self.records_mode not in ("none", "request"):
            raise ValueError("coverage_state 'nothing_online' needs records_mode none or request")
        return self


class RegistryFile(_Strict):
    schema_version: Literal[1]
    scope: Literal["county", "state"]
    county: County | None = None
    # Pins the order of the five files the hand-coded registry had. Never set
    # it on a new file; new files load after these, by file name.
    legacy_order: int | None = Field(default=None, ge=1)
    places: list[Place] = Field(default_factory=list)
    jurisdictions: list[Jurisdiction] = Field(min_length=1)
    bodies: list[Body] = Field(default_factory=list)

    @model_validator(mode="after")
    def _scope(self) -> RegistryFile:
        if self.scope == "county" and self.county is None:
            raise ValueError("a county file needs county: {name, fips}")
        if self.scope == "state":
            if self.county is not None or self.places:
                raise ValueError("the state file has no county and no places")
            if any(j.level != "state" for j in self.jurisdictions):
                raise ValueError("the state file lists only the state government")
        elif any(j.level == "state" for j in self.jurisdictions):
            raise ValueError("the state government belongs in _state.yaml")
        return self


# ---------------------------------------------------------------------------
# Loading
# ---------------------------------------------------------------------------


class _UniqueKeyLoader(yaml.SafeLoader):
    """SafeLoader that refuses a mapping with the same key twice."""


def _construct_mapping(loader: _UniqueKeyLoader, node: yaml.MappingNode, deep: bool = False):
    seen: set = set()
    for key_node, _ in node.value:
        key = loader.construct_object(key_node, deep=deep)
        if key in seen:
            raise yaml.constructor.ConstructorError(
                None, None, f"duplicate key {key!r}", key_node.start_mark
            )
        seen.add(key)
    return loader.construct_mapping(node, deep)


_UniqueKeyLoader.add_constructor(yaml.resolver.BaseResolver.DEFAULT_MAPPING_TAG, _construct_mapping)
# Dates stay strings unless a field asks for a date; zips and codes stay text.
_UniqueKeyLoader.yaml_implicit_resolvers = {
    k: [(tag, rx) for tag, rx in v if tag != "tag:yaml.org,2002:timestamp"]
    for k, v in yaml.SafeLoader.yaml_implicit_resolvers.items()
}


def parse_file(path: Path) -> RegistryFile:
    """Read and validate one file. Raises RegistryError naming the file."""
    try:
        raw = yaml.load(path.read_text(encoding="utf-8"), Loader=_UniqueKeyLoader)
    except yaml.YAMLError as e:
        raise RegistryError(f"{path.name}: not valid YAML: {e}") from e
    if not isinstance(raw, dict):
        raise RegistryError(f"{path.name}: the file must be a mapping")
    try:
        f = RegistryFile.model_validate(raw)
    except ValidationError as e:
        raise RegistryError(f"{path.name}: {e}") from e
    stem = path.stem
    if f.scope == "state":
        if stem != "_state":
            raise RegistryError(f"{path.name}: the state file must be named _state.yaml")
    else:
        assert f.county is not None
        want = county_slug(f.county.name)
        if stem != want:
            raise RegistryError(
                f"{path.name}: a file for {f.county.name} must be named {want}.yaml"
            )
    return f


def validate_registry(files: dict[str, RegistryFile]) -> None:
    """Checks across files. ``files`` maps file name to its parsed content."""
    problems: list[str] = []
    jur_file: dict[str, str] = {}
    body_file: dict[str, str] = {}
    zips: dict[str, str] = {}
    fips: dict[str, str] = {}
    legacy_files: dict[int, str] = {}
    legacy_bodies: dict[int, str] = {}
    seat_keys: dict[tuple[str, str], str] = {}
    geoids: dict[tuple[str, str], str] = {}
    spine_ids: dict[str, str] = {}
    states = [n for n, f in files.items() if f.scope == "state"]
    if len(states) != 1:
        problems.append(f"exactly one state file is needed, found {len(states)}")
    for name, f in files.items():
        if f.county is not None:
            if f.county.fips in fips:
                problems.append(f"{name}: county {f.county.fips} is also in {fips[f.county.fips]}")
            fips[f.county.fips] = name
        if f.legacy_order is not None:
            if f.legacy_order in legacy_files:
                problems.append(f"{name}: legacy_order {f.legacy_order} repeats")
            legacy_files[f.legacy_order] = name
        for p in f.places:
            if p.zip in zips:
                problems.append(f"{name}: zip {p.zip} is also in {zips[p.zip]}")
            zips[p.zip] = name
        for j in f.jurisdictions:
            if j.slug in jur_file:
                problems.append(f"{name}: jurisdiction {j.slug} is also in {jur_file[j.slug]}")
            jur_file[j.slug] = name
            if j.geoid and j.boundary_layer:
                k = (j.boundary_layer, j.geoid)
                if k in geoids:
                    problems.append(
                        f"{name}: {j.boundary_layer} GEOID {j.geoid} is also {geoids[k]}"
                    )
                geoids[k] = j.slug
            if j.spine_id:
                if j.spine_id in spine_ids:
                    problems.append(
                        f"{name}: spine_id {j.spine_id} is also {spine_ids[j.spine_id]}"
                    )
                spine_ids[j.spine_id] = j.slug
    jurs = {j.slug: j for f in files.values() for j in f.jurisdictions}
    for name, f in files.items():
        own = {j.slug for j in f.jurisdictions}
        for b in f.bodies:
            if b.slug in body_file:
                problems.append(f"{name}: body {b.slug} is also in {body_file[b.slug]}")
            body_file[b.slug] = name
            if b.jurisdiction not in own:
                where = jur_file.get(b.jurisdiction)
                problems.append(
                    f"{name}: body {b.slug} names jurisdiction {b.jurisdiction}, "
                    + (f"which is in {where}" if where else "which no file lists")
                )
                continue
            j = jurs[b.jurisdiction]
            if b.level != j.level:
                problems.append(
                    f"{name}: body {b.slug} is level {b.level}, its government {j.level}"
                )
            if b.enabled and not j.enabled:
                problems.append(f"{name}: body {b.slug} is enabled but {j.slug} is not")
            if b.legacy_order is not None:
                if b.legacy_order in legacy_bodies:
                    problems.append(f"{name}: body legacy_order {b.legacy_order} repeats")
                legacy_bodies[b.legacy_order] = b.slug
            if b.seat_layer is not None and b.enabled:
                k = (b.seat_layer, b.seat_key or "")
                if k in seat_keys:
                    problems.append(
                        f"{name}: {b.slug} and {seat_keys[k]} both hold {b.seat_layer} "
                        f"seats for {b.seat_key!r}"
                    )
                seat_keys[k] = b.slug
    if problems:
        raise RegistryError("registry check failed:\n  " + "\n  ".join(problems))


def load_dir(directory: Path) -> dict[str, RegistryFile]:
    """Parse and validate every ``*.yaml`` in ``directory``, in load order.

    Load order: files with ``legacy_order`` first, in that order, then the
    rest by file name. Any problem in any file raises RegistryError.
    """
    paths = sorted(directory.glob("*.yaml"))
    if not paths:
        raise RegistryError(f"no registry files in {directory}")
    parsed: dict[str, RegistryFile] = {}
    errors: list[str] = []
    for p in paths:
        try:
            parsed[p.name] = parse_file(p)
        except RegistryError as e:
            errors.append(str(e))
    if errors:
        raise RegistryError("\n".join(errors))
    order = sorted(
        parsed,
        key=lambda n: (parsed[n].legacy_order is None, parsed[n].legacy_order or 0, n),
    )
    files = {n: parsed[n] for n in order}
    validate_registry(files)
    return files
