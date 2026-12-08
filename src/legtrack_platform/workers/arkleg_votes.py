"""ArkLeg roll-call vote page parser + fetcher.

Source: arkleg.state.ar.us/Bills/Votes?id={BILL}&rcs={N}&chamber={...}
&ddBienniumSession={ODD_YYYY}/{SESSION}

The page is semantic HTML — section headers are `<b style="font-size:23px;">`
elements like "Yeas: 99", "Nays: 0", "Non Voting: 1", "Present: 0",
"Excused: 0". Per-member anchors live between section headers as
`<a href="/Legislators/Detail?member={short_name}&...">`.

Staffer panel (2026-05-08) flagged that BLR rewrites markup mid-session
without warning. We parse around section-header text content, not column
positions or specific class names, so the parser survives reasonable
markup churn. The CI smoke test (`tests/test_arkleg_votes.py`) hits a
known live URL and asserts non-empty parse — first sentinel for drift.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from datetime import datetime
from html.parser import HTMLParser
from urllib.parse import unquote, urlencode
from zoneinfo import ZoneInfo

import httpx

from .version_identity import biennium_session

logger = logging.getLogger(__name__)

_AR_TZ = ZoneInfo("America/Chicago")

# Section labels match the bold headers on the page. Anything not in
# this set is treated as bill-title or noise and ignored for tallies.
_SECTION_HEADER_RE = re.compile(
    r"^(Yeas|Nays|Non Voting|Present|Excused)\s*:\s*(\d+)\s*$",
    re.IGNORECASE,
)

# H1 reads e.g. "House Vote - Wednesday, February 5, 2025 2:03:15 PM".
_H1_DATE_RE = re.compile(
    r"(?P<chamber>House|Senate)\s+Vote\s*-\s*"
    r"\w+,\s+(?P<rest>[A-Za-z]+\s+\d{1,2},\s+\d{4}\s+\d{1,2}:\d{2}:\d{2}\s+[AP]M)",
    re.IGNORECASE,
)

# <title> reads e.g. "HB1156 House Vote - Arkansas State Legislature".
_TITLE_RE = re.compile(r"^\s*(?P<bill>[A-Z]{2,4}\d+)\s+(?P<chamber>House|Senate)\s+Vote\b", re.IGNORECASE)

# BLR-03: seats per chamber. A tally above this is not a real roll call.
CHAMBER_SEATS = {"House": 100, "Senate": 35}

# Position labels in our schema. Map ArkLeg's section text → schema code.
_POSITION_FROM_SECTION = {
    "yeas": "Y",
    "nays": "N",
    "present": "P",
    "non voting": "NV",
    "excused": "E",
}


@dataclass
class VoteMember:
    short_name: str  # ArkLeg's "member" query-param form, e.g. "F. Allen"
    position: str  # one of Y / N / P / NV / E


@dataclass
class ParsedVote:
    chamber: str | None = None  # "House" / "Senate"
    # Bill named in the page <title>, e.g. "HB1156". BLR-03 cross-checks it
    # (and the chamber) against the action that pointed us here.
    bill_id: str | None = None
    vote_date: datetime | None = None
    # ArkLeg's vote page doesn't surface a separate motion string — the
    # bold header is just the bill title we already know. Reserved for
    # future use if BLR adds a motion line.
    motion: str | None = None
    yeas: int = 0
    nays: int = 0
    present: int = 0
    non_voting: int = 0
    excused: int = 0
    members: list[VoteMember] = field(default_factory=list)
    source_url: str | None = None


# ---------------------------------------------------------------------------
# URL builder
# ---------------------------------------------------------------------------


def build_vote_url(bill_id: str, rcs: str | int, chamber: str, session_code: str) -> str | None:
    """Return canonical ArkLeg vote URL for a bill+rcs+chamber.

    `chamber` accepts both 'House'/'Senate' and the short 'H'/'S' codes.
    `session_code` is e.g. '2025R' or '2026F'; the biennium prefix is the
    odd year that starts it (2026F -> 2025/2026F).
    """
    session = biennium_session(session_code)
    if session is None:
        return None
    long_chamber = {"H": "House", "S": "Senate"}.get(chamber, chamber)
    qs = urlencode(
        {
            "id": bill_id,
            "rcs": str(rcs),
            "chamber": long_chamber,
            "ddBienniumSession": session,
        }
    )
    return f"https://www.arkleg.state.ar.us/Bills/Votes?{qs}"


# ---------------------------------------------------------------------------
# Parser
# ---------------------------------------------------------------------------


class _VoteHTMLParser(HTMLParser):
    """State machine over ArkLeg vote pages.

    Strategy:
      - Track <b>...</b> bold elements; their text decides whether we
        are in a section (Yeas / Nays / etc) or not.
      - Track <a href="/Legislators/Detail?member=...">; while inside
        a section, every such anchor adds a member at that position.
      - Track <h1> for the chamber + datetime line.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.result = ParsedVote()
        self._current_section: str | None = None
        self._b_depth = 0
        self._b_buffer: list[str] = []
        self._h1_depth = 0
        self._h1_buffer: list[str] = []
        # Track the most recently-opened legislator anchor's short_name.
        # Anchor text (the member's display name) can also be used; we
        # prefer the query-param form because it's the join key.
        self._pending_member: str | None = None
        self._in_title = False
        self._title_buffer: list[str] = []

    # ----- tag handlers ----------------------------------------------------

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag == "b":
            self._b_depth += 1
            self._b_buffer = []
        elif tag == "h1":
            self._h1_depth += 1
            self._h1_buffer = []
        elif tag == "title":
            self._in_title = True
            self._title_buffer = []
        elif tag == "a":
            href = next((v for k, v in attrs if k == "href" and v), None)
            if href and "/Legislators/Detail" in href and "member=" in href:
                m = re.search(r"[?&]member=([^&]+)", href)
                if m:
                    short = unquote(m.group(1)).replace("+", " ").strip()
                    self._pending_member = short

    def handle_endtag(self, tag: str) -> None:
        if tag == "b" and self._b_depth > 0:
            self._b_depth -= 1
            text = "".join(self._b_buffer).strip()
            self._b_buffer = []
            self._handle_bold_text(text)
        elif tag == "h1" and self._h1_depth > 0:
            self._h1_depth -= 1
            text = " ".join("".join(self._h1_buffer).split()).strip()
            self._h1_buffer = []
            self._handle_h1_text(text)
        elif tag == "title" and self._in_title:
            self._in_title = False
            m = _TITLE_RE.match(" ".join("".join(self._title_buffer).split()))
            if m:
                self.result.bill_id = m.group("bill").upper()
        elif tag == "a":
            if self._pending_member and self._current_section:
                code = _POSITION_FROM_SECTION.get(self._current_section.lower())
                if code:
                    self.result.members.append(
                        VoteMember(short_name=self._pending_member, position=code)
                    )
            self._pending_member = None

    def handle_data(self, data: str) -> None:
        if self._b_depth > 0:
            self._b_buffer.append(data)
        if self._h1_depth > 0:
            self._h1_buffer.append(data)
        if self._in_title:
            self._title_buffer.append(data)

    # ----- text dispatchers ------------------------------------------------

    def _handle_bold_text(self, text: str) -> None:
        if not text:
            return
        m = _SECTION_HEADER_RE.match(text)
        if m:
            label = m.group(1).strip().lower()
            count = int(m.group(2))
            if label == "yeas":
                self.result.yeas = count
                self._current_section = "yeas"
            elif label == "nays":
                self.result.nays = count
                self._current_section = "nays"
            elif label == "non voting":
                self.result.non_voting = count
                self._current_section = "non voting"
            elif label == "present":
                self.result.present = count
                self._current_section = "present"
            elif label == "excused":
                self.result.excused = count
                self._current_section = "excused"
            return

    def _handle_h1_text(self, text: str) -> None:
        m = _H1_DATE_RE.search(text)
        if not m:
            return
        self.result.chamber = m.group("chamber").title()
        try:
            dt = datetime.strptime(m.group("rest"), "%B %d, %Y %I:%M:%S %p")
            self.result.vote_date = dt.replace(tzinfo=_AR_TZ)
        except ValueError:
            logger.warning("vote_date parse failed: %r", m.group("rest"))


