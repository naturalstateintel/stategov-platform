"""Deterministic extraction of Arkansas Code references from bill text.

Arkansas bills are highly regular: each codifying section opens with
"SECTION n.  Arkansas Code Sec. X-Y-Z(subdiv), concerning ..., is amended to read
as follows:" (or "is repealed", or a prose "Arkansas Code Title N, Chapter M ...
is amended to add an additional section"). We anchor on the literal phrase
"Arkansas Code" + the citation, then classify the operation from the verb.

Validated on 16 real 2025R bills (47 refs, 0 misclassified operations, 0 false
negatives). Two choices that proved decisive on real pypdf-extracted text:

- Anchoring on the literal "Arkansas Code Sec." / "Arkansas Code Title" phrase
  auto-excludes the date-stamp false positives (03/17/2025 -> 03-17-2025) that a
  naive "grab every Title-Chapter-Section pattern" would mint.
- Taking only the FIRST citation after the SECTION marker (the amended target is
  always first) skips body cross-references like "Sec. 6-18-206 [repealed]".
"""

from __future__ import annotations

import re
from dataclasses import dataclass

# --- header/footer noise that pypdf interleaves into the extracted text ---
_HEADER_PATTERNS = [
    re.compile(r"^\s*\*[A-Z0-9]+\*.*$"),  # *JLL442* drafter-code lines
    re.compile(r"^\s*State of Arkansas\b.*$"),
    re.compile(r"^\s*\d+\w{0,2}\s+General Assembly\b.*$"),
    re.compile(r"^\s*As Engrossed:.*$"),
    re.compile(
        r"^\s*(Regular|First Extraordinary|Second Extraordinary|Fiscal)\s+Session.*$"
    ),
    re.compile(r"^\s*Stricken language would be deleted.*$"),
    re.compile(r"^\s*A Bill\b.*$"),
    re.compile(
        r"^\s*(SENATE|HOUSE)\s+(BILL|RESOLUTION|JOINT RESOLUTION|CONCURRENT)\b.*$"
    ),
    re.compile(r"^\s*Call Item\b.*$"),
    re.compile(r"^\s*By:\s.*$"),
    re.compile(r"^\s*\d{1,2}[/-]\d{1,2}[/-]\d{4}\s.*$"),  # date-stamp lines
    re.compile(r"^\s*Page\s+\d+\s+of\s+\d+\s*$", re.IGNORECASE),
    # Running header on pages 2+: the bill number alone ("  HB1022 ").
    re.compile(r"^\s*[HS](?:B|R|JR|CR|MR|CMR)\s?\d{1,4}\s*$"),
    # Page footer: page number, then the drafting stamp
    # (" 4 12/09/2026 4:34:14 PM AHF080 ").
    re.compile(r"^\s*\d{1,3}\s+\d{1,2}[/-]\d{1,2}[/-]\d{4}\s+\d{1,2}:\d{2}.*$"),
]
_TRAILING_LINE_NUMBER = re.compile(r"\s{1,}\d{1,3}\s*$")  # the line-number column

_WRAPPED_CODE_NUMBER = re.compile(r"(?:\b(?:title|chapter|subchapter)|-)\s+\d{1,3}\s*$", re.I)

# A bill page prints its line numbers 1..36 down the right margin. pypdf puts a
# space before that number, except after a line that ends in a hyphen, where
# the number lands glued to the text: line 22 ending "under § 26-26-" comes out
# as "under § 26-26-22". Whether a trailing number is the margin is decided by
# the column itself: the margin counts up by one on consecutive lines.
_MAX_MARGIN_LINE = 60
_SPACED_NUMBER = re.compile(r"(?:^|\s)(\d{1,3})\s*$")
_GLUED_NUMBER = re.compile(r"(?<=-)(\d{1,3})\s*$")
# A citation or compound word broken at its hyphen continues on the next line.
_HYPHEN_WRAP = re.compile(r"[0-9A-Za-z]-$")
_WRAP_CONTINUES = re.compile(r"^(?!(?:and|or|to|through)\b)[0-9A-Za-z]", re.I)
# Text whose line number leads the line: "§ 26-26-" then "22 1110;". A section
# number never contains a space, so the first of two numbers is the margin.
_LEADING_MARGIN_AFTER_WRAP = re.compile(r"^\s*(\d{1,3})\s+(?=\d)")

