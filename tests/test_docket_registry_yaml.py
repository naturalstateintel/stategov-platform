"""The registry YAML files: same output as the hand-coded registry, and bad files refused.

The equivalence tests compare the loader against a frozen copy of the
hand-coded ``docket/registry.py`` as it stood when the registry moved to YAML
(``tests/fixtures/docket_registry/legacy_registry_2026_10_26.py``). The golden
test (``tests/docket_golden``) proves the same thing end to end through the API.
"""

from __future__ import annotations

import copy
import importlib.util
import logging
import shutil
import sys
from dataclasses import asdict
from pathlib import Path

import pytest
import yaml
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.docket import ingest, registry
from legtrack_platform.docket.models import (
    LocalBody,
    LocalBodyRegistry,
    LocalBodySource,
    LocalJurisdiction,
    LocalJurisdictionRegistry,
)
from legtrack_platform.docket.registry import schema
from legtrack_platform.docket.registry.counties import AR_COUNTIES, county_slug
from legtrack_platform.docket.registry.schema import RegistryError, load_dir, parse_file

from .conftest import TEST_DB_URL

LEGACY_PATH = (
    Path(__file__).parent / "fixtures" / "docket_registry" / "legacy_registry_2026_10_26.py"
)


@pytest.fixture(scope="module")
def legacy():
    spec = importlib.util.spec_from_file_location("legacy_docket_registry", LEGACY_PATH)
    mod = importlib.util.module_from_spec(spec)
    sys.modules["legacy_docket_registry"] = mod
    spec.loader.exec_module(mod)
    yield mod
    sys.modules.pop("legacy_docket_registry", None)


# ---------------------------------------------------------------------------
# Equivalence with the hand-coded registry
# ---------------------------------------------------------------------------


def _rows(items) -> list[dict]:
    return [asdict(x) for x in items]


def test_places_match_legacy_in_order(legacy):
    assert _rows(registry.PLACES) == _rows(legacy.PLACES)
    assert list(registry.COVERED_ZIPS.items()) == list(legacy.COVERED_ZIPS.items())
    assert registry.MIN_SHARE == legacy.MIN_SHARE


def test_jurisdictions_match_legacy_in_order(legacy):
    assert _rows(registry.JURISDICTIONS) == _rows(legacy.JURISDICTIONS)


def test_bodies_match_legacy_in_order(legacy):
    # Field by field, coverage dicts included (key order too: the API serves them).
    assert _rows(registry.BODIES) == _rows(legacy.BODIES)
    for new, old in zip(registry.BODIES, legacy.BODIES, strict=True):
        assert list(new.coverage) == list(old.coverage), new.slug


def test_every_followed_id_and_slug_survives(legacy):
    assert [b.slug for b in registry.BODIES] == [b.slug for b in legacy.BODIES]
    assert [j.slug for j in registry.JURISDICTIONS] == [j.slug for j in legacy.JURISDICTIONS]
    assert len(registry.BODIES) == 30
    assert len(registry.JURISDICTIONS) == 26


def test_appointed_seats_and_layers_match_legacy(legacy):
    assert list(registry.APPOINTED.items()) == list(legacy.APPOINTED.items())
    assert list(registry.SEAT_OWNERS) == list(legacy.SEAT_OWNERS)
    for layer, (attr, owners) in legacy.SEAT_OWNERS.items():
        new_attr, new_owners = registry.SEAT_OWNERS[layer]
        assert new_attr == attr
        # Order matters: the layer where clauses list the keys in this order.
        assert list(new_owners.items()) == list(owners.items()), layer
    assert registry.SEAT_LAYERS == legacy.SEAT_LAYERS
    assert _rows(registry.LAYERS) == _rows(legacy.LAYERS)


def test_constants_match_legacy(legacy):
    for name in (
        "CITY_YT",
        "POPE_YT",
        "HOT_SPRINGS_YT",
        "CITY_PUBLISHER",
        "COUNTY_PUBLISHER",
        "SCHOOLS_PUBLISHER",
        "CITYCORP_PUBLISHER",
        "HOT_SPRINGS_PUBLISHER",
        "GARLAND_PUBLISHER",
        "STATE_PUBLISHER",
        "CENSUS_PUBLISHER",
        "AR_GIS_PUBLISHER",
        "TIGER",
        "AR_GIS",
    ):
        assert getattr(registry, name) == getattr(legacy, name), name


