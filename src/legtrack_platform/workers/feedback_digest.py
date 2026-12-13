"""Feedback digest: a twice-daily email of StateGov in-app feedback.

The app's Feedback button files each note as a GitHub issue labeled from-app
(stategov-one scripts/deploy/api/feedback.mjs). Twice a day, at 08:00 and
16:30 in FEEDBACK_DIGEST_TZ (America/Chicago), this module emails every note
filed since the previous slot to FEEDBACK_DIGEST_TO:

- 08:00 covers (yesterday 16:30, today 08:00].
- 16:30 covers (today 08:00, today 16:30].

The org mail worker calls `run_pass` on every pass (workers/org_mail.py). A
slot is due from its local time for CATCH_UP; a worker that starts later than
that waits for the next slot instead of mailing an old window. Times are
computed with ZoneInfo, so the windows stay right across both DST changes.

Each slot is claimed in feedback_digest_runs under its slot_key before
anything is fetched, under a Postgres advisory lock, so a slot is mailed at
most once. A slot that failed, or a claim left pending by a crashed pass for
longer than STALE_PENDING, is retried on the next pass. Resend also gets an
Idempotency-Key per slot. An empty slot is recorded as skipped_empty and not
mailed unless FEEDBACK_DIGEST_SEND_EMPTY=1. ORG_MAIL_KILL stops it too.

    python -m legtrack_platform.workers.feedback_digest --dry-run [--hours 24]

prints the digest for the last N hours without touching the database or
sending anything (needs GITHUB_FEEDBACK_TOKEN).
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime, time, timedelta
from html import escape
from typing import Any
from urllib.parse import quote, urlsplit
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection

from ..config import Settings, get_settings

logger = logging.getLogger("feedback_digest")

# Distinct from org_mail.LOCK_ID (0x0A6E_3A11): the digest never waits on org mail.
LOCK_ID = 0x0FEE_D1E5
SLOTS: tuple[time, time] = (time(8, 0), time(16, 30))
CATCH_UP = timedelta(hours=6)
STALE_PENDING = timedelta(minutes=15)
GITHUB_API = "https://api.github.com"
MAX_PAGES = 5
PER_PAGE = 100
MAX_BILLS = 12
MAX_LISTS = 6
MAX_ERROR = 300

PAPER = "#FAFAFA"
CARD = "#FFFFFF"
INK = "#09090B"
INK2 = "#3F3F46"
INK3 = "#71717A"
RULE = "#E4E4E7"
FONT = "-apple-system, BlinkMacSystemFont, 'Segoe UI', Helvetica, Arial, sans-serif"

KIND_WORDS = {"bug": "Problem", "idea": "Idea", "general": "Other"}
KNOWN_WORDS = {"problem": "Problem", "idea": "Idea", "other": "Other"}

# Em dash, en dash, figure dash, horizontal bar and minus sign all become "-".
_DASHES = re.compile("[\u2012\u2013\u2014\u2015\u2212]")
# Markdown escapes added by feedback.mjs `plain`, and the zero-width space it puts after "@".
_MD_ESCAPE = re.compile(r"\\([\\`*_\[\]<>|#])")
_JSON_BLOCK = re.compile(
    r"<details><summary>Context as JSON</summary>\s*(`{3,})json\n(.*?)\n\1", re.DOTALL
)
_IMAGE = re.compile(r"!\[([^\]]*)\]\((https://[^)\s]+)\)")
_RECORD = re.compile(r"^[a-z]+:[A-Za-z0-9][A-Za-z0-9:._\-]{0,99}$")
_BILL_KEY = re.compile(r"^[A-Za-z0-9]+:[A-Za-z0-9.\-]+$")
_ROUTE = re.compile(r"^[#/][A-Za-z0-9#/:._\-?=&%~+,]*$")
_SECRETISH = re.compile(
    r"(Bearer\s+\S+|gh[pousr]_[A-Za-z0-9]+|github_pat_[A-Za-z0-9_]+|re_[A-Za-z0-9_]{8,}"
    r"|postgres(?:ql)?(?:\+\w+)?://\S+)",
    re.IGNORECASE,
)


# ---------------------------------------------------------------- slots


@dataclass(frozen=True)
class Slot:
    key: str
    local_end: datetime
    window_start: datetime  # UTC, exclusive
    window_end: datetime  # UTC, inclusive


def _at(day: date, t: time, tz: ZoneInfo) -> datetime:
    # 08:00 and 16:30 never fall in a DST gap or fold, so this is unambiguous.
    return datetime.combine(day, t, tzinfo=tz)


def slot_for(day: date, which: time, tz: ZoneInfo) -> Slot:
    """The slot at `which` on local `day`, with its window in UTC."""
    end_local = _at(day, which, tz)
    if which == SLOTS[0]:
        start_local = _at(day - timedelta(days=1), SLOTS[1], tz)
    else:
        start_local = _at(day, SLOTS[0], tz)
    return Slot(
        key=f"{day.isoformat()}:{which.strftime('%H:%M')}",
        local_end=end_local,
        window_start=start_local.astimezone(UTC),
        window_end=end_local.astimezone(UTC),
    )


def current_slot(now_utc: datetime, tz_name: str = "America/Chicago") -> Slot | None:
    """The latest slot at or before `now_utc`, or None when it is older than CATCH_UP."""
    tz = ZoneInfo(tz_name)
    now_utc = now_utc.astimezone(UTC)
    today = now_utc.astimezone(tz).date()
    candidates = [
        slot_for(day, which, tz) for day in (today - timedelta(days=1), today) for which in SLOTS
    ]
    due = [s for s in candidates if s.window_end <= now_utc]
    if not due:
        return None
    latest = max(due, key=lambda s: s.window_end)
    if now_utc - latest.window_end > CATCH_UP:
        return None
    return latest


def fmt_local(dt: datetime, tz: ZoneInfo) -> str:
    """'Dec 8, 11:23 AM CST' in `tz`."""
    loc = dt.astimezone(tz)
    hour = loc.hour % 12 or 12
    ampm = "AM" if loc.hour < 12 else "PM"
    return f"{loc.strftime('%b')} {loc.day}, {hour}:{loc.minute:02d} {ampm} {loc.tzname()}"


# ---------------------------------------------------------------- GitHub


class FetchError(Exception):
    pass


def _parse_ts(v: Any) -> datetime | None:
    if not isinstance(v, str) or not v:
        return None
    try:
        dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt if dt.tzinfo else dt.replace(tzinfo=UTC)


def in_window(issues: list[dict[str, Any]], start: datetime, end: datetime) -> list[dict[str, Any]]:
    """Issues (not pull requests) created in (start, end], oldest first.

    GitHub's `since` filters on updated_at, so an old note that was edited or
    closed comes back from the API. Filtering on created_at keeps it out.
    """
    out = []
    seen: set[int] = set()
    for it in issues:
        if not isinstance(it, dict) or "pull_request" in it:
            continue
        created = _parse_ts(it.get("created_at"))
        if created is None or not (start < created <= end):
            continue
        num = it.get("number")
        if isinstance(num, int):
            if num in seen:
                continue
            seen.add(num)
        out.append(it)
    out.sort(key=lambda it: (_parse_ts(it.get("created_at")), it.get("number") or 0))
    return out


async def fetch_issues(
    repo: str, token: str, since: datetime, *, client: httpx.AsyncClient | None = None
) -> list[dict[str, Any]]:
    """from-app issues on `repo` updated since `since`, up to MAX_PAGES pages."""
    if not token:
        raise FetchError("GITHUB_FEEDBACK_TOKEN is not set")
    headers = {
        "Accept": "application/vnd.github+json",
        "Authorization": f"Bearer {token}",
        "User-Agent": "stategov-feedback-digest",
        "X-GitHub-Api-Version": "2022-11-28",
    }
    params: dict[str, Any] = {
        "labels": "from-app",
        "state": "all",
        "sort": "created",
        "direction": "asc",
        "since": since.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "per_page": PER_PAGE,
    }
    own = client is None
    http = client or httpx.AsyncClient(timeout=20.0)
    out: list[dict[str, Any]] = []
    try:
        for page in range(1, MAX_PAGES + 1):
            r = await http.get(
                f"{GITHUB_API}/repos/{repo}/issues",
                params={**params, "page": page},
                headers=headers,
            )
            if r.status_code >= 300:
                raise FetchError(f"github {r.status_code}")
            batch = r.json()
            if not isinstance(batch, list):
                raise FetchError("github returned an unexpected body")
            out.extend(batch)
            if len(batch) < PER_PAGE or 'rel="next"' not in r.headers.get("link", ""):
                break
    finally:
        if own:
            await http.aclose()
    return out


# ---------------------------------------------------------------- parsing


def clean(v: Any, limit: int | None = None) -> str:
    """A user-supplied string made safe to show: no em or en dashes, no markdown escapes."""
    s = "" if v is None else str(v)
    s = _MD_ESCAPE.sub(r"\1", s).replace("\u200b", "")
    s = _DASHES.sub("-", s)
    if limit is not None and len(s) > limit:
        s = s[: limit - 3].rstrip() + "..."
    return s


def safe_url(u: Any) -> str | None:
    """`u` when it is a plain https URL with a host, else None."""
    if not isinstance(u, str):
        return None
    u = u.strip()
    if not u or any(c in u for c in "\"'<>\\ \t\r\n") or any(ord(c) < 32 for c in u):
        return None
    try:
        parts = urlsplit(u)
    except ValueError:
        return None
    if parts.scheme != "https" or not parts.netloc or "@" in parts.netloc:
        return None
    return u


def app_link(route: str, app_url: str = "https://app.stategov.io/") -> str | None:
    """The app URL for a route like '#/bills', or None when the route looks wrong."""
    if not route or not _ROUTE.match(route):
        return None
    base = app_url.rstrip("/") + "/"
    clean = route.lstrip("#")
    path, _, query = clean.partition("?")
    path = "/" + path.lstrip("/")
    if path == "/":
        return safe_url(base)
    go = quote(path, safe="/:._-%~+,")
    qs = quote(query, safe=":._-=&%~+,/") if query else ""
    return safe_url(f"{base}?go={go}" + (f"&{qs}" if qs else ""))


@dataclass
class Item:
    number: int | None
    html_url: str | None
    title: str
    created_at: datetime | None
    kind: str = "Other"
    message: str = ""
    name: str = ""
    email: str = ""
    org: str = ""
    route: str = ""
    surface: str = ""
    page_title: str = ""
    bills: list[str] = field(default_factory=list)
    lists: list[str] = field(default_factory=list)
    images: list[tuple[str, str]] = field(default_factory=list)  # (label, https URL)


def _json_context(body: str) -> dict[str, Any] | None:
    m = _JSON_BLOCK.search(body)
    if not m:
        return None
    try:
        data = json.loads(m.group(2))
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


def _code_spans(s: str) -> list[str]:
    return [x.strip() for x in re.findall(r"`+([^`]+)`+", s)]


def _markdown_fields(body: str) -> dict[str, Any]:
    """The header lines feedback.mjs writes above the JSON, for when the JSON is missing."""
    out: dict[str, Any] = {"records": []}
    lines = body.splitlines()
    quoted = []
    for ln in lines:
        if ln.startswith(">"):
            quoted.append(ln[1:].removeprefix(" "))
        elif quoted or ln.strip():
            break
    if quoted:
        out["message"] = "\n".join(quoted).strip()
    for ln in lines:
        if ln.startswith("**Kind:**"):
            out["kind_word"] = ln.removeprefix("**Kind:**").strip()
        elif ln.startswith("**From:**"):
            rest = ln.removeprefix("**From:**").strip()
            who, _, org = rest.partition(" · ")
            m = re.match(r"^(.*?)\s*\(`+([^`]*)`+\)\s*$", who)
            if m:
                out["name"], out["email"] = m.group(1).strip(), m.group(2).strip()
            else:
                out["name"] = who.strip()
            if org:
                out["org"] = org.strip()
        elif ln.startswith("**Where:**"):
            rest = ln.removeprefix("**Where:**").strip()
            # The page title is last and quoted; it can hold " · " itself.
            m = re.search(r'(?:^| · )"(.*)"$', rest)
            if m:
                out["page_title"] = m.group(1)
                rest = rest[: m.start()]
            for part in rest.split(" · "):
                part = part.strip()
                if part.startswith("[") and "route" not in out:
                    spans = _code_spans(part)
                    if spans:
                        out["route"] = spans[0]
                elif part.startswith("surface "):
                    spans = _code_spans(part)
                    if spans:
                        out["surface"] = spans[0]
        elif ln.startswith("| Records |"):
            out["records"].extend(_code_spans(ln))
        else:
            m = re.match(r"^- \*\*([a-z]+)\*\*: (.*)$", ln)
            if m:
                out["records"].extend(f"{m.group(1)}:{v}" for v in _code_spans(m.group(2)))
    return out


def _records(values: list[Any]) -> tuple[list[str], list[str]]:
    bills: list[str] = []
    lists: list[str] = []
    for v in values:
        if not isinstance(v, str) or not _RECORD.match(v):
            continue
        kind, _, key = v.partition(":")
        if kind == "bill" and key not in bills:
            bills.append(key)
        elif kind == "list" and key not in lists:
            lists.append(key)
    return bills, lists


def _images(body: str) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    seen: set[str] = set()
    for alt, url in _IMAGE.findall(body):
        u = safe_url(url)
        if not u or "stategov-feedback-assets" not in u or u in seen:
            continue
        seen.add(u)
        path = urlsplit(u).path.lower()
        # The file name decides first: the screenshot's alt text also mentions
        # "the selected element outlined".
        alt = alt.lower()
        if "/screen." in path:
            label = "Screenshot"
        elif "/element." in path or alt.startswith("the selected element"):
            label = "Selected element"
        elif "screen" in alt:
            label = "Screenshot"
        else:
            label = "Image"
        out.append((label, u))
    return out


def parse_issue(issue: dict[str, Any]) -> Item:
    """One feedback issue as an Item: the JSON context when present, else the markdown header."""
    body = issue.get("body") or ""
    if not isinstance(body, str):
        body = ""
    md = _markdown_fields(body)
    data = _json_context(body) or {}
    who = data.get("from") if isinstance(data.get("from"), dict) else {}
    org = who.get("org") if isinstance(who.get("org"), dict) else {}
    ctx = data.get("context") if isinstance(data.get("context"), dict) else {}
    el = data.get("element") if isinstance(data.get("element"), dict) else {}

    raw_kind = data.get("kind")
    if isinstance(raw_kind, str) and raw_kind in KIND_WORDS:
        kind = KIND_WORDS[raw_kind]
    else:
        kind = KNOWN_WORDS.get(str(md.get("kind_word", "")).lower(), "Other")

    def pick(*vals: Any) -> str:
        for v in vals:
            if isinstance(v, str) and v.strip():
                return v
        return ""

    el_records = el.get("records") if isinstance(el.get("records"), list) else []
    ctx_records = ctx.get("records") if isinstance(ctx.get("records"), list) else []
    if el_records or ctx_records:
        bills, lists = _records(list(el_records) + list(ctx_records))
    else:
        bills, lists = _records(md["records"])

    number = issue.get("number") if isinstance(issue.get("number"), int) else None
    route = pick(ctx.get("route"), md.get("route"))
    return Item(
        number=number,
        html_url=safe_url(issue.get("html_url")),
        title=clean(issue.get("title") or "", 200),
        created_at=_parse_ts(issue.get("created_at")),
        kind=kind,
        message=clean(pick(data.get("message"), md.get("message"))).strip(),
        name=clean(pick(who.get("name"), md.get("name")), 120),
        email=clean(pick(who.get("email"), md.get("email")), 200),
        org=clean(pick(org.get("name"), md.get("org")), 160),
        route=clean(route, 200) if _ROUTE.match(route or "") else "",
        surface=clean(pick(ctx.get("surface"), md.get("surface")), 80),
        page_title=clean(pick(ctx.get("title"), md.get("page_title")), 160),
        bills=bills,
        lists=lists,
        images=_images(body),
    )


# ---------------------------------------------------------------- rendering


@dataclass
class Rendered:
    subject: str
    text: str
    html: str


def _e(v: Any) -> str:
    return escape("" if v is None else str(v), quote=True)


def _a(href: str | None, label: str, style: str) -> str:
    u = safe_url(href)
    if not u:
        return _e(label)
    return f'<a href="{_e(u)}" style="{style}">{_e(label)}</a>'


def _capped(values: list[str], cap: int) -> tuple[list[str], int]:
    return values[:cap], max(0, len(values) - cap)


S = {
    "body": f"margin:0;padding:24px 0;background:{PAPER};font-family:{FONT};color:{INK}",
    "wrap": f"max-width:640px;margin:0 auto;padding:24px;background:{CARD};border:1px solid {RULE}",
    "brand": f"font-size:13px;font-weight:600;letter-spacing:.02em;color:{INK3};margin:0 0 16px",
    "h1": f"font-size:22px;line-height:1.25;font-weight:600;margin:0 0 6px;color:{INK}",
    "lede": f"font-size:14px;line-height:1.5;color:{INK3};margin:0 0 8px",
    "row": f"padding:18px 0;border-top:1px solid {RULE}",
    "head": f"font-size:13px;color:{INK3};margin:0 0 6px",
    "num": f"font-weight:600;color:{INK}",
    "badge": (
        f"display:inline-block;font-size:12px;font-weight:600;color:{INK};"
        f"border:1px solid {RULE};border-radius:4px;padding:1px 6px"
    ),
    "title": f"font-size:16px;line-height:1.4;font-weight:600;color:{INK};margin:0 0 8px",
    "msg": f"font-size:15px;line-height:1.55;color:{INK};margin:0 0 10px;white-space:pre-wrap",
    "meta": f"font-size:13px;line-height:1.5;color:{INK2};margin:0 0 4px",
    "a": f"color:{INK};text-decoration:underline",
    "foot": f"font-size:12px;color:{INK3};margin:20px 0 0;padding-top:12px;border-top:1px solid {RULE}",
}


def render(
    items: list[Item],
    window_start: datetime,
    window_end: datetime,
    tz_name: str = "America/Chicago",
    app_url: str = "https://app.stategov.io/",
    repo: str = "tswic-highdesert/stategov-one",
) -> Rendered:
    """The digest as subject, plain text and HTML. Every user field is escaped."""
    tz = ZoneInfo(tz_name)
    n = len(items)
    count = f"{n} item" if n == 1 else f"{n} items"
    end_label = fmt_local(window_end, tz)
    subject = f"StateGov feedback digest: {count} ({end_label})"
    span = f"{fmt_local(window_start, tz)} to {end_label}"
    issues_url = safe_url(
        f"https://github.com/{repo}/issues?q=label%3Afrom-app"
        if re.match(r"^[\w.-]+/[\w.-]+$", repo)
        else ""
    )

    t: list[str] = [f"StateGov feedback digest: {count}", f"Filed {span}", ""]
    h: list[str] = [
        '<!doctype html><html><head><meta charset="utf-8">'
        '<meta name="viewport" content="width=device-width,initial-scale=1">'
        f"<title>{_e(subject)}</title></head>",
        f'<body style="{S["body"]}"><div style="{S["wrap"]}">',
        f'<p style="{S["brand"]}">StateGov</p>',
        f'<h1 style="{S["h1"]}">Feedback digest: {_e(count)}</h1>',
        f'<p style="{S["lede"]}">Filed {_e(span)}</p>',
    ]
    if not items:
        t.append("No feedback filed in this window.")
        h.append(f'<p style="{S["msg"]}">No feedback filed in this window.</p>')

    for it in items:
        num = f"#{it.number}" if it.number is not None else "#?"
        when = fmt_local(it.created_at, tz) if it.created_at else ""
        who = it.name or "Unknown sender"
        who_t = who + (f" <{it.email}>" if it.email else "") + (f", {it.org}" if it.org else "")
        link = app_link(it.route, app_url) if it.route else None
        bills, more_bills = _capped(it.bills, MAX_BILLS)
        lists, more_lists = _capped(it.lists, MAX_LISTS)

        # plain text
        t.append("-" * 60)
        t.append(" · ".join(x for x in (num, it.kind, when) if x))
        if it.title:
            t.append(it.title)
        t.append("")
        t.append(it.message or "(no message)")
        t.append("")
        t.append(f"From: {who_t}")
        where = " · ".join(
            x
            for x in (
                it.route,
                it.surface and f"surface {it.surface}",
                it.page_title and f'"{it.page_title}"',
            )
            if x
        )
        if where:
            t.append(f"Where: {where}")
        if link:
            t.append(f"Open in app: {link}")
        if bills:
            t.append(
                "Bills: " + ", ".join(bills) + (f" and {more_bills} more" if more_bills else "")
            )
        if lists:
            t.append(
                "Lists: " + ", ".join(lists) + (f" and {more_lists} more" if more_lists else "")
            )
        for label, url in it.images:
            t.append(f"{label}: {url}")
        if it.html_url:
            t.append(f"GitHub issue: {it.html_url}")
        t.append("")

        # HTML
        h.append(f'<div style="{S["row"]}">')
        head = [
            f'<span style="{S["num"]}">{_e(num)}</span>',
            f'<span style="{S["badge"]}">{_e(it.kind)}</span>',
        ]
        if when:
            head.append(_e(when))
        h.append(f'<p style="{S["head"]}">{" &middot; ".join(head)}</p>')
        if it.title:
            h.append(f'<p style="{S["title"]}">{_a(it.html_url, it.title, S["a"])}</p>')
        h.append(f'<p style="{S["msg"]}">{_e(it.message or "(no message)")}</p>')
        who_h = f"<strong>{_e(who)}</strong>"
        if it.email:
            who_h += f" &lt;{_e(it.email)}&gt;"
        if it.org:
            who_h += f", {_e(it.org)}"
        h.append(f'<p style="{S["meta"]}">From {who_h}</p>')
        where_h = []
        if it.route:
            where_h.append(_a(link, it.route, S["a"]))
        if it.surface:
            where_h.append(f"surface {_e(it.surface)}")
        if it.page_title:
            where_h.append(f"&quot;{_e(it.page_title)}&quot;")
        if where_h:
            h.append(f'<p style="{S["meta"]}">Where: {" &middot; ".join(where_h)}</p>')
        if bills:
            links = [
                _a(app_link(f"#/bill/{b}", app_url) if _BILL_KEY.match(b) else None, b, S["a"])
                for b in bills
            ]
            tail = f" and {more_bills} more" if more_bills else ""
            h.append(f'<p style="{S["meta"]}">Bills: {", ".join(links)}{_e(tail)}</p>')
        if lists:
            tail = f" and {more_lists} more" if more_lists else ""
            h.append(f'<p style="{S["meta"]}">Lists: {_e(", ".join(lists) + tail)}</p>')
        foot_links = [_a(url, label, S["a"]) for label, url in it.images]
        if it.html_url:
            foot_links.append(_a(it.html_url, f"GitHub issue {num}", S["a"]))
        if foot_links:
            h.append(f'<p style="{S["meta"]}">{" &middot; ".join(foot_links)}</p>')
        h.append("</div>")

    if issues_url:
        t.append(f"All feedback: {issues_url}")
        h.append(f'<p style="{S["foot"]}">{_a(issues_url, "All feedback on GitHub", S["a"])}</p>')
    h.append("</div></body></html>")
    return Rendered(subject=subject, text="\n".join(t).rstrip() + "\n", html="".join(h))


# ---------------------------------------------------------------- sending


def recipients(raw: str) -> list[str]:
    return [x.strip() for x in (raw or "").split(",") if "@" in x.strip()]


def sanitize_error(err: Any) -> str:
    s = _SECRETISH.sub("[redacted]", str(err or "error"))
    return clean(s.replace("\n", " "), MAX_ERROR)


Post = Callable[[dict[str, Any], str, Settings], Awaitable[tuple[bool, str | None, str | None]]]
Fetch = Callable[[str, str, datetime], Awaitable[list[dict[str, Any]]]]


async def resend_post(
    payload: dict[str, Any], idem: str, settings: Settings
) -> tuple[bool, str | None, str | None]:
    """POST one email to Resend. (ok, provider id, error). Tests replace it."""
    try:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {settings.resend_api_key}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": idem,
                },
                json=payload,
            )
        if r.status_code >= 300:
            return False, None, f"resend {r.status_code}: {r.text[:200]}"
        try:
            return True, (r.json() or {}).get("id"), None
        except ValueError:
            return True, None, None
    except Exception as exc:  # network, timeout
        return False, None, type(exc).__name__


_CLAIM = text(
    """
    INSERT INTO feedback_digest_runs (slot_key, window_start, window_end, status, recipient)
    VALUES (:k, :ws, :we, 'pending', :to)
    ON CONFLICT (slot_key) DO UPDATE
       SET status = 'pending', error = NULL, recipient = EXCLUDED.recipient,
           window_start = EXCLUDED.window_start, window_end = EXCLUDED.window_end
     WHERE feedback_digest_runs.status = 'failed'
        OR (feedback_digest_runs.status = 'pending'
            AND feedback_digest_runs.created_at < now() - make_interval(secs => :stale))
    RETURNING slot_key
    """
)

_FINISH = text(
    """
    UPDATE feedback_digest_runs
       SET status = :status, item_count = :n, resend_id = :rid, error = :err,
           sent_at = CASE WHEN :status = 'sent' THEN now() ELSE sent_at END
     WHERE slot_key = :k
    """
)

# Slots this process already finished, so a busy loop does not ask the database every tick.
_finished: set[str] = set()


async def _finish(
    conn: AsyncConnection,
    key: str,
    status: str,
    n: int = 0,
    rid: str | None = None,
    err: str | None = None,
) -> None:
    await conn.execute(_FINISH, {"k": key, "status": status, "n": n, "rid": rid, "err": err})
    await conn.commit()


async def run_slot(
    conn: AsyncConnection,
    settings: Settings,
    now_utc: datetime | None = None,
    *,
    fetch: Fetch | None = None,
    post: Post | None = None,
) -> dict[str, Any]:
    """Claim, build and send the digest for the slot due at `now_utc`. {} when nothing is due."""
    if not settings.feedback_digest_enabled:
        return {}
    to = recipients(settings.feedback_digest_to)
    if not to:
        logger.warning("feedback digest: FEEDBACK_DIGEST_TO is empty; nothing sent")
        return {}
    if settings.org_mail_kill:
        logger.info("feedback digest: ORG_MAIL_KILL is on; nothing sent")
        return {}
    slot = current_slot(now_utc or datetime.now(UTC), settings.feedback_digest_tz)
    if slot is None or slot.key in _finished:
        return {}

    fetch = fetch or fetch_issues
    post = post or resend_post

    got = (await conn.execute(text("SELECT pg_try_advisory_lock(:k)"), {"k": LOCK_ID})).scalar()
    await conn.commit()
    if not got:
        logger.info("feedback digest: another pass holds the lock; skipping")
        return {}
    try:
        claimed = (
            await conn.execute(
                _CLAIM,
                {
                    "k": slot.key,
                    "ws": slot.window_start,
                    "we": slot.window_end,
                    "to": ", ".join(to),
                    "stale": STALE_PENDING.total_seconds(),
                },
            )
        ).scalar()
        await conn.commit()
        if not claimed:
            _finished.add(slot.key)
            return {"slot": slot.key, "status": "already_done"}

        n = 0
        try:
            raw = await fetch(
                settings.feedback_digest_repo, settings.github_feedback_token, slot.window_start
            )
            items = [parse_issue(i) for i in in_window(raw, slot.window_start, slot.window_end)]
            n = len(items)
            if n == 0 and not settings.feedback_digest_send_empty:
                await _finish(conn, slot.key, "skipped_empty", 0)
                _finished.add(slot.key)
                logger.info("feedback digest %s: no feedback; skipped", slot.key)
                return {"slot": slot.key, "status": "skipped_empty", "items": 0}
            r = render(
                items,
                slot.window_start,
                slot.window_end,
                settings.feedback_digest_tz,
                settings.org_mail_app_url or "https://app.stategov.io/",
                settings.feedback_digest_repo,
            )
            payload = {
                "from": f"{settings.resend_from_name or 'StateGov'} <{settings.resend_from_email}>",
                "to": to,
                "subject": r.subject,
                "html": r.html,
                "text": r.text,
            }
            ok, rid, err = await post(payload, f"feedback-digest:{slot.key}", settings)
        except Exception as exc:
            ok, rid, err = False, None, f"{type(exc).__name__}: {exc}"
        if ok:
            await _finish(conn, slot.key, "sent", n, rid=rid)
            _finished.add(slot.key)
            logger.info("feedback digest %s: sent %d item(s)", slot.key, n)
            return {"slot": slot.key, "status": "sent", "items": n}
        safe = sanitize_error(err)
        await _finish(conn, slot.key, "failed", n, err=safe)
        logger.warning("feedback digest %s: failed: %s", slot.key, safe)
        return {"slot": slot.key, "status": "failed", "items": n}
    finally:
        await conn.rollback()
        await conn.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": LOCK_ID})
        await conn.commit()


async def run_pass(settings: Settings | None = None) -> dict[str, Any]:
    """One digest pass on its own connection (the org mail worker calls this)."""
    from ..db import engine

    settings = settings or get_settings()
    if not settings.feedback_digest_enabled:
        return {}
    async with engine().connect() as conn:
        return await run_slot(conn, settings)


# ---------------------------------------------------------------- CLI


async def dry_run(hours: float, settings: Settings | None = None) -> tuple[Rendered, int]:
    """Fetch and render the last `hours`; no database, no email."""
    settings = settings or get_settings()
    end = datetime.now(UTC)
    start = end - timedelta(hours=hours)
    raw = await fetch_issues(settings.feedback_digest_repo, settings.github_feedback_token, start)
    items = [parse_issue(i) for i in in_window(raw, start, end)]
    rendered = render(
        items,
        start,
        end,
        settings.feedback_digest_tz,
        settings.org_mail_app_url or "https://app.stategov.io/",
        settings.feedback_digest_repo,
    )
    return rendered, len(items)


def main() -> None:
    ap = argparse.ArgumentParser(description="StateGov feedback digest")
    ap.add_argument("--dry-run", action="store_true", help="print the digest; no DB, no email")
    ap.add_argument("--hours", type=float, default=24.0, help="dry-run window in hours")
    ap.add_argument("--once", action="store_true", help="run one real pass (claims and sends)")
    a = ap.parse_args()
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    if a.dry_run:
        r, n = asyncio.run(dry_run(a.hours))
        print(f"Items: {n}")
        print(f"Subject: {r.subject}")
        print()
        print(r.text)
        return
    if a.once:
        print(asyncio.run(run_pass()))
        return
    ap.print_help()


if __name__ == "__main__":
    main()
