"""Feedback digest (workers/feedback_digest.py): slots, fetch, parse, render, send.

Every test uses synthetic people and organizations at example.org. Nothing
reaches GitHub or Resend: fetch goes through httpx.MockTransport or a stub,
and the send is a fake that records its payload. The claim tests use the test
database and slot keys in 2031 so they never meet a real row.
"""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime, timedelta
from itertools import pairwise
from typing import Any
from zoneinfo import ZoneInfo

import httpx
import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from legtrack_platform.config import get_settings
from legtrack_platform.workers import feedback_digest as fd
from legtrack_platform.workers import org_mail
from tests.conftest import TEST_DB_URL

CT = ZoneInfo("America/Chicago")
DASHES = re.compile("[\u2012\u2013\u2014\u2015\u2212]")
ASSET = "https://github.com/example-org/stategov-feedback-assets/blob/abc123/feedback/2031-01/{}?raw=true"


def utc(*a: int) -> datetime:
    return datetime(*a, tzinfo=UTC)


# ---------------------------------------------------------------- fixtures


def make_body(
    *,
    message: str = "The filter resets when I go back.",
    kind: str = "bug",
    name: str = "Reader A",
    email: str = "reader.a@example.org",
    org: str = "Org A",
    route: str = "#/bills",
    surface: str = "bills",
    title: str = "Bills · StateGov",
    records: list[str] | None = None,
    element_records: list[str] | None = None,
    with_json: bool = True,
    truncate_json: bool = False,
) -> str:
    """An issue body in the shape stategov-one's feedback.mjs writes."""
    records = (
        ["bill:2031R:HB1001", "list:my-list-a", "bill:2031R:SB2"] if records is None else records
    )
    element_records = ["bill:2031R:HB1001"] if element_records is None else element_records
    word = {"bug": "Problem", "idea": "Idea"}.get(kind, "Other")
    quoted = "\n".join("> " + ln for ln in message.split("\n"))
    by_kind: dict[str, list[str]] = {}
    for r in records:
        k, _, v = r.partition(":")
        by_kind.setdefault(k, []).append(v)
    b = f"{quoted}\n\n"
    b += f"**Kind:** {word}\n"
    b += f"**From:** {name} (`{email}`) · {org}\n"
    b += f'**Where:** [`{route}`](https://app.stategov.io/{route}) · surface `{surface}` · "{title}"\n\n'
    b += f"### Screenshot\n\n![The screen when the note was written, with the selected element outlined]({ASSET.format('screen.jpg')})\n\n"
    b += f"### Selected element\n\n![The selected element]({ASSET.format('element.png')})\n\n"
    b += "| | |\n|---|---|\n"
    b += "| Records | " + ", ".join(f"`{r}`" for r in element_records) + " |\n\n"
    if by_kind:
        b += "### Records in view\n\n"
        b += "\n".join(
            f"- **{k}**: " + ", ".join(f"`{v}`" for v in vs) for k, vs in by_kind.items()
        )
        b += "\n\n"
    if with_json:
        raw = {
            "message": message,
            "kind": kind,
            "from": {
                "id": "user_a",
                "name": name,
                "email": email,
                "org": {"id": "org_a", "name": org},
            },
            "context": {"route": route, "surface": surface, "title": title, "records": records},
            "element": {"tag": "a", "records": element_records},
        }
        dumped = json.dumps(raw, indent=1)
        if truncate_json:
            b += f"<details><summary>Context as JSON</summary>\n\n```json\n{dumped[:80]}\n\n(cut to fit)\n"
            return b
        b += f"<details><summary>Context as JSON</summary>\n\n```json\n{dumped}\n```\n\n</details>\n\n"
    b += "<sub>Filed by StateGov's Feedback button.</sub>\n"
    return b


def make_issue(number: int, created: datetime, updated: datetime | None = None, **kw: Any) -> dict:
    return {
        "number": number,
        "html_url": f"https://github.com/example-org/app/issues/{number}",
        "title": kw.pop("issue_title", f"[bills] note {number}"),
        "created_at": created.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "updated_at": (updated or created).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "labels": [{"name": "from-app"}],
        "body": make_body(**kw),
    }


# ---------------------------------------------------------------- slots and DST