_SECTION_SPLIT = re.compile(r"(?:^|\s)SECTION\s+(\d+)\.\s+")
# section-form: "Arkansas Code [Annotated] Sec. T-C-S(subdiv)(subdiv)" with
# pypdf-injected spaces around hyphens tolerated.
_CITE = re.compile(
    r"Arkansas\s+Code\s+(?:Annotated\s+)?(?:§+|Sec(?:tion)?\.?)\s*"
    r"(\d{1,2})\s*-\s*(\d{1,3}[A-Z]?)\s*-\s*(\d{1,4}(?:\.\d+)?)"  # T-C-S
    r"((?:\s*\([0-9a-zA-Z]+\))*)"  # trailing subdivisions
)
# prose-form (new section/chapter/title adds):
# "Arkansas Code Title 14, Chapter 88, Subchapter 5, is amended to add ..."
_PROSE = re.compile(
    r"Arkansas\s+Code\s+Title\s+(\d{1,2})"
    r"(?:,\s*Chapter\s+(\d+))?"
    r"(?:,\s*Subchapter\s+(\d+))?"
)
_NONCODIFY = re.compile(
    r"^\s*(EMERGENCY CLAUSE|DO NOT CODIFY|TEMPORARY LANGUAGE)", re.IGNORECASE
)
# The universal "the proposed new statutory text begins here" marker. AR amend/add
# sections write "... is amended to read as follows: {NEW TEXT}"; everything after
# this (up to the next SECTION, already bounded by the split) is the bill's new
# text for that section. Repeals carry no new text.
_READ_AS_FOLLOWS = re.compile(r"to\s+read\s+as\s+follows\s*:", re.IGNORECASE)
# A whole-section rewrite's new text can be long; cap so one block can't balloon
# the payload. The diff normalizes either side anyway.
_NEW_TEXT_CAP = 12000

_AR_MAX_TITLE = 28  # Arkansas Code has 28 titles; a higher first group is noise.

# operations where the cited section is expected to ALREADY exist in the code
EXPECT_EXISTING = frozenset({"amend", "repeal", "add_subdivision"})
# operations that CREATE new law (the cited target will not pre-exist)
CREATES_NEW = frozenset({"add_section", "add_chapter", "add_subchapter"})


@dataclass(frozen=True)
class CodeRef:
    """One Arkansas Code reference extracted from a bill's SECTION block."""

    section_no: int
    operation: str  # amend|repeal|add_subdivision|add_section|add_chapter|add_subchapter|unknown
    citation: str | None  # canonical "T-C-S" for section-form; "T{n}-C{n}-SC{n}" for prose; None if no code ref
    subdivision: str  # raw captured "(a)(4)" for display, "" if none
    target_kind: str  # section|subchapter_add|chapter_add|title_add
    form: str  # section|prose|none
    snippet: str  # the matched operative clause, for provenance
    bill_new_text: str | None  # the proposed new statutory text (amend/add); None for repeal/no-text


def _margin_candidate(line: str) -> tuple[int, bool] | None:
    """(number, glued) when the line ends in what could be a margin line number."""
    if m := _SPACED_NUMBER.search(line):
        return int(m.group(1)), False
    if m := _GLUED_NUMBER.search(line):
        return int(m.group(1)), True
    return None


def _confirmed_margins(lines: list[str]) -> list[bool]:
    """Which lines end in a margin number the neighbouring lines vouch for.

    A number is the margin when the line before ends in the number one lower,
    or the line after in the number one higher. A number glued to a hyphen
    vouches for nothing until a neighbour has vouched for it, so a plain list
    of sections ("6-17-21" over "6-17-22") is left alone.
    """
    cands = [_margin_candidate(line) for line in lines]
    sure = [False] * len(lines)

    def vouches(i: int, j: int, step: int) -> bool:
        a, b = cands[i], cands[j]
        if a is None or b is None or not 1 <= a[0] <= _MAX_MARGIN_LINE or b[0] != a[0] + step:
            return False
        return not b[1] or sure[j]

    for i in range(1, len(lines)):
        sure[i] = vouches(i, i - 1, -1)
    for i in range(len(lines) - 2, -1, -1):
        sure[i] = sure[i] or vouches(i, i + 1, 1)
    return sure


