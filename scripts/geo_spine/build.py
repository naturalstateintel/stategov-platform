# /// script
# requires-python = ">=3.12"
# dependencies = [
#   "geopandas==1.2.0",
#   "pyogrio==0.13.0",
#   "shapely==2.2.0",
#   "pandas==3.1.0",
#   "pyproj==3.8.0",
#   "numpy==2.5.4",
#   "openpyxl==3.1.5",
# ]
# ///
"""Build the Square geography spine (statewide plan WS3, section 2.1).

Reads stored bulk files only. It never makes a network request: the inputs are
downloaded once by hand (Census and HRSA from their federal bulk hosts; the
Arkansas GIS Office layers through the fetch path the plan allows) and checked
here against the sha256 values in ``sources.json``. A file that does not match
stops the build.

    uv run apps/platform-api/scripts/geo_spine/build.py \
        --raw ~/Projects/square-geo-spine/raw \
        --out apps/platform-api/src/legtrack_platform/docket/geo_spine_data

Writes, all sorted and gzipped with a zero mtime so the same inputs give the
same bytes:

- ``zips.csv.gz``: the 706 USPS zips (HRSA crosswalk), their ZCTA, kind,
  2020 residents in Arkansas, primary county.
- ``governments.csv.gz``: 75 counties, 501 incorporated places, 238 school
  districts, with stable ids (uuid5 of the key) and every source id.
- ``zip_governments.csv.gz``: one row for each government with residents in
  the zip, with residents, population share, area share and the small-part
  flag (under 5% of the zip's residents).
- ``boundaries.jsonl.gz``: one simplified outline per government and per ZCTA.
- ``manifest.json``: spine version, source versions, counts, checks, and the
  coverage-rule comparison (area cutoff against residents).

Method. Shares come from 2020 Census blocks: each block's internal point
(INTPTLAT20/INTPTLON20, published by Census) is placed in one ZCTA, one county
(from its GEOID), one city or town (AGIO city limits, current to the AGIO
download) and one school district (AGIO, which has the 4 districts formed in
March 2026 that TIGER does not). A government is listed for a zip when it holds
at least one 2020 resident of the zip; for a zip with no residents, when it
covers at least 1% of the zip's area. Area shares use NAD83 Conus Albers
(EPSG:5070).
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import geopandas as gpd
import numpy as np
import pandas as pd
import shapely
from shapely.geometry import mapping

HERE = Path(__file__).resolve().parent
CRS = 5070
STATE = "05"
# The namespace for government and boundary ids. Never change it: the ids are
# what follows and the registry will key on.
NAMESPACE = uuid.UUID("6f1c4c1e-9a3b-5d7e-8f20-5ae0a2c0d305")
SMALL_PART = 0.05
ZERO_POP_MIN_AREA = 0.01
# About 10 m at Arkansas latitudes; the live boundaries are simplified to 5 m.
SIMPLIFY_DEG = 0.0001
COORD_DP = 6

CITY_CLASS = {"First Class": "first_class", "Second Class": "second_class", "Incorporated": "town"}


def gov_id(key: str) -> str:
    return str(uuid.uuid5(NAMESPACE, key))


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def load_sources(raw: Path) -> dict[str, dict]:
    spec = json.loads((HERE / "sources.json").read_text())
    out = {}
    bad = []
    for s in spec["sources"]:
        p = raw / s["file"]
        if not p.exists():
            if s.get("optional"):
                continue
            bad.append(f"missing {p}")
            continue
        got = sha256(p)
        if got != s["sha256"]:
            bad.append(f"{s['file']}: sha256 {got} does not match sources.json {s['sha256']}")
        out[s["key"]] = {**s, "path": p, "bytes": p.stat().st_size}
    if bad:
        sys.exit("geo spine build stopped:\n  " + "\n  ".join(bad))
    return out


def read_zip(src: dict, **kw) -> gpd.GeoDataFrame:
    return gpd.read_file(f"zip://{src['path']}", **kw)


def read_geojson(src: dict) -> gpd.GeoDataFrame:
    return gpd.read_file(src["path"])


def csv_gz(df: pd.DataFrame) -> bytes:
    buf = io.StringIO()
    df.to_csv(buf, index=False, lineterminator="\n", float_format="%.6f")
    return gzip.compress(buf.getvalue().encode("utf-8"), mtime=0)


def round_coords(geom):
    return shapely.set_precision(geom, 10**-COORD_DP, mode="pointwise")


def build(raw: Path, out: Path, overrides: dict) -> dict:
    src = load_sources(raw)
    checks: dict[str, object] = {}

    # ---- counties (TIGER 2026) -------------------------------------------
    county = read_zip(src["tiger_county"])
    county = county[county.STATEFP == STATE].to_crs(CRS)[["GEOID", "NAME", "NAMELSAD", "geometry"]]
    assert len(county) == 75, len(county)
    agio_cty = read_geojson(src["agio_counties"])
    checks["counties_tiger_vs_agio_same_fips"] = sorted(county.GEOID) == sorted(agio_cty.statefips)
    state = shapely.union_all(county.geometry.values)

    # ---- zips (HRSA UDS 2025) ---------------------------------------------
    hrsa = pd.read_excel(src["hrsa_zip_zcta"]["path"], dtype=str)
    hrsa = hrsa[hrsa.STATE == "AR"].copy()
    hrsa["kind"] = hrsa.ZIP_TYPE.map(
        {"Zip Code Area": "standard", "Post Office or large volume customer": "po_box"}
    )
    assert hrsa.kind.notna().all(), hrsa.ZIP_TYPE.unique()
    zctas = sorted(set(hrsa.ZCTA))

    # ---- ZCTAs (TIGER 2026, 2020 ZCTAs) -------------------------------------
    bbox = tuple(county.to_crs(4269).total_bounds)
    zcta = read_zip(src["tiger_zcta"], bbox=bbox)
    zcta = zcta[zcta.ZCTA5CE20.isin(zctas)].to_crs(CRS)[["ZCTA5CE20", "geometry"]]
    zcta = zcta.rename(columns={"ZCTA5CE20": "zcta"}).sort_values("zcta").reset_index(drop=True)
    missing = sorted(set(zctas) - set(zcta.zcta))
    assert not missing, f"ZCTAs in the crosswalk but not in TIGER: {missing}"
    zcta["zarea"] = zcta.area
    zcta["ar_area"] = zcta.geometry.intersection(state).area
    zcta["ar_area_share"] = zcta.ar_area / zcta.zarea

    # ---- places (AGIO city limits, joined to TIGER 2026) -------------------
    agio_pl = read_geojson(src["agio_municipal"]).to_crs(CRS)
    agio_pl["geoid"] = STATE + agio_pl.city_fips.str.strip()
    tiger_pl = read_zip(src["tiger_place"])
    tiger_inc = tiger_pl[tiger_pl.FUNCSTAT == "A"].set_index("GEOID")
    checks["places_agio"] = len(agio_pl)
    checks["places_tiger_funcstat_a"] = len(tiger_inc)
    checks["places_agio_equals_tiger"] = sorted(agio_pl.geoid) == sorted(tiger_inc.index)
    assert checks["places_agio_equals_tiger"], "AGIO and TIGER incorporated places differ"
    assert agio_pl.geoid.is_unique

    # ---- school districts (AGIO, joined to TIGER 2026 UNSD) ----------------
    agio_sd = read_geojson(src["agio_school_districts"]).to_crs(CRS)
    agio_sd["lea"] = agio_sd["lea"].str.strip()
    agio_sd["nces"] = agio_sd["unified"].fillna("").str.strip()
    agio_sd["geoid"] = [STATE + n if n else None for n in agio_sd.nces]
    tiger_sd = read_zip(src["tiger_unsd"])
    tiger_sd = tiger_sd[tiger_sd.UNSDLEA != "99999"].set_index("GEOID")
    agio_geoids = set(agio_sd.geoid.dropna())
    checks["school_districts_agio"] = len(agio_sd)
    checks["school_districts_tiger"] = len(tiger_sd)
    checks["school_districts_tiger_missing_from_agio"] = sorted(set(tiger_sd.index) - agio_geoids)
    new_sd = agio_sd[agio_sd.geoid.isna()]
    checks["school_districts_agio_only"] = sorted(
        f"{r.lea} {r['name']}" for _, r in new_sd.iterrows()
    )
    assert agio_sd.lea.is_unique

    # ---- 2020 blocks ----------------------------------------------------------
    blk = read_zip(
        src["tiger_tabblock20"],
        columns=["GEOID20", "POP20", "HOUSING20", "INTPTLAT20", "INTPTLON20"],
        ignore_geometry=True,
    )
    blk["POP20"] = blk.POP20.astype(int)
    blk["HOUSING20"] = blk.HOUSING20.astype(int)
    pts = gpd.GeoDataFrame(
        blk[["GEOID20", "POP20", "HOUSING20"]],
        geometry=gpd.points_from_xy(blk.INTPTLON20.astype(float), blk.INTPTLAT20.astype(float)),
        crs=4269,
    ).to_crs(CRS)
    pts["county"] = pts.GEOID20.str[:5]
    checks["blocks"] = len(pts)
    checks["blocks_pop20"] = int(pts.POP20.sum())

    def tag(polys: gpd.GeoDataFrame, col: str) -> pd.Series:
        j = gpd.sjoin(
            pts[["GEOID20", "geometry"]], polys[[col, "geometry"]], how="left", predicate="within"
        )
        dup = j[j.duplicated("GEOID20", keep=False)]
        # A point inside two features of one layer (an overlap in the source):
        # keep the smallest key so the build is deterministic, and report it.
        j = j.sort_values(["GEOID20", col]).drop_duplicates("GEOID20", keep="first")
        return j.set_index("GEOID20")[col].reindex(pts.GEOID20).values, int(dup.GEOID20.nunique())

    pts["zcta"], checks["blocks_in_two_zctas"] = tag(zcta, "zcta")
    pts["place"], checks["blocks_in_two_places"] = tag(agio_pl, "geoid")
    pts["sd"], checks["blocks_in_two_school_districts"] = tag(agio_sd, "lea")
    in_zcta = pts[pts.zcta.notna()]
    checks["blocks_in_a_mapped_zcta"] = len(in_zcta)
    checks["residents_in_a_mapped_zcta"] = int(in_zcta.POP20.sum())
    checks["residents_outside_every_school_district"] = int(pts[pts.sd.isna()].POP20.sum())

    zpop = in_zcta.groupby("zcta").agg(pop=("POP20", "sum"), hu=("HOUSING20", "sum"))
    zcta = zcta.join(zpop, on="zcta")
    zcta[["pop", "hu"]] = zcta[["pop", "hu"]].fillna(0).astype(int)

    # ---- governments --------------------------------------------------------
    gov_rows = []
    county_pop = pts.groupby("county").POP20.sum()
    place_pop = pts.groupby("place").POP20.sum()
    sd_pop = pts.groupby("sd").POP20.sum()

    def primary_county(geom) -> str:
        """The county holding most of the feature's area (counties nest exactly
        only for blocks; places and districts can cross county lines)."""
        hits = county[county.intersects(geom)]
        if hits.empty:
            return None
        areas = hits.geometry.intersection(geom).area
        return hits.loc[areas.idxmax(), "GEOID"]

    for _, r in county.sort_values("GEOID").iterrows():
        key = f"county:{r.GEOID}"
        gov_rows.append(
            dict(
                id=gov_id(key),
                key=key,
                kind="county",
                name=r.NAMELSAD,
                short_name=r.NAME,
                geoid=r.GEOID,
                county_fips=r.GEOID,
                place_fips=None,
                lea_id=None,
                nces_id=None,
                census_class="county",
                city_class=None,
                active=True,
                valid_from=None,
                name_source="tiger_county",
                boundary_source="tiger_county",
                notes=None,
                pop2020=int(county_pop.get(r.GEOID, 0)),
            )
        )

    place_status = overrides.get("place_status", {})
    for _, r in agio_pl.sort_values("geoid").iterrows():
        key = f"place:{r.geoid}"
        ov = place_status.get(r.geoid, {})
        cls = ov.get("city_class") or CITY_CLASS[r.classification]
        t = tiger_inc.loc[r.geoid]
        lsad = {"25": "city", "43": "town"}[t.LSAD]
        nm = r.city_name.strip()
        gov_rows.append(
            dict(
                id=gov_id(key),
                key=key,
                kind="town" if cls == "town" else "city",
                name=("Town of " if cls == "town" else "City of ") + nm,
                short_name=nm,
                geoid=r.geoid,
                county_fips=primary_county(r.geometry),
                place_fips=r.geoid,
                lea_id=None,
                nces_id=None,
                census_class=lsad,
                city_class=cls,
                active=ov.get("active", True),
                valid_from=None,
                name_source="agio_municipal",
                boundary_source="agio_municipal",
                notes=ov.get("note"),
                pop2020=int(place_pop.get(r.geoid, 0)),
            )
        )

    for _, r in agio_sd.sort_values("lea").iterrows():
        key = f"school_district:{r.lea}"
        geoid = r.geoid if pd.notna(r.geoid) else None
        if geoid is not None:
            name = tiger_sd.loc[geoid, "NAME"]
            name_source = "tiger_unsd"
            active, notes, valid_from = True, None, None
        else:
            name = f"{r['name'].strip()} School District"
            name_source = "agio_school_districts"
            began = (
                datetime.fromtimestamp(r.begin_date / 1000, UTC)
                .astimezone(ZoneInfo("America/Chicago"))
                .date()
                if pd.notna(r.begin_date)
                else None
            )
            # AGIO records the election that formed the district. Lane 04 found
            # no DESE NID entry and no confirmed board, so active stays unknown.
            active = None
            valid_from = None if began is None else began.isoformat()
            notes = (
                f"AGIO: {str(r.edit_desc or '').strip()}; {str(r.comment_ or '').strip()}. "
                "Not in TIGER 2026, NCES or the DESE NID as of 2026-10-26; board not confirmed."
            )
        gov_rows.append(
            dict(
                id=gov_id(key),
                key=key,
                kind="school_district",
                name=name,
                short_name=r["name"].strip(),
                geoid=geoid,
                county_fips=primary_county(r.geometry),
                place_fips=None,
                lea_id=r.lea,
                nces_id=None if geoid is None else geoid[2:],
                census_class="unified" if geoid else None,
                city_class=None,
                active=active,
                valid_from=valid_from,
                name_source=name_source,
                boundary_source="agio_school_districts",
                notes=notes,
                pop2020=int(sd_pop.get(r.lea, 0)),
            )
        )
    gov = pd.DataFrame(gov_rows)
    assert gov.key.is_unique and gov.id.is_unique
    counts = gov.kind.value_counts().to_dict()
    checks["governments"] = {k: int(v) for k, v in sorted(counts.items())}
    by_key = gov.set_index("key")

    # ---- zip x government shares -------------------------------------------
    layers = {
        "county": (
            county.rename(columns={"GEOID": "gkey"}).assign(gkey=lambda d: "county:" + d.gkey),
            "county",
            lambda v: "county:" + v,
        ),
        "place": (agio_pl.assign(gkey="place:" + agio_pl.geoid), "place", lambda v: "place:" + v),
        "school_district": (
            agio_sd.assign(gkey="school_district:" + agio_sd.lea),
            "sd",
            lambda v: "school_district:" + v,
        ),
    }
    share_rows = []
    for layer, (polys, col, keyf) in layers.items():
        ov = gpd.overlay(
            zcta[["zcta", "zarea", "geometry"]],
            polys[["gkey", "geometry"]],
            how="intersection",
            keep_geom_type=True,
        )
        ov["area_share"] = ov.area / ov.zarea
        area = ov.groupby(["zcta", "gkey"]).area_share.sum()
        p = in_zcta[in_zcta[col].notna()].copy()
        p["gkey"] = p[col].map(keyf)
        res = p.groupby(["zcta", "gkey"]).POP20.sum()
        m = (
            pd.concat([res.rename("residents"), area.rename("area_share")], axis=1)
            .fillna(0)
            .reset_index()
        )
        m["layer"] = layer
        share_rows.append(m)
    sh = pd.concat(share_rows, ignore_index=True)
    sh["residents"] = sh.residents.astype(int)
    sh = sh.merge(zcta[["zcta", "pop", "ar_area_share"]], on="zcta")
    # Links today's area cutoff keeps that hold no residents (annexed fields, lakes).
    empty_kept = int(
        (
            (sh.layer == "place") & (sh["pop"] > 0) & (sh.residents == 0) & (sh.area_share >= 0.01)
        ).sum()
    )
    keep = (sh.residents >= 1) | ((sh["pop"] == 0) & (sh.area_share >= ZERO_POP_MIN_AREA))
    sh = sh[keep].copy()
    sh["pop_share"] = np.where(sh["pop"] > 0, sh.residents / sh["pop"].where(sh["pop"] > 0), np.nan)
    sh["share"] = np.where(sh["pop"] > 0, sh.pop_share, sh.area_share / sh.ar_area_share)
    sh["small_part"] = sh.share < SMALL_PART
    sh["method"] = np.where(sh["pop"] > 0, "blocks2020_residents", "area_no_residents")

    # Comparison with the rule the API uses today (area share >= 1%), for cities
    # and towns: links with at least 1% of the zip's residents that the area
    # cutoff drops (lane 02 counted 149 links, 52,114 residents, on TIGER places).
    pl = sh[(sh.layer == "place") & (sh["pop"] > 0)]
    dropped = pl[(pl.pop_share >= 0.01) & (pl.area_share < 0.01)]
    any_res = pl[pl.area_share < 0.01]
    checks["area_rule_comparison"] = {
        "place_links_with_1pct_residents_dropped_by_area_cutoff": len(dropped),
        "residents_in_those_links": int(dropped.residents.sum()),
        "place_links_with_any_residents_dropped_by_area_cutoff": len(any_res),
        "residents_in_those": int(any_res.residents.sum()),
        "place_links_the_area_cutoff_keeps_with_no_residents": empty_kept,
    }
    # Same count on TIGER 2026 places, which is how lane 02 measured it.
    tiger_inc_g = gpd.GeoDataFrame(
        tiger_inc.reset_index(), geometry="geometry", crs=tiger_pl.crs
    ).to_crs(CRS)
    tp, _ = tag(tiger_inc_g, "GEOID")
    tmp = in_zcta.assign(tplace=pd.Series(tp, index=pts.index).loc[in_zcta.index])
    tres = tmp[tmp.tplace.notna()].groupby(["zcta", "tplace"]).POP20.sum().rename("residents")
    tov = gpd.overlay(
        zcta[["zcta", "zarea", "geometry"]],
        tiger_inc_g[["GEOID", "geometry"]],
        how="intersection",
        keep_geom_type=True,
    )
    tov["area_share"] = tov.area / tov.zarea
    tarea = (
        tov.groupby(["zcta", "GEOID"])
        .area_share.sum()
        .rename_axis(["zcta", "tplace"])
        .rename("area_share")
    )
    tm = (
        pd.concat([tres, tarea], axis=1)
        .fillna(0)
        .reset_index()
        .merge(zcta[["zcta", "pop"]], on="zcta")
    )
    tm = tm[tm["pop"] > 0]
    tm["pop_share"] = tm.residents / tm["pop"]
    tdrop = tm[(tm.pop_share >= 0.01) & (tm.area_share < 0.01)]
    checks["area_rule_comparison"]["on_tiger_places"] = {
        "links_with_1pct_residents_dropped": len(tdrop),
        "residents_in_those_links": int(tdrop.residents.sum()),
    }

    # ---- zips -----------------------------------------------------------------
    hz = hrsa.merge(
        zcta[["zcta", "pop", "hu", "ar_area_share", "geometry"]], left_on="ZCTA", right_on="zcta"
    )
    assert len(hz) == 706, len(hz)
    cty = sh[sh.layer == "county"].sort_values(
        ["zcta", "share", "gkey"], ascending=[True, False, True]
    )
    primary = cty.drop_duplicates("zcta").set_index("zcta").gkey.str.removeprefix("county:")
    plc = sh[sh.layer == "place"].groupby("zcta").share.sum()
    cent = gpd.GeoSeries(hz.geometry.values, crs=CRS).representative_point().to_crs(4326)
    zips = pd.DataFrame(
        dict(
            zip=hz.ZIP_CODE,
            zcta=hz.ZCTA,
            kind=hz.kind,
            mailing_name=hz.PO_NAME,
            zcta_join=hz.ZIP_JOIN_TYPE.map(
                {"Zip matches ZCTA": "same", "Spatial join to ZCTA": "spatial"}
            ),
            pop2020=hz["pop"].astype(int),
            housing2020=hz.hu.astype(int),
            ar_area_share=hz.ar_area_share.round(6),
            lat=cent.y.round(6).values,
            lon=cent.x.round(6).values,
            primary_county_fips=hz.ZCTA.map(primary).values,
            incorporated_share=hz.ZCTA.map(plc).fillna(0).clip(upper=1).round(6).values,
        )
    ).sort_values("zip")
    assert zips.zip.is_unique and len(zips) == 706

    zg = (
        hz[["ZIP_CODE", "ZCTA"]]
        .rename(columns={"ZIP_CODE": "zip", "ZCTA": "zcta"})
        .merge(sh, on="zcta")
    )
    zg = zg.merge(gov[["key", "id"]], left_on="gkey", right_on="key")
    zg = pd.DataFrame(
        dict(
            zip=zg.zip,
            government_id=zg.id,
            government_key=zg.gkey,
            layer=zg.layer,
            residents=zg.residents,
            pop_share=zg.pop_share.round(6),
            area_share=zg.area_share.round(6),
            share=zg.share.round(6),
            small_part=zg.small_part,
            method=zg.method,
        )
    ).sort_values(["zip", "layer", "share", "government_key"], ascending=[True, True, False, True])

    # ---- acceptance checks ---------------------------------------------------
    fails = []
    per = zg.groupby(["zip", "layer"]).share.sum().unstack("layer")
    if (zg[zg.layer == "county"].groupby("zip").size().reindex(zips.zip).fillna(0) < 1).any():
        fails.append("a zip has no county")
    for layer in ("county", "school_district"):
        off = per[layer].reindex(zips.zip).fillna(0)
        bad = off[(off - 1).abs() > 0.01]
        checks[f"zips_{layer}_share_off_by_more_than_0.01"] = sorted(bad.index)
        if len(bad):
            fails.append(f"{layer} shares do not sum to 1 for {sorted(bad.index)[:10]}")
    inc = per.get("place").reindex(zips.zip).fillna(0)
    checks["zips_with_no_city_or_town"] = int((inc == 0).sum())
    if (inc > 1.01).any():
        fails.append("city and town shares above 1")
    want = {("71913", "county:05059"), ("72315", "place:0527700")}
    have = set(zip(zg.zip, zg.government_key, strict=True))
    for w in sorted(want):
        checks[f"has {w[0]} {by_key.loc[w[1], 'name']}"] = w in have
        if w not in have:
            fails.append(f"{w} missing")
    for k, n in {"county": 75, "school_district": 238}.items():
        if counts.get(k) != n:
            fails.append(f"{k} count {counts.get(k)} != {n}")
    if counts.get("city", 0) + counts.get("town", 0) != 501:
        fails.append("place count != 501")
    checks["zips"] = len(zips)
    checks["zips_by_kind"] = {k: int(v) for k, v in zips.kind.value_counts().sort_index().items()}
    checks["zctas"] = int(zips.zcta.nunique())
    checks["zip_government_rows"] = len(zg)
    checks["zip_government_rows_by_layer"] = {
        k: int(v) for k, v in zg.layer.value_counts().sort_index().items()
    }
    checks["zctas_with_no_residents"] = sorted(zcta.loc[zcta["pop"] == 0, "zcta"])
    if fails:
        sys.exit("geo spine checks failed:\n  " + "\n  ".join(fails))

    # ---- boundaries ----------------------------------------------------------
    src_of = {
        "tiger_county": county.assign(gkey="county:" + county.GEOID),
        "agio_municipal": layers["place"][0],
        "agio_school_districts": layers["school_district"][0],
    }
    blines = []
    for source, frame in src_of.items():
        g4326 = frame[["gkey", "geometry"]].to_crs(4326)
        for _, r in g4326.sort_values("gkey").iterrows():
            geom = round_coords(shapely.simplify(r.geometry, SIMPLIFY_DEG, preserve_topology=True))
            blines.append(
                dict(
                    key=r.gkey,
                    government_id=by_key.loc[r.gkey, "id"],
                    layer=by_key.loc[r.gkey, "kind"],
                    source=source,
                    bbox=[round(v, COORD_DP) for v in geom.bounds],
                    geometry=mapping(geom),
                )
            )
    z4326 = zcta[["zcta", "geometry"]].to_crs(4326)
    for _, r in z4326.iterrows():
        geom = round_coords(shapely.simplify(r.geometry, SIMPLIFY_DEG, preserve_topology=True))
        blines.append(
            dict(
                key=f"zcta:{r.zcta}",
                government_id=None,
                layer="zcta",
                source="tiger_zcta",
                bbox=[round(v, COORD_DP) for v in geom.bounds],
                geometry=mapping(geom),
            )
        )
    blines.sort(key=lambda b: b["key"])
    bjson = "".join(json.dumps(b, separators=(",", ":"), sort_keys=True) + "\n" for b in blines)

    # ---- write -----------------------------------------------------------------
    out.mkdir(parents=True, exist_ok=True)
    files = {
        "zips.csv.gz": csv_gz(zips),
        "governments.csv.gz": csv_gz(gov.sort_values("key")),
        "zip_governments.csv.gz": csv_gz(zg),
        "boundaries.jsonl.gz": gzip.compress(bjson.encode("utf-8"), mtime=0),
    }
    digests = {}
    for name, data in files.items():
        (out / name).write_bytes(data)
        digests[name] = hashlib.sha256(data).hexdigest()
    version = hashlib.sha256(json.dumps(digests, sort_keys=True).encode()).hexdigest()[:16]
    manifest = {
        "spine_version": version,
        "rule": {
            "include": "at least one 2020 resident of the zip (blocks by internal point); a zip with no residents: at least 1% of its area",
            "small_part_below": SMALL_PART,
            "order": "share, descending",
            "share": "residents / the zip's 2020 residents in Arkansas; area share within Arkansas for a zip with no residents",
        },
        "files": digests,
        "sources": [
            {k: v for k, v in s.items() if k not in ("path", "optional")}
            for _, s in sorted(src.items())
        ],
        "overrides": overrides,
        "build": {
            "script_sha256": sha256(Path(__file__)),
            "crs_area": f"EPSG:{CRS}",
            "simplify_degrees": SIMPLIFY_DEG,
            "python": sys.version.split()[0],
            "geopandas": gpd.__version__,
            "shapely": shapely.__version__,
            "pandas": pd.__version__,
        },
        "checks": checks,
    }
    (out / "manifest.json").write_text(
        json.dumps(manifest, indent=1, sort_keys=False, default=str) + "\n"
    )
    return manifest


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--raw", required=True, type=Path)
    ap.add_argument("--out", required=True, type=Path)
    a = ap.parse_args()
    overrides = json.loads((HERE / "overrides.json").read_text())
    m = build(a.raw.expanduser(), a.out, overrides)
    print(
        json.dumps(
            {"spine_version": m["spine_version"], "checks": m["checks"]}, indent=1, default=str
        )
    )


if __name__ == "__main__":
    main()
