"""Fast amendment triage: how much does an amendment change the bill?

A deterministic, rules-only read of an amendment's extracted text that sorts it
into one of three levels a reader can act on before opening the PDF:

* ``substantive``: changes what the bill does (strike-all rewrites, dollar or
  appropriation figures, emergency clauses, effective dates, Arkansas Code
  citations, added or removed sections, penalties, negation or mandate flips,
  any changed number, blocks of new language, or many edits at once).
* ``technical``: changes how the bill reads without changing its reach
  (renumbering, cross-reference cleanup, one or two short phrase edits).
* ``cosmetic``: cosponsor changes or one or two typo / punctuation fixes, and
  nothing else.

The rules follow Arkansas Bureau of Legislative Research drafting grammar:
"Page 2, line 14, delete "shall" and substitute "may"", "AND" between
instructions, "substitute the following:" before a block of new language, and
"Add Senator ... as a cosponsor of the bill".

Safety bias: a miss in the cosmetic direction can cost a reader a real policy
change, so every ambiguity resolves upward. Text that matches no known pattern
is ``substantive``. Any changed number, negation, or modal verb is
``substantive``. ``cosmetic`` needs every instruction to be explained by a
cosponsor change or a near-identical spelling fix.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Literal

from pydantic import BaseModel

from .review_text import amendment_lines

TriageLevel = Literal["cosmetic", "technical", "substantive"]

_LABELS: dict[TriageLevel, str] = {
    "substantive": "Substantive",
    "technical": "Technical",
    "cosmetic": "Cosmetic",
}

# Reasons, highest severity first. The output lists them in this order.
STRIKE_ALL = "Strike-all rewrite"
DOLLAR = "Dollar or appropriation change"
EMERGENCY = "Emergency clause"
TIMING = "Effective date or timing"
CODE = "Code section change"
SECTION = "Adds or removes section"
POLICY = "Policy or penalty change"
FLIP = "Negation or mandate flip"
NUMBER = "Number or rate change"
MULTIPLE = "Multiple text edits"
LANGUAGE = "Language change"
UNRECOGNIZED = "Unrecognized edit format"
RENUMBER = "Section renumbering"
CROSS_REF = "Cross-reference cleanup"
PHRASING = "Minor phrasing edit"
COSPONSOR = "Cosponsor change"
TYPO = "Typo or punctuation fix"

_SUBSTANTIVE: tuple[str, ...] = (
    STRIKE_ALL,
    DOLLAR,
    EMERGENCY,
    TIMING,
    CODE,
    SECTION,
    POLICY,
    FLIP,
    NUMBER,
    MULTIPLE,
    LANGUAGE,
    UNRECOGNIZED,
)
_TECHNICAL: tuple[str, ...] = (RENUMBER, CROSS_REF, PHRASING)
_COSMETIC: tuple[str, ...] = (COSPONSOR, TYPO)
# Generic fallbacks: listed only when no specific substantive reason fired.
_FALLBACK = frozenset({LANGUAGE, UNRECOGNIZED})
_MAX_REASONS = 4
# One or two short edits stay technical; more than this is a rewrite.
_MAX_MINOR_EDITS = 2
_MAX_TYPO_EDITS = 2
_SHORT_PHRASE_WORDS = 8


class AmendmentTriage(BaseModel):
    """Triage signal for one amendment's text."""

    level: TriageLevel
    label: str
    reasons: list[str]
    summary_line: str
    operation_count: int


# ---------------------------------------------------------------------------
# Whole-text signals
# ---------------------------------------------------------------------------

_I = re.IGNORECASE