def test_morning_slot_cst_boundary():
    s = fd.current_slot(utc(2031, 1, 8, 14, 0))  # 08:00 CST
    assert s is not None
    assert s.key == "2031-01-08:08:00"
    assert s.window_start == utc(2031, 1, 7, 22, 30)  # yesterday 16:30 CST
    assert s.window_end == utc(2031, 1, 8, 14, 0)


def test_before_morning_slot_nothing_due():
    # 07:59:59 CST: the last slot was yesterday 16:30, more than six hours ago.
    assert fd.current_slot(utc(2031, 1, 8, 13, 59, 59)) is None


def test_afternoon_slot_cst_boundary():
    # 16:29:59 CST is past the six-hour catch-up for 08:00 and before 16:30.
    assert fd.current_slot(utc(2031, 1, 8, 22, 29, 59)) is None
    s = fd.current_slot(utc(2031, 1, 8, 22, 30))  # 16:30 CST
    assert s.key == "2031-01-08:16:30"
    assert s.window_start == utc(2031, 1, 8, 14, 0)
    assert s.window_end == utc(2031, 1, 8, 22, 30)


def test_slot_key_uses_local_date_after_utc_midnight():
    # 01:00Z on Jan 9 is 19:00 CST on Jan 8.
    assert fd.current_slot(utc(2031, 1, 9, 1, 0)).key == "2031-01-08:16:30"


def test_catch_up_window_is_six_hours():
    assert fd.current_slot(utc(2031, 1, 9, 4, 30)).key == "2031-01-08:16:30"
    assert fd.current_slot(utc(2031, 1, 9, 4, 30, 1)) is None
    assert fd.current_slot(utc(2031, 1, 8, 20, 0)).key == "2031-01-08:08:00"
    assert fd.current_slot(utc(2031, 1, 8, 20, 0, 1)) is None  # 16:30 not yet


def test_cdt_slots():
    s = fd.current_slot(utc(2031, 7, 1, 13, 0))  # 08:00 CDT
    assert s.key == "2031-07-01:08:00"
    assert s.window_start == utc(2031, 6, 30, 21, 30)
    s = fd.current_slot(utc(2031, 7, 1, 21, 30))  # 16:30 CDT
    assert s.key == "2031-07-01:16:30"
    assert s.window_start == utc(2031, 7, 1, 13, 0)


def test_spring_forward_window():
    # US DST starts Sunday 2031-03-09 at 02:00 local.
    s = fd.current_slot(utc(2031, 3, 9, 13, 0))  # 08:00 CDT
    assert s.key == "2031-03-09:08:00"
    assert s.window_start == utc(2031, 3, 8, 22, 30)  # Saturday 16:30 CST
    assert s.window_end - s.window_start == timedelta(hours=14, minutes=30)
    assert fd.current_slot(utc(2031, 3, 9, 12, 59)) is None  # 07:59 CDT


def test_fall_back_window():
    # US DST ends Sunday 2031-11-02 at 02:00 local.
    s = fd.current_slot(utc(2031, 11, 2, 14, 0))  # 08:00 CST
    assert s.key == "2031-11-02:08:00"
    assert s.window_start == utc(2031, 11, 1, 21, 30)  # Saturday 16:30 CDT
    assert s.window_end - s.window_start == timedelta(hours=16, minutes=30)
    assert fd.current_slot(utc(2031, 11, 2, 13, 0)) is None  # 07:00 CST


def test_consecutive_windows_tile_without_gaps():
    tz = ZoneInfo("America/Chicago")
    day = datetime(2031, 3, 7).date()
    slots = []
    for i in range(10):
        d = day + timedelta(days=i)
        slots += [fd.slot_for(d, fd.SLOTS[0], tz), fd.slot_for(d, fd.SLOTS[1], tz)]
    for a, b in pairwise(slots):
        assert a.window_end == b.window_start


def test_fmt_local():
    assert fd.fmt_local(utc(2031, 1, 8, 17, 23), CT) == "Jan 8, 11:23 AM CST"
    assert fd.fmt_local(utc(2031, 7, 1, 17, 5), CT) == "Jul 1, 12:05 PM CDT"
    assert fd.fmt_local(utc(2031, 1, 8, 6, 0), CT) == "Jan 8, 12:00 AM CST"


# ---------------------------------------------------------------- created_at filter


