"""Word-level redline between the CURRENT statute and a bill's proposed new text.

This is deliberately NOT `workers/text_diff.py`. That diff was built for two bill
versions that share formatting lineage; statute-HTML/RTF vs bill-PDF text have
different whitespace, line-numbering, and reflow, so a naive line diff reports a
near-100%-changed garbage redline that looks authoritative and misleads. Here we:

1. Normalize BOTH sides the same way (collapse whitespace) and match
   case-insensitively so a capitalization or wrapping difference is not "a change".
2. Scope the current statute to the named subdivision when the bill amends one
   (a before/after of "(a)" must not be drowned by the rest of a 4,000-word
   section). When scoping fails, we keep the whole section and let suppression fire.
3. Compute a changed-percentage and SUPPRESS the per-word redline above a high
   threshold, falling back to a labeled side-by-side. A 90%-changed "redline" is
   noise; better to show the two texts plainly and say "substantially rewritten".

Pure functions, no I/O. Tokens carry their original spacing so the rendered redline
reads as real statute, not space-joined word soup.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from difflib import SequenceMatcher

# Above this changed-percentage the redline is noise; show side-by-side instead.
REDLINE_SUPPRESS_PCT = 65.0

_WS = re.compile(r"\s+")
# A token is a non-space run plus its trailing whitespace, so "".join(tokens)
# reconstructs the text verbatim and punctuation stays glued to its word.
_TOK = re.compile(r"\S+\s*")
_TOPLEVEL_LETTER = re.compile(r"\(([a-z])\)")


@dataclass(frozen=True)
class DiffToken:
    op: str  # equal | delete | insert
    text: str


@dataclass(frozen=True)
class CodeDiff:
    # highlight: render current/proposed with changed words marked.
    # plain: the change is too large to redline usefully; show the two texts plainly.
    mode: str
    changed_pct: float
    subdivision_anchored: bool  # did we scope the current text to the named subdivision?
    current_compare_text: str  # the current text actually compared (scoped or whole)
    added_words: int
    removed_words: int
    current_tokens: list[DiffToken] | None  # None in 'plain' mode
    proposed_tokens: list[DiffToken] | None  # None in 'plain' mode


def _norm(text: str) -> str:
    return _WS.sub(" ", (text or "").strip())


def _tokens(text: str) -> list[str]:
    return _TOK.findall(text)


def extract_subdivision(text: str, subdivision: str) -> str | None:
    """Best-effort scope of full-section statute text to the top-level letter
    subdivision the bill names, e.g. subdivision "(a)(1)(C)" -> the "(a)" block.

    AR statute text marks subdivisions inline as "(a) ... (b) ...". We slice from
    the first "(a)" marker to the next sibling "(b)" (or end of text). Deeper
    levels aren't sliced (the flat markers are too ambiguous); the suppression
    gate handles the case where the named subdivision is much smaller than "(a)".
    Returns None when the marker can't be located (caller keeps the whole section).
    """
    m = _TOPLEVEL_LETTER.match((subdivision or "").strip())
    if not m:
        return None
    letter = m.group(1)
    start = re.search(r"\(" + re.escape(letter) + r"\)", text)
    if not start:
        return None
    nxt = chr(ord(letter) + 1)
    end = re.search(r"\(" + re.escape(nxt) + r"\)", text[start.end() :])
    end_idx = start.end() + end.start() if end else len(text)
    scoped = text[start.start() : end_idx].strip()
    return scoped or None


def compute_code_diff(
    current_text: str | None,
    bill_new_text: str | None,
    subdivision: str = "",
) -> CodeDiff | None:
    """Redline the current statute against the bill's proposed text. Returns None
    when either side is missing (nothing honest to diff)."""
    if not current_text or not bill_new_text:
        return None

    scoped = extract_subdivision(current_text, subdivision) if subdivision else None
    anchored = scoped is not None
    compare_text = scoped if anchored else current_text

    a = _tokens(_norm(compare_text))
    b = _tokens(_norm(bill_new_text))
    a_key = [t.strip().lower() for t in a]
    b_key = [t.strip().lower() for t in b]

    matcher = SequenceMatcher(None, a_key, b_key, autojunk=False)
    current_tokens: list[DiffToken] = []
    proposed_tokens: list[DiffToken] = []
    equal = removed = added = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        if tag == "equal":
            equal += i2 - i1
            current_tokens.append(DiffToken("equal", "".join(a[i1:i2])))
            proposed_tokens.append(DiffToken("equal", "".join(b[j1:j2])))
            continue
        if i2 > i1:
            removed += i2 - i1
            current_tokens.append(DiffToken("delete", "".join(a[i1:i2])))
        if j2 > j1:
            added += j2 - j1
            proposed_tokens.append(DiffToken("insert", "".join(b[j1:j2])))

    total = equal + removed + added
    changed_pct = round(100.0 * (removed + added) / total, 1) if total else 0.0

    if changed_pct > REDLINE_SUPPRESS_PCT:
        return CodeDiff(
            mode="plain",
            changed_pct=changed_pct,
            subdivision_anchored=anchored,
            current_compare_text=compare_text,
            added_words=added,
            removed_words=removed,
            current_tokens=None,
            proposed_tokens=None,
        )
    return CodeDiff(
        mode="highlight",
        changed_pct=changed_pct,
        subdivision_anchored=anchored,
        current_compare_text=compare_text,
        added_words=added,
        removed_words=removed,
        current_tokens=current_tokens,
        proposed_tokens=proposed_tokens,
    )