_STRIKE_ALL_RE = re.compile(
    r"\b(?:delete|strike)\s+(?:all|everything)\s+(?:\w+\s+){0,4}?after\s+the\s+enacting\s+clause"
    r"|\b(?:delete|strike)\s+the\s+entire\s+(?:text\s+of\s+the\s+)?bill"
    r"|\b(?:delete|strike)\s+(?:all\s+of\s+)?the\s+(?:text|body)\s+of\s+the\s+bill",
    _I,
)
_DOLLAR_RE = re.compile(
    r"\$\s?\d"
    r"|\bappropriat(?:ion|ions|ed|es|e|ing)\b"
    r"|\bgeneral\s+revenue\b"
    r"|\b(?:million|billion)\b"
    r"|\bthousand\s+dollars\b"
    r"|\bdollars?\b",
    _I,
)
_EMERGENCY_RE = re.compile(
    r"\bemergency\s+clause\b"
    r"|\bfound\s+and\s+determined\s+by\s+the\s+general\s+assembly\b"
    r"|\bemergency\s+is\s+(?:hereby\s+)?declared\b"
    r"|\bemergency\s+exists\b",
    _I,
)
_TIMING_RE = re.compile(
    r"\beffective\s+date\b"
    r"|\bretroactiv"
    r"|\bsunset"
    r"|\bon\s+and\s+after\b"
    r"|\b(?:become|becomes|be)\s+effective\b"
    r"|\btakes?\s+effect\b"
    r"|\bexpire[sd]?\b",
    _I,
)
_CODE_WORD_RE = re.compile(
    r"\barkansas\s+code\b"
    r"|§"
    r"|\bA\.C\.A\."
    r"|\b(?:sub)?chapter\s+\d+"
    r"|\btitle\s+\d+\b",
    _I,
)
# Arkansas Code citation: title-chapter-section, e.g. 26-51-201.
_CODE_CITE_RE = re.compile(r"\b(\d{1,2})-(\d{1,3})-(\d{1,4})\b")
_SECTION_RE = re.compile(
    r"\b(?:add|insert)\s+(?:an?\s+)?(?:additional|new)\s+sections?\b"
    r"|\b(?:delete|strike|remove|repeal)\s+(?:all\s+of\s+)?sections?\s+\d+"
    r"|\bsections?\s+\d+[a-z]?\s+in\s+its\s+entirety\b",
    _I,
)
_POLICY_RE = re.compile(
    r"\bmisdemeanor"
    r"|\bfelon(?:y|ies)\b"
    r"|\b(?:civil|criminal)\s+penalt"
    r"|\bfines?\s+of\b"
    r"|\bimprison"
    r"|\btax\s+(?:rate|credit)s?\b"
    r"|\bexempt(?:ion|ions|ed)?\b"
    r"|\bshall\s+not\b"
    r"|\bprohibit"
    r"|\bunlawful\b"
    r"|\bfees?\b",
    _I,
)
_RENUMBER_RE = re.compile(r"\b(?:renumber|reletter|redesignate)", _I)
_CROSS_REF_RE = re.compile(
    r"\bcross[-\s]?references?\b|\binternal\s+references?\b|\bconforming\s+(?:change|reference)s?\b",
    _I,
)
_TYPO_PHRASE_RE = re.compile(
    r"\btypographical\b|\bmisspell|\bspelling\b|\bpunctuation\b|\bscrivener|\bclerical\s+error",
    _I,
)
_COSPONSOR_RE = re.compile(r"\bco-?sponsors?(?:hip)?\b", _I)
_SPONSOR_OP_RE = re.compile(
    r"^(?:add|remove|delete|strike)\s+(?:the\s+)?(?:representatives?|senators?|rep\.|sen\.)\s", _I
)
_SPONSOR_WORD_RE = re.compile(r"\b(?:representatives?|senators?|rep\.|sen\.)", _I)

# ---------------------------------------------------------------------------
# Instruction segments
# ---------------------------------------------------------------------------

# A line that starts a drafting instruction. "AND" alone separates instructions.
_OP_START_RE = re.compile(
    r"^(?:(?:on\s+)?page\s+\d+"
    r"|(?:delete|strike|insert|add|remove|substitute)\b"
    r"|immediately\s+following\b"
    r"|after\s+(?:page|line|section|subsection)\b)",
    _I,
)
_AND_RE = re.compile(r"^and\.?$", _I)
_BLOCK_RE = re.compile(
    r"\bthe\s+following\b|\bdelete\s+lines?\s+\d+|\blines?\s+\d+\s+through\b", _I
)

_QUOTE = r"\"([^\"]*)\""
_PAIR_RE = re.compile(
    rf"\b(?:delete|strike)\s+{_QUOTE}\s*,?\s*and\s+(?:substitute|insert)\s+{_QUOTE}", _I
)
_INSERT_RE = re.compile(rf"\binsert\s+{_QUOTE}", _I)
_DELETE_RE = re.compile(rf"\b(?:delete|strike)\s+{_QUOTE}", _I)