# ---------------------------------------------------------------------------
# The shipped files
# ---------------------------------------------------------------------------


def test_one_file_per_county_plus_state():
    names = sorted(p.name for p in registry.REGISTRY_DIR.glob("*.yaml"))
    legacy = ["_state.yaml", "garland.yaml", "mississippi.yaml", "pope.yaml", "pulaski.yaml"]
    counties = {f"{county_slug(n)}.yaml" for n in AR_COUNTIES.values()}
    assert set(legacy + BIG_EIGHT_NEW) <= set(names)
    assert set(names) - {"_state.yaml"} <= counties
    # The five legacy files keep their pinned order; new files follow by name.
    assert list(registry.FILES) == [
        "pope.yaml",
        "garland.yaml",
        "mississippi.yaml",
        "pulaski.yaml",
        "_state.yaml",
        *(n for n in names if n not in legacy),
    ]


# Statewide WS8a: disabled stubs for the eight largest counties (plan section 10, item 12).
BIG_EIGHT_NEW = [
    "benton.yaml",
    "craighead.yaml",
    "faulkner.yaml",
    "saline.yaml",
    "sebastian.yaml",
    "washington.yaml",
]
BIG_EIGHT_FIPS = {"05119", "05007", "05143", "05131", "05045", "05125", "05031", "05051"}


def test_big_eight_lists_every_spine_government():
    import csv
    import gzip

    spine = registry.REGISTRY_DIR.parent / "geo_spine_data" / "governments.csv.gz"
    layer = {
        "county": "county",
        "city": "city",
        "town": "city",
        "school_district": "school_district",
    }
    with gzip.open(spine, "rt", encoding="utf-8") as fh:
        want = {
            (layer[r["kind"]], r["geoid"])
            for r in csv.DictReader(fh)
            if r["county_fips"] in BIG_EIGHT_FIPS and r["active"] == "True"
        }
    have = {
        (j.boundary_layer, j.geoid)
        for _, _, j in registry.jurisdiction_entries(enabled_only=False)
        if j.geoid
    }
    assert len(want) == 137
    assert want <= have, sorted(want - have)


def test_big_eight_stubs_are_dark():
    for name, _, j in registry.jurisdiction_entries(enabled_only=False):
        if name in BIG_EIGHT_NEW:
            assert not j.enabled, j.slug
    govs = {j.slug: j for _, _, j in registry.jurisdiction_entries(enabled_only=False)}
    new = 0
    for _, f, b in registry.body_entries(enabled_only=False):
        if f.county is None or f.county.fips not in BIG_EIGHT_FIPS or b.legacy_order is not None:
            continue
        new += 1
        assert not b.enabled and not govs[b.jurisdiction].enabled, b.slug
        assert b.coverage_state in ("not_yet", "unknown"), b.slug
        assert not b.coverage.claims_any, b.slug
        assert all(s.collector is None and not s.enabled for s in b.sources), b.slug
        # "Not yet" means we know where it publishes; "unknown" means we do not.
        assert bool(b.sources) == (b.coverage_state == "not_yet"), b.slug
        assert (b.records_mode == "online") == (b.coverage_state == "not_yet"), b.slug
        if b.custodian is not None:
            assert b.custodian.email is None and b.custodian.phone is None, b.slug
    assert new == 125


# Statewide WS7: every spine school district, disabled (plan section 10, item 6).


def _spine_school_districts() -> list[dict]:
    import csv
    import gzip

    spine = registry.REGISTRY_DIR.parent / "geo_spine_data" / "governments.csv.gz"
    with gzip.open(spine, "rt", encoding="utf-8") as fh:
        return [r for r in csv.DictReader(fh) if r["kind"] == "school_district"]


def test_every_spine_school_district_is_registered():
    want = _spine_school_districts()
    assert len(want) == 238
    have = {
        j.spine_id: (f, j)
        for _, f, j in registry.jurisdiction_entries(enabled_only=False)
        if j.spine_id
    }
    boards = {
        b.jurisdiction
        for _, _, b in registry.body_entries(enabled_only=False)
        if b.kind == "school_board"
    }
    for r in want:
        assert r["id"] in have, r["name"]
        f, j = have[r["id"]]
        assert j.kind == "school_district", j.slug
        assert (j.geoid or "") == r["geoid"], j.slug
        # Fountain Lake's board is live from garland.yaml; the spine puts the
        # district in Saline County (05125).
        if j.slug != "fountain-lake-school-district":
            assert (j.county_fips or f.county.fips) == r["county_fips"], j.slug
        assert j.slug in boards, j.slug
    # Every school district in the registry is one of the spine's.
    for _, _, j in registry.jurisdiction_entries(enabled_only=False):
        if j.kind == "school_district":
            assert j.spine_id, j.slug


