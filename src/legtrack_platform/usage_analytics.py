"""First-party product usage events: what is kept, and the operator's read of it.

A row in `usage_events` says that someone looked at a page, left it, clicked,
clicked in frustration or scrolled to a quarter mark. It is kept in this
database only and names:

- the person by `user_hash`, a salted SHA-256 of the Clerk user id (never the
  id itself, never an email);
- the page by its route template (`#/bill/:id`, never the bill);
- the control by a fixed component key (`act:follow`), never its text.

Nothing typed is kept: no search query, note, watch list name or share token.
Whatever the browser sends is cut down to that here (`normalize_route`,
`sanitize_component`, `clean_event`) before a row is written, so a client that
sends more still stores no more. Staff are not counted (api/telemetry.py).

Rows are deleted after 90 days (`prune_old_usage_events`, run daily by the
ingester), with the organization (`account_purge.purge_clerk_org`) and with the
person (`account_purge.purge_clerk_user`, by `user_hash_candidates`).
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .config import get_settings

RETENTION_DAYS = 90
MAX_DWELL_MS = 3_600_000
SCROLL_MARKS = frozenset({25, 50, 75, 100})
BIN_PCT = 5.0

OTHER_ROUTE = "#/other"
ONBOARDING_ROUTE = "#/onboarding"
ONBOARDING_EVENT_TYPES = frozenset({"page_view", "page_leave"})
# Every route template a row may carry, with the page's name. A route outside
# this list is stored as `#/other`.
ROUTE_LABELS: dict[str, str] = {
    "#/today": "Today",
    ONBOARDING_ROUTE: "Onboarding",
    "#/bills": "Bills",
    "#/bill/:id": "Bill",
    "#/hearings": "Hearings",
    "#/hearing/:id": "Hearing",
    "#/watch": "Watch",
    "#/calendar": "Calendar",
    "#/amendments": "Amendments",
    "#/people": "People",
    "#/person/:id": "Person",
    "#/committees": "Committees",
    "#/committee/:id": "Committee",
    "#/reports": "Reports",
    "#/count": "Count",
    "#/count/:id": "Count detail",
    "#/team": "Team",
    "#/settings": "Settings",
    "#/search": "Search",
    "#/upgrade": "Upgrade",
    "#/study": "Study",
    "#/drafts": "Drafts",
    "#/hopper": "Hopper",
    OTHER_ROUTE: "Other",
}
# Keep the guided setup in aggregate route counts and dwell time only. Its page
# contains client-specific drafts, so never keep components, clicks, scrolls, or
# heatmap positions on this route.
HEATMAP_ROUTES = tuple(route for route in ROUTE_LABELS if route != ONBOARDING_ROUTE)
# The pages the summary always lists, viewed or not, in this order.
CANONICAL_ROUTES: tuple[str, ...] = (
    "#/today",
    "#/bills",
    "#/bill/:id",
    "#/hearings",
    "#/hearing/:id",
    "#/watch",
    "#/calendar",
    "#/amendments",
    "#/people",
    "#/person/:id",
    "#/committees",
    "#/committee/:id",
    "#/reports",
    "#/count",
    "#/team",
    "#/settings",
    "#/search",
    "#/upgrade",
    "#/study",
)
_DETAIL_HEADS = frozenset(
    r.split("/")[1] for r in ROUTE_LABELS if r.endswith("/:id")
)
_LIST_HEADS = frozenset(r.split("/")[1] for r in ROUTE_LABELS if not r.endswith("/:id"))

_COMPONENT = re.compile(r"[a-z0-9:._/-]{1,80}")
# A key that carries an identifier is not a fixed component key: a run of four
# or more digits, a UUID or long hex string, or a bill number (hb1234, sjr5).
_IDENTIFIER = re.compile(
    r"\d{4,}|[0-9a-f]{12,}|[0-9a-f]{8}-[0-9a-f]{4}-|(?:^|[:._/-])[hs](?:b|r|jr|cr|mr)\d"
)

_FALLBACK_SALT = "stategov-usage-analytics-v1"

SUMMARY_COMPONENT_LIMIT = 500
FRICTION_LIMIT = 50
HEATMAP_COMPONENT_LIMIT = 100


# ---------------------------------------------------------------------------
# What is kept
# ---------------------------------------------------------------------------


def normalize_route(raw: object) -> str:
    """The route template for whatever the browser called the page.

    `#/bill/HB1001?tab=votes` is `#/bill/:id`; `#/search?q=...` is `#/search`;
    anything unknown is `#/other`. The answer is always one of ROUTE_LABELS, so
    an id, a query or a token in the address is never stored.
    """
    if not isinstance(raw, str):
        return OTHER_ROUTE
    path = raw.strip()
    if "#" in path:
        path = path.split("#", 1)[1]
    path = path.split("?", 1)[0]
    parts = [p for p in path.split("/") if p]
    if not parts:
        return OTHER_ROUTE
    head = parts[0].lower()
    if len(parts) > 1 and head in _DETAIL_HEADS:
        return f"#/{head}/:id"
    if head in _LIST_HEADS:
        return f"#/{head}"
    return OTHER_ROUTE


def sanitize_component(raw: object) -> str | None:
    """A fixed component key (`nav:bills`, `act:follow`), or None.

    Lower case letters, digits and `:._/-` only, 80 at most. Anything else, an
    address, a link or a key carrying an identifier is dropped, not repaired.
    """
    if not isinstance(raw, str) or not _COMPONENT.fullmatch(raw):
        return None
    if "@" in raw or "http" in raw or _IDENTIFIER.search(raw):
        return None
    return raw


def bin_pct(value: float) -> float:
    """A position as a percentage of the page, to the nearest 5."""
    return round(min(100.0, max(0.0, float(value))) / BIN_PCT) * BIN_PCT


def clean_event(
    *,
    event_type: str,
    route: object,
    component: object = None,
    dwell_ms: float | None = None,
    scroll_pct: int | None = None,
    x_pct: float | None = None,
    y_pct: float | None = None,
) -> dict[str, Any] | None:
    """The row to keep for one event, or None when the event says nothing.

    Each measure is kept only on the event it belongs to: time on the page on
    `page_leave`, depth on `scroll`, position on a click. On `#/onboarding`,
    only `page_view` and `page_leave` (with dwell time) are kept, with no
    component key.
    """
    normalized_route = normalize_route(route)
    if normalized_route == ONBOARDING_ROUTE and event_type not in ONBOARDING_EVENT_TYPES:
        return None
    row: dict[str, Any] = {
        "event_type": event_type,
        "route": normalized_route,
        "component": None if normalized_route == ONBOARDING_ROUTE else sanitize_component(component),
        "dwell_ms": None,
        "scroll_pct": None,
        "x_pct": None,
        "y_pct": None,
    }
    if event_type == "page_leave" and dwell_ms is not None:
        row["dwell_ms"] = int(min(MAX_DWELL_MS, max(0.0, float(dwell_ms))))
    elif event_type == "scroll":
        if scroll_pct not in SCROLL_MARKS:
            return None
        row["scroll_pct"] = scroll_pct
    elif (
        event_type in ("click", "rage_click")
        and normalized_route in HEATMAP_ROUTES
        and x_pct is not None and y_pct is not None
    ):
        row["x_pct"] = bin_pct(x_pct)
        row["y_pct"] = bin_pct(y_pct)
    return row


def _hash(salt: str, clerk_user_id: str) -> str:
    return hashlib.sha256(f"{salt}:{clerk_user_id}".encode()).hexdigest()


def _salts() -> list[str]:
    """The current salt first, then every salt a stored hash may have used."""
    s = get_settings()
    current = s.email_link_secret or s.clerk_secret_key or _FALLBACK_SALT
    earlier = [s.email_link_secret, s.email_link_secret_previous, s.clerk_secret_key, _FALLBACK_SALT]
    return list(dict.fromkeys([current, *(x for x in earlier if x)]))


def user_hash(clerk_user_id: str) -> str:
    """The person as `usage_events` names them. Not reversible without the salt."""
    return _hash(_salts()[0], clerk_user_id)


def user_hash_candidates(clerk_user_id: str) -> list[str]:
    """Every hash the person's rows may carry, for deleting them.

    The salt is the email link secret, which can be rotated; rows written under
    the previous one (or before any was set) must still go with the account.
    """
    return [_hash(salt, clerk_user_id) for salt in _salts()]


def tier_for(*, is_org: bool, allowed: frozenset[str] | set[str]) -> str:
    if is_org or "team" in allowed:
        return "enterprise"
    if allowed & {"whip", "clips", "connect_ai"}:
        return "pro"
    return "free"


async def record_events(
    db: AsyncSession,
    *,
    user_hash: str,
    org_id: str | None,
    tier: str,
    session_id: str,
    viewport: str,
    rows: list[dict[str, Any]],
) -> int:
    """Insert cleaned rows (`clean_event`). The caller commits."""
    if not rows:
        return 0
    who = {
        "user_hash": user_hash,
        "org_id": org_id,
        "tier": tier,
        "session_id": session_id,
        "viewport": viewport,
    }
    await db.execute(
        text(
            "INSERT INTO usage_events (user_hash, org_id, tier, session_id, viewport, "
            "event_type, route, component, dwell_ms, scroll_pct, x_pct, y_pct) "
            "VALUES (:user_hash, :org_id, :tier, :session_id, :viewport, "
            ":event_type, :route, :component, :dwell_ms, :scroll_pct, :x_pct, :y_pct)"
        ),
        [{**who, **row} for row in rows],
    )
    return len(rows)


async def prune_old_usage_events(db: AsyncSession, retention_days: int = RETENTION_DAYS) -> int:
    """Delete events older than `retention_days`. The caller commits."""
    return (
        await db.execute(
            text(
                "DELETE FROM usage_events "
                "WHERE created_at < now() - make_interval(days => CAST(:days AS integer))"
            ),
            {"days": max(1, int(retention_days))},
        )
    ).rowcount or 0


async def purge_user(db: AsyncSession, clerk_user_id: str) -> int:
    return (
        await db.execute(
            text("DELETE FROM usage_events WHERE user_hash = ANY(:hashes)"),
            {"hashes": user_hash_candidates(clerk_user_id)},
        )
    ).rowcount or 0


async def purge_org(db: AsyncSession, clerk_org_id: str) -> int:
    return (
        await db.execute(
            text("DELETE FROM usage_events WHERE org_id = :org"), {"org": clerk_org_id}
        )
    ).rowcount or 0


# ---------------------------------------------------------------------------
# The operator's read
# ---------------------------------------------------------------------------

_VIEWS = "count(*) FILTER (WHERE event_type = 'page_view')"
_CLICKS = "count(*) FILTER (WHERE event_type = 'click')"
_RAGE = "count(*) FILTER (WHERE event_type = 'rage_click')"
_MEDIAN_DWELL = (
    "percentile_cont(0.5) WITHIN GROUP (ORDER BY dwell_ms) "
    "FILTER (WHERE event_type = 'page_leave' AND dwell_ms IS NOT NULL)"
)


def _scope(
    *, days: int, tier: str, viewport: str, org_id: str | None = None, route: str | None = None
) -> tuple[str, dict[str, Any]]:
    """The WHERE clause and its parameters for one set of filters."""
    where = ["created_at >= now() - make_interval(days => CAST(:days AS integer))"]
    params: dict[str, Any] = {"days": days}
    for column, value in (("tier", tier), ("viewport", viewport)):
        if value != "all":
            where.append(f"{column} = :{column}")
            params[column] = value
    if org_id:
        where.append("org_id = :org_id")
        params["org_id"] = org_id
    if route:
        where.append("route = :route")
        params["route"] = route
    return " AND ".join(where), params


async def _rows(db: AsyncSession, sql: str, params: dict[str, Any]) -> list[dict[str, Any]]:
    return [dict(r) for r in (await db.execute(text(sql), params)).mappings().all()]


def _ms(value: Any) -> int:
    return round(value) if value is not None else 0


def _pct(part: int, whole: int) -> float:
    return round(part * 100.0 / whole, 1) if whole else 0.0


def _point(r: dict[str, Any]) -> dict[str, Any]:
    return {"x_pct": float(r["x_pct"]), "y_pct": float(r["y_pct"]), "count": r["n"]}


async def _org_names(db: AsyncSession, org_ids: list[str]) -> dict[str, str]:
    """Each organization's name as this database last kept it (no Clerk call)."""
    if not org_ids:
        return {}
    rows = await _rows(
        db,
        """
        SELECT o.org_id,
               COALESCE(NULLIF(btrim(p.name), ''), NULLIF(btrim(t.name), '')) AS name
        FROM unnest(CAST(:ids AS text[])) AS o(org_id)
        LEFT JOIN org_profiles p ON p.tenant_key = 'org:' || o.org_id
        LEFT JOIN tenants t ON t.clerk_org_id = o.org_id
        """,
        {"ids": org_ids},
    )
    return {r["org_id"]: r["name"] for r in rows if r["name"]}


