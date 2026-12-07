"""The geography spine: every Arkansas zip and the governments its residents live in.

Square statewide plan section 2.1 (WS3). The spine is built offline from
public bulk files by ``scripts/geo_spine/build.py`` (2020 Census blocks, TIGER
2026, the Arkansas GIS Office boundaries, the HRSA zip-to-ZCTA crosswalk). The
build writes the files in ``geo_spine_data/`` with a manifest that pins every
input by sha256. This module loads those files into five shadow tables:

- ``geo_spine_versions``: one row per loaded build (version, rule, sources).
- ``geo_zip``: the 706 USPS zips (581 standard, 125 PO box) with their ZCTA.
- ``geo_government``: 75 counties, 501 incorporated places (cities and towns)
  and 238 school districts, keyed ``county:05059``, ``place:0527700``,
  ``school_district:<DESE LEA>``. Ids are stable uuid5 values of the key.
- ``geo_boundary``: simplified outlines of every government and ZCTA.
- ``geo_zip_government``: which governments each zip's residents live in,
  with residents, ``pop_share``, ``area_share`` and ``small_part``.

The rule (replacing the 1% of area cutoff): a government belongs to a zip when
at least one 2020 resident of the zip lives in it. A zip with no residents
(72905) keeps the governments that hold at least 1% of its area. ``share`` is
the population share, or the area share for a zip with no residents.

Dark by default. Nothing reads these tables unless ``DOCKET_GEO_SPINE=1``:

- ``GET /api/docket/place?zip=`` (new route) serves the spine for any
  Arkansas zip; it is a 404 while the flag is off.
- ``GET /api/docket/places/{zip}``, the zip bodies and the alert fan-out then
  also count a government when at least 1% of the zip's residents live in it
  (``MIN_SHARE`` applied to people instead of area). Every row the area rule
  serves today stays.

The tables are shadow tables: no foreign key to or from ``local_*``.
"""

from __future__ import annotations

import csv
import gzip
import hashlib
import io
import json
import logging
import os
import uuid
from dataclasses import dataclass
from datetime import date, datetime
from pathlib import Path
from typing import Any

from sqlalchemy import (
    Boolean,
    Date,
    DateTime,
    Float,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    delete,
    func,
    insert,
    select,
)
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base
from .contract import legacy_level
from .models import LocalJurisdiction, LocalZipCoverage
from .registry import MIN_SHARE

log = logging.getLogger(__name__)

DATA = Path(__file__).with_name("geo_spine_data")
FLAG = "DOCKET_GEO_SPINE"
SPINE_FILES = ("zips.csv.gz", "governments.csv.gz", "zip_governments.csv.gz", "boundaries.jsonl.gz")


def enabled() -> bool:
    """True when the spine is switched on (read at request time)."""
    return os.environ.get(FLAG, "").strip().lower() in ("1", "true", "on", "yes")


# ---------------------------------------------------------------------------
# Tables (migration 20261026_ws3_geo_spine)
# ---------------------------------------------------------------------------


class GeoSpineVersion(Base):
    __tablename__ = "geo_spine_versions"

    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    rule: Mapped[dict] = mapped_column(JSONB, nullable=False)
    sources: Mapped[list] = mapped_column(JSONB, nullable=False)
    overrides: Mapped[dict] = mapped_column(JSONB, nullable=False)
    checks: Mapped[dict] = mapped_column(JSONB, nullable=False)
    build: Mapped[dict] = mapped_column(JSONB, nullable=False)
    counts: Mapped[dict] = mapped_column(JSONB, nullable=False)
    with_boundaries: Mapped[bool] = mapped_column(Boolean, nullable=False)
    loaded_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=func.now()
    )