def test_ws7_school_boards_are_dark():
    govs = {j.slug: j for _, _, j in registry.jurisdiction_entries(enabled_only=False)}
    states: dict[str, int] = {}
    for _, f, b in registry.body_entries(enabled_only=False):
        if f.county is None or f.county.fips in BIG_EIGHT_FIPS or b.legacy_order is not None:
            continue
        states[b.coverage_state] = states.get(b.coverage_state, 0) + 1
        assert b.kind == "school_board", b.slug
        assert not b.enabled and not govs[b.jurisdiction].enabled, b.slug
        assert not b.coverage.claims_any, b.slug
        assert all(s.collector is None and not s.enabled for s in b.sources), b.slug
        # "Not yet" means we know where it publishes; "unknown" means we do not.
        assert bool(b.sources) == (b.coverage_state == "not_yet"), b.slug
        assert (b.records_mode == "online") == (b.coverage_state == "not_yet"), b.slug
    assert states == {"not_yet": 133, "unknown": 49}


def test_spine_id_repeats_are_refused(regdir: Path):
    pope = _load(regdir / "pope.yaml")
    dup = next(j for j in pope["jurisdictions"] if j.get("spine_id"))
    path = regdir / "garland.yaml"
    data = _load(path)
    target = next(j for j in data["jurisdictions"] if j.get("spine_id"))
    target["spine_id"] = dup["spine_id"]
    _write(path, data)
    _refused(regdir, f"spine_id {dup['spine_id']} is also")


def test_every_source_names_a_real_collector():
    steps = set(ingest.STEPS)
    for _, _, b in registry.body_entries(enabled_only=False):
        for src in b.sources:
            c = src.collector
            assert c is None or c in steps or c.startswith("platform:"), (b.slug, src.key, c)


def test_no_source_is_enabled_yet():
    # The source scheduler (WS4) is not built; every source lands dark.
    for _, _, b in registry.body_entries(enabled_only=False):
        assert not any(s.enabled for s in b.sources), b.slug


def test_records_fed_bodies_name_an_office_not_a_person():
    pope = next(b for _, _, b in registry.body_entries() if b.slug == "pope-quorum-court")
    assert pope.records_mode == "both"
    assert pope.coverage_state == "records_request"
    assert pope.custodian is not None
    assert pope.custodian.office == "Pope County Clerk"
    assert pope.custodian.request_tier == "A"


def test_county_table_is_all_75():
    assert len(AR_COUNTIES) == 75
    assert county_slug("St. Francis County") == "st-francis"
    assert county_slug("Hot Spring County") == "hot-spring"
    assert len({county_slug(n) for n in AR_COUNTIES.values()}) == 75


def test_cli_check_passes(capsys):
    from legtrack_platform.docket.registry import __main__ as cli

    assert cli.main([]) == 0
    assert "30 enabled bodies" in capsys.readouterr().out


# ---------------------------------------------------------------------------
# Bad files are refused
# ---------------------------------------------------------------------------


def _load(path: Path) -> dict:
    return yaml.safe_load(path.read_text())


def _write(path: Path, data: dict) -> None:
    path.write_text(yaml.safe_dump(data, sort_keys=False, allow_unicode=True))


@pytest.fixture
def regdir(tmp_path: Path) -> Path:
    d = tmp_path / "registry"
    d.mkdir()
    for p in registry.REGISTRY_DIR.glob("*.yaml"):
        shutil.copy(p, d / p.name)
    return d


def _body(data: dict, slug: str) -> dict:
    return next(b for b in data["bodies"] if b["slug"] == slug)


def _refused(regdir: Path, match: str) -> None:
    with pytest.raises(RegistryError, match=match):
        load_dir(regdir)


def test_copied_registry_loads(regdir: Path):
    files = load_dir(regdir)
    assert sum(len(f.bodies) for f in files.values()) == 337
    assert sum(b.enabled for f in files.values() for b in f.bodies) == 30


