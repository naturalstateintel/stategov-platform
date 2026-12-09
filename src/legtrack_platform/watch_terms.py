"""Watch-list keyword matching: generic words need context.

A watch list's keywords match bill titles as whole words. Some single words are
in so many unrelated titles that alone they say nothing about the list's topic:
"exemptions" from a records list matched a sales-tax exemption for farm
equipment. Such a generic word counts only beside context, another of the
list's keywords that is not generic matching the same text. A list whose
keywords are all generic keeps them as typed (the person chose them alone).

Phrases ("public records exemptions") are never generic: the whole phrase must
match, which is its own context.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# Lowercase, singular and plural. Words that turn up across every policy area.
GENERIC_TERMS = frozenset(
    {
        "act", "acts", "agency", "agencies", "amendment", "amendments", "board", "boards",
        "code", "commission", "commissions", "credit", "credits", "department",
        "departments", "exempt", "exemption", "exemptions", "fee", "fees", "fund", "funds",
        "funding", "grant", "grants", "information", "law", "laws", "office", "offices",
        "procedure", "procedures", "process", "program", "programs", "provision",
        "provisions", "regulation", "regulations", "report", "reports", "requirement",
        "requirements", "rule", "rules", "service", "services", "standard", "standards",
        "state", "tax", "taxes", "use",
    }
)


def norm(term: str | None) -> str:
    return re.sub(r"\s+", " ", (term or "").strip().lower())


def is_generic(term: str | None) -> bool:
    t = norm(term)
    return bool(t) and " " not in t and t in GENERIC_TERMS


def _hit(text: str, term: str) -> bool:
    t = norm(term)
    return bool(t) and re.search(rf"(?<![a-z0-9]){re.escape(t)}(?![a-z0-9])", text) is not None


def context_ok(text: str | None, matched: str | None, terms: Iterable[str]) -> bool:
    """True when a hit on `matched` in `text` counts for a list keyed on `terms`."""
    if not is_generic(matched):
        return True
    specific = [t for t in terms if norm(t) and not is_generic(t)]
    if not specific:
        return True
    hay = norm(text)
    return any(_hit(hay, t) for t in specific)


def generic_sql(term_expr: str) -> str:
    """SQL predicate: is the watch term `term_expr` (an expression this code
    writes, never user input) a generic single word?"""
    words = ", ".join(f"'{w}'" for w in sorted(GENERIC_TERMS))
    return f"(lower(btrim({term_expr})) IN ({words}))"