def test_in_window_filters_on_created_at():
    start, end = utc(2031, 1, 8, 14, 0), utc(2031, 1, 8, 22, 30)
    issues = [
        make_issue(1, utc(2030, 12, 1), updated=utc(2031, 1, 8, 15)),  # old, edited in window
        make_issue(2, start),  # exactly at start: belongs to the previous slot
        make_issue(4, utc(2031, 1, 8, 20)),
        make_issue(3, utc(2031, 1, 8, 15)),
        make_issue(5, end),  # exactly at end: included
        make_issue(6, end + timedelta(seconds=1)),
        {**make_issue(7, utc(2031, 1, 8, 16)), "pull_request": {"url": "x"}},
        make_issue(3, utc(2031, 1, 8, 15)),  # duplicate across pages
    ]
    got = fd.in_window(issues, start, end)
    assert [i["number"] for i in got] == [3, 4, 5]


# ---------------------------------------------------------------- GitHub fetch


async def test_fetch_issues_paginates_and_sends_filters():
    seen: list[httpx.Request] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        page = int(req.url.params["page"])
        if page == 1:
            items = [make_issue(i, utc(2031, 1, 8, 15)) for i in range(100)]
            return httpx.Response(
                200, json=items, headers={"link": '<https://x?page=2>; rel="next"'}
            )
        return httpx.Response(200, json=[make_issue(500, utc(2031, 1, 8, 16))])

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await fd.fetch_issues(
            "example-org/app", "tok-test", utc(2031, 1, 8, 14), client=client
        )
    assert len(out) == 101
    assert len(seen) == 2
    p = seen[0].url.params
    assert p["labels"] == "from-app"
    assert p["state"] == "all"
    assert p["sort"] == "created"
    assert p["direction"] == "asc"
    assert p["since"] == "2031-01-08T14:00:00Z"
    assert p["per_page"] == "100"
    assert seen[0].url.path == "/repos/example-org/app/issues"
    assert seen[0].headers["authorization"] == "Bearer tok-test"


