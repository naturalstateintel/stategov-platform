"""Live bill-run pings: a tracked bill was called or mentioned in a hearing.

Two inputs feed one matcher (`process_bill_mention`):

- push: the live transcript service posts each new agenda item and each final
  transcript turn to POST /api/internal/live/bill-mention;
- poll: `poll_live_state_once` reads the same service's /api/state and
  /api/transcript and feeds what is new.

The matcher reads Arkansas measure numbers out of the text (written forms such
as "HB1001" and "S.B. 10", and spoken forms such as "House Bill ten oh one"),
keeps the ones that are real, visible bills of the session, and finds who to
tell. Live alerts are on by default: everyone who tracks the bill is told
unless they turned live alerts off (`hearing_coverage_prefs.auto_cover_tracked
= false`). A person with no settings row yet is found through what they track
(a personal follow or list) or through the organization rows that name them
(`org_member_roles`, `watch_list_viewer_grants`). A `hearing_coverage` row for
this hearing is the person's own choice for it and wins: its channels, its
named bills, pings off.

The same transcript also feeds the watch-list topic matcher
(workers/live_topic_pings.py): the poller hands it a rolling window of turns.

A person is told about a bill once per hearing. The claim is the insert into
`hearing_live_pings`, whose unique key makes a second insert a no-op, so two
web processes or a push and a poll racing on the same turn send one ping.

Never sent: an operator-hidden bill (`hide_bill`, visibility.py), a bill the
person muted (`org_bill_alert_mutes`), a list a scoped viewer was not given, a
person walled off from the organization. Email goes out only when the person's
alert policy allows hearing email, RESEND_API_KEY is set and ORG_MAIL_KILL is
off, through the notifier's one alert send path.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import re
import uuid
from dataclasses import dataclass, field
from datetime import date
from typing import Any
from urllib.parse import quote, urlsplit

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_policy import resolve_alert_policy
from ..api.alert_policy import (
    load_consent,
    load_member_row,
    load_org_policy,
    member_doc,
    with_plan,
)
from ..config import Settings, get_settings
from ..email_links import normalize_email
from ..visibility import hidden_refs
from . import notifier

logger = logging.getLogger(__name__)

CHANNELS = ("in_app", "email", "push", "sms")
DEFAULT_CHANNELS = ("in_app", "email", "push")
SOURCES = ("agenda_item", "transcript")
EXCERPT_MAX = 300
# The alert policy row a live ping and a recap belong to.
POLICY_CATEGORY = "hearings"

# ── Measure numbers in text ───────────────────────────────────────────────

_UNITS = {
    "zero": 0, "one": 1, "two": 2, "three": 3, "four": 4,
    "five": 5, "six": 6, "seven": 7, "eight": 8, "nine": 9,
}  # fmt: skip
_OH = ("oh", "o")
_TEENS = {
    "ten": 10, "eleven": 11, "twelve": 12, "thirteen": 13, "fourteen": 14,
    "fifteen": 15, "sixteen": 16, "seventeen": 17, "eighteen": 18, "nineteen": 19,
}  # fmt: skip
_TENS = {
    "twenty": 20, "thirty": 30, "forty": 40, "fifty": 50,
    "sixty": 60, "seventy": 70, "eighty": 80, "ninety": 90,
}  # fmt: skip
_NUMBER_WORDS = frozenset((*_UNITS, *_OH, *_TEENS, *_TENS, "hundred", "thousand", "and"))
# "one" right after "Senate Bill" is the English word when one of these follows
# ("the Senate bill one of my colleagues filed").
_ONE_IS_A_WORD_BEFORE = frozenset(
    ("of", "day", "more", "thing", "time", "way", "that", "who", "which", "at", "by", "or", "in")
)
_SPOKEN_KINDS = {
    "bill": "B",
    "bills": "B",
    "jointresolution": "JR",
    "concurrentresolution": "CR",
    "resolution": "R",
}

# A measure prefix. The written forms: compact or dotted in any case ("HB",
# "h.b.", "SJR"); letters apart in capitals only ("H B", "S J R"), so the "s b"
# of "it's b 10" is not a Senate bill; a bare resolution in capitals only ("HR",
# "S.R."), so "hr" for hours is not a House resolution.
_PREFIX = re.compile(
    r"""
    (?<![A-Za-z0-9'\u2019.])
    (?:
        (?P<chamber>(?i:house|senate))[ \t\u00a0]+
        (?P<kind>(?i:bills?|joint[ \t]+resolution|concurrent[ \t]+resolution|resolution))
      | (?P<compact>(?i:[hs])\.?(?i:b|j\.?r|c\.?r)\.?)
      | (?P<apart>[HS]\.?[ ]+(?:B|J\.?[ ]?R|C\.?[ ]?R)\.?)
      | (?P<bare>[HS]\.?[ ]?R\.?)
    )
    """,
    re.VERBOSE,
)
_GAP = r"[ \t\u00a0]*(?:-[ \t]*)?"
# Digits, with "number", "no." or "#" allowed in front. Not the start of a
# longer number, a decimal, a time or a word ("10,000", "10.5", "10:30").
_DIGITS = re.compile(
    _GAP + r"(?:(?i:number|num\.?|no\.?)[ \t]*|\#[ \t]*)?"
    r"(?P<n>\d,\d{3}|\d{1,4})(?![0-9A-Za-z]|[.,:]\d)"
)
_SPOKEN_FILLER = re.compile(r"[ \t\u00a0]*(?i:number)(?![A-Za-z])")
_WORD = re.compile(r"(?:[ \t\u00a0]+|-)+([A-Za-z]+)")
_NEXT_WORD = re.compile(r"[ \t\u00a0]+([A-Za-z]+)")
_MAX_NUMBER_WORDS = 8


@dataclass(frozen=True)
class BillMention:
    """One measure named in a text: 'SB10', and where the mention sits."""

    measure: str
    start: int
    end: int


def _cardinal(words: list[str]) -> tuple[int, int] | None:
    """A number said with 'hundred' or 'thousand': (value, words used)."""
    total = current = used = 0
    last = ""
    seen_thousand = False
    i = 0
    while i < len(words):
        w = words[i]
        if w in _UNITS and w != "zero":
            if last in ("unit", "teen"):
                break
            current += _UNITS[w]
            last = "unit"
        elif w in _TEENS or w in _TENS:
            if last in ("unit", "teen", "tens"):
                break
            current += _TEENS.get(w) or _TENS[w]
            last = "teen" if w in _TEENS else "tens"
        elif w == "hundred":
            if current == 0 or current > 99 or last == "hundred":
                break
            current *= 100
            last = "hundred"
        elif w == "thousand":
            if current == 0 or current > 9 or seen_thousand:
                break
            total, current, seen_thousand, last = current * 1000, 0, True, "thousand"
        elif w == "and":
            following = words[i + 1] if i + 1 < len(words) else ""
            if last not in ("hundred", "thousand") or not (
                (following in _UNITS and following != "zero")
                or following in _TEENS
                or following in _TENS
            ):
                break
            i += 1
            continue
        else:
            break
        i += 1
        used = i
    value = total + current
    return (value, used) if used and 0 < value <= 9999 else None


def _grouped(words: list[str]) -> tuple[int, int] | None:
    """A number said in groups, the way measure numbers are read aloud:
    'ten oh one' (1001), 'twelve thirty four' (1234), 'one oh one' (101),
    'two fifty' (250), 'twenty three' (23). (value, words used)."""
    digits = ""
    used = 0
    last = ""
    i = 0

    def is_digit(w: str) -> bool:
        return w in _UNITS or w in _OH

    while i < len(words):
        w = words[i]
        following = words[i + 1] if i + 1 < len(words) else ""
        if w in _TENS or w in _TEENS:
            if last == "oh":
                break
            value = _TENS.get(w) or _TEENS[w]
            step = 1
            if w in _TENS and following in _UNITS and following != "zero":
                value += _UNITS[following]
                step = 2
            piece, kind = (str(value) if not digits else f"{value:02d}"), "pair"
        elif is_digit(w):
            zero = w in _OH or w == "zero"
            if not digits:
                if zero:
                    break
                piece, kind, step = str(_UNITS[w]), "digit", 1
            elif last == "digit":
                # Said digit by digit ("one oh one"). A trailing "oh" is a word.
                if w in _OH and not is_digit(following):
                    break
                piece, kind, step = ("0" if zero else str(_UNITS[w])), "digit", 1
            elif last == "pair" and zero and following in _UNITS and following != "zero":
                # "ten oh one": the oh and its digit close the number.
                piece, kind, step = f"0{_UNITS[following]}", "oh", 2
            else:
                break
        else:
            break
        if len(digits) + len(piece) > 4:
            break
        digits += piece
        last = kind
        i += step
        used = i
    return (int(digits), used) if digits and int(digits) > 0 else None


def _spoken_number(src: str, pos: int) -> tuple[int, int] | None:
    """A number in words starting at `pos`: (value, end position in `src`)."""
    filler = _SPOKEN_FILLER.match(src, pos)
    if filler:
        pos = filler.end()
    words: list[str] = []
    ends: list[int] = []
    at = pos
    while len(words) < _MAX_NUMBER_WORDS:
        m = _WORD.match(src, at)
        if not m or m.group(1).lower() not in _NUMBER_WORDS:
            break
        words.append(m.group(1).lower())
        ends.append(m.end())
        at = m.end()
    if not words:
        return None
    said_in_full = any(w in ("hundred", "thousand") for w in words[1:3])
    got = (_cardinal(words) if said_in_full else None) or _grouped(words)
    if got is None:
        return None
    value, used = got
    end = ends[used - 1]
    if used == 1 and words[0] == "one":
        nxt = _NEXT_WORD.match(src, end)
        if nxt and nxt.group(1).lower() in _ONE_IS_A_WORD_BEFORE:
            return None
    return value, end


def extract_bill_mentions(src: str | None) -> list[BillMention]:
    """Every Arkansas measure named in `src`, once each, in the order first named.

    Finds bills and resolutions only where the text says so ("HB 1001", "Senate
    Bill ten"). A bare number ("section 10", "page 10", "Act 1001") is never a
    measure.
    """
    if not src:
        return []
    out: list[BillMention] = []
    seen: set[str] = set()
    for m in _PREFIX.finditer(src):
        if m.group("chamber"):
            letters = m.group("chamber")[0].upper() + _SPOKEN_KINDS[
                re.sub(r"\s+", "", m.group("kind")).lower()
            ]
        else:
            letters = re.sub(r"[^A-Za-z]", "", m.group(0)).upper()
        number: tuple[int, int] | None = None
        d = _DIGITS.match(src, m.end())
        if d:
            number = int(d.group("n").replace(",", "")), d.end()
        elif m.group("chamber"):
            number = _spoken_number(src, m.end())
        if number is None or number[0] <= 0:
            continue
        measure = f"{letters}{number[0]}"
        if measure not in seen:
            seen.add(measure)
            out.append(BillMention(measure, m.start(), number[1]))
    return out


def excerpt_around(src: str, mention: BillMention, limit: int = EXCERPT_MAX) -> str:
    """Up to `limit` characters of `src`, word for word, around one mention."""
    flat = " ".join(src.split())
    if len(flat) <= limit:
        return flat
    # Positions shift when whitespace collapses; find the mention again.
    needle = " ".join(src[mention.start : mention.end].split())
    at = flat.find(needle)
    at = 0 if at < 0 else at
    room = limit - 2
    start = max(0, min(at - room // 3, len(flat) - room))
    end = start + room
    if start > 0:
        cut = flat.find(" ", start)
        start = cut + 1 if 0 <= cut < at else start
    if end < len(flat):
        cut = flat.rfind(" ", start, end)
        end = cut if cut > at + len(needle) else end
    body = flat[start:end].strip()
    return ("…" if start > 0 else "") + body + ("…" if end < len(flat) else "")


# ── Session and bills ─────────────────────────────────────────────────────


@dataclass(frozen=True)
class SessionBill:
    id: uuid.UUID
    measure: str  # "SB10"
    key: str  # "2027R:SB10"
    title: str


async def resolve_session(db: AsyncSession, session_code: str | None) -> tuple[Any, str] | None:
    """(session id, code) for `session_code`, else the newest Arkansas session."""
    code = (session_code or "").strip().upper()
    if code:
        row = (
            await db.execute(
                text("SELECT id, code FROM sessions WHERE upper(code) = :c LIMIT 1"), {"c": code}
            )
        ).first()
        return (row.id, row.code) if row else None
    row = (
        await db.execute(
            text(
                "SELECT id, code FROM sessions WHERE jurisdiction = 'AR' "
                "ORDER BY year DESC, start_date DESC NULLS LAST LIMIT 1"
            )
        )
    ).first()
    return (row.id, row.code) if row else None


async def session_bills(
    db: AsyncSession, session: tuple[Any, str], measures: list[str]
) -> tuple[dict[str, SessionBill], set[str]]:
    """The measures that are bills of this session: the visible ones by measure,
    and the measures an operator hid."""
    wanted = sorted({m.upper() for m in measures})
    if not wanted:
        return {}, set()
    rows = (
        await db.execute(
            text(
                "SELECT b.id, b.bill_id, b.title, bill_is_hidden(b.id) AS hidden "
                "FROM bills b WHERE b.session_id = :sid AND b.bill_id = ANY(:m)"
            ),
            {"sid": session[0], "m": wanted},
        )
    ).all()
    visible: dict[str, SessionBill] = {}
    hidden: set[str] = set()
    for r in rows:
        if r.hidden:
            hidden.add(r.bill_id)
        else:
            visible[r.bill_id] = SessionBill(
                r.id, r.bill_id, f"{session[1]}:{r.bill_id}".upper(), r.title or ""
            )
    return visible, hidden


# ── Who tracks a bill ─────────────────────────────────────────────────────

# An organization list this member may read: every list, unless an admin scoped
# them (org_member_list_scope.scoped = true), in which case only the lists they
# were explicitly granted. The worker has no Clerk session to verify whether a
# stored org_member_roles row was lowered in Clerk, so it always fails closed on
# org_member_list_scope.scoped.
_LIST_READABLE = """(
    NOT EXISTS (
        SELECT 1 FROM org_member_list_scope ms
         WHERE ms.org_id = substr(cand.tenant_key, 5) AND ms.user_id = cand.user_id AND ms.scoped)
    OR EXISTS (
        SELECT 1 FROM watch_list_viewer_grants vg
         WHERE vg.org_id = substr(cand.tenant_key, 5) AND vg.user_id = cand.user_id
           AND vg.list_id = {list_id})
)"""

LIST_READABLE_SQL = _LIST_READABLE

# True when the bill (:bid, :bk) is one `cand` tracks: a personal follow, a
# follow or saved list in their own workspace, or a list of the organization
# the row belongs to that they may read.
TRACKED_SQL = f"""(
    EXISTS (
        SELECT 1 FROM tracked_bills tb JOIN users tu ON tu.id = tb.user_id
         WHERE tu.clerk_user_id = cand.user_id AND tb.bill_id = :bid)
    OR EXISTS (
        SELECT 1 FROM tenant_watch_subscriptions s
         WHERE s.item_type = 'bill' AND s.bill_id = :bid
           AND (s.tenant_key = 'user:' || cand.user_id
                OR (s.tenant_key = cand.tenant_key AND cand.tenant_key LIKE 'org:%'
                    AND {_LIST_READABLE.format(list_id="coalesce(s.watchlist_id, 'default')")})))
    OR EXISTS (
        SELECT 1 FROM tenant_watch_groups g,
               jsonb_array_elements_text(
                   CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                        THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
               ) AS gb(ref)
         WHERE upper(regexp_replace(gb.ref, '^bill:', '', 'i')) = :bk
           AND (g.tenant_key = 'user:' || cand.user_id
                OR (g.tenant_key = cand.tenant_key AND cand.tenant_key LIKE 'org:%'
                    AND {_LIST_READABLE.format(list_id="g.watchlist_id")})))
)"""

# The person muted this bill, in the row's workspace or their own.
NOT_MUTED_SQL = """NOT EXISTS (
    SELECT 1 FROM org_bill_alert_mutes m
     WHERE m.user_id = cand.user_id AND upper(m.bill_key) = :bk
       AND m.tenant_key IN (cand.tenant_key, 'user:' || cand.user_id))"""

# The person is walled off from the organization the row belongs to.
NOT_WALLED_SQL = """NOT EXISTS (
    SELECT 1 FROM org_restricted_users ru
     WHERE cand.tenant_key = 'org:' || ru.clerk_org_id
       AND (ru.clerk_user_id = cand.user_id
            OR lower(ru.email) = (
                SELECT lower(wu.email) FROM users wu WHERE wu.clerk_user_id = cand.user_id)))"""

DEFAULT_CHANNELS_SQL = """CAST('["in_app","email","push"]' AS jsonb)"""

# Every (workspace, person) pair an organization's own rows name. The worker
# has no Clerk roster, so these rows and the settings rows are the members it
# knows: Clerk's membership webhook keeps org_member_roles, and opening the
# coverage page writes a settings row (api/hearing_coverage). An outside
# reviewer reads one bill through a review link and is never a member here.
# Active org membership: every org recipient (bill pings, topic pings, recaps)
# must still hold a non-outside_reviewer row in org_member_roles. A stale prefs
# or coverage row alone never counts as org membership.
ORG_ACTIVE_MEMBER_SQL = """(
    cand.tenant_key NOT LIKE 'org:%'
    OR EXISTS (
        SELECT 1 FROM org_member_roles mr
         WHERE mr.org_id = substr(cand.tenant_key, 5)
           AND mr.user_id = cand.user_id
           AND mr.role <> 'outside_reviewer')
)"""

ORG_MEMBERS_SQL = """
    SELECT 'org:' || r.org_id AS tenant_key, r.user_id FROM org_member_roles r
     WHERE r.role <> 'outside_reviewer'
"""

# People with no settings row who may still be owed a live alert about the bill
# (:bid, :bk): whoever tracks it in their own workspace, and every known member
# of an organization. Whether each one tracks the bill is still TRACKED_SQL's
# call. Callers leave out anyone with a settings row or a row for the hearing.
IMPLICIT_TRACKERS_SQL = f"""
    SELECT 'user:' || tu.clerk_user_id AS tenant_key, tu.clerk_user_id AS user_id
      FROM tracked_bills tb JOIN users tu ON tu.id = tb.user_id
     WHERE tb.bill_id = :bid
    UNION
    SELECT s.tenant_key, substr(s.tenant_key, 6)
      FROM tenant_watch_subscriptions s
     WHERE s.item_type = 'bill' AND s.bill_id = :bid AND s.tenant_key LIKE 'user:%'
    UNION
    SELECT g.tenant_key, substr(g.tenant_key, 6)
      FROM tenant_watch_groups g
     WHERE g.tenant_key LIKE 'user:%'
       AND EXISTS (
           SELECT 1 FROM jsonb_array_elements_text(
                      CASE WHEN jsonb_typeof(g.app_state -> 'list' -> 'bills') = 'array'
                           THEN g.app_state -> 'list' -> 'bills' ELSE '[]'::jsonb END
                  ) AS gb(ref)
            WHERE upper(regexp_replace(gb.ref, '^bill:', '', 'i')) = :bk)
    UNION
    {ORG_MEMBERS_SQL}
"""

# `i` has no settings row: live alerts are on for them by default.
NO_SETTINGS_ROW_SQL = """NOT EXISTS (
    SELECT 1 FROM hearing_coverage_prefs np
     WHERE np.tenant_key = i.tenant_key AND np.user_id = i.user_id)"""

_PING_RECIPIENTS_SQL = f"""
WITH cand AS (
    SELECT c.tenant_key, c.user_id, c.channels,
           (jsonb_typeof(c.ping_bills) = 'array' AND c.ping_bills ? :bk) AS listed,
           c.ping_any_tracked AS any_tracked
      FROM hearing_coverage c
     WHERE c.hearing_key = :hk
    UNION ALL
    SELECT p.tenant_key, p.user_id, p.default_channels, false, true
      FROM hearing_coverage_prefs p
     WHERE p.auto_cover_tracked
       AND NOT EXISTS (
           SELECT 1 FROM hearing_coverage c
            WHERE c.tenant_key = p.tenant_key AND c.user_id = p.user_id
              AND c.hearing_key = :hk)
    UNION ALL
    SELECT i.tenant_key, i.user_id, {DEFAULT_CHANNELS_SQL}, false, true
      FROM ({IMPLICIT_TRACKERS_SQL}) i
     WHERE {NO_SETTINGS_ROW_SQL}
       AND NOT EXISTS (
           SELECT 1 FROM hearing_coverage c
            WHERE c.tenant_key = i.tenant_key AND c.user_id = i.user_id
              AND c.hearing_key = :hk)
)
SELECT cand.tenant_key, cand.user_id, cand.channels
  FROM cand
 WHERE (cand.listed OR (cand.any_tracked AND {TRACKED_SQL}))
   AND {NOT_MUTED_SQL}
   AND {NOT_WALLED_SQL}
   AND {ORG_ACTIVE_MEMBER_SQL}
 ORDER BY cand.tenant_key, cand.user_id
"""


def clean_channels(raw: Any) -> list[str]:
    """The known channels in `raw`, in the fixed order."""
    have = {c for c in raw if isinstance(c, str)} if isinstance(raw, list) else set()
    return [c for c in CHANNELS if c in have]


# ── Email ─────────────────────────────────────────────────────────────────


@dataclass
class _Account:
    id: uuid.UUID
    email: str | None
    email_event_cadences: dict
    clerk_user_id: str


class EmailGate:
    """Whether coverage email may go to a person, and where, for one pass.

    `on` is the process-wide answer: a Resend key, a link-signing key (every
    alert carries a working unsubscribe link) and ORG_MAIL_KILL off. `address`
    is the person's: their alert policy in the workspace must deliver hearing
    email, which also covers an unsubscribed address, email turned off and a
    plan without email alerts. A plan lookup that does not answer sends nothing.
    """

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.on = bool(
            settings.resend_api_key and settings.email_link_secret and not settings.org_mail_kill
        )
        self._known: dict[tuple[str, str | None], str | None] = {}
        self._sent = 0

    async def address(self, db: AsyncSession, clerk_user_id: str, tenant_key: str) -> str | None:
        workspace = tenant_key if tenant_key.startswith("org:") else None
        key = (clerk_user_id, workspace)
        if key not in self._known:
            self._known[key] = await self._resolve(db, clerk_user_id, workspace)
        return self._known[key]

    async def _resolve(
        self, db: AsyncSession, clerk_user_id: str, workspace: str | None
    ) -> str | None:
        row = (
            await db.execute(
                text(
                    "SELECT id, email, email_event_cadences, clerk_user_id FROM users "
                    "WHERE clerk_user_id = :c"
                ),
                {"c": clerk_user_id},
            )
        ).first()
        if row is None or not (row.email or "").strip():
            return None
        account = _Account(row.id, row.email, row.email_event_cadences or {}, row.clerk_user_id)
        org = await load_org_policy(db, workspace)
        doc = member_doc(
            await load_member_row(db, account.id, workspace),
            account.email_event_cadences,
            workspace,
        )
        consent, _facts = await load_consent(db, account)  # type: ignore[arg-type]
        consent = await with_plan(consent, clerk_user_id, workspace, unknown_allows=False)
        policy = resolve_alert_policy(org, doc, consent)
        if not policy.cell(POLICY_CATEGORY, "email").deliverable:
            return None
        return normalize_email(account.email)

    async def send(self, to: str, subject: str, html: str, body: str, idem: str) -> bool:
        if not self.on:
            return False
        if self._sent:
            await asyncio.sleep(notifier._RESEND_MIN_INTERVAL_S)
        self._sent += 1
        return await notifier._send_alert_email(
            self.settings, to, subject, html, body, idempotency_key=idem
        )


def app_base(settings: Settings) -> str:
    return settings.web_base_url.rstrip("/")


def hearing_url(settings: Settings, hearing_ref: str, at_sec: int | None = None) -> str:
    """The app's page for one hearing, at a second of its video when given."""
    url = f"{app_base(settings)}/?go=/hearing/{quote(str(hearing_ref), safe='')}"
    return url if at_sec is None else f"{url}&t={max(0, int(at_sec))}"


def stream_url(settings: Settings, raw: str | None) -> str:
    """`raw` when it is an https link to the app or to the legislature's video
    host (SLIQ), else "". Anything else a caller sends is never stored."""
    url = (raw or "").strip()
    if not url or len(url) > 500:
        return ""
    try:
        parts = urlsplit(url)
        host = (parts.hostname or "").lower()
    except ValueError:
        return ""
    if parts.scheme != "https" or not host:
        return ""
    app_host = (urlsplit(app_base(settings)).hostname or "").lower()
    return url if host == app_host or host == "sliq.net" or host.endswith(".sliq.net") else ""


def clock(seconds: int) -> str:
    """'1:02:03' or '12:34' for a second count."""
    s = max(0, int(seconds))
    h, rest = divmod(s, 3600)
    m, sec = divmod(rest, 60)
    return f"{h}:{m:02d}:{sec:02d}" if h else f"{m}:{sec:02d}"


def mail_frame(subject: str, preheader: str, rows: str, recipient: str) -> str:
    """The alert email shell (the digest's masthead, surface and footer)."""
    n = notifier
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="color-scheme" content="light">
<meta name="supported-color-schemes" content="light">
<title>{n._esc(subject)}</title>
<style>{n._DIGEST_CSS}</style>
</head>
<body class="sg-bg" style="margin:0;padding:0;background-color:{n._MAIL_BG};">
<div style="display:none;font-size:1px;line-height:1px;max-height:0;max-width:0;opacity:0;overflow:hidden;mso-hide:all;">{n._esc(preheader)}</div>
<table role="presentation" class="sg-bg" width="100%" cellpadding="0" cellspacing="0" border="0" style="background-color:{n._MAIL_BG};">
<tr><td class="sg-outer" align="center" style="padding:28px 12px;">
<table role="presentation" class="sg-shell sg-surface" width="600" cellpadding="0" cellspacing="0" border="0" style="width:100%;max-width:600px;background-color:{n._MAIL_SURFACE};border-radius:12px;">
<tr><td class="sg-inset" style="padding:24px 32px 0;font-family:{n._MAIL_FONT};">
<table role="presentation" cellpadding="0" cellspacing="0" border="0" bgcolor="{n._MAIL_INK}" style="background-color:{n._MAIL_INK};border-radius:8px;"><tr>
<td style="padding:8px 8px 8px 10px;"><img src="{n._MAIL_MARK_URL}" alt="" width="36" height="36" style="display:block;border:0;border-radius:5px;background-color:#FFFFFF;"></td>
<td style="padding:8px 12px 8px 0;"><h1 style="margin:0;font-size:22px;line-height:1.2;font-weight:700;letter-spacing:-0.8px;color:#FFFFFF;">StateGov</h1></td>
</tr></table></td></tr>
<tr><td class="sg-inset" style="padding:0 32px;font-family:{n._MAIL_FONT};color:{n._MAIL_INK};">
{rows}
<div class="sg-muted" style="padding:24px 0 28px;font-size:14px;line-height:1.6;color:{n._MAIL_FAINT};">{n._footer_html(recipient)}</div>
</td></tr>
</table>
</td></tr>
</table>
</body></html>"""


def button(label: str, url: str) -> str:
    n = notifier
    return (
        f'<a href="{n._esc_attr(url)}" style="display:inline-block;padding:12px 20px;'
        f"border-radius:8px;background-color:{n._MAIL_ACCENT};color:#FFFFFF;font-size:16px;"
        f'font-weight:700;text-decoration:none;">{n._esc(label)}</a>'
    )


def render_ping_email(
    *,
    measure: str,
    title: str,
    committee: str,
    source: str,
    excerpt: str,
    offset_sec: int | None,
    url: str,
    recipient: str,
) -> tuple[str, str, str]:
    """(subject, html, text) for one live ping."""
    n = notifier
    where = committee.strip() or "a committee hearing"
    if source == "agenda_item":
        headline = f"{measure} is up now in {where}"
        lead = "The committee just reached this item."
        quote_label = "On the agenda"
    else:
        headline = f"{measure} was just mentioned in {where}"
        lead = "It came up in the live transcript."
        quote_label = "What was said"
    subject = f"{headline} · StateGov"
    # The live transcript's clock starts when capture did, not at the gavel.
    when = f"At {clock(offset_sec)} in the live transcript" if offset_sec is not None else ""
    name = n._readable_title(title, 140)

    rows = [
        f'<h2 style="margin:24px 0 6px;font-size:26px;line-height:1.2;letter-spacing:-0.6px;'
        f'color:{n._MAIL_INK};">{n._esc(headline)}</h2>',
        f'<p style="margin:0 0 4px;font-size:16px;line-height:1.5;color:{n._MAIL_MUTED};">'
        f"{n._esc(lead)}{(' ' + n._esc(when) + '.') if when else ''}</p>",
    ]
    if name:
        rows.append(
            f'<p style="margin:0;font-size:15px;line-height:1.5;color:{n._MAIL_MUTED};">'
            f"{n._esc(measure)}: {n._esc(name)}</p>"
        )
    if excerpt:
        rows.append(
            f'<div style="margin:18px 0 0;padding:14px 16px;border-radius:8px;'
            f'background-color:{n._MAIL_CARD};">'
            f'<div style="font-size:12px;letter-spacing:0.6px;text-transform:uppercase;'
            f'color:{n._MAIL_FAINT};">{n._esc(quote_label)}</div>'
            f'<div style="margin-top:6px;font-size:16px;line-height:1.5;color:{n._MAIL_INK};">'
            f"{n._esc(excerpt)}</div></div>"
        )
    rows.append(f'<div style="margin:22px 0 0;">{button("Watch the hearing", url)}</div>')
    if source == "transcript":
        rows.append(
            f'<p style="margin:14px 0 0;font-size:13px;line-height:1.5;color:{n._MAIL_FAINT};">'
            "Live transcripts are machine-made and can mishear a bill number.</p>"
        )
    html = mail_frame(subject, f"{lead} {excerpt}".strip()[:140], "\n".join(rows), recipient)

    lines = [headline, "", lead + (f" {when}." if when else "")]
    if name:
        lines.append(f"{measure}: {name}")
    if excerpt:
        lines += ["", f"{quote_label}: {excerpt}"]
    lines += ["", f"Watch the hearing: {url}"]
    if source == "transcript":
        lines += ["", "Live transcripts are machine-made and can mishear a bill number."]
    lines += ["", "--", *n._footer_text_lines(recipient)]
    return subject, html, "\n".join(lines)


# ── The matcher ───────────────────────────────────────────────────────────


@dataclass
class MentionResult:
    bills_detected: list[str] = field(default_factory=list)
    pings_created: int = 0
    emails_sent: int = 0

    def as_dict(self) -> dict[str, Any]:
        return {
            "bills_detected": self.bills_detected,
            "pings_created": self.pings_created,
            "emails_sent": self.emails_sent,
        }


async def process_bill_mention(
    db: AsyncSession,
    *,
    hearing_key: str,
    text_in: str,
    source: str,
    committee_name: str = "",
    meeting_date: date | None = None,
    hearing_offset_sec: int | None = None,
    live_url: str = "",
    session_code: str | None = None,
    settings: Settings | None = None,
) -> MentionResult:
    """Find the bills one agenda item or transcript turn names and ping the
    people who should hear about each. Commits its own work."""
    del meeting_date  # accepted for the route's contract; the hearing key is the identity
    result = MentionResult()
    if source not in SOURCES:
        raise ValueError(f"unknown ping source {source}")
    mentions = extract_bill_mentions(text_in)
    if not mentions:
        return result
    session = await resolve_session(db, session_code)
    if session is None:
        return result
    visible, hidden = await session_bills(db, session, [m.measure for m in mentions])
    if not visible:
        return result
    settings = settings or get_settings()
    committee = " ".join((committee_name or "").split())[:200]
    # Mail always links to the app's page for the hearing. The stream link the
    # live service sent is kept for the app's banner when it is one we know.
    url = hearing_url(settings, hearing_key)
    watch_url = stream_url(settings, live_url) or url
    gate = EmailGate(settings)

    created: list[tuple[uuid.UUID, str, str, list[str], SessionBill, str]] = []
    for mention in mentions:
        bill = visible.get(mention.measure)
        if bill is None:
            continue
        result.bills_detected.append(bill.key)
        # A turn that also names a hidden bill is never quoted back.
        excerpt = "" if hidden else excerpt_around(text_in, mention)
        rows = (
            await db.execute(
                text(_PING_RECIPIENTS_SQL), {"hk": hearing_key, "bk": bill.key, "bid": bill.id}
            )
        ).all()
        for row in rows:
            channels = clean_channels(row.channels)
            ping_id = (
                await db.execute(
                    text(
                        """
                        INSERT INTO hearing_live_pings
                            (tenant_key, user_id, hearing_key, committee_name, bill_key, source,
                             excerpt, hearing_offset_sec, live_url, channels_sent)
                        VALUES (:tk, :u, :hk, :cn, :bk, :src, :ex, :off, :url,
                                CAST(:sent AS jsonb))
                        ON CONFLICT DO NOTHING
                        RETURNING id
                        """
                    ),
                    {
                        "tk": row.tenant_key,
                        "u": row.user_id,
                        "hk": hearing_key,
                        "cn": committee,
                        "bk": bill.key,
                        "src": source,
                        "ex": excerpt,
                        "off": hearing_offset_sec,
                        "url": watch_url,
                        "sent": '["in_app"]' if "in_app" in channels else "[]",
                    },
                )
            ).scalar_one_or_none()
            if ping_id is not None:
                result.pings_created += 1
                created.append((ping_id, row.tenant_key, row.user_id, channels, bill, excerpt))
    # The claims are durable before any mail leaves, so a failed send can never
    # be replayed as a second ping.
    await db.commit()

    if not gate.on:
        return result
    emailed: set[tuple[str, str]] = set()
    for ping_id, tenant_key, user_id, channels, bill, excerpt in created:
        if "email" not in channels or (user_id, bill.key) in emailed:
            continue
        to = await gate.address(db, user_id, tenant_key)
        if to is None:
            continue
        subject, html, body = render_ping_email(
            measure=bill.measure,
            title=bill.title,
            committee=committee,
            source=source,
            excerpt=excerpt,
            offset_sec=hearing_offset_sec,
            url=url,
            recipient=to,
        )
        emailed.add((user_id, bill.key))
        if await gate.send(to, subject, html, body, f"live-ping:{ping_id}"):
            result.emails_sent += 1
            await db.execute(
                text(
                    "UPDATE hearing_live_pings SET channels_sent = channels_sent || '[\"email\"]'::jsonb "
                    "WHERE id = :id"
                ),
                {"id": ping_id},
            )
    await db.commit()
    return result


async def excerpts_naming_hidden(db: AsyncSession, excerpts: list[tuple[str, str]]) -> set[int]:
    """Indexes of the (session code, excerpt) pairs that name an operator-hidden bill."""
    refs: dict[int, list[str]] = {}
    for i, (code, excerpt) in enumerate(excerpts):
        found = [f"{code}:{m.measure}".upper() for m in extract_bill_mentions(excerpt)]
        if found:
            refs[i] = found
    if not refs:
        return set()
    hidden = await hidden_refs(db, [r for found in refs.values() for r in found])
    return {i for i, found in refs.items() if any(r in hidden for r in found)}


# ── Poll the live transcript service ──────────────────────────────────────

# On first sight of a hearing only the last stretch of its transcript is read,
# so a restart does not ping people about something said an hour ago.
FIRST_READ_WINDOW_MS = 120_000
_POLL_TIMEOUT_S = 6.0
_MAX_TURNS_PER_POLL = 200


# The topic matcher reads the transcript in rolling windows: a window is handed
# over once it holds enough speech and either spans this long or is this big.
# modules/live (runner.py) cuts its pushed windows by the same three numbers.
TOPIC_WINDOW_MS = 45_000
TOPIC_WINDOW_MAX_CHARS = 1_200
TOPIC_WINDOW_MIN_CHARS = 120


@dataclass
class TopicWindow:
    """Final turns of one hearing waiting to be read as one stretch of speech."""

    turns: list[tuple[str, int]] = field(default_factory=list)  # (text, start second)
    chars: int = 0
    start_ms: int = 0

    def add(self, said: str, start_ms: int, end_ms: int) -> list[tuple[str, int]] | None:
        """Add one turn. Returns the window's turns, and empties it, once it is ready."""
        said = " ".join(said.split())
        if not said:
            return None
        if not self.turns:
            self.start_ms = start_ms
        self.turns.append((said, max(0, start_ms) // 1000))
        self.chars += len(said) + 1
        spans = end_ms - self.start_ms >= TOPIC_WINDOW_MS
        if self.chars < TOPIC_WINDOW_MIN_CHARS or not (
            spans or self.chars >= TOPIC_WINDOW_MAX_CHARS
        ):
            return None
        ready, self.turns, self.chars = self.turns, [], 0
        return ready


@dataclass
class PollState:
    """What one poller has already fed the matcher, per hearing."""

    items: dict[str, str] = field(default_factory=dict)
    cursors: dict[str, int] = field(default_factory=dict)
    windows: dict[str, TopicWindow] = field(default_factory=dict)

    def forget(self, live_ids: set[str]) -> None:
        for known in (self.items, self.cursors, self.windows):
            for hearing_id in [h for h in known if h not in live_ids]:
                del known[hearing_id]


@dataclass
class PollResult:
    hearings: int = 0
    texts: int = 0
    pings_created: int = 0
    emails_sent: int = 0
    topic_windows: int = 0
    topic_pings_created: int = 0
    ok: bool = True


async def poll_live_state_once(
    db: AsyncSession,
    state: PollState,
    *,
    settings: Settings | None = None,
    client: httpx.AsyncClient | None = None,
) -> PollResult:
    """Read the live service once and feed every new agenda item and final
    transcript turn of each live hearing to the bill matcher, and each full
    rolling window of turns to the watch-list topic matcher."""
    from . import live_topic_pings  # it imports this module

    settings = settings or get_settings()
    out = PollResult()
    windows: list[tuple[str, str, list[tuple[str, int]]]] = []
    base = (settings.live_state_url or "").rstrip("/")
    if not base:
        out.ok = False
        return out
    async with contextlib.AsyncExitStack() as stack:
        if client is None:
            client = await stack.enter_async_context(httpx.AsyncClient(timeout=_POLL_TIMEOUT_S))
        try:
            r = await client.get(f"{base}/api/state")
            r.raise_for_status()
            hearings = (r.json() or {}).get("hearings") or []
        except Exception as exc:
            logger.warning("live pings: state read failed: %s", type(exc).__name__)
            out.ok = False
            return out
        live = [
            h
            for h in hearings
            if isinstance(h, dict)
            and h.get("status") == "live"
            and h.get("mode", "live") == "live"
            and isinstance(h.get("id"), str)
            and h["id"]
        ]
        state.forget({h["id"] for h in live})
        for h in live:
            hid = h["id"]
            out.hearings += 1
            title = h.get("title") if isinstance(h.get("title"), str) else ""
            feed: list[tuple[str, str, int | None]] = []
            item = h.get("current_item")
            if isinstance(item, str) and item.strip() and state.items.get(hid) != item:
                state.items[hid] = item
                feed.append(("agenda_item", item, None))
            try:
                t = await client.get(f"{base}/api/transcript", params={"hearing_id": hid})
                t.raise_for_status()
                segments = (t.json() or {}).get("segments") or []
            except Exception as exc:
                logger.warning("live pings: transcript read failed: %s", type(exc).__name__)
                out.ok = False
                segments = []
            turns = [
                s
                for s in segments
                if isinstance(s, dict)
                and isinstance(s.get("text"), str)
                and isinstance(s.get("start_ms"), int)
                and isinstance(s.get("end_ms"), int)
            ]
            if turns:
                newest = max(s["end_ms"] for s in turns)
                cursor = state.cursors.get(hid, newest - FIRST_READ_WINDOW_MS)
                fresh = sorted(
                    (s for s in turns if s["end_ms"] > cursor), key=lambda s: s["end_ms"]
                )[-_MAX_TURNS_PER_POLL:]
                feed += [("transcript", s["text"], s["start_ms"] // 1000) for s in fresh]
                state.cursors[hid] = newest
                window = state.windows.setdefault(hid, TopicWindow())
                for s in fresh:
                    ready = window.add(s["text"], s["start_ms"], s["end_ms"])
                    if ready:
                        windows.append((hid, title, ready))
            for source, said, offset in feed:
                out.texts += 1
                try:
                    got = await process_bill_mention(
                        db,
                        hearing_key=hid,
                        text_in=said,
                        source=source,
                        committee_name=title,
                        hearing_offset_sec=offset,
                        settings=settings,
                    )
                except Exception:
                    await db.rollback()
                    logger.exception("live pings: matcher failed for hearing %s", hid)
                    out.ok = False
                    continue
                out.pings_created += got.pings_created
                out.emails_sent += got.emails_sent
        # Topic windows go last: a model check can take seconds, and a bill
        # called by number is the more urgent ping.
        for hid, title, turns in windows:
            out.topic_windows += 1
            try:
                matched = await live_topic_pings.process_topic_window(
                    db, hearing_key=hid, turns=turns, committee_name=title, settings=settings
                )
            except Exception:
                await db.rollback()
                logger.exception("live pings: topic matcher failed for hearing %s", hid)
                out.ok = False
                continue
            out.topic_pings_created += matched.pings_created
            out.pings_created += matched.pings_created
            out.emails_sent += matched.emails_sent
    return out


async def run_forever() -> None:
    """The poll loop (LIVE_PING_POLL_ENABLED). One bad pass never ends it."""
    from ..db import sessionmaker

    state = PollState()
    while True:
        settings = get_settings()
        try:
            async with sessionmaker()() as db:
                await poll_live_state_once(db, state, settings=settings)
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("live pings: poll pass failed")
        await asyncio.sleep(max(2.0, settings.live_ping_poll_seconds))
