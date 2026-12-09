"""A committee agenda's text as an outline: lettered items, numbered sub-items.

scheduled_meetings.agenda_text is the agenda PDF's whole text. Many agendas
carry more than the agenda: Legislative Joint Auditing prints its chairs,
vice chairs and auditor above the "A G E N D A" title, and after "Adjournment"
appends the list of audited entities the committee will review (cities,
districts, their auditors and fiscal years), often several pages. Split by
letter alone, the last item, "Adjournment", swallowed that whole list.

`outline` reads only the agenda itself:

- `preamble`: the lines before the agenda starts (the letterhead and roster),
- `items`: each lettered item ("A. Call to Order") with its numbered
  sub-items ("1. Executive Committee") and wrapped continuation lines,
- `appendix`: everything after the adjournment line, kept apart and labeled
  by its first line, never folded into an item.

Hide-not-fake: text with no lettered items gives no outline (None).
"""

from __future__ import annotations

import re
from typing import Any

_AGENDA_TITLE = re.compile(r"^\s*(?:A\s+G\s+E\s+N\s+D\s+A|AGENDA)\s*$", re.IGNORECASE)
_TOP = re.compile(r"^\s*([A-Z])[.)]\s+(\S.*)$")
_SUB = re.compile(r"^\s*(\d{1,2})[.)]\s+(\S.*)$")
_ADJOURN = re.compile(r"^adjourn(?:ment|ed)?\b", re.IGNORECASE)
MAX_ITEMS = 60
MAX_CHILDREN = 80
MAX_LINE = 400
MAX_APPENDIX_LINES = 400


def _clean(s: str) -> str:
    return re.sub(r"\s+", " ", s).strip()[:MAX_LINE]


def outline(agenda_text: str | None) -> dict[str, Any] | None:
    if not agenda_text or not agenda_text.strip():
        return None
    lines = agenda_text.replace("\r", "").split("\n")
    start = next((i for i, ln in enumerate(lines) if _AGENDA_TITLE.match(ln)), None)
    if start is None:
        # No title line: the agenda starts at its "A." item.
        start = next((i for i, ln in enumerate(lines) if (m := _TOP.match(ln)) and m.group(1) == "A"), None)
        if start is None:
            return None
        preamble_end = start
    else:
        preamble_end = start
        start += 1
    preamble = [_clean(ln) for ln in lines[:preamble_end] if _clean(ln)]

    items: list[dict[str, Any]] = []
    expect = "A"
    appendix: list[str] | None = None
    i = start
    while i < len(lines):
        raw = lines[i]
        text = _clean(raw)
        i += 1
        if not text:
            continue
        top = _TOP.match(raw)
        if top and top.group(1) == expect and len(items) < MAX_ITEMS:
            items.append({"label": top.group(1), "title": _clean(top.group(2)), "children": []})
            expect = chr(ord(expect) + 1) if expect != "Z" else expect
            if _ADJOURN.match(items[-1]["title"]):
                rest = [_clean(x) for x in lines[i:]]
                rest = [x for x in rest if x]
                appendix = rest[:MAX_APPENDIX_LINES] or None
                break
            continue
        if not items:
            # Lines between the title and "A." (the date, the room) are header.
            preamble.append(text)
            continue
        cur = items[-1]
        sub = _SUB.match(raw)
        if sub and len(cur["children"]) < MAX_CHILDREN:
            cur["children"].append({"label": sub.group(1), "title": _clean(sub.group(2))})
        elif cur["children"]:
            last = cur["children"][-1]
            last["title"] = _clean(f"{last['title']} {text}")
        else:
            cur["title"] = _clean(f"{cur['title']} {text}")
    if not items:
        return None
    return {
        "preamble": preamble[:40],
        "items": items,
        "appendix_title": appendix[0] if appendix else None,
        "appendix": appendix,
    }