# ---------------------------------------------------------------------------
# Edit-pair helpers
# ---------------------------------------------------------------------------

# Words whose presence on only one side of an edit changes legal effect.
_SENSITIVE = frozenset(
    {
        "not", "no", "nor", "never", "none", "neither",
        "shall", "may", "must", "will", "should", "can", "cannot", "might",
        "include", "includes", "including", "included",
        "exclude", "excludes", "excluding", "excluded",
        "except", "unless", "without", "only", "all", "any", "each", "every",
        "and", "or",
        "prohibit", "prohibits", "prohibited", "require", "requires", "required",
        "permit", "permits", "permitted", "allow", "allows", "allowed",
        "before", "after", "more", "less", "greater", "fewer", "least", "most",
        "minimum", "maximum", "above", "below", "under", "over",
    }
)  # fmt: skip
_NUMBER_WORDS = frozenset(
    {
        "zero", "one", "two", "three", "four", "five", "six", "seven", "eight",
        "nine", "ten", "eleven", "twelve", "thirteen", "fourteen", "fifteen",
        "sixteen", "seventeen", "eighteen", "nineteen", "twenty", "thirty",
        "forty", "fifty", "sixty", "seventy", "eighty", "ninety", "hundred",
        "thousand", "percent", "half", "double", "triple", "first", "second",
        "third", "fourth", "fifth", "annual", "annually", "monthly", "weekly",
        "daily", "days", "months", "years", "year", "month", "day",
    }
)  # fmt: skip
_MONTH_RE = re.compile(
    r"\b(?:january|february|march|april|may\s+\d|june|july|august|september|october|november|december)\b",
    _I,
)
_DESIGNATOR_RES = (
    re.compile(
        r"^(?:section|subsection|subdivision|subparagraph|paragraph)s?\s+"
        r"(?:\d{1,3}[a-z]?)?(?:\([0-9a-z]{1,5}\))*\.?$"
    ),
    re.compile(r"^(?:\([0-9a-z]{1,5}\))+\.?$"),
)
_WORD_RE = re.compile(r"[a-z0-9$%§]+(?:[.'-][a-z0-9]+)*", _I)


@dataclass
class _Scan:
    reasons: set[str] = field(default_factory=set)
    typo_edits: int = 0
    minor_edits: int = 0
    heavy_edits: int = 0


def _norm(s: str) -> str:
    return " ".join(s.split())


def _tokens(s: str) -> list[str]:
    return [t.lower() for t in _WORD_RE.findall(s)]


def _letters(s: str) -> str:
    return re.sub(r"[^a-z0-9]", "", s.lower())


def _is_code_cite(s: str) -> bool:
    for m in _CODE_CITE_RE.finditer(s):
        a, b, c = (int(g) for g in m.groups())
        # 03-10-2025 is a date stamp, not a code citation.
        if len(m.group(3)) == 4 and 1 <= a <= 12 and 1 <= b <= 31 and 1900 <= c <= 2100:
            continue
        return True
    return False


def _is_designator(s: str) -> bool:
    t = _norm(s).lower()
    return bool(t) and any(r.match(t) for r in _DESIGNATOR_RES)


def _osa_distance(a: str, b: str) -> int:
    """Edit distance counting an adjacent transposition as one edit."""
    rows = [[0] * (len(b) + 1) for _ in range(len(a) + 1)]
    for i in range(len(a) + 1):
        rows[i][0] = i
    for j in range(len(b) + 1):
        rows[0][j] = j
    for i in range(1, len(a) + 1):
        for j in range(1, len(b) + 1):
            cost = 0 if a[i - 1] == b[j - 1] else 1
            rows[i][j] = min(rows[i - 1][j] + 1, rows[i][j - 1] + 1, rows[i - 1][j - 1] + cost)
            if i > 1 and j > 1 and a[i - 1] == b[j - 2] and a[i - 2] == b[j - 1]:
                rows[i][j] = min(rows[i][j], rows[i - 2][j - 2] + 1)
    return rows[len(a)][len(b)]


