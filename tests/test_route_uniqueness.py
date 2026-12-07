"""Every method and path pair has exactly one handler.

FastAPI keeps the first route that matches, so a second router that reuses a
path is silently unreachable. Two PRs both claimed PUT /org/reports/{id}.
"""

from __future__ import annotations

from collections import Counter

from legtrack_platform.main import create_app


def test_no_two_routes_share_a_method_and_path():
    app = create_app()
    seen = Counter(
        (method, route.path)
        for route in app.routes
        for method in (getattr(route, "methods", None) or ())
    )
    assert [k for k, n in seen.items() if n > 1] == []