async def summary(
    db: AsyncSession, *, days: int, tier: str, viewport: str, org_id: str | None
) -> dict[str, Any]:
    """Use of the product over the last `days` days, under the filters.

    `orgs` ignores `org_id`, so every organization stays selectable while one
    is being looked at. A click is a `click` event; a `rage_click` is counted
    on its own and never as a click. Days are UTC.
    """
    where, params = _scope(days=days, tier=tier, viewport=viewport, org_id=org_id)
    all_orgs, org_params = _scope(days=days, tier=tier, viewport=viewport)

    totals = (
        await _rows(
            db,
            f"""
            SELECT count(DISTINCT user_hash) AS active_users,
                   count(DISTINCT org_id) AS active_orgs,
                   {_VIEWS} AS total_views, {_CLICKS} AS total_clicks,
                   {_RAGE} AS total_rage_clicks, {_MEDIAN_DWELL} AS median_dwell_ms
            FROM usage_events WHERE {where}
            """,
            params,
        )
    )[0]
    totals["median_dwell_ms"] = _ms(totals["median_dwell_ms"])
    active_users = totals["active_users"]

    by_route = {
        r["route"]: r
        for r in await _rows(
            db,
            f"""
            SELECT route, {_VIEWS} AS views,
                   count(DISTINCT user_hash) FILTER (WHERE event_type = 'page_view')
                       AS unique_users,
                   {_MEDIAN_DWELL} AS median_dwell_ms,
                   {_CLICKS} AS clicks, {_RAGE} AS rage_clicks
            FROM usage_events WHERE {where} GROUP BY route
            """,
            params,
        )
    }
    # How far down a visit got: the deepest mark each session reached on the page.
    depth = {
        r["route"]: r["avg_scroll_pct"]
        for r in await _rows(
            db,
            f"""
            SELECT route, avg(deepest) AS avg_scroll_pct FROM (
                SELECT route, max(scroll_pct) AS deepest FROM usage_events
                WHERE {where} AND event_type = 'scroll' AND scroll_pct IS NOT NULL
                GROUP BY route, user_hash, session_id
            ) s GROUP BY route
            """,
            params,
        )
    }
    routes = list(CANONICAL_ROUTES) + sorted(r for r in by_route if r not in CANONICAL_ROUTES)
    pages = []
    for route in routes:
        r = by_route.get(route, {})
        users = r.get("unique_users", 0)
        pages.append(
            {
                "route": route,
                "label": ROUTE_LABELS.get(route, route),
                "views": r.get("views", 0),
                "unique_users": users,
                "adoption_pct": _pct(users, active_users),
                "median_dwell_ms": _ms(r.get("median_dwell_ms")),
                "clicks": r.get("clicks", 0),
                "rage_clicks": r.get("rage_clicks", 0),
                "avg_scroll_pct": round(float(depth.get(route) or 0.0), 1),
            }
        )
    # Most viewed first; the sort is stable, so unviewed pages keep the canonical order.
    pages.sort(key=lambda p: -p["views"])

    components = await _rows(
        db,
        f"""
        SELECT route, component, {_CLICKS} AS clicks,
               count(DISTINCT user_hash) AS unique_users, {_RAGE} AS rage_clicks
        FROM usage_events
        WHERE {where} AND component IS NOT NULL AND event_type IN ('click', 'rage_click')
        GROUP BY route, component
        ORDER BY clicks DESC, route, component
        LIMIT {SUMMARY_COMPONENT_LIMIT}
        """,
        params,
    )
    friction = await _rows(
        db,
        f"""
        SELECT route, component, count(*) AS rage_clicks,
               count(DISTINCT user_hash) AS unique_users
        FROM usage_events
        WHERE {where} AND component IS NOT NULL AND event_type = 'rage_click'
        GROUP BY route, component
        ORDER BY rage_clicks DESC, unique_users DESC, route, component
        LIMIT {FRICTION_LIMIT}
        """,
        params,
    )

    orgs = await _rows(
        db,
        f"""
        SELECT org_id, mode() WITHIN GROUP (ORDER BY tier) AS tier,
               count(DISTINCT user_hash) AS active_users,
               {_VIEWS} AS views, {_CLICKS} AS clicks, {_RAGE} AS rage_clicks
        FROM usage_events WHERE {all_orgs} AND org_id IS NOT NULL
        GROUP BY org_id ORDER BY views DESC, org_id
        """,
        org_params,
    )
    top_route = {
        r["org_id"]: r["route"]
        for r in await _rows(
            db,
            f"""
            SELECT DISTINCT ON (org_id) org_id, route FROM (
                SELECT org_id, route, count(*) AS n FROM usage_events
                WHERE {all_orgs} AND org_id IS NOT NULL AND event_type = 'page_view'
                GROUP BY org_id, route
            ) v ORDER BY org_id, n DESC, route
            """,
            org_params,
        )
    }
    names = await _org_names(db, [o["org_id"] for o in orgs])
    orgs = [
        {
            "org_id": o["org_id"],
            "org_name": names.get(o["org_id"]) or o["org_id"],
            "tier": o["tier"],
            "active_users": o["active_users"],
            "views": o["views"],
            "clicks": o["clicks"],
            "rage_clicks": o["rage_clicks"],
            "top_route": top_route.get(o["org_id"]),
        }
        for o in orgs
    ]

    trend = await _rows(
        db,
        f"""
        SELECT to_char(d.day, 'YYYY-MM-DD') AS day, COALESCE(e.views, 0) AS views,
               COALESCE(e.clicks, 0) AS clicks, COALESCE(e.active_users, 0) AS active_users
        FROM (
            SELECT generate_series(
                ((now() - make_interval(days => CAST(:days AS integer))) AT TIME ZONE 'UTC')::date,
                (now() AT TIME ZONE 'UTC')::date,
                interval '1 day'
            )::date AS day
        ) d
        LEFT JOIN (
            SELECT (created_at AT TIME ZONE 'UTC')::date AS day, {_VIEWS} AS views,
                   {_CLICKS} AS clicks, count(DISTINCT user_hash) AS active_users
            FROM usage_events WHERE {where} GROUP BY 1
        ) e ON e.day = d.day
        ORDER BY d.day
        """,
        params,
    )

    return {
        "window_days": days,
        "filters": {"tier": tier, "org_id": org_id, "viewport": viewport},
        "totals": totals,
        "orgs": orgs,
        "pages": pages,
        "components": components,
        "friction": friction,
        "daily_trend": trend,
    }