def _is_typo_word(a: str, b: str) -> bool:
    """True when two single words differ only as a misspelling would."""
    if a == b:
        return True
    if not (a.isalpha() and b.isalpha()):
        return False
    if a in _SENSITIVE or b in _SENSITIVE or a in _NUMBER_WORDS or b in _NUMBER_WORDS:
        return False
    # A suffix or prefix change ("license" / "licensee") is a word change.
    if a.startswith(b) or b.startswith(a) or a.endswith(b) or b.endswith(a):
        return False
    if sorted(a) == sorted(b):
        return _osa_distance(a, b) <= 2
    shortest = min(len(a), len(b))
    dist = _osa_distance(a, b)
    return (shortest >= 5 and dist <= 1) or (shortest >= 7 and dist <= 2)


def _classify_edit(old: str, new: str) -> str:
    """Reason for one quoted edit. Order is the safety order: highest first."""
    old_n, new_n = _norm(old), _norm(new)
    both = f"{old_n} {new_n}"
    if old_n.lower() == new_n.lower() or _letters(old_n) == _letters(new_n):
        # Same words; only case, spacing, or punctuation moves.
        return TYPO
    if "$" in both or _DOLLAR_RE.search(both):
        return DOLLAR
    if _is_code_cite(both) or _CODE_WORD_RE.search(both):
        return CODE
    if _MONTH_RE.search(both) or _TIMING_RE.search(both):
        return TIMING
    old_t, new_t = _tokens(old_n), _tokens(new_n)
    diff = set(old_t) ^ set(new_t)
    if _SPONSOR_WORD_RE.search(both) and not any(ch.isdigit() for ch in both):
        return COSPONSOR
    if diff & _SENSITIVE:
        return FLIP
    if _is_designator(old_n) and _is_designator(new_n):
        return RENUMBER
    if any(ch.isdigit() for ch in both) or "%" in both or diff & _NUMBER_WORDS:
        return NUMBER
    if _POLICY_RE.search(both):
        return POLICY
    if old_t and new_t and len(old_t) == len(new_t):
        changed = [(a, b) for a, b in zip(old_t, new_t, strict=True) if a != b]
        if changed and len(changed) <= 2 and all(_is_typo_word(a, b) for a, b in changed):
            return TYPO
    if max(len(old_t), len(new_t)) <= _SHORT_PHRASE_WORDS:
        return PHRASING
    return LANGUAGE


def _segment_edits(segment: str) -> list[tuple[str, str]]:
    """(old, new) pairs quoted in one instruction; one side empty for insert/delete."""
    edits: list[tuple[str, str]] = []
    taken: list[tuple[int, int]] = []
    for m in _PAIR_RE.finditer(segment):
        edits.append((m.group(1), m.group(2)))
        taken.append(m.span())

    def free(span: tuple[int, int]) -> bool:
        return not any(s <= span[0] < e for s, e in taken)

    for m in _INSERT_RE.finditer(segment):
        if free(m.span()):
            edits.append(("", m.group(1)))
    for m in _DELETE_RE.finditer(segment):
        if free(m.span()):
            edits.append((m.group(1), ""))
    return edits


def _segments(lines: list[str]) -> list[str]:
    """Split amendment lines into drafting instructions, dropping the preamble."""
    out: list[list[str]] = []
    for line in lines:
        if _AND_RE.match(line):
            continue
        if _OP_START_RE.match(line):
            out.append([line])
        elif out:
            out[-1].append(line)
    return [" ".join(seg) for seg in out]