async def test_fetch_issues_stops_at_max_pages():
    calls = 0

    def handler(req: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        items = [make_issue(i, utc(2031, 1, 8, 15)) for i in range(100)]
        return httpx.Response(200, json=items, headers={"link": '<https://x>; rel="next"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        out = await fd.fetch_issues("example-org/app", "tok-test", utc(2031, 1, 8), client=client)
    assert calls == fd.MAX_PAGES
    assert len(out) == 100 * fd.MAX_PAGES


async def test_fetch_issues_errors_without_leaking_token():
    with pytest.raises(fd.FetchError, match="GITHUB_FEEDBACK_TOKEN"):
        await fd.fetch_issues("example-org/app", "", utc(2031, 1, 8))

    def handler(req: httpx.Request) -> httpx.Response:
        return httpx.Response(401, json={"message": "Bad credentials"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        with pytest.raises(fd.FetchError) as ei:
            await fd.fetch_issues(
                "example-org/app", "tok-secret-value", utc(2031, 1, 8), client=client
            )
    assert "tok-secret-value" not in str(ei.value)
    assert "401" in str(ei.value)


# ---------------------------------------------------------------- parsing


def test_parse_json_context():
    it = fd.parse_issue(make_issue(42, utc(2031, 1, 8, 17, 23), message="Line one\nLine two"))
    assert it.number == 42
    assert it.html_url == "https://github.com/example-org/app/issues/42"
    assert it.kind == "Problem"
    assert it.message == "Line one\nLine two"
    assert (it.name, it.email, it.org) == ("Reader A", "reader.a@example.org", "Org A")
    assert (it.route, it.surface, it.page_title) == ("#/bills", "bills", "Bills · StateGov")
    assert it.bills == ["2031R:HB1001", "2031R:SB2"]  # element first, deduped
    assert it.lists == ["my-list-a"]
    assert [lbl for lbl, _ in it.images] == ["Screenshot", "Selected element"]
    assert all(u.startswith("https://github.com/") for _, u in it.images)


@pytest.mark.parametrize(
    ("kind", "word"), [("bug", "Problem"), ("idea", "Idea"), ("general", "Other")]
)
def test_parse_kind_words(kind, word):
    assert fd.parse_issue(make_issue(1, utc(2031, 1, 8), kind=kind)).kind == word


@pytest.mark.parametrize("variant", ["missing", "truncated"])
def test_parse_markdown_fallback(variant):
    kw = {"with_json": False} if variant == "missing" else {"truncate_json": True}
    it = fd.parse_issue(
        make_issue(7, utc(2031, 1, 8), kind="idea", message="Add a session filter.", **kw)
    )
    assert it.kind == "Idea"
    assert it.message == "Add a session filter."
    assert (it.name, it.email, it.org) == ("Reader A", "reader.a@example.org", "Org A")
    assert (it.route, it.surface, it.page_title) == ("#/bills", "bills", "Bills · StateGov")
    assert "2031R:HB1001" in it.bills
    assert "2031R:SB2" in it.bills
    assert it.lists == ["my-list-a"]
    assert len(it.images) == 2


def test_parse_empty_body_is_safe():
    it = fd.parse_issue(
        {"number": 9, "title": "x", "created_at": "2031-01-08T15:00:00Z", "body": None}
    )
    assert it.kind == "Other"
    assert it.message == ""
    assert it.images == []


def test_parse_rejects_non_https_and_foreign_images():
    issue = make_issue(3, utc(2031, 1, 8))
    issue["body"] += "\n![x](http://github.com/example-org/stategov-feedback-assets/a.png)\n"
    issue["body"] += "![y](https://evil.example.org/tracker.png)\n"
    issue["html_url"] = "javascript:alert(1)"
    it = fd.parse_issue(issue)
    assert it.html_url is None
    assert len(it.images) == 2
    assert all(u.startswith("https://github.com/") for _, u in it.images)


# ---------------------------------------------------------------- rendering


def _items(n: int, **kw: Any) -> list[fd.Item]:
    return [fd.parse_issue(make_issue(100 + i, utc(2031, 1, 8, 15 + i), **kw)) for i in range(n)]


def test_render_subject_singular_and_plural():
    start, end = utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30)
    assert (
        fd.render(_items(1), start, end).subject
        == "StateGov feedback digest: 1 item (Jan 8, 4:30 PM CST)"
    )
    assert (
        fd.render(_items(2), start, end).subject
        == "StateGov feedback digest: 2 items (Jan 8, 4:30 PM CST)"
    )
    assert (
        fd.render([], start, end).subject
        == "StateGov feedback digest: 0 items (Jan 8, 4:30 PM CST)"
    )


def test_render_contents():
    r = fd.render(_items(1), utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30))
    for part in (r.text, r.html):
        assert "#100" in part
        assert "Problem" in part
        assert "Jan 8, 9:00 AM CST" in part
        assert "Reader A" in part
        assert "reader.a@example.org" in part
        assert "Org A" in part
        assert "The filter resets when I go back." in part
        assert "https://app.stategov.io/?go=/bills" in part
        assert "2031R:HB1001" in part
        assert ASSET.format("screen.jpg") in part.replace("&amp;", "&")
        assert "https://github.com/example-org/app/issues/100" in part
    assert 'href="https://app.stategov.io/?go=/bill/2031R:HB1001"' in r.html
    for c in ("#FAFAFA", "#FFFFFF", "#09090B", "#E4E4E7"):
        assert c in r.html


def test_render_caps_records():
    bills = [f"bill:2031R:HB{1000 + i}" for i in range(30)]
    items = _items(1, records=bills, element_records=[])
    r = fd.render(items, utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30))
    assert f"and {30 - fd.MAX_BILLS} more" in r.text
    assert "2031R:HB1029" not in r.text


def test_render_escapes_user_fields():
    evil = '<script>alert(1)</script>"><img src=x onerror=alert(2)>'
    items = _items(
        1,
        message=evil,
        name='Reader "A" <b>',
        org="Org <A> & Co",
        title="</title><script>x</script>",
        issue_title="<img src=x onerror=alert(3)>",
    )
    r = fd.render(items, utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30))
    assert "<script>" not in r.html
    assert "<img" not in r.html
    assert "onerror=alert(2)>" not in r.html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in r.html
    assert "Org &lt;A&gt; &amp; Co" in r.html


def test_render_rejects_javascript_urls():
    issue = make_issue(5, utc(2031, 1, 8, 15), route="javascript:alert(1)")
    issue["html_url"] = "javascript:alert(document.cookie)"
    items = [fd.parse_issue(issue)]
    r = fd.render(items, utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30))
    assert "javascript:" not in r.html.lower()
    assert "javascript:" not in r.text.lower()
    hrefs = re.findall(r'href="([^"]*)"', r.html)
    assert hrefs
    assert all(h.startswith("https://") for h in hrefs)