def _mutate(regdir: Path, name: str, fn) -> None:
    data = _load(regdir / name)
    fn(data)
    _write(regdir / name, data)


BAD_FILES = [
    # (file, mutation, error the loader must give)
    ("pope.yaml", lambda d: d.update(extra_key=1), "extra_key"),
    ("pope.yaml", lambda d: d.update(schema_version=2), "schema_version"),
    ("pope.yaml", lambda d: d["county"].update(fips="05999"), "05999"),
    ("pope.yaml", lambda d: d["county"].update(name="Pope Parish"), "Pope Parish"),
    ("pope.yaml", lambda d: d["places"][0].update(zip="7280"), "zip"),
    ("pope.yaml", lambda d: d["places"][0].pop("enabled"), "enabled"),
    (
        "garland.yaml",
        lambda d: d["places"].append({"zip": "72801", "name": "X", "enabled": True}),
        "72801",
    ),
    ("pope.yaml", lambda d: d["jurisdictions"][0].update(level="township"), "township"),
    ("pope.yaml", lambda d: d["jurisdictions"][0].update(kind="county"), "does not belong"),
    (
        "pope.yaml",
        lambda d: d["jurisdictions"][0].update(census_class_source=None),
        "census_class_source",
    ),
    ("pope.yaml", lambda d: d["jurisdictions"][0].update(geoid=None), "geoid"),
    (
        "garland.yaml",
        lambda d: d["jurisdictions"][0].update(slug="city-of-russellville"),
        "city-of-russellville",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court").update(kind="county_board"),
        "county_board",
    ),
    ("pope.yaml", lambda d: _body(d, "pope-quorum-court").update(level="city"), "level"),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court").update(jurisdiction="nowhere"),
        "nowhere",
    ),
    ("pope.yaml", lambda d: _body(d, "pope-quorum-court").update(seat_key=None), "seat_key"),
    ("pope.yaml", lambda d: _body(d, "rsd-school-board").update(seat_key="12-60"), "seat_key"),
    ("pope.yaml", lambda d: _body(d, "pope-quorum-court").pop("tier"), "tier"),
    ("pope.yaml", lambda d: _body(d, "pope-quorum-court").update(tier="Z"), "tier"),
    ("pope.yaml", lambda d: _body(d, "pope-quorum-court").update(custodian=None), "custodian"),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court")["custodian"].update(email="clerk@example.org"),
        "source_url",
    ),
    ("pope.yaml", lambda d: _body(d, "pope-quorum-court")["coverage"].pop("note"), "note"),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court")["coverage"].update(votes_note=" "),
        "votes_note",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court").update(
            coverage_override={"state": "live", "reason": "short", "expires_on": "2026-12-01"}
        ),
        "reason",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court").update(
            coverage_override={
                "state": "live",
                "reason": "Clerk mailed journals",
                "expires_on": "soon",
            }
        ),
        "expires_on",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["cadence"].pop("source_url"),
        "source_url",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["cadence"].update(meets="daily"),
        "meets",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["sources"][0].update(adapter="ftp"),
        "ftp",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["sources"][0].update(platform="myspace"),
        "myspace",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["sources"][0].update(roles=[]),
        "roles",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["sources"][0].update(url="not a url"),
        "url",
    ),
    (
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council")["sources"].append(
            copy.deepcopy(_body(d, "russellville-city-council")["sources"][0])
        ),
        "repeat",
    ),
    ("pope.yaml", lambda d: _body(d, "russellville-city-council").update(sources=[]), "collector"),
    (
        "pope.yaml",
        lambda d: _body(d, "pope-quorum-court").update(records_mode="online"),
        "records_request",
    ),
    (
        "mississippi.yaml",
        lambda d: _body(d, "mississippi-quorum-court").update(records_mode="online"),
        "nothing_online",
    ),
    (
        "mississippi.yaml",
        lambda d: _body(d, "mississippi-quorum-court")["coverage"].update(minutes=True),
        "claim",
    ),
    (
        "garland.yaml",
        lambda d: _body(d, "lakeside-school-board")["coverage"].update(agendas=True),
        "claim",
    ),
    ("pope.yaml", lambda d: d["jurisdictions"][0].update(enabled=False), "not"),
    (
        "_state.yaml",
        lambda d: d.update(places=[{"zip": "72201", "name": "X", "enabled": True}]),
        "state",
    ),
    ("pope.yaml", lambda d: _body(d, "rsd-school-board").update(legacy_order=1), "legacy_order"),
    ("pope.yaml", lambda d: _body(d, "rsd-school-board").update(slug="Bad Slug"), "slug"),
]