def _scan_segment(seg: str, scan: _Scan) -> None:
    if _SPONSOR_OP_RE.match(seg) or (_COSPONSOR_RE.search(seg) and not _PAIR_RE.search(seg)):
        scan.reasons.add(COSPONSOR)
        return
    if _BLOCK_RE.search(seg):
        # New or replaced lines of bill text: cannot be shown to be minor.
        scan.reasons.add(LANGUAGE)
        scan.heavy_edits += 1
        return
    edits = _segment_edits(seg)
    if not edits:
        if _STRIKE_ALL_RE.search(seg) or _SECTION_RE.search(seg):
            return  # Reported by the whole-text scan.
        if _RENUMBER_RE.search(seg):
            scan.reasons.add(RENUMBER)
        elif _CROSS_REF_RE.search(seg):
            scan.reasons.add(CROSS_REF)
        elif _TYPO_PHRASE_RE.search(seg):
            scan.reasons.add(TYPO)
            scan.typo_edits += 1
        else:
            scan.reasons.add(LANGUAGE)
            scan.heavy_edits += 1
        return
    for old, new in edits:
        if not old.strip() or not new.strip():
            reason = _classify_one_sided(old or new)
        else:
            reason = _classify_edit(old, new)
        scan.reasons.add(reason)
        if reason == TYPO:
            scan.typo_edits += 1
        elif reason == PHRASING:
            scan.minor_edits += 1
        elif reason not in (COSPONSOR, RENUMBER):
            scan.heavy_edits += 1


def _classify_one_sided(text: str) -> str:
    """Reason for a quoted insertion or deletion with nothing on the other side."""
    t = _norm(text)
    if not _letters(t):
        return TYPO  # A comma, period, or other punctuation mark.
    return _classify_edit("", t)


def _scan_text(flat: str, scan: _Scan) -> None:
    checks = (
        (_STRIKE_ALL_RE, STRIKE_ALL),
        (_DOLLAR_RE, DOLLAR),
        (_EMERGENCY_RE, EMERGENCY),
        (_TIMING_RE, TIMING),
        (_CODE_WORD_RE, CODE),
        (_SECTION_RE, SECTION),
        (_POLICY_RE, POLICY),
    )
    for regex, reason in checks:
        if regex.search(flat):
            scan.reasons.add(reason)
    if _is_code_cite(flat):
        scan.reasons.add(CODE)


def _summary(level: TriageLevel, reasons: list[str], ops: int) -> str:
    if level == "cosmetic":
        return f"Cosmetic only: {' and '.join(r.lower() for r in reasons)}."
    head = ", ".join(r.lower() for r in reasons[:2])
    tail = f" across {ops} edits" if ops > 1 else ""
    return f"{_LABELS[level]}: {head}{tail}."


def classify_amendment_text(text: str | None) -> AmendmentTriage | None:
    """Triage an amendment from its extracted text; None when there is no text."""
    if text is None or not text.strip():
        return None
    lines = [ln["t"] for ln in amendment_lines(text)]
    flat = _norm(" ".join(lines).replace("“", '"').replace("”", '"'))
    if not flat:
        return None
    lines = [ln.replace("“", '"').replace("”", '"') for ln in lines]
    segments = _segments(lines)

    scan = _Scan()
    _scan_text(flat, scan)
    for seg in segments:
        _scan_segment(seg, scan)
    if _RENUMBER_RE.search(flat):
        scan.reasons.add(RENUMBER)
    if _CROSS_REF_RE.search(flat):
        scan.reasons.add(CROSS_REF)
    if not segments and not scan.reasons:
        if _COSPONSOR_RE.search(flat):
            scan.reasons.add(COSPONSOR)
        else:
            scan.reasons.add(UNRECOGNIZED)
    if scan.heavy_edits + scan.minor_edits > _MAX_MINOR_EDITS:
        scan.reasons.add(MULTIPLE)

    substantive = [r for r in _SUBSTANTIVE if r in scan.reasons]
    if any(r not in _FALLBACK for r in substantive):
        substantive = [r for r in substantive if r not in _FALLBACK]
    level: TriageLevel
    if substantive:
        level, reasons = "substantive", substantive
    else:
        technical = [r for r in _TECHNICAL if r in scan.reasons]
        if scan.typo_edits > _MAX_TYPO_EDITS and TYPO in scan.reasons:
            technical.append(TYPO)
        if technical:
            level, reasons = "technical", technical
        else:
            level = "cosmetic"
            reasons = [r for r in _COSMETIC if r in scan.reasons]
            if not reasons:
                level, reasons = "substantive", [UNRECOGNIZED]

    reasons = list(dict.fromkeys(reasons))[:_MAX_REASONS]
    ops = len(segments)
    return AmendmentTriage(
        level=level,
        label=_LABELS[level],
        reasons=reasons,
        summary_line=_summary(level, reasons, ops),
        operation_count=ops,
    )