def _denoise(text: str) -> str:
    """Bill text without page headers, footers and the margin line numbers,
    as one line, with citations and words broken at a hyphen rejoined."""
    lines = [
        line for line in text.splitlines() if not any(p.match(line) for p in _HEADER_PATTERNS)
    ]
    sure = _confirmed_margins(lines)
    out: list[str] = []
    for line, margin in zip(lines, sure, strict=True):
        if margin:
            line = line[: (_SPACED_NUMBER.search(line) or _GLUED_NUMBER.search(line)).start()]
        # With no margin column to go by, a wrapped chapter or subchapter
        # number is statutory text too.
        elif not _WRAPPED_CODE_NUMBER.search(line):
            line = _TRAILING_LINE_NUMBER.sub("", line)
        if out and _HYPHEN_WRAP.search(out[-1]):
            if (
                out[-1][-2].isdigit()
                and (m := _LEADING_MARGIN_AFTER_WRAP.match(line))
                and int(m.group(1)) <= _MAX_MARGIN_LINE
            ):
                line = line[m.end() :]
            if _WRAP_CONTINUES.match(line.lstrip()):
                out[-1] += line.strip()
                continue
        if stripped := line.strip():
            out.append(stripped)
    return re.sub(r"\s+", " ", " ".join(out)).strip()


def _classify(span: str) -> str:
    s = span.lower()
    if "is repealed" in s or "are repealed" in s:
        return "repeal"
    if "amended to add an additional section" in s:
        return "add_section"
    if "amended to add an additional subchapter" in s:
        return "add_subchapter"
    if "amended to add an additional chapter" in s:
        return "add_chapter"
    if "amended to add an additional subdivision" in s or "amended to add a subdivision" in s:
        return "add_subdivision"
    if "amended to add" in s and "section to read" in s:
        return "add_section"
    if "is amended" in s:
        return "amend"
    return "unknown"


def _new_text(body: str, op: str, after: int) -> str | None:
    """The bill's proposed new statutory text for an amend/add section: the text
    after "to read as follows:" up to the next SECTION (already bounded by the
    split). Repeals and unmatched blocks carry no new text.
    """
    if op == "repeal":
        return None
    am = _READ_AS_FOLLOWS.search(body, after)
    if not am:
        return None
    text = body[am.end() :].strip()
    return text[:_NEW_TEXT_CAP] or None


def parse_code_refs(bill_text: str) -> list[CodeRef]:
    """Extract Arkansas Code references from a bill's full text.

    Returns one CodeRef per SECTION block. Blocks with no code anchor
    (effective-date clauses, appropriations, resolution language) come back with
    operation='no_code_ref' / citation=None so callers can audit recall.
    """
    clean = _denoise(bill_text)
    parts = _SECTION_SPLIT.split(clean)
    # parts = [preamble, num1, body1, num2, body2, ...]
    refs: list[CodeRef] = []
    for i in range(1, len(parts), 2):
        sec_no = int(parts[i])
        body = parts[i + 1] if i + 1 < len(parts) else ""
        if _NONCODIFY.match(body):
            continue
        head = body[:400]  # the operative clause sits at the top of the block

        m = _CITE.search(head)
        if m and m.start() < 200:
            title, chapter, section = m.group(1), m.group(2), m.group(3)
            if int(title) > _AR_MAX_TITLE:
                continue
            verb_span = body[m.end() : m.end() + 220]
            op = _classify(verb_span)
            refs.append(
                CodeRef(
                    section_no=sec_no,
                    operation=op,
                    citation=f"{title}-{chapter}-{section}",
                    subdivision=(m.group(4) or "").strip(),
                    target_kind="section",
                    form="section",
                    snippet=(m.group(0) + verb_span)[:200].strip(),
                    bill_new_text=_new_text(body, op, m.end()),
                )
            )
            continue

        mp = _PROSE.search(head)
        if mp and mp.start() < 200:
            if int(mp.group(1)) > _AR_MAX_TITLE:
                continue
            verb_span = body[mp.end() : mp.end() + 220]
            op = _classify(verb_span)
            if op == "unknown":
                op = "add_section"
            target_kind = (
                "subchapter_add"
                if mp.group(3)
                else ("chapter_add" if mp.group(2) else "title_add")
            )
            cite = "T" + mp.group(1)
            if mp.group(2):
                cite += f"-C{mp.group(2)}"
            if mp.group(3):
                cite += f"-SC{mp.group(3)}"
            refs.append(
                CodeRef(
                    section_no=sec_no,
                    operation=op,
                    citation=cite,
                    subdivision="",
                    target_kind=target_kind,
                    form="prose",
                    snippet=(mp.group(0) + verb_span)[:200].strip(),
                    bill_new_text=_new_text(body, op, mp.end()),
                )
            )
            continue

        refs.append(
            CodeRef(
                section_no=sec_no,
                operation="no_code_ref",
                citation=None,
                subdivision="",
                target_kind="section",
                form="none",
                snippet=head[:120].strip(),
                bill_new_text=None,
            )
        )
    return refs
