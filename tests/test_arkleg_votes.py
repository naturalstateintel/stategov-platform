"""Roll-call vote parser tests.

Two layers, in priority order:

1. **Offline fixture** — deterministic, runs in CI without network. Parses
   a saved HTML capture (`fixtures/vote_hb1156_rcs100_house_2025r.html`)
   and asserts the full shape: chamber, date, totals, member list. This
   is the regression guard.

2. **Live smoke** — hits ArkLeg directly. Skipped by default (network
   I/O is flaky in CI); enable with `STATELEG_LIVE_TESTS=1`. Per
   roadmap markup-stability watch (2026-05-08): staffer panelist
   flagged that BLR rewrites markup mid-session. The live test is the
   first sentinel — when it goes red, the parser needs work before the
   ingester ships hollow rows.
"""

from __future__ import annotations

import os
from collections import Counter
from pathlib import Path

import httpx
import pytest

from legtrack_platform.workers import arkleg_votes
from legtrack_platform.workers.version_identity import biennium_session, listing_url

FIXTURE_DIR = Path(__file__).parent / "fixtures"


def test_parse_known_fixture() -> None:
    html = (FIXTURE_DIR / "vote_hb1156_rcs100_house_2025r.html").read_text()
    result = arkleg_votes.parse_vote_html(html, source_url="fixture://hb1156")

    assert result.chamber == "House"
    assert result.vote_date is not None
    assert result.vote_date.year == 2025

    # Headline tally on this fixture.
    assert result.yeas == 99
    assert result.nays == 0
    assert result.present == 0
    assert result.non_voting == 1
    assert result.excused == 0

    # Member list shape: 100 voters, partitioned to match the totals.
    assert len(result.members) == 100
    counts = Counter(m.position for m in result.members)
    assert counts == {"Y": 99, "NV": 1}

    # Short names use ArkLeg's "member=" query-param form. Verify a
    # member that exercises the URL-encoded "+" → space normalization.
    assert any(m.short_name == "F. Allen" for m in result.members)
    # Plain single-token name.
    assert any(m.short_name == "Achor" for m in result.members)


def test_parse_empty_page_yields_zeros() -> None:
    """A page with no vote section (e.g. `?rcs=` doesn't match) parses
    to an empty result rather than raising — the ingester depends on
    this to skip-and-retry instead of inserting hollow headers."""
    result = arkleg_votes.parse_vote_html(
        "<html><body><h1>Nope</h1></body></html>", source_url="x"
    )
    assert result.members == []
    assert result.yeas == 0
    assert result.nays == 0


def test_build_vote_url_short_chamber() -> None:
    url = arkleg_votes.build_vote_url(
        bill_id="HB1156",
        rcs=100,
        chamber="H",
        session_code="2025R",
    )
    assert "id=HB1156" in url
    assert "rcs=100" in url
    assert "chamber=House" in url
    assert "ddBienniumSession=2025%2F2025R" in url


@pytest.mark.parametrize(
    ("session_code", "expected"),
    [
        ("2025R", "2025/2025R"),
        ("2026F", "2025/2026F"),
        ("2026S1", "2025/2026S1"),
        ("2027R", "2027/2027R"),
    ],
)
def test_vote_url_uses_biennium_start_year(session_code: str, expected: str) -> None:
    # ArkLeg answers 2026/2026F with an empty page; the biennium starts in 2025.
    assert biennium_session(session_code) == expected
    url = arkleg_votes.build_vote_url("HB1001", 7, "S", session_code)
    assert "ddBienniumSession=" + expected.replace("/", "%2F") in url
    assert listing_url("HB1001", session_code).endswith(
        "ddBienniumSession=" + expected.replace("/", "%2F")
    )


# ---------------------------------------------------------------------------
# Live smoke — first sentinel for BLR markup churn.
# ---------------------------------------------------------------------------


@pytest.mark.skipif(
    os.environ.get("STATELEG_LIVE_TESTS") != "1",
    reason="set STATELEG_LIVE_TESTS=1 to run",
)
def test_live_known_recorded_vote() -> None:
    url = arkleg_votes.build_vote_url(
        bill_id="HB1156",
        rcs=100,
        chamber="House",
        session_code="2025R",
    )
    r = httpx.get(
        url,
        headers={"User-Agent": arkleg_votes._USER_AGENT},
        timeout=15.0,
        follow_redirects=True,
    )
    assert r.status_code == 200
    parsed = arkleg_votes.parse_vote_html(r.text, source_url=url)

    assert parsed.chamber == "House"
    assert parsed.vote_date is not None
    # All four vote sections survived — the canary the staffer asked for.
    total = (
        parsed.yeas + parsed.nays + parsed.present
        + parsed.non_voting + parsed.excused
    )
    assert total > 0, "no recorded votes parsed — markup may have changed"
    assert len(parsed.members) > 0, "no member rows parsed"
    assert len(parsed.members) == total, (
        f"member rows ({len(parsed.members)}) don't sum to totals ({total})"
    )


def test_diff_event_source_links_use_biennium_start_year():
    from legtrack_platform.api.diff_events import _arkleg_bill_url

    assert _arkleg_bill_url("HB1", "2025R") == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2025R%2FPublic%2FHB1.pdf"
    )
    assert _arkleg_bill_url("HB1", "2026F") == (
        "https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FBills%2F2026F%2FPublic%2FHB1.pdf"
    )
    assert _arkleg_bill_url("HB1", "Rd65") is None