@pytest.mark.parametrize(
    "bad",
    [
        "javascript:alert(1)",
        "http://example.org",
        "data:text/html,x",
        "https://",
        "https://a b",
        'https://example.org/"onmouseover=x',
        "https://user@example.org/",
        " ",
        None,
        7,
    ],
)
def test_safe_url_rejects(bad):
    assert fd.safe_url(bad) is None


def test_safe_url_accepts_https():
    assert fd.safe_url("https://example.org/a?b=1") == "https://example.org/a?b=1"


def test_render_has_no_em_or_en_dashes():
    items = _items(
        2,
        message="Dates 1\u20132 \u2014 broken \u2015 x",
        name="Reader\u2014A",
        title="Bills \u2013 StateGov",
    )
    r = fd.render(items, utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30))
    for part in (r.subject, r.text, r.html):
        assert not DASHES.search(part)
    empty = fd.render([], utc(2031, 1, 8, 14), utc(2031, 1, 8, 22, 30))
    for part in (empty.subject, empty.text, empty.html):
        assert not DASHES.search(part)


def test_module_source_has_no_em_or_en_dashes():
    with open(fd.__file__, encoding="utf-8") as f:
        src = f.read()
    assert not DASHES.search(src)


def test_sanitize_error_redacts_secrets():
    out = fd.sanitize_error(
        "boom Bearer abc.def ghp_ABCdef123 re_ABCDEFGH1234 postgresql://u:p@h/db"
    )
    assert "abc.def" not in out
    assert "ghp_ABCdef123" not in out
    assert "re_ABCDEFGH1234" not in out
    assert "u:p@h" not in out
    assert len(fd.sanitize_error("x" * 2000)) <= fd.MAX_ERROR


# ---------------------------------------------------------------- claim and send


class FakePost:
    def __init__(self, results: list[tuple[bool, str | None, str | None]] | None = None) -> None:
        self.calls: list[tuple[dict, str]] = []
        self.results = results or []

    async def __call__(self, payload, idem, settings):
        self.calls.append((payload, idem))
        if self.results:
            return self.results.pop(0)
        return True, f"re_test_{len(self.calls)}", None


def stub_fetch(issues: list[dict]):
    calls: list[tuple] = []

    async def fetch(repo, token, since):
        calls.append((repo, token, since))
        return issues

    fetch.calls = calls  # type: ignore[attr-defined]
    return fetch


def settings(**kw):
    base = {
        "feedback_digest_enabled": True,
        "feedback_digest_to": "ops-a@example.org, ops-b@example.org",
        "feedback_digest_repo": "example-org/app",
        "feedback_digest_tz": "America/Chicago",
        "feedback_digest_send_empty": False,
        "github_feedback_token": "tok-test",
        "resend_api_key": "test-key",
        "resend_from_email": "digest@example.org",
        "resend_from_name": "StateGov",
        "org_mail_kill": False,
    }
    base.update(kw)
    return get_settings().model_copy(update=base)


NOW = utc(2031, 1, 8, 22, 35)  # 16:35 CST, slot 2031-01-08:16:30
KEY = "2031-01-08:16:30"


@pytest.fixture
async def conn():
    fd._finished.clear()
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    async with engine.connect() as c:
        await c.execute(text("DELETE FROM feedback_digest_runs WHERE slot_key LIKE '2031-%'"))
        await c.commit()
        yield c
        await c.rollback()
        await c.execute(text("DELETE FROM feedback_digest_runs WHERE slot_key LIKE '2031-%'"))
        await c.commit()
    await engine.dispose()
    fd._finished.clear()


async def _row(c, key: str = KEY) -> dict | None:
    r = (
        (
            await c.execute(
                text("SELECT * FROM feedback_digest_runs WHERE slot_key = :k"), {"k": key}
            )
        )
        .mappings()
        .first()
    )
    await c.commit()
    return dict(r) if r else None


def _two_in_window() -> list[dict]:
    return [
        make_issue(11, utc(2031, 1, 8, 15)),
        make_issue(12, utc(2031, 1, 8, 21)),
        make_issue(10, utc(2030, 12, 1), updated=utc(2031, 1, 8, 16)),  # old, edited
    ]


