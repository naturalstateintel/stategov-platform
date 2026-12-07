"""Small pure-Python geometry helpers for GeoJSON Polygon/MultiPolygon.

The platform DB has no PostGIS, and the pilot has a few dozen polygons, so
point-in-polygon runs in Python over boundaries loaded from JSONB. Coordinates
are [lng, lat] (GeoJSON order).
"""

from __future__ import annotations

import math
from collections.abc import Iterable

Ring = list[list[float]]


def polygons(geometry: dict) -> list[list[Ring]]:
    """Normalize a Polygon or MultiPolygon into a list of polygons (ring lists)."""
    kind = geometry.get("type")
    coords = geometry.get("coordinates") or []
    if kind == "Polygon":
        return [coords]
    if kind == "MultiPolygon":
        return list(coords)
    return []


def _ring_contains(ring: Ring, x: float, y: float) -> bool:
    inside = False
    n = len(ring)
    j = n - 1
    for i in range(n):
        xi, yi = ring[i][0], ring[i][1]
        xj, yj = ring[j][0], ring[j][1]
        if (yi > y) != (yj > y):
            x_cross = (xj - xi) * (y - yi) / (yj - yi) + xi
            if x < x_cross:
                inside = not inside
        j = i
    return inside


def contains(geometry: dict, lng: float, lat: float) -> bool:
    """True when the point is inside the polygon (outer ring minus holes)."""
    for poly in polygons(geometry):
        if not poly:
            continue
        if _ring_contains(poly[0], lng, lat) and not any(
            _ring_contains(hole, lng, lat) for hole in poly[1:]
        ):
            return True
    return False


def bbox(geometry: dict) -> list[float]:
    xs: list[float] = []
    ys: list[float] = []
    for poly in polygons(geometry):
        for ring in poly:
            for pt in ring:
                xs.append(pt[0])
                ys.append(pt[1])
    if not xs:
        return [0.0, 0.0, 0.0, 0.0]
    return [min(xs), min(ys), max(xs), max(ys)]


def bbox_contains(b: list[float], lng: float, lat: float) -> bool:
    return b[0] <= lng <= b[2] and b[1] <= lat <= b[3]


def bbox_union(boxes: Iterable[list[float]]) -> list[float]:
    boxes = list(boxes)
    return [
        min(b[0] for b in boxes),
        min(b[1] for b in boxes),
        max(b[2] for b in boxes),
        max(b[3] for b in boxes),
    ]


def _ring_area(ring: Ring) -> float:
    s = 0.0
    for i in range(len(ring) - 1):
        s += ring[i][0] * ring[i + 1][1] - ring[i + 1][0] * ring[i][1]
    return s / 2.0


def centroid(geometry: dict) -> tuple[float, float]:
    """Area-weighted centroid of the largest outer ring (good enough for a map pin)."""
    best: Ring | None = None
    best_area = -1.0
    for poly in polygons(geometry):
        if poly and abs(_ring_area(poly[0])) > best_area:
            best = poly[0]
            best_area = abs(_ring_area(poly[0]))
    if not best:
        return (0.0, 0.0)
    a = _ring_area(best) or 1e-12
    cx = cy = 0.0
    for i in range(len(best) - 1):
        f = best[i][0] * best[i + 1][1] - best[i + 1][0] * best[i][1]
        cx += (best[i][0] + best[i + 1][0]) * f
        cy += (best[i][1] + best[i + 1][1]) * f
    return (cx / (6 * a), cy / (6 * a))


def share_inside(zone: dict, other: dict, samples: int = 80) -> float:
    """Approximate share of ``zone``'s area that lies inside ``other``.

    Grid-samples the zone's bounding box (``samples`` x ``samples`` points,
    latitude-corrected so cells are roughly square). Accuracy is about a
    percent, which is all ``share_of_zip`` needs.
    """
    zb = bbox(zone)
    ob = bbox(other)
    if zb[2] < ob[0] or ob[2] < zb[0] or zb[3] < ob[1] or ob[3] < zb[1]:
        return 0.0
    mid_lat = math.radians((zb[1] + zb[3]) / 2)
    width = (zb[2] - zb[0]) * math.cos(mid_lat)
    height = zb[3] - zb[1]
    if width <= 0 or height <= 0:
        return 0.0
    step = max(width, height) / samples
    nx = max(1, int(width / step))
    ny = max(1, int(height / step))
    total = hit = 0
    for i in range(nx):
        lng = zb[0] + (i + 0.5) * (zb[2] - zb[0]) / nx
        for j in range(ny):
            lat = zb[1] + (j + 0.5) * (zb[3] - zb[1]) / ny
            if not contains(zone, lng, lat):
                continue
            total += 1
            if bbox_contains(ob, lng, lat) and contains(other, lng, lat):
                hit += 1
    return hit / total if total else 0.0


def _rdp(points: Ring, eps: float) -> Ring:
    if len(points) < 3:
        return points
    (x1, y1), (x2, y2) = points[0][:2], points[-1][:2]
    dx, dy = x2 - x1, y2 - y1
    norm = math.hypot(dx, dy)
    max_d, idx = 0.0, 0
    for i in range(1, len(points) - 1):
        px, py = points[i][0], points[i][1]
        if norm == 0:
            d = math.hypot(px - x1, py - y1)
        else:
            d = abs(dy * px - dx * py + x2 * y1 - y2 * x1) / norm
        if d > max_d:
            max_d, idx = d, i
    if max_d > eps:
        left = _rdp(points[: idx + 1], eps)
        right = _rdp(points[idx:], eps)
        return left[:-1] + right
    return [points[0], points[-1]]


def simplify(geometry: dict, eps: float = 0.00005, digits: int = 6) -> dict:
    """Douglas-Peucker simplify every ring (eps in degrees, ~5 m) and round."""
    out: list[list[Ring]] = []
    for poly in polygons(geometry):
        rings: list[Ring] = []
        for ring in poly:
            pts = _rdp([[p[0], p[1]] for p in ring], eps)
            if len(pts) < 4:
                pts = [[p[0], p[1]] for p in ring]
            if pts[0] != pts[-1]:
                pts.append(pts[0])
            rings.append([[round(p[0], digits), round(p[1], digits)] for p in pts])
        out.append(rings)
    if len(out) == 1:
        return {"type": "Polygon", "coordinates": out[0]}
    return {"type": "MultiPolygon", "coordinates": out}
