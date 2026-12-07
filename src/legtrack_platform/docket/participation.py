"""How to take part in a body's meetings, quoted from what the body publishes.

Each fact is {topic, text, source_url, source_title}. The text is the
published wording (whitespace squashed), never a paraphrase, so the app can
show it as a quote and link to where it came from. When a source's wording
changes and a pattern no longer matches, that fact is dropped rather than
guessed. Bodies with no published rules get no facts.

Topics: who (who may speak), sign_up, speaking_time, when (where public
comment falls in the meeting), agenda_meeting, where, watch.
"""

from __future__ import annotations

import re

from bs4 import BeautifulSoup

from .parsing import squash

COUNCIL_RULES = (
    "https://www.russellvillearkansas.org/DocumentCenter/View/12511/"
    "City-Council-Rules-of-Procedure-15th-Edition-1-13-2026"
)
COUNCIL_RULES_TITLE = "City Council Rules of Procedure, 15th Edition"
SCHOOL_COMMENT = (
    "https://core-docs.s3.us-east-1.amazonaws.com/documents/asset/uploaded_file/"
    "120/District/6068676/Binder5.pdf"
)
SCHOOL_COMMENT_TITLE = "RSD Public Comment Procedures"


def _fact(topic: str, text: str, url: str, title: str) -> dict:
    # rejoin words the PDF hyphenated across a line break ("Clerk-\nTreasurer")
    text = re.sub(r"(\w)- (\w)", r"\1-\2", squash(text))
    return {"topic": topic, "text": text, "source_url": url, "source_title": title}


def _find(pattern: str, text: str) -> str | None:
    m = re.search(pattern, text, re.S)
    return squash(m.group(0)) if m else None


def _section(text: str, start: str, end: str) -> str:
    """The flat text from one rule heading to the next, without page footers."""
    flat = squash(text)
    i = flat.find(start)
    if i < 0:
        return ""
    j = flat.find(end, i)
    body = flat[i : j if j > 0 else None]
    # the PDF repeats a footer on every page; drop it so quotes read straight
    return re.sub(r"Page \d+ of \d+ Revised: .*?Russellville, AR 72801\s*", "", body, flags=re.S)


def council_rules(text: str, url: str = COUNCIL_RULES) -> list[dict]:
    """Rules 10.9 (regular and special meetings) and 10.10 (agenda meetings)."""
    t = COUNCIL_RULES_TITLE
    out = []
    regular = _section(text, "10.9 Public Comment at Regular", "10.10 Public Comment")
    agenda = _section(text, "10.10 Public Comment at City Council Agenda", "(b) All comments")
    sign = _find(
        r"Each person desiring to speak on an Agenda item.*?City Council meeting\.", regular
    )
    if sign:
        out.append(_fact("sign_up", sign, url, t))
    when = _find(
        r"When members of the Council have finished debate.*?recognized by the Chair\.", regular
    )
    if when:
        out.append(_fact("speaking_time", when, url, t))
    ten = _find(
        r"When the business portion of the Agenda Meeting.*?recognized by the Chair\.", agenda
    )
    if ten:
        out.append(_fact("agenda_meeting", ten, url, t))
    return out


def school_comment(text: str, url: str = SCHOOL_COMMENT) -> list[dict]:
    """The district's Public Comment Procedures page (after the Act 902 text)."""
    t = SCHOOL_COMMENT_TITLE
    flat = squash(text)
    i = flat.find("The following individuals shall have a right to provide public comment")
    if i < 0:
        return []
    flat = flat[i:]
    out = []
    who = _find(r"The following individuals shall have a right.*?District employees\.", flat)
    if who:
        out.append(_fact("who", re.sub(r"\s*•\s*", " ", who), url, t))
    sign = _find(
        r"A sign-up sheet shall be provided at least.*?wishing to provide public comment\.", flat
    )
    if sign:
        out.append(_fact("sign_up", sign, url, t))
    minutes = _find(
        r"Individuals who sign up to provide public comment shall have three \(3\) minutes", flat
    )
    if minutes:
        out.append(_fact("speaking_time", minutes + ".", url, t))
    when = _find(r"a\.\s+Individuals who have not signed up.*?signed up to speak on\.", flat)
    if when:
        out.append(_fact("when", when, url, t))
    return out


def _lines(html: str) -> list[str]:
    soup = BeautifulSoup(html, "html.parser")
    return [squash(x) for x in soup.get_text("\n").splitlines() if squash(x)]


def council_page(html: str, url: str, title: str = "City Council Members") -> list[dict]:
    """Where the council meets and where to watch, from the members page."""
    lines = _lines(html)
    out = []
    for i, ln in enumerate(lines):
        m = re.fullmatch(r"Where:\s*(.+)", ln)
        if m:
            out.append(_fact("where", m.group(1), url, title))
        if ln == "Meetings may be viewed on":
            tail = []
            for nxt in lines[i + 1 : i + 8]:
                tail.append(nxt)
                if nxt.endswith("."):
                    break
            joined = re.sub(r"\s+,", ",", " ".join([ln, *tail]))
            if joined.endswith("."):
                out.append(_fact("watch", joined, url, title))
    return out


def pc_page(html: str, url: str, title: str = "Planning Commission") -> list[dict]:
    """Where the planning commission meets: the block under its Meetings heading."""
    lines = _lines(html)
    for i, ln in enumerate(lines):
        if (
            ln == "City Hall"
            and i + 2 < len(lines)
            and "Commerce" in lines[i + 1]
            and re.fullmatch(r"Russellville, AR \d{5}", lines[i + 2])
        ):
            return [_fact("where", ", ".join(lines[i : i + 3]), url, title)]
    return []