async def test_send_records_sent(conn):
    post = FakePost()
    fetch = stub_fetch(_two_in_window())
    out = await fd.run_slot(conn, settings(), NOW, fetch=fetch, post=post)
    assert out == {"slot": KEY, "status": "sent", "items": 2}
    assert fetch.calls[0] == ("example-org/app", "tok-test", utc(2031, 1, 8, 14))
    payload, idem = post.calls[0]
    assert idem == f"feedback-digest:{KEY}"
    assert payload["to"] == ["ops-a@example.org", "ops-b@example.org"]
    assert payload["from"] == "StateGov <digest@example.org>"
    assert payload["subject"] == "StateGov feedback digest: 2 items (Jan 8, 4:30 PM CST)"
    assert "#11" in payload["text"]
    assert "#10" not in payload["text"]
    assert payload["html"].startswith("<!doctype html>")
    row = await _row(conn)
    assert row["status"] == "sent"
    assert row["item_count"] == 2
    assert row["resend_id"] == "re_test_1"
    assert row["sent_at"] is not None
    assert row["window_start"] == utc(2031, 1, 8, 14)
    assert row["window_end"] == utc(2031, 1, 8, 22, 30)
    assert row["recipient"] == "ops-a@example.org, ops-b@example.org"


async def test_duplicate_slot_is_suppressed(conn):
    post = FakePost()
    fetch = stub_fetch(_two_in_window())
    await fd.run_slot(conn, settings(), NOW, fetch=fetch, post=post)
    fd._finished.clear()  # a second process, or a restart
    out = await fd.run_slot(conn, settings(), NOW + timedelta(minutes=10), fetch=fetch, post=post)
    assert out == {"slot": KEY, "status": "already_done"}
    assert len(post.calls) == 1
    assert len(fetch.calls) == 1
    # Same process: answered from memory without touching the database.
    assert (
        await fd.run_slot(conn, settings(), NOW + timedelta(minutes=20), fetch=fetch, post=post)
        == {}
    )


async def test_empty_window_is_skipped_without_sending(conn):
    post = FakePost()
    out = await fd.run_slot(conn, settings(), NOW, fetch=stub_fetch([]), post=post)
    assert out == {"slot": KEY, "status": "skipped_empty", "items": 0}
    assert post.calls == []
    assert (await _row(conn))["status"] == "skipped_empty"
    fd._finished.clear()
    again = await fd.run_slot(conn, settings(), NOW, fetch=stub_fetch(_two_in_window()), post=post)
    assert again["status"] == "already_done"
    assert post.calls == []


async def test_empty_window_sends_when_configured(conn):
    post = FakePost()
    out = await fd.run_slot(
        conn, settings(feedback_digest_send_empty=True), NOW, fetch=stub_fetch([]), post=post
    )
    assert out["status"] == "sent"
    assert post.calls[0][0]["subject"].startswith("StateGov feedback digest: 0 items")


async def test_failed_send_is_retried(conn):
    post = FakePost(results=[(False, None, "resend 500: Bearer leaked-key oops")])
    fetch = stub_fetch(_two_in_window())
    out = await fd.run_slot(conn, settings(), NOW, fetch=fetch, post=post)
    assert out["status"] == "failed"
    row = await _row(conn)
    assert row["status"] == "failed"
    assert "leaked-key" not in row["error"]
    assert row["sent_at"] is None
    out = await fd.run_slot(conn, settings(), NOW + timedelta(minutes=10), fetch=fetch, post=post)
    assert out["status"] == "sent"
    assert len(post.calls) == 2
    assert post.calls[0][1] == post.calls[1][1]  # same idempotency key
    row = await _row(conn)
    assert row["status"] == "sent"
    assert row["error"] is None


async def test_fetch_failure_marks_failed(conn):
    async def broken(repo, token, since):
        raise fd.FetchError("github 502")

    post = FakePost()
    out = await fd.run_slot(conn, settings(), NOW, fetch=broken, post=post)
    assert out["status"] == "failed"
    assert post.calls == []
    assert "github 502" in (await _row(conn))["error"]


async def test_pending_claim_blocks_until_stale(conn):
    await conn.execute(
        text(
            "INSERT INTO feedback_digest_runs (slot_key, window_start, window_end, status, recipient)"
            " VALUES (:k, :ws, :we, 'pending', 'x@example.org')"
        ),
        {"k": KEY, "ws": utc(2031, 1, 8, 14), "we": utc(2031, 1, 8, 22, 30)},
    )
    await conn.commit()
    post = FakePost()
    out = await fd.run_slot(conn, settings(), NOW, fetch=stub_fetch(_two_in_window()), post=post)
    assert out["status"] == "already_done"
    assert post.calls == []
    fd._finished.clear()
    await conn.execute(
        text(
            "UPDATE feedback_digest_runs SET created_at = now() - interval '16 minutes' WHERE slot_key = :k"
        ),
        {"k": KEY},
    )
    await conn.commit()
    out = await fd.run_slot(conn, settings(), NOW, fetch=stub_fetch(_two_in_window()), post=post)
    assert out["status"] == "sent"
    assert len(post.calls) == 1