class GeoZip(Base):
    __tablename__ = "geo_zip"

    zip: Mapped[str] = mapped_column(String(5), primary_key=True)
    zcta: Mapped[str | None] = mapped_column(String(5), nullable=True)
    # standard | po_box
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    mailing_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    # same (the zip is a ZCTA) | spatial (a PO box zip placed in the ZCTA it sits in)
    zcta_join: Mapped[str | None] = mapped_column(String(16), nullable=True)
    pop2020: Mapped[int | None] = mapped_column(Integer, nullable=True)
    housing2020: Mapped[int | None] = mapped_column(Integer, nullable=True)
    ar_area_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    primary_county_fips: Mapped[str | None] = mapped_column(String(5), nullable=True)
    incorporated_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    spine_version: Mapped[str] = mapped_column(String(32), nullable=False)


class GeoGovernment(Base):
    __tablename__ = "geo_government"

    id: Mapped[uuid.UUID] = mapped_column(primary_key=True)
    key: Mapped[str] = mapped_column(String(48), nullable=False, unique=True)
    # county | city | town | school_district
    kind: Mapped[str] = mapped_column(String(24), nullable=False)
    name: Mapped[str] = mapped_column(String(160), nullable=False)
    short_name: Mapped[str] = mapped_column(String(80), nullable=False)
    geoid: Mapped[str | None] = mapped_column(String(16), nullable=True, index=True)
    county_fips: Mapped[str | None] = mapped_column(String(5), nullable=True)
    place_fips: Mapped[str | None] = mapped_column(String(7), nullable=True)
    lea_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    nces_id: Mapped[str | None] = mapped_column(String(8), nullable=True)
    census_class: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # first_class | second_class | town (Arkansas municipal classification)
    city_class: Mapped[str | None] = mapped_column(String(16), nullable=True)
    # False: listed as inactive; None: formed but not yet confirmed
    active: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    valid_from: Mapped[date | None] = mapped_column(Date, nullable=True)
    name_source: Mapped[str] = mapped_column(String(32), nullable=False)
    boundary_source: Mapped[str] = mapped_column(String(32), nullable=False)
    notes: Mapped[str | None] = mapped_column(Text, nullable=True)
    pop2020: Mapped[int | None] = mapped_column(Integer, nullable=True)
    spine_version: Mapped[str] = mapped_column(String(32), nullable=False)


class GeoBoundary(Base):
    __tablename__ = "geo_boundary"

    # A government key, or zcta:<zcta>
    key: Mapped[str] = mapped_column(String(48), primary_key=True)
    government_id: Mapped[uuid.UUID | None] = mapped_column(nullable=True, index=True)
    layer: Mapped[str] = mapped_column(String(24), nullable=False)
    source: Mapped[str] = mapped_column(String(32), nullable=False)
    bbox: Mapped[list] = mapped_column(JSONB, nullable=False)
    geometry: Mapped[dict] = mapped_column(JSONB, nullable=False)
    spine_version: Mapped[str] = mapped_column(String(32), nullable=False)


class GeoZipGovernment(Base):
    __tablename__ = "geo_zip_government"
    __table_args__ = (PrimaryKeyConstraint("zip", "government_id"),)

    zip: Mapped[str] = mapped_column(String(5), nullable=False)
    government_id: Mapped[uuid.UUID] = mapped_column(nullable=False, index=True)
    government_key: Mapped[str] = mapped_column(String(48), nullable=False)
    # county | place | school_district
    layer: Mapped[str] = mapped_column(String(24), nullable=False)
    residents: Mapped[int] = mapped_column(Integer, nullable=False)
    pop_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    area_share: Mapped[float | None] = mapped_column(Float, nullable=True)
    share: Mapped[float] = mapped_column(Float, nullable=False)
    small_part: Mapped[bool] = mapped_column(Boolean, nullable=False)
    # blocks2020_residents | area_no_residents
    method: Mapped[str] = mapped_column(String(32), nullable=False)
    spine_version: Mapped[str] = mapped_column(String(32), nullable=False)


# ---------------------------------------------------------------------------
# Loading the packaged build
# ---------------------------------------------------------------------------


def manifest(data: Path = DATA) -> dict:
    return json.loads((data / "manifest.json").read_text())


def _read(data: Path, name: str, want: str) -> bytes:
    raw = (data / name).read_bytes()
    got = hashlib.sha256(raw).hexdigest()
    if got != want:
        raise ValueError(f"geo spine file {name} does not match its manifest ({got[:12]})")
    return gzip.decompress(raw)