def vote_page_mismatch(parsed: ParsedVote, *, bill_id: str, chamber: str) -> str | None:
    """BLR-03: why this page does not belong to the action, or None.

    The page header must name the same chamber and bill as the action row, and
    the tally cannot exceed the chamber's seats (Senate 35, House 100).
    """
    long_chamber = {"H": "House", "S": "Senate"}.get(chamber, chamber)
    if parsed.chamber is not None and parsed.chamber != long_chamber:
        return f"page chamber {parsed.chamber} differs from action chamber {long_chamber}"
    if parsed.bill_id is not None and parsed.bill_id != bill_id.upper():
        return f"page bill {parsed.bill_id} differs from action bill {bill_id}"
    total = parsed.yeas + parsed.nays + parsed.present + parsed.non_voting + parsed.excused
    seats = CHAMBER_SEATS.get(long_chamber)
    if seats is not None and total > seats:
        return f"tally {total} exceeds the {seats}-seat {long_chamber}"
    return None


def parse_vote_html(html: str, *, source_url: str | None = None) -> ParsedVote:
    p = _VoteHTMLParser()
    p.feed(html)
    p.close()
    p.result.source_url = source_url
    return p.result


# ---------------------------------------------------------------------------
# Fetch
# ---------------------------------------------------------------------------


_USER_AGENT = (
    "StateLegBot/0.1 (+https://stategov.io; admin@example.org)"
)


async def fetch_vote(
    *,
    bill_id: str,
    rcs: str | int,
    chamber: str,
    session_code: str,
    client: httpx.AsyncClient | None = None,
    timeout: float = 15.0,
) -> ParsedVote | None:
    """Fetch + parse a single vote page. Returns None on HTTP error.

    Caller is responsible for distinguishing "no vote at this rcs" from
    "real vote": empty member list + zero totals → likely no vote.
    """
    url = build_vote_url(bill_id, rcs, chamber, session_code)
    if url is None:
        return None
    headers = {"User-Agent": _USER_AGENT}
    owns_client = client is None
    try:
        if owns_client:
            client = httpx.AsyncClient(timeout=timeout, headers=headers, follow_redirects=True)
        else:
            assert client is not None
        try:
            r = await client.get(url, headers=headers)
            if r.status_code != 200:
                logger.warning("vote fetch %s → %d", url, r.status_code)
                return None
            return parse_vote_html(r.text, source_url=url)
        finally:
            if owns_client and client is not None:
                await client.aclose()
    except httpx.HTTPError:
        logger.exception("vote fetch failed: %s", url)
        return None
