"""Load map layers (Census TIGERweb and the Arkansas GIS Office) into local_boundaries.

Shapes are stored simplified (about 5 m tolerance) as GeoJSON in lng/lat, with
a bounding box for fast point lookups. After loading, the share of the zip
inside each city, county and school district is written to local_zip_coverage.
"""

from __future__ import annotations

import json
import logging
import re
from urllib.parse import urlencode

import httpx
from sqlalchemy import delete, select
from sqlalchemy.ext.asyncio import AsyncSession

from . import geo, polite
from .models import LocalBoundary, LocalJurisdiction, LocalZipCoverage
from .registry import COVERED_ZIPS, JURISDICTIONS, LAYERS, LayerDef
from .store import get_with_retry, served_from_cache, upsert, upsert_source

log = logging.getLogger(__name__)


def layer_query_url(layer: LayerDef, zip_code: str, extent: list[float] | None) -> str:
    params = {
        "where": layer.where.format(zip=zip_code),
        "outFields": "*",
        "outSR": "4326",
        "f": "geojson",
    }
    if layer.by_zip_extent and extent:
        params.update(
            {
                "geometry": ",".join(f"{v:.6f}" for v in extent),
                "geometryType": "esriGeometryEnvelope",
                "inSR": "4326",
                "spatialRel": "esriSpatialRelIntersects",
            }
        )
    return f"{layer.url}?{urlencode(params)}"


def feature_fields(layer: LayerDef, props: dict) -> tuple[str, str | None, str]:
    """(key, number, label) for one feature, all read from its attributes."""
    lower = {k.lower(): v for k, v in props.items()}
    parts = [str(lower.get(f.lower()) or "") for f in layer.key_fields]
    key = "-".join(parts) if all(parts) else ""
    number = None
    if layer.number_field:
        raw = str(lower.get(layer.number_field.lower()) or "")
        m = re.search(r"\d+", raw)
        number = str(int(m.group(0))) if m else None
    if layer.label_field and lower.get(layer.label_field.lower()):
        label = str(lower[layer.label_field.lower()])
    else:
        label = layer.label_format.format(number=number or "", key=key)
    return key, number, label


async def load_layer(
    db: AsyncSession,
    client: httpx.AsyncClient,
    layer: LayerDef,
    zip_code: str,
    extent: list[float] | None,
) -> list[str]:
    """Upsert one query's features; returns their keys (the caller prunes the rest)."""
    url = layer_query_url(layer, zip_code, extent)
    # Reference data: the polite layer asks again at most weekly.
    resp = await get_with_retry(client, url, extensions=polite.extensions(polite.REFERENCE))
    resp.raise_for_status()
    data = resp.json()
    feats = data.get("features") or []
    if not feats:
        log.warning("layer %s returned no features for %s", layer.layer, zip_code)
        return []
    src = await upsert_source(
        db,
        url=url,
        kind="boundary",
        title=layer.title.format(zip=zip_code),
        publisher=layer.publisher,
        content=resp.content,
        content_type="application/geo+json",
        retrieved=not served_from_cache(resp),
    )
    keys = []
    for f in feats:
        geom = f.get("geometry")
        if not geom or geom.get("type") not in ("Polygon", "MultiPolygon"):
            continue
        key, number, label = feature_fields(layer, f.get("properties") or {})
        if not key:
            continue
        simple = geo.simplify(geom)
        await upsert(
            db,
            LocalBoundary,
            {"layer": layer.layer, "key": key},
            {
                "number": number,
                "label": label,
                "geometry": simple,
                "bbox": geo.bbox(simple),
                "properties": json.loads(json.dumps(f.get("properties") or {}, default=str)),
                "source_id": src.id,
            },
            source_id=src.id,
            audit=False,  # geometry churn from re-simplification is not a fact change
        )
        keys.append(key)
    return keys


async def prune_layer(db: AsyncSession, layer: str, keys: set[str]) -> None:
    """Features the source no longer returns are removed."""
    if keys:
        await db.execute(
            delete(LocalBoundary).where(
                LocalBoundary.layer == layer, LocalBoundary.key.not_in(sorted(keys))
            )
        )


async def load_all(db: AsyncSession, client: httpx.AsyncClient) -> dict[str, int]:
    """Load every layer for every covered zip, then each zip's coverage shares.

    Layers named by government (cities, counties, districts, wards) are one
    query for all areas. State districts are read per zip, by its extent.
    """
    counts: dict[str, int] = {}
    zcta_layer = next(x for x in LAYERS if x.layer == "zcta")
    zip_keys: set[str] = set()
    for zip_code in COVERED_ZIPS:
        zip_keys.update(await load_layer(db, client, zcta_layer, zip_code, None))
    await prune_layer(db, "zcta", zip_keys)
    counts["zcta"] = len(zip_keys)
    zctas = {
        z.key: z
        for z in (
            await db.execute(select(LocalBoundary).where(LocalBoundary.layer == "zcta"))
        ).scalars()
    }
    for layer in LAYERS:
        if layer.layer == "zcta":
            continue
        keys: set[str] = set()
        if layer.by_zip_extent:
            for zip_code, z in zctas.items():
                keys.update(await load_layer(db, client, layer, zip_code, z.bbox))
        else:
            first = next(iter(zctas), "")
            keys.update(await load_layer(db, client, layer, first, None))
        await prune_layer(db, layer.layer, keys)
        counts[layer.layer] = len(keys)
    for zip_code, z in zctas.items():
        await compute_zip_coverage(db, zip_code, z.geometry)
    return counts


async def compute_zip_coverage(db: AsyncSession, zip_code: str, zcta_geom: dict) -> None:
    # Share of the zip inside each feature, kept on the feature so the API can
    # list only the districts that actually cross the zip.
    for b in (
        await db.execute(select(LocalBoundary).where(LocalBoundary.layer != "zcta"))
    ).scalars():
        share = round(geo.share_inside(zcta_geom, b.geometry), 3)
        props = dict(b.properties or {})
        props["_zip_share"] = {**(props.get("_zip_share") or {}), zip_code: share}
        b.properties = props
    jur_rows = {j.slug: j for j in (await db.execute(select(LocalJurisdiction))).scalars()}
    for jd in JURISDICTIONS:
        j = jur_rows.get(jd.slug)
        if j is None:
            continue
        if jd.boundary_layer is None:
            share = 1.0  # the whole zip is in Arkansas
        else:
            b = (
                await db.execute(
                    select(LocalBoundary).where(
                        LocalBoundary.layer == jd.boundary_layer, LocalBoundary.key == jd.geoid
                    )
                )
            ).scalar_one_or_none()
            if b is None:
                continue
            share = round(geo.share_inside(zcta_geom, b.geometry), 3)
        row = await db.get(LocalZipCoverage, (zip_code, j.id))
        if row is None:
            db.add(LocalZipCoverage(zip=zip_code, jurisdiction_id=j.id, share=share))
        else:
            row.share = share
    await db.flush()