async def test_lock_held_elsewhere_skips(conn):
    engine = create_async_engine(TEST_DB_URL, poolclass=NullPool)
    async with engine.connect() as other:
        await other.execute(text("SELECT pg_advisory_lock(:k)"), {"k": fd.LOCK_ID})
        await other.commit()
        post = FakePost()
        assert await fd.run_slot(conn, settings(), NOW, fetch=stub_fetch([]), post=post) == {}
        await other.execute(text("SELECT pg_advisory_unlock(:k)"), {"k": fd.LOCK_ID})
        await other.commit()
    await engine.dispose()
    assert await _row(conn) is None
    assert fd.LOCK_ID != org_mail.LOCK_ID


@pytest.mark.parametrize(
    "kw",
    [
        {"feedback_digest_enabled": False},
        {"feedback_digest_to": ""},
        {"feedback_digest_to": "not-an-address"},
        {"org_mail_kill": True},
    ],
)
async def test_off_switches_do_nothing(conn, kw):
    post = FakePost()
    fetch = stub_fetch(_two_in_window())
    assert await fd.run_slot(conn, settings(**kw), NOW, fetch=fetch, post=post) == {}
    assert post.calls == []
    assert fetch.calls == []
    assert await _row(conn) is None


async def test_nothing_due_outside_catch_up(conn):
    post = FakePost()
    assert (
        await fd.run_slot(conn, settings(), utc(2031, 1, 8, 12), fetch=stub_fetch([]), post=post)
        == {}
    )
    assert await _row(conn, "2031-01-07:16:30") is None


# ---------------------------------------------------------------- org mail hook


async def test_hook_swallows_errors(monkeypatch):
    monkeypatch.setattr(org_mail, "get_settings", lambda: settings())

    async def boom(_settings):
        raise RuntimeError("digest exploded")

    monkeypatch.setattr(fd, "run_pass", boom)
    assert await org_mail.feedback_digest_pass() == {}


async def test_hook_off_by_default(monkeypatch):
    monkeypatch.setattr(org_mail, "get_settings", lambda: settings(feedback_digest_enabled=False))
    called = []

    async def run_pass(_settings):
        called.append(1)
        return {}

    monkeypatch.setattr(fd, "run_pass", run_pass)
    assert await org_mail.feedback_digest_pass() == {}
    assert called == []


async def test_once_runs_every_pass_in_isolation(monkeypatch):
    order: list[str] = []

    async def org_pass():
        order.append("org_mail")
        return {}

    async def onboarding_pass():
        order.append("onboarding")
        return {}

    async def digest_boom(_settings):
        order.append("digest")
        raise RuntimeError("digest exploded")

    monkeypatch.setattr(org_mail, "one_pass", org_pass)
    monkeypatch.setattr(org_mail, "self_serve_onboarding_pass", onboarding_pass)
    monkeypatch.setattr(org_mail, "get_settings", lambda: settings())
    monkeypatch.setattr(fd, "run_pass", digest_boom)
    monkeypatch.setattr("sys.argv", ["org_mail", "--once"])
    await org_mail.main()
    assert order == ["org_mail", "onboarding", "digest"]


async def test_once_still_runs_digest_when_org_mail_fails(monkeypatch):
    order: list[str] = []

    async def org_boom():
        order.append("org_mail")
        raise RuntimeError("org mail exploded")

    async def onboarding_pass():
        order.append("onboarding")
        return {}

    async def digest(_settings):
        order.append("digest")
        return {}

    monkeypatch.setattr(org_mail, "one_pass", org_boom)
    monkeypatch.setattr(org_mail, "self_serve_onboarding_pass", onboarding_pass)
    monkeypatch.setattr(org_mail, "get_settings", lambda: settings())
    monkeypatch.setattr(fd, "run_pass", digest)
    monkeypatch.setattr("sys.argv", ["org_mail", "--once"])
    with pytest.raises(RuntimeError, match="org mail exploded"):
        await org_mail.main()
    assert order == ["org_mail", "onboarding", "digest"]
