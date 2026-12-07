"""Census geocoder (no key). Used by /locate and to pin item addresses.

The address is sent to the Census Bureau and nowhere else. Callers must not
store or log it.
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from .polite import PRIVATE, extensions

GEOCODER_URL = "https://geocoding.geo.census.gov/geocoder/locations/onelineaddress"


class GeocoderUnavailableError(Exception):
    """The Census geocoder failed or timed out."""


@dataclass
class GeocodeMatch:
    matched_address: str
    lat: float
    lng: float
    zip: str | None


async def geocode(client: httpx.AsyncClient, address: str) -> GeocodeMatch | None:
    """First Census match for a one-line address, or None when nothing matches."""
    try:
        resp = await client.get(
            GEOCODER_URL,
            params={"address": address, "benchmark": "Public_AR_Current", "format": "json"},
            timeout=httpx.Timeout(15.0, connect=10.0),
            # Never cached by the polite layer: the address must not be stored.
            extensions=extensions(PRIVATE),
        )
        resp.raise_for_status()
        data = resp.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise GeocoderUnavailableError(type(exc).__name__) from exc
    matches = (data.get("result") or {}).get("addressMatches") or []
    if not matches:
        return None
    m = matches[0]
    coords = m.get("coordinates") or {}
    if coords.get("x") is None or coords.get("y") is None:
        return None
    return GeocodeMatch(
        matched_address=m.get("matchedAddress") or address,
        lat=float(coords["y"]),
        lng=float(coords["x"]),
        zip=(m.get("addressComponents") or {}).get("zip"),
    )
