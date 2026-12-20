"""A basic in-process sliding-window rate limit for routes that send mail or
answer without a login.

Per process on purpose, like the one in api/reviews.py: it stops a double
click, a loop in a script or a scraper on one replica. Caps that must hold
across replicas are counted in the database by the route itself.
"""

from __future__ import annotations

import time
from collections import defaultdict, deque

from fastapi import HTTPException, Request

_hits: dict[tuple[str, str], deque[float]] = defaultdict(deque)


def reset() -> None:
    _hits.clear()


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        parts = [p.strip() for p in fwd.split(",") if p.strip()]
        if parts:
            return parts[-1]
    return request.client.host if request.client else "unknown"


def hit(
    key: tuple[str, str],
    window: float,
    most: int,
    message: str = "Too many requests. Try again in a minute.",
    code: str = "rate_limited",
) -> None:
    """Count one call under `key`; 429 with Retry-After when `most` were made in `window` seconds."""
    now = time.monotonic()
    q = _hits[key]
    while q and now - q[0] >= window:
        q.popleft()
    if len(q) >= most:
        retry = max(1, int(window - (now - q[0])) + 1)
        raise HTTPException(
            status_code=429,
            detail={"code": code, "message": message},
            headers={"Retry-After": str(retry)},
        )
    q.append(now)
    if len(_hits) > 50_000:
        for k in [k for k, v in _hits.items() if not v or now - v[-1] >= window]:
            _hits.pop(k, None)
        if len(_hits) > 50_000:
            for k in list(_hits)[: len(_hits) - 40_000]:
                _hits.pop(k, None)
