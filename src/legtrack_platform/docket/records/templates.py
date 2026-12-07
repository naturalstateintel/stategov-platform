"""Request templates T1 to T7 (lane 06 section 4.4), stored as text files.

Each file in ``templates/`` is: comment lines starting with ``#`` (when to use
it, rules), then ``Subject: ...``, a blank line, and the body. Placeholders are
``{name}``. One paragraph is one line: Gmail wraps for the reader, so a newline
in the file is a newline the clerk sees.

Rendering is strict. A field with no value stays as ``{name}`` in the text and
is listed in ``missing``; a request with anything missing is not ready, and its
batch cannot be approved (records/lock.py). Nothing is ever filled with a guess.

The one exception is a signature line that holds only an optional field (the
signer phone): with no value, the whole line is left out instead of counting
as missing. Arkansas FOIA does not ask for a phone, and Tal signs without one.
A phone used inside a sentence (T4) is still required.
"""

from __future__ import annotations

import itertools
import re
import string
from dataclasses import dataclass, field
from datetime import date
from functools import lru_cache
from pathlib import Path

TEMPLATE_DIR = Path(__file__).parent / "templates"

TEMPLATE_FILES = {
    "T1": "t1_first_request.txt",
    "T2": "t2_recurring.txt",
    "T3": "t3_nudge.txt",
    "T4": "t4_second_follow_up.txt",
    "T5": "t5_thank_you.txt",
    "T6": "t6_agenda_schedule.txt",
    "T7": "t7_recording.txt",
}

# Follow-ups and thank-yous answer an earlier request in its thread.
REPLY_TEMPLATES = frozenset({"T3", "T4", "T5"})

# Fields that may be empty when they sit alone on a line: the line is dropped.
OPTIONAL_LINE_FIELDS = frozenset({"signer_phone"})


class TemplateError(ValueError):
    pass


@dataclass(frozen=True)
class Template:
    code: str
    notes: tuple[str, ...]
    subject: str
    body: str

    @property
    def fields(self) -> tuple[str, ...]:
        names: list[str] = []
        for text in (self.subject, self.body):
            for _, name, _, _ in string.Formatter().parse(text):
                if name and name not in names:
                    names.append(name)
        return tuple(names)


@dataclass(frozen=True)
class Rendered:
    template: str
    subject: str
    body: str
    missing: tuple[str, ...] = field(default=())

    @property
    def ready(self) -> bool:
        return not self.missing


def parse_template(code: str, text: str) -> Template:
    lines = text.replace("\r\n", "\n").split("\n")
    notes: list[str] = []
    i = 0
    while i < len(lines) and lines[i].startswith("#"):
        notes.append(lines[i].lstrip("#").strip())
        i += 1
    if i >= len(lines) or not lines[i].startswith("Subject: "):
        raise TemplateError(f"{code}: the first line after the notes must be 'Subject: ...'")
    subject = lines[i][len("Subject: ") :].strip()
    if i + 1 >= len(lines) or lines[i + 1] != "":
        raise TemplateError(f"{code}: a blank line must follow the subject")
    body = "\n".join(lines[i + 2 :]).strip("\n")
    if not body:
        raise TemplateError(f"{code}: empty body")
    return Template(code=code, notes=tuple(notes), subject=subject, body=body)


@lru_cache
def load_templates() -> dict[str, Template]:
    return {
        code: parse_template(code, (TEMPLATE_DIR / name).read_text(encoding="utf-8"))
        for code, name in TEMPLATE_FILES.items()
    }


def get_template(code: str) -> Template:
    try:
        return load_templates()[code]
    except KeyError:
        raise TemplateError(f"unknown template {code!r}") from None


class _Strict(dict):
    def __init__(self, values: dict[str, object]):
        super().__init__()
        self.missing: list[str] = []
        for key, value in values.items():
            if value is None:
                continue
            text = str(value).strip()
            if text:
                self[key] = text

    def __missing__(self, key: str) -> str:
        if key not in self.missing:
            self.missing.append(key)
        return "{" + key + "}"


