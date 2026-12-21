"""A basic in-process sliding-window rate limit for routes that send mail or
answer without a login.

Per process on purpose, like the one in api/reviews.py: it stops a double
click, a loop in a script or a scraper on one replica. Caps that must hold
across replicas are counted in the database by the route itself.
"""

from __future__ import annotations

import ipaddress
import threading
import time
from collections import OrderedDict, deque

from fastapi import HTTPException, Request

_MAX_KEYS = 50_000
_EVICT_TO = 40_000

_lock = threading.Lock()
_hits: OrderedDict[tuple[str, str], deque[float]] = OrderedDict()
_windows: dict[tuple[str, str], float] = {}


def reset() -> None:
    with _lock:
        _hits.clear()
        _windows.clear()


def _valid_ip(raw: str | None) -> str | None:
    if not raw:
        return None
    candidate = raw.strip()
    if not candidate:
        return None
    try:
        return str(ipaddress.ip_address(candidate))
    except ValueError:
        return None


def client_ip(request: Request) -> str:
    # Railway's edge proxy (hikari) sets X-Real-IP to the true connecting client IP.
    real = _valid_ip(request.headers.get("x-real-ip"))
    if real:
        return real
    fwd = request.headers.get("x-forwarded-for")
    if fwd:
        for part in reversed(fwd.split(",")):
            ip = _valid_ip(part)
            if ip:
                return ip
    peer = request.client.host if request.client else None
    return _valid_ip(peer) or peer or "unknown"


def hit(
    key: tuple[str, str],
    window: float,
    most: int,
    message: str = "Too many requests. Try again in a minute.",
    code: str = "rate_limited",
) -> None:
    """Count one call under `key`; 429 with Retry-After when `most` were made in `window` seconds."""
    win = float(window)
    with _lock:
        now = time.monotonic()
        q = _hits.get(key)
        if q is None:
            q = deque()
            _hits[key] = q
        else:
            _hits.move_to_end(key)
        prev_win = _windows.get(key, 0.0)
        if win > prev_win:
            _windows[key] = win
        while q and now - q[0] >= win:
            q.popleft()
        if len(q) >= most:
            retry = max(1, int(win - (now - q[0])) + 1)
            raise HTTPException(
                status_code=429,
                detail={"code": code, "message": message},
                headers={"Retry-After": str(retry)},
            )
        q.append(now)
        if len(_hits) > _MAX_KEYS:
            expired = [
                k
                for k, v in _hits.items()
                if not v or now - v[-1] >= _windows.get(k, win)
            ]
            for k in expired:
                _hits.pop(k, None)
                _windows.pop(k, None)
            if len(_hits) > _MAX_KEYS:
                while len(_hits) > _EVICT_TO:
                    k, _ = _hits.popitem(last=False)
                    _windows.pop(k, None)