def _csv(raw: bytes) -> list[dict[str, str]]:
    return list(csv.DictReader(io.StringIO(raw.decode("utf-8"))))


def _s(v: str | None) -> str | None:
    return v if v not in (None, "") else None


def _i(v: str | None) -> int | None:
    return int(v) if v not in (None, "") else None


def _f(v: str | None) -> float | None:
    return float(v) if v not in (None, "") else None


def _b(v: str | None) -> bool | None:
    return {"True": True, "False": False}.get(v or "")


def _d(v: str | None) -> date | None:
    return date.fromisoformat(v) if v else None


async def current_version(db: AsyncSession) -> GeoSpineVersion | None:
    return (
        await db.execute(
            select(GeoSpineVersion).order_by(GeoSpineVersion.loaded_at.desc()).limit(1)
        )
    ).scalar_one_or_none()


async def load_spine(
    db: AsyncSession, *, boundaries: bool = True, data: Path = DATA, force: bool = False
) -> dict[str, Any]:
    """Load the packaged spine into the shadow tables, in one transaction.

    Idempotent: when the loaded version equals the packaged one (and has
    boundaries if they are asked for) it does nothing. Otherwise it replaces
    every spine row. Writes only the ``geo_*`` tables. Commits.
    """
    m = manifest(data)
    version = m["spine_version"]
    have = await current_version(db)
    if (
        not force
        and have is not None
        and have.version == version
        and (have.with_boundaries or not boundaries)
    ):
        return {"status": "current", "version": version}

    files = m["files"]
    zips = _csv(_read(data, "zips.csv.gz", files["zips.csv.gz"]))
    govs = _csv(_read(data, "governments.csv.gz", files["governments.csv.gz"]))
    links = _csv(_read(data, "zip_governments.csv.gz", files["zip_governments.csv.gz"]))
    bounds: list[dict] = []
    if boundaries:
        raw = _read(data, "boundaries.jsonl.gz", files["boundaries.jsonl.gz"])
        bounds = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line]

    for t in (GeoZipGovernment, GeoBoundary, GeoGovernment, GeoZip, GeoSpineVersion):
        await db.execute(delete(t))

    async def put(table, rows: list[dict]) -> None:
        for i in range(0, len(rows), 1000):
            chunk = rows[i : i + 1000]
            if chunk:
                await db.execute(insert(table), chunk)

    await put(
        GeoZip,
        [
            dict(
                zip=r["zip"], zcta=_s(r["zcta"]), kind=r["kind"], mailing_name=_s(r["mailing_name"]),
                zcta_join=_s(r["zcta_join"]), pop2020=_i(r["pop2020"]),
                housing2020=_i(r["housing2020"]), ar_area_share=_f(r["ar_area_share"]),
                lat=_f(r["lat"]), lon=_f(r["lon"]), primary_county_fips=_s(r["primary_county_fips"]),
                incorporated_share=_f(r["incorporated_share"]), spine_version=version,
            )
            for r in zips
        ],
    )  # fmt: skip
    await put(
        GeoGovernment,
        [
            dict(
                id=uuid.UUID(r["id"]), key=r["key"], kind=r["kind"], name=r["name"],
                short_name=r["short_name"], geoid=_s(r["geoid"]), county_fips=_s(r["county_fips"]),
                place_fips=_s(r["place_fips"]), lea_id=_s(r["lea_id"]), nces_id=_s(r["nces_id"]),
                census_class=_s(r["census_class"]), city_class=_s(r["city_class"]),
                active=_b(r["active"]), valid_from=_d(r["valid_from"]),
                name_source=r["name_source"], boundary_source=r["boundary_source"],
                notes=_s(r["notes"]), pop2020=_i(r["pop2020"]), spine_version=version,
            )
            for r in govs
        ],
    )  # fmt: skip
    await put(
        GeoZipGovernment,
        [
            dict(
                zip=r["zip"], government_id=uuid.UUID(r["government_id"]),
                government_key=r["government_key"], layer=r["layer"],
                residents=int(r["residents"]), pop_share=_f(r["pop_share"]),
                area_share=_f(r["area_share"]), share=float(r["share"]),
                small_part=r["small_part"] == "True", method=r["method"], spine_version=version,
            )
            for r in links
        ],
    )  # fmt: skip
    await put(
        GeoBoundary,
        [
            dict(
                key=b["key"],
                government_id=uuid.UUID(b["government_id"]) if b.get("government_id") else None,
                layer=b["layer"], source=b["source"], bbox=b["bbox"], geometry=b["geometry"],
                spine_version=version,
            )
            for b in bounds
        ],
    )  # fmt: skip
    counts = {
        "zips": len(zips),
        "governments": len(govs),
        "zip_governments": len(links),
        "boundaries": len(bounds),
    }
    db.add(
        GeoSpineVersion(
            version=version, rule=m["rule"], sources=m["sources"], overrides=m["overrides"],
            checks=m["checks"], build=m["build"], counts=counts, with_boundaries=boundaries,
        )
    )  # fmt: skip
    await db.commit()
    log.info("geo spine %s loaded: %s", version, counts)
    return {"status": "loaded", "version": version, **counts}