def render(code: str, values: dict[str, object]) -> Rendered:
    """Fill a template. Empty or None values count as missing."""
    tpl = get_template(code)
    ctx = _Strict(values)
    lines = [
        line
        for line in tpl.body.split("\n")
        if not (
            line.startswith("{")
            and line.endswith("}")
            and line[1:-1] in OPTIONAL_LINE_FIELDS
            and line[1:-1] not in ctx
        )
    ]
    subject = string.Formatter().vformat(tpl.subject, (), ctx)
    body = string.Formatter().vformat("\n".join(lines), (), ctx)
    return Rendered(template=code, subject=subject, body=body, missing=tuple(ctx.missing))


# ---- values a template needs, from desk rows -------------------------------


def date_text(d: date | None) -> str | None:
    """'October 1, 2026'. None stays None (missing), never a guess."""
    if d is None:
        return None
    return f"{d.strftime('%B')} {d.day}, {d.year}"


def dates_text(days: list[date]) -> str | None:
    """One or more meeting dates in plain words: 'October 1, 2026',
    'October 1 and October 15, 2026', or full dates when the years differ."""
    days = sorted(set(days))
    if not days:
        return None
    if len(days) == 1:
        return date_text(days[0])
    if len({d.year for d in days}) == 1:
        parts = [f"{d.strftime('%B')} {d.day}" for d in days]
        head = ", ".join(parts[:-1])
        return f"{head} and {parts[-1]}, {days[0].year}"
    parts = [date_text(d) for d in days]
    return ", ".join(parts[:-1]) + " and " + parts[-1]


def greeting(salutation: str | None) -> str:
    """'Hi Ms. Ennis,' when the custodian row has a salutation, else 'Hello,'."""
    salutation = (salutation or "").strip()
    return f"Hi {salutation}," if salutation else "Hello,"


# ---- voice and policy lint, run on every template in the test suite ---------

_DASHES = re.compile("[\\u2014\\u2013]")  # em and en dash
# Tal's decision 3 (2026-10-26): requests never mention fees or offer to pay.
_FEE = re.compile(
    r"\$|\b(fee|fees|cost|costs|pay|paid|paying|payment|charge|charges|invoice|price|prepay\w*|reimburs\w*)\b",
    re.I,
)
# No threat of court ever in a template. "quorum court" is a body, not a threat.
_LEGAL_PRESSURE = re.compile(
    r"\b(lawsuit|sue|suing|attorney|lawyer|litigation|penalt\w*|misdemeanor|violation)\b|(?<!quorum )\bcourt\b",
    re.I,
)
# No deadlines in the first two messages.
_DEADLINE = re.compile(
    r"\b(deadline|within|immediately|business days?|working days?|asap|urgent\w*|by (monday|tuesday|wednesday|thursday|friday))\b",
    re.I,
)
_FILLER = re.compile(
    r"\b(delve|leverage|utilize|seamless\w*|robust|empower\w*|game-changer|cutting-edge|circle back)\b|I'd be happy to|in order to",
    re.I,
)


def lint(tpl: Template) -> list[str]:
    """Problems with a template's subject and body. Empty = clean."""
    problems: list[str] = []
    text = tpl.subject + "\n" + tpl.body
    if _DASHES.search(text):
        problems.append("em or en dash")
    if m := _FEE.search(text):
        problems.append(f"fee language: {m.group(0)!r}")
    if m := _LEGAL_PRESSURE.search(text):
        problems.append(f"legal pressure: {m.group(0)!r}")
    if tpl.code in ("T1", "T2") and (m := _DEADLINE.search(text)):
        problems.append(f"deadline in a first or recurring ask: {m.group(0)!r}")
    if m := _FILLER.search(text):
        problems.append(f"filler: {m.group(0)!r}")
    # Hard wrap: a long line followed straight away by more text instead of a
    # blank line (the writing-emails-for-tal awk check). Sign-off lines are short.
    lines = tpl.body.split("\n")
    for prev, line in itertools.pairwise(lines):
        if line and len(prev) >= 60 and not re.match(r"^([0-9]+[.)] |[-*] )", prev):
            problems.append(f"hard-wrapped paragraph near: {line[:40]!r}")
    if tpl.code in REPLY_TEMPLATES and not tpl.subject.startswith("Re: "):
        problems.append("a follow-up must reply in the thread (subject 'Re: ...')")
    return problems
