"""Bill text as numbered lines for the public review page.

`bill_version_texts.text_content` is the PDF's extracted text. ArkLeg prints a
line number at the right edge of every body line and restarts it on each page,
so a line reads "appropriated, to the Arkansas House of Representatives, 27".
This module turns that text into rows a reviewer can point at:

    {"p": 2, "n": 5, "t": "TRANSFERS.  If the Speaker ...", "s": None}

`p` and `n` are the page and the printed line number, the same pair the
StateGov One bill reader anchors on, so a comment on "page 2, line 5" lands on
the line the sender sees. `s` names the section a "SECTION 3." line opens.

What is dropped: the drafting stamps ("*JAR101* 04/01/2026 2:34:56 PM JAR101"),
the running page headers and footers (unnumbered lines after the first numbered
one), and the strike/underline legend, which plain text cannot show. Nothing is
reworded: every kept row is the extracted line minus its trailing number.
"""

from __future__ import annotations

import re
from typing import TypedDict

_NUMBERED = re.compile(r"^(?P<t>.*?)\s+(?P<n>\d{1,3})$|^(?P<blank>\s*)(?P<n2>\d{1,3})$")
_STAMP = re.compile(r"\d{2}/\d{2}/\d{4}\s+\d{1,2}:\d{2}:\d{2}\s*[AP]M", re.I)
_LEGEND = re.compile(r"^stricken language would be deleted from and underlined language", re.I)
_SECTION = re.compile(r"^\s*SECTION\s+(\d+[A-Z]?)\.", re.I)

# A bill page never prints more lines than this; a bigger trailing number is
# content (a dollar figure, a year), not a line number.
_MAX_LINE = 60


class Line(TypedDict):
    p: int | None
    n: int | None
    t: str
    s: str | None


def _split(raw: str) -> tuple[str, int] | None:
    m = _NUMBERED.match(raw)
    if not m:
        return None
    if m.group("n2") is not None:
        return "", int(m.group("n2"))
    return m.group("t"), int(m.group("n"))


def bill_lines(text: str | None) -> list[Line]:
    """Numbered rows of a bill's extracted text, in reading order."""
    if not text:
        return []
    out: list[Line] = []
    page = 1
    prev: int | None = None
    started = False
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if _STAMP.search(line) or _LEGEND.match(line.strip()):
            continue
        parts = _split(line)
        n = None
        body = line
        if parts is not None:
            cand_body, cand_n = parts
            # Accept the trailing number as a line number only when it continues
            # the page's count or starts a new page; anything else is content.
            if 1 <= cand_n <= _MAX_LINE and (
                prev is None or cand_n == prev + 1 or (cand_n < prev and cand_n <= 2)
            ):
                if prev is not None and cand_n < prev:
                    page += 1
                n = cand_n
                body = cand_body
                prev = cand_n
                started = True
        if n is None:
            # Unnumbered: the caption above the first numbered line stays (the
            # Act number, for one). After that it is a running header or footer.
            if started or not body.strip():
                continue
            out.append({"p": None, "n": None, "t": body.strip(), "s": None})
            continue
        sec = _SECTION.match(body)
        out.append({"p": page, "n": n, "t": body.rstrip(), "s": sec.group(1).upper() if sec else None})
    # The last page's empty numbered lines are the page's unused space.
    while out and not out[-1]["t"].strip():
        out.pop()
    return out


def amendment_lines(text: str | None) -> list[Line]:
    """Rows of an amendment's extracted plain text, preserving every line intact.

    ArkLeg amendment forms do not carry printed right-margin line numbers, and
    plain extracted text cannot distinguish a trailing right-margin number from
    legal prose such as "Page 1, delete line 1" / "Page 1, delete line 2" or
    "Page 1, delete lines 23 through 30". Leave `p` and `n` unset and preserve
    the full line text verbatim (dropping only drafting stamps, the strike/
    underline legend, and blank lines).
    """
    if not text:
        return []
    out: list[Line] = []
    for raw in text.replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        line = raw.rstrip()
        if _STAMP.search(line) or _LEGEND.match(line.strip()):
            continue
        stripped = line.strip()
        if not stripped:
            continue
        sec = _SECTION.match(stripped)
        out.append(
            {
                "p": None,
                "n": None,
                "t": stripped,
                "s": sec.group(1).upper() if sec else None,
            }
        )
    return out


def find_line(lines: list[Line], page: int, number: int) -> Line | None:
    for ln in lines:
        if ln["p"] == page and ln["n"] == number:
            return ln
    return None


def find_section(lines: list[Line], section: str) -> Line | None:
    want = section.strip().upper()
    for ln in lines:
        if ln["s"] == want:
            return ln
    return None
