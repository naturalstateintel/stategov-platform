"""The geography spine (WS3): the packaged build, its load, and the shadow route.

Reads only the files in ``docket/geo_spine_data`` (built from public bulk
files by ``scripts/geo_spine/build.py``) and the test database.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
from collections import Counter, defaultdict

import httpx
import pytest
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from legtrack_platform.api.docket import _JurRow, order_jurisdictions, reset_rate_limits
from legtrack_platform.db import get_session
from legtrack_platform.docket import geo_spine
from legtrack_platform.docket.geo_spine import (
    GeoBoundary,
    GeoGovernment,
    GeoSpineVersion,
    GeoZip,
    GeoZipGovernment,
)
from legtrack_platform.main import app

from .conftest import TEST_DB_URL

DATA = geo_spine.DATA
HOT_SPRING_COUNTY = "county:05059"
GOSNELL = "place:0527700"


def _rows(name: str) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(gzip.decompress((DATA / name).read_bytes()).decode())))


# ---------------------------------------------------------------------------
# The packaged build (no database)
# ---------------------------------------------------------------------------


def test_files_match_the_manifest():
    m = geo_spine.manifest()
    assert set(m["files"]) == set(geo_spine.SPINE_FILES)
    for name, want in m["files"].items():
        assert hashlib.sha256((DATA / name).read_bytes()).hexdigest() == want, name
    digest = hashlib.sha256(json.dumps(m["files"], sort_keys=True).encode())
    assert m["spine_version"] == digest.hexdigest()[:16]


def test_every_input_is_pinned_and_public():
    for s in geo_spine.manifest()["sources"]:
        assert len(s["sha256"]) == 64, s["key"]
        assert s["url"].startswith("https://"), s["key"]
        assert s["vintage"] and s["retrieved"] and s["license"], s["key"]


def test_706_zips_and_the_government_counts():
    zips = _rows("zips.csv.gz")
    assert len(zips) == len({z["zip"] for z in zips}) == 706
    assert Counter(z["kind"] for z in zips) == {"standard": 581, "po_box": 125}
    govs = _rows("governments.csv.gz")
    kinds = Counter(g["kind"] for g in govs)
    assert kinds["county"] == 75
    assert kinds["city"] + kinds["town"] == 501
    assert kinds["school_district"] == 238
    # The four districts formed in 2026 are in AGIO only, with no Census geoid.
    new = sorted(g["lea_id"] for g in govs if g["kind"] == "school_district" and not g["geoid"])
    assert new == ["3107000", "4404000", "6905000", "6906000"]
    by_key = {g["key"]: g for g in govs}
    assert by_key["place:0515310"]["active"] == "False"  # Corinth, inactive (AML 2026)
    assert by_key["place:0518880"]["name"] == "City of Diamondhead"


def test_every_zip_has_a_county_and_layer_shares_sum_to_one():
    zips = {z["zip"] for z in _rows("zips.csv.gz")}
    share: dict[tuple[str, str], float] = defaultdict(float)
    for r in _rows("zip_governments.csv.gz"):
        share[(r["zip"], r["layer"])] += float(r["share"])
    for z in zips:
        assert abs(share[(z, "county")] - 1) <= 0.01, z
        assert abs(share[(z, "school_district")] - 1) <= 0.01, z
        assert share[(z, "place")] <= 1.01, z


def test_named_fixes_are_in_the_build():
    links = {(r["zip"], r["government_key"]): r for r in _rows("zip_governments.csv.gz")}
    hsc = links[("71913", HOT_SPRING_COUNTY)]
    assert int(hsc["residents"]) > 0 and float(hsc["pop_share"]) >= 0.01
    gos = links[("72315", GOSNELL)]
    assert int(gos["residents"]) == 2712  # every 2020 resident of Gosnell
    # Below the old 1%-of-area cutoff, which is why it was missing.
    assert float(gos["area_share"]) < 0.01


def test_population_rule_restores_the_dropped_links():
    cmp = geo_spine.manifest()["checks"]["area_rule_comparison"]
    assert cmp["place_links_with_1pct_residents_dropped_by_area_cutoff"] == 149
    assert cmp["place_links_with_any_residents_dropped_by_area_cutoff"] == 237
    # Counted per ZCTA: a PO box zip repeats the rows of the ZCTA it sits in.
    zctas = {z["zip"] for z in _rows("zips.csv.gz") if z["zcta_join"] == "same"}
    back = [
        r
        for r in _rows("zip_governments.csv.gz")
        if r["zip"] in zctas
        and r["layer"] == "place"
        and float(r["area_share"]) < 0.01
        and int(r["residents"]) > 0
    ]
    assert len(back) == 237
    assert sum(int(r["residents"]) for r in back) == cmp["residents_in_those"]


# ---------------------------------------------------------------------------
# Load and route (test database)
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def loaded():
    import asyncio

    async def go():
        engine = create_async_engine(TEST_DB_URL)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        async with maker() as db:
            first = await geo_spine.load_spine(db, force=True)
        async with maker() as db:
            again = await geo_spine.load_spine(db)
        await engine.dispose()
        return first, again

    return asyncio.run(go())


@pytest.fixture
async def sdb(loaded):
    engine = create_async_engine(TEST_DB_URL)
    maker = async_sessionmaker(engine, expire_on_commit=False)
    async with maker() as s:
        yield s
    await engine.dispose()


def test_load_is_idempotent(loaded):
    first, again = loaded
    assert first["status"] == "loaded"
    assert (first["zips"], first["governments"]) == (706, 814)
    assert again == {"status": "current", "version": first["version"]}


async def test_loaded_tables(sdb):
    count = lambda t: sdb.scalar(select(func.count()).select_from(t))  # noqa: E731
    assert await count(GeoZip) == 706
    assert await count(GeoGovernment) == 814
    assert await count(GeoSpineVersion) == 1
    assert await count(GeoZipGovernment) == sum(1 for _ in _rows("zip_governments.csv.gz"))
    assert await count(GeoBoundary) == 814 + 615
    no_county = await sdb.scalar(
        select(func.count())
        .select_from(GeoZip)
        .where(
            ~GeoZip.zip.in_(select(GeoZipGovernment.zip).where(GeoZipGovernment.layer == "county"))
        )
    )
    assert no_county == 0


async def test_flag_off_reads_nothing(sdb, monkeypatch):
    monkeypatch.delenv(geo_spine.FLAG, raising=False)
    assert not geo_spine.enabled()
    # No registry rows here; the area rule's empty answer stays empty.
    assert await geo_spine.zip_jurisdiction_ids(sdb, "71913") == set()


@pytest.fixture
async def api(sdb):
    async def _session():
        yield sdb

    app.dependency_overrides[get_session] = _session
    reset_rate_limits()
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://test"
    ) as c:
        yield c
    app.dependency_overrides.pop(get_session, None)


async def test_place_route_is_dark_without_the_flag(api, monkeypatch):
    monkeypatch.delenv(geo_spine.FLAG, raising=False)
    r = await api.get("/api/docket/place", params={"zip": "71913"})
    assert r.status_code == 404


async def test_place_route_serves_any_arkansas_zip(api, sdb, monkeypatch):
    monkeypatch.setenv(geo_spine.FLAG, "1")
    r = await api.get("/api/docket/place", params={"zip": "71913"})
    assert r.status_code == 200
    body = r.json()
    assert body["kind"] == "standard" and body["covered"] is True
    keys = [g["key"] for g in body["governments"]]
    assert HOT_SPRING_COUNTY in keys
    hsc = next(g for g in body["governments"] if g["key"] == HOT_SPRING_COUNTY)
    assert hsc["level"] == "county" and hsc["legacy_level"] == "county"
    assert hsc["small_part"] is True and hsc["residents"] > 0
    shares = [g["share"] for g in body["governments"]]
    assert shares == sorted(shares, reverse=True)
    assert body["outline"]["type"] in ("Polygon", "MultiPolygon")
    assert body["spine"]["version"] == geo_spine.manifest()["spine_version"]
    assert {s["key"] for s in body["spine"]["sources"]} >= {"tiger_tabblock20", "hrsa_zip_zcta"}

    r = await api.get("/api/docket/place", params={"zip": "72315"})
    gos = next(g for g in r.json()["governments"] if g["key"] == GOSNELL)
    assert (gos["name"], gos["level"], gos["legacy_level"]) == ("City of Gosnell", "city", "city")
    assert gos["residents"] == 2712 and gos["small_part"] is False

    # A PO box zip has no ZCTA of its own; it is placed in the one it sits in.
    r = await api.get("/api/docket/place", params={"zip": "72902"})
    assert r.status_code == 200 and r.json()["kind"] == "po_box"
    assert r.json()["zcta"] == "72901" and r.json()["zcta_join"] == "spatial"
    # It has no residents of its own; the counts it carries are its ZCTA's.
    zcta = await sdb.get(GeoZip, "72901")
    assert r.json()["population_2020"] is None and r.json()["housing_2020"] is None
    assert r.json()["zcta_population_2020"] == zcta.pop2020 > 0
    assert r.json()["zcta_housing_2020"] == zcta.housing2020 > 0
    std = (await api.get("/api/docket/place", params={"zip": "72901"})).json()
    assert std["population_2020"] == std["zcta_population_2020"] == zcta.pop2020

    # The zip with no residents keeps its governments by area.
    r = await api.get("/api/docket/place", params={"zip": "72905"})
    assert r.json()["population_2020"] == 0
    assert {g["method"] for g in r.json()["governments"]} == {"area_no_residents"}

    assert (await api.get("/api/docket/place", params={"zip": "10001"})).status_code == 404
    assert (await api.get("/api/docket/place", params={"zip": "7191"})).status_code == 400


def _jr(level: str, name: str, area_index: int | None, spine_rank: int = 0) -> _JurRow:
    return _JurRow(level, area_index, spine_rank, {"name": name, "level": level})


def test_spine_adds_go_after_the_existing_jurisdictions_of_their_level():
    """docs/docket-contract.md section 6: nothing the area rule serves moves.

    The coverage rows come back in no fixed order, so a spine-admitted row
    (City of Gosnell in 72315, below the area cutoff) must not take its place
    from them: it would decide which city an old build reads first.
    """
    rows = [
        _jr("schools", "Armorel", 0),
        _jr("city", "City of Gosnell", None, spine_rank=4),  # admitted by the spine
        _jr("county", "Mississippi County", 2),
        _jr("city", "City of Blytheville", 3),
        _jr("schools", "Gosnell", 4),
        _jr("city", "Town of Burdette", 5),
        _jr("city", "City of Newtown", None, spine_rank=2),  # a spine-only government
        _jr("schools", "Blytheville", 7),
    ]
    names = [e["name"] for e in order_jurisdictions(rows)]
    assert names == [
        "City of Blytheville",
        "Town of Burdette",
        "City of Newtown",
        "City of Gosnell",
        "Mississippi County",
        "Armorel",
        "Gosnell",
        "Blytheville",
    ]
    # With no spine rows the order is today's: by level, coverage order within.
    today = [r for r in rows if r.area_index is not None]
    assert [e["name"] for e in order_jurisdictions(today)] == [
        n for n in names if n not in ("City of Newtown", "City of Gosnell")
    ]


async def test_new_districts_stay_out_of_legacy_answers(sdb, monkeypatch):
    monkeypatch.setenv(geo_spine.FLAG, "1")
    kingston = await sdb.scalar(
        select(GeoGovernment).where(GeoGovernment.key == "school_district:4404000")
    )
    assert kingston.active is None and kingston.geoid is None
    assert kingston.valid_from.isoformat() == "2026-03-03"
    links = await geo_spine.zip_links(sdb, "72624")
    k = [lk for lk in links if lk.gov.key == "school_district:4404000"]
    assert k and not k[0].counts_for_legacy


def test_manifest_json_is_valid():
    m = json.loads((DATA / "manifest.json").read_text())
    assert m["rule"]["small_part_below"] == 0.05