async def ensure_loaded(db: AsyncSession) -> dict[str, Any]:
    """Load the spine if the packaged build is newer; never raises (ingest hook)."""
    try:
        return await load_spine(db)
    except Exception:  # the ingest run must not stop for the shadow tables
        log.exception("geo spine load failed")
        await db.rollback()
        return {"status": "failed"}


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Link:
    """One government with residents (or area, for an empty zip) in one zip."""

    gov: GeoGovernment
    row: GeoZipGovernment

    @property
    def legacy_level(self) -> str | None:
        return legacy_level(self.gov.kind)

    @property
    def counts_for_legacy(self) -> bool:
        """At least MIN_SHARE of the zip's residents, and a confirmed, active government."""
        return (
            self.gov.active is True
            and self.gov.geoid is not None
            and self.legacy_level is not None
            and self.row.share >= MIN_SHARE
        )


async def zip_links(db: AsyncSession, zip_code: str) -> list[Link]:
    """The spine's governments for a zip, largest share first."""
    rows = (
        await db.execute(
            select(GeoZipGovernment, GeoGovernment)
            .join(GeoGovernment, GeoGovernment.id == GeoZipGovernment.government_id)
            .where(GeoZipGovernment.zip == zip_code)
            .order_by(GeoZipGovernment.share.desc(), GeoGovernment.key)
        )
    ).all()
    return [Link(gov=g, row=r) for r, g in rows]


def registry_match(link: Link, jurs: list[LocalJurisdiction]) -> LocalJurisdiction | None:
    """The registry jurisdiction for a spine government (same geoid and legacy level)."""
    for j in jurs:
        if j.geoid == link.gov.geoid and j.level == link.legacy_level:
            return j
    return None


async def zip_jurisdiction_ids(db: AsyncSession, zip_code: str) -> set[uuid.UUID]:
    """Registry jurisdictions that count for a zip (their bodies serve the zip).

    Today's rule: at least MIN_SHARE of the zip's area. With the spine on, a
    registry jurisdiction also counts when at least MIN_SHARE of the zip's
    residents live in it. Nothing the area rule counts is dropped.
    """
    ids = set(
        (
            await db.execute(
                select(LocalZipCoverage.jurisdiction_id).where(
                    LocalZipCoverage.zip == zip_code, LocalZipCoverage.share >= MIN_SHARE
                )
            )
        ).scalars()
    )
    if not enabled():
        return ids
    links = [lk for lk in await zip_links(db, zip_code) if lk.counts_for_legacy]
    if not links:
        return ids
    jurs = list(
        (
            await db.execute(
                select(LocalJurisdiction).where(
                    LocalJurisdiction.geoid.in_({lk.gov.geoid for lk in links})
                )
            )
        ).scalars()
    )
    for lk in links:
        j = registry_match(lk, jurs)
        if j is not None:
            ids.add(j.id)
    return ids
