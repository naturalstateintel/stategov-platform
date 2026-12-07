"""Version-to-version redline diff for bill text. Pure functions, no I/O —
unit-tested without a database or network.

Given two plain-text bill versions (e.g. Introduced vs Engrossed), produce a
structured, line-level redline with optional word-level inline marking inside
changed lines. The output is rendering-agnostic: a client can draw it
side-by-side or as an inline redline.

Text is normalized before diffing — runs of whitespace collapsed, blank lines
dropped, lines stripped — so cosmetic PDF-extraction noise (reflowed wrapping,
stray indentation) doesn't masquerade as substantive change. We deliberately
do NOT lowercase or strip punctuation: legislative edits often turn on a single
word, a "shall" vs "may", or a number.
"""

from __future__ import annotations

import re
from difflib import SequenceMatcher
from typing import Any

_WS = re.compile(r"\s+")


def normalize_lines(text: str) -> list[str]:
    """Split into comparable lines: strip each, collapse internal whitespace,
    drop blanks. Order preserved.
    """
    out: list[str] = []
    for raw in (text or "").splitlines():
        line = _WS.sub(" ", raw).strip()
        if line:
            out.append(line)
    return out


def _word_tokens(line: str) -> list[str]:
    # Keep words and punctuation as separate tokens so "may;" vs "shall;" marks
    # only the changed word. Whitespace is implicit (re-join with spaces).
    return re.findall(r"\w+|[^\w\s]", line)


def inline_diff(old_line: str, new_line: str) -> list[dict[str, str]]:
    """Word-level diff between two lines → ordered tokens tagged
    'equal' | 'delete' | 'insert'. Used to render redline within a changed line.
    """
    a = _word_tokens(old_line)
    b = _word_tokens(new_line)
    tokens: list[dict[str, str]] = []
    for tag, i1, i2, j1, j2 in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag == "equal":
            tokens.append({"op": "equal", "text": " ".join(a[i1:i2])})
        else:
            if i1 != i2:
                tokens.append({"op": "delete", "text": " ".join(a[i1:i2])})
            if j1 != j2:
                tokens.append({"op": "insert", "text": " ".join(b[j1:j2])})
    return tokens


def diff_texts(old: str, new: str) -> dict[str, Any]:
    """Structured redline between two bill texts.

    Returns::

        {
          "summary": {"added": int, "removed": int, "changed": int,
                       "unchanged": int, "changed_pct": float},
          "segments": [
            {"op": "equal"|"insert"|"delete"|"replace",
             "old_lines": [...], "new_lines": [...],
             # present only for "replace" when old/new line counts match:
             "inline": [[token, ...], ...]},
            ...
          ]
        }

    `segments` covers the whole document in order (including unchanged
    stretches) so a client can render the full text with changes marked.
    """
    a = normalize_lines(old)
    b = normalize_lines(new)
    matcher = SequenceMatcher(None, a, b, autojunk=False)

    segments: list[dict[str, Any]] = []
    added = removed = changed = unchanged = 0

    for tag, i1, i2, j1, j2 in matcher.get_opcodes():
        old_lines = a[i1:i2]
        new_lines = b[j1:j2]
        seg: dict[str, Any] = {
            "op": tag,
            "old_lines": old_lines,
            "new_lines": new_lines,
        }
        if tag == "equal":
            unchanged += len(old_lines)
        elif tag == "insert":
            added += len(new_lines)
        elif tag == "delete":
            removed += len(old_lines)
        elif tag == "replace":
            changed += max(len(old_lines), len(new_lines))
            # Pair lines positionally for inline word-diff when the block is a
            # clean 1:1 (or n:n) edit; otherwise leave it as a block replace.
            if len(old_lines) == len(new_lines):
                seg["inline"] = [
                    inline_diff(o, n)
                    for o, n in zip(old_lines, new_lines, strict=True)
                ]
        segments.append(seg)

    total_changed = added + removed + changed
    denom = unchanged + total_changed
    changed_pct = round(100.0 * total_changed / denom, 1) if denom else 0.0

    return {
        "summary": {
            "added": added,
            "removed": removed,
            "changed": changed,
            "unchanged": unchanged,
            "changed_pct": changed_pct,
        },
        "segments": segments,
    }
