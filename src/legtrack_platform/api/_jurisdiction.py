"""Shared jurisdiction-param semantics for every read endpoint.

One convention, applied uniformly so it can't drift between routers:

  - omitted / empty  =>  'AR'   (safe default — preserves the AR-only
                                 experience for every existing consumer)
  - 'ALL' (any case) =>  None   (span every jurisdiction; explicit opt-in,
                                 used by the media module's cross-state
                                 legislator hydration)
  - anything else    =>  uppercased exact match, e.g. 'ms' -> 'MS'

Endpoints translate the returned value into a WHERE clause: a string means
filter to that state; None means no jurisdiction filter at all.
"""

from __future__ import annotations

ALL_SENTINEL = "ALL"


def resolve_jurisdiction(value: str | None) -> str | None:
    """Map a raw ?jurisdiction= query value to a filter value.

    Returns 'AR' when omitted, None for the 'ALL' sentinel (no filter),
    else the uppercased two-letter code.
    """
    if value is None or value.strip() == "":
        return "AR"
    upper = value.strip().upper()
    if upper == ALL_SENTINEL:
        return None
    return upper