@pytest.mark.parametrize(("name", "mutate", "match"), BAD_FILES)
def test_bad_file_is_refused(regdir: Path, name: str, mutate, match: str):
    _mutate(regdir, name, mutate)
    _refused(regdir, match)


def test_wrong_file_name_is_refused(regdir: Path):
    (regdir / "pope.yaml").rename(regdir / "pope-county.yaml")
    _refused(regdir, "must be named pope.yaml")


def test_duplicate_yaml_key_is_refused(regdir: Path):
    p = regdir / "pope.yaml"
    p.write_text(
        p.read_text().replace("schema_version: 1\n", "schema_version: 1\nschema_version: 1\n", 1)
    )
    _refused(regdir, "schema_version")


def test_not_yaml_is_refused(regdir: Path):
    (regdir / "pope.yaml").write_text("bodies: [unclosed\n")
    _refused(regdir, "not valid YAML")


def test_errors_name_every_bad_file(regdir: Path):
    _mutate(regdir, "pope.yaml", lambda d: d.update(extra_key=1))
    _mutate(regdir, "garland.yaml", lambda d: d.update(extra_key=1))
    with pytest.raises(RegistryError) as e:
        load_dir(regdir)
    assert "pope.yaml" in str(e.value)
    assert "garland.yaml" in str(e.value)


def test_unquoted_numbers_are_refused(regdir: Path):
    p = regdir / "pope.yaml"
    p.write_text(p.read_text().replace("seat_key: '12060'", "seat_key: 12060", 1))
    _refused(regdir, "seat_key")


def test_parse_file_reads_one_file():
    f = parse_file(registry.REGISTRY_DIR / "pope.yaml")
    assert f.county is not None
    assert f.county.fips == "05115"


# ---------------------------------------------------------------------------
# New bodies land dark
# ---------------------------------------------------------------------------


NEW_COUNTY = """\
schema_version: 1
scope: county
county:
  name: Yell County
  fips: '05149'
places:
- zip: '72834'
  name: Dardanelle
  enabled: false
jurisdictions:
- slug: yell-county
  level: county
  kind: county
  name: Yell County
  geoid: null
  boundary_layer: null
  enabled: false
bodies:
- slug: yell-quorum-court
  jurisdiction: yell-county
  level: county
  kind: quorum_court
  name: Yell County Quorum Court
  short_name: Quorum Court
  enabled: false
  tier: B
  records_mode: null
  coverage_state: unknown
  coverage:
    agendas: false
    minutes: false
    named_votes: false
    video: false
    note: null
"""


def test_disabled_county_loads_but_serves_nothing(regdir: Path):
    (regdir / "yell.yaml").write_text(NEW_COUNTY)
    files = load_dir(regdir)
    assert list(files)[-1] == "yell.yaml"
    assert "yell-quorum-court" not in {b.slug for _, _, b in registry.body_entries(files)}
    assert "yell-county" not in {j.slug for _, _, j in registry.jurisdiction_entries(files)}
    assert {b.slug for _, _, b in registry.body_entries(files, enabled_only=False)} >= {
        "yell-quorum-court"
    }


def test_enabled_body_needs_enabled_government(regdir: Path):
    (regdir / "yell.yaml").write_text(
        NEW_COUNTY.replace("  enabled: false\n  tier: B", "  enabled: true\n  tier: B")
    )
    _refused(regdir, "yell-quorum-court is enabled but yell-county is not")


# ---------------------------------------------------------------------------
# ensure_registry writes the tables
# ---------------------------------------------------------------------------


async def _sync(files=None) -> None:
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        if files is None:
            await ingest.ensure_registry(db)
        else:
            saved = registry.FILES
            registry.FILES = files
            try:
                await ingest.ensure_registry(db)
            finally:
                registry.FILES = saved
    await engine.dispose()


async def _query(stmt):
    engine = create_async_engine(TEST_DB_URL, future=True)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        out = (await db.execute(stmt)).all()
    await engine.dispose()
    return out