async def heatmap(
    db: AsyncSession, *, route: str, days: int, tier: str, viewport: str, org_id: str | None
) -> dict[str, Any]:
    """Where one page is clicked: its components by share of the page's clicks,
    each with its click positions, and every click position on the page.

    Positions are `click` events binned to 5% of the page. `page_points` covers
    every click on the route, on a component or not.
    """
    where, params = _scope(days=days, tier=tier, viewport=viewport, org_id=org_id, route=route)
    totals = (
        await _rows(
            db,
            f"""
            SELECT {_VIEWS} AS total_views, {_CLICKS} AS total_clicks,
                   {_RAGE} AS total_rage_clicks
            FROM usage_events WHERE {where}
            """,
            params,
        )
    )[0]
    components = await _rows(
        db,
        f"""
        SELECT component, {_CLICKS} AS clicks,
               count(DISTINCT user_hash) AS unique_users, {_RAGE} AS rage_clicks
        FROM usage_events
        WHERE {where} AND component IS NOT NULL AND event_type IN ('click', 'rage_click')
        GROUP BY component
        ORDER BY clicks DESC, component
        LIMIT {HEATMAP_COMPONENT_LIMIT}
        """,
        params,
    )
    positioned = (
        f"{where} AND event_type = 'click' AND x_pct IS NOT NULL AND y_pct IS NOT NULL"
    )
    points: dict[str, list[dict[str, Any]]] = {}
    for r in await _rows(
        db,
        f"""
        SELECT component, x_pct, y_pct, count(*) AS n FROM usage_events
        WHERE {positioned} AND component IS NOT NULL
        GROUP BY component, x_pct, y_pct
        ORDER BY n DESC, x_pct, y_pct
        """,
        params,
    ):
        points.setdefault(r["component"], []).append(_point(r))
    page_points = await _rows(
        db,
        f"""
        SELECT x_pct, y_pct, count(*) AS n FROM usage_events
        WHERE {positioned} AND component IS NULL GROUP BY x_pct, y_pct ORDER BY n DESC, x_pct, y_pct
        """,
        params,
    )
    return {
        "route": route,
        "window_days": days,
        "filters": {"tier": tier, "org_id": org_id, "viewport": viewport},
        **totals,
        "components": [
            {
                **c,
                "rank": rank,
                "share_pct": _pct(c["clicks"], totals["total_clicks"]),
                "points": points.get(c["component"], []),
            }
            for rank, c in enumerate(components, start=1)
        ],
        "page_points": [_point(r) for r in page_points],
    }