async def test_ensure_registry_writes_yaml_fields_and_keeps_ids(regdir: Path, caplog):
    await _sync()
    before = dict(await _query(select(LocalBody.slug, LocalBody.id)))
    jur_before = dict(await _query(select(LocalJurisdiction.slug, LocalJurisdiction.id)))
    assert set(before) >= {b.slug for b in registry.BODIES}

    # Idempotent: a second run changes no id.
    await _sync()
    assert dict(await _query(select(LocalBody.slug, LocalBody.id))) == before
    assert dict(await _query(select(LocalJurisdiction.slug, LocalJurisdiction.id))) == jur_before

    async def body_reg(slug: str) -> LocalBodyRegistry:
        rows = await _query(
            select(LocalBodyRegistry)
            .join(LocalBody, LocalBody.id == LocalBodyRegistry.body_id)
            .where(LocalBody.slug == slug)
        )
        return rows[0][0]

    pope_qc = await body_reg("pope-quorum-court")
    assert pope_qc.registry_file == "pope.yaml"
    assert pope_qc.tier == "A"
    assert pope_qc.records_mode == "both"
    assert pope_qc.coverage_state == "records_request"
    assert pope_qc.custodian["office"] == "Pope County Clerk"
    assert pope_qc.seat_key == "Pope"
    council = await body_reg("russellville-city-council")
    assert council.cadence["meets"] == "monthly"
    assert council.cadence["expected_days"] == 31
    assert (await body_reg("ar-house")).tier is None
    ((n_reg,),) = await _query(select(func.count()).select_from(LocalBodyRegistry))
    assert n_reg >= len(registry.BODIES)
    ((pope,),) = await _query(
        select(LocalJurisdictionRegistry)
        .join(LocalJurisdiction, LocalJurisdiction.id == LocalJurisdictionRegistry.jurisdiction_id)
        .where(LocalJurisdiction.slug == "pope-county")
    )
    assert pope.county_fips == "05115"
    assert pope.census_class == "H1"
    assert pope.kind == "county"
    assert pope.registry_file == "pope.yaml"

    # The served rows are not rewritten when nothing they serve changed.
    stamps = dict(await _query(select(LocalBody.slug, LocalBody.updated_at)))
    await _sync()
    assert dict(await _query(select(LocalBody.slug, LocalBody.updated_at))) == stamps

    n_sources = sum(len(b.sources) for _, _, b in registry.body_entries())
    ((count,),) = await _query(select(func.count()).select_from(LocalBodySource))
    assert count == n_sources
    ((enabled,),) = await _query(
        select(func.count()).select_from(LocalBodySource).where(LocalBodySource.enabled)
    )
    assert enabled == 0

    # A source dropped from the YAML is deleted; a new disabled county writes nothing;
    # a body switched off is left as it is and logged.
    _mutate(
        regdir,
        "pope.yaml",
        lambda d: _body(d, "russellville-city-council").update(
            sources=_body(d, "russellville-city-council")["sources"][:1]
        ),
    )
    _mutate(regdir, "pope.yaml", lambda d: _body(d, "rsd-school-board").update(enabled=False))
    (regdir / "yell.yaml").write_text(NEW_COUNTY)
    files = load_dir(regdir)
    try:
        # alembic's fileConfig (conftest) disables loggers created before it ran.
        ingest.log.disabled = False
        with caplog.at_level(logging.WARNING, logger="docket.ingest"):
            await _sync(files)
        assert "rsd-school-board" in caplog.text
        council_id = before["russellville-city-council"]
        ((left,),) = await _query(
            select(func.count())
            .select_from(LocalBodySource)
            .where(LocalBodySource.body_id == council_id)
        )
        assert left == 1
        assert not await _query(select(LocalBody.id).where(LocalBody.slug == "yell-quorum-court"))
        assert not await _query(
            select(LocalJurisdiction.id).where(LocalJurisdiction.slug == "yell-county")
        )
        assert dict(await _query(select(LocalBody.slug, LocalBody.id))) == before
    finally:
        await _sync()
    ((count,),) = await _query(select(func.count()).select_from(LocalBodySource))
    assert count == n_sources


def test_schema_module_exports():
    # The authoring guide points at these names.
    for name in ("PLATFORMS", "ADAPTERS", "CADENCE_DAYS", "load_dir", "parse_file"):
        assert hasattr(schema, name)
