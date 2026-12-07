"""Turn a bill's full text into citeable "code context" blocks.

For each Arkansas Code reference in the bill, attach the CURRENT statute text the
bill edits (when available in the public-domain edition), so an AI summary can
explain the real change instead of guessing from the bill paragraph alone.

Honesty rules (trust is the product):
- amend/repeal of an existing section -> attach current statute, or, if the
  edition has no usable text for it, say so plainly. Never invent or show stale
  text as current.
- add_* / prose targets create NEW law -> there is no prior statute; label it so
  and cite the bill, not the code.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from .client import ArkansasCodeCorpus
from .code_diff import CodeDiff, compute_code_diff
from .corpus import EDITION, EDITION_LABEL, source_anchor_url
from .parser import CREATES_NEW, EXPECT_EXISTING, parse_code_refs

# generous per-section cap; the app applies its own grounding-record budget too
CODE_TEXT_CHAR_CAP = 8000
# cap resolved sections per bill so a 69-section recodification can't blow up the
# response; anything beyond is reported as truncated rather than silently dropped.
MAX_RESOLVED_SECTIONS = 25


@dataclass(frozen=True)
class CodeContextBlock:
    bill_section_no: int
    citation: str
    heading: str | None  # the section's caption, e.g. "Additional taxes levied."
    subdivision: str
    operation: str
    ref_state: str  # resolved | unavailable | creates_new
    current_code_text: str | None
    current_code_source: str | None  # html | rtf | None
    # the bill's proposed new statutory text (amend/add). Present even when the
    # current text is unavailable, so the reader can still show what the bill does.
    bill_new_text: str | None
    # a deterministic, fabrication-free plain-English "what changes" line.
    change_summary: str | None
    # the current-vs-proposed redline, or None when there's nothing to diff
    # (repeal, new law, current text unavailable). See code_diff.CodeDiff.
    diff: dict[str, Any] | None
    cite_token: str | None  # [cite:code:T-C-S] when resolved
    source_url: str | None
    edition: str
    note: str | None


def _caption(heading: str | None, citation: str) -> str | None:
    """Clean section caption without the leading "T-C-S." number (the reader shows
    the citation separately). HTML headings carry the number; RTF ones don't.
    """
    h = (heading or "").strip()
    if h.startswith(citation):
        h = h[len(citation):].lstrip(". ").strip()
    return h or None


def _diff_payload(cd: CodeDiff) -> dict[str, Any]:
    """JSON-ready diff for the app reader (the app stays a thin reader)."""
    return {
        "mode": cd.mode,
        "changed_pct": cd.changed_pct,
        "subdivision_anchored": cd.subdivision_anchored,
        "current_compare_text": cd.current_compare_text,
        "added_words": cd.added_words,
        "removed_words": cd.removed_words,
        "current_tokens": (
            [{"op": t.op, "text": t.text} for t in cd.current_tokens]
            if cd.current_tokens is not None
            else None
        ),
        "proposed_tokens": (
            [{"op": t.op, "text": t.text} for t in cd.proposed_tokens]
            if cd.proposed_tokens is not None
            else None
        ),
    }


def _words(n: int) -> str:
    return f"{n} word{'s' if n != 1 else ''}"


def _change_summary(
    operation: str,
    citation: str,
    subdivision: str,
    *,
    ref_state: str,
    diff: CodeDiff | None,
) -> str:
    """Deterministic, grounded plain-English "what changes" line. No LLM, so it
    can never fabricate: every claim is derived from the operation and the diff
    counts of the real texts (trust is the product)."""
    cite = f"§ {citation}{subdivision}"
    if operation == "repeal":
        return f"This bill repeals {cite} in full, striking it from the Arkansas Code."
    if ref_state == "creates_new":
        return (
            "This bill adds new language to the Arkansas Code. There is no prior "
            "statute to compare, so only the proposed text is shown."
        )
    if ref_state == "unavailable":
        return (
            f"This bill amends {cite}, but its current statutory text is not in the "
            f"{EDITION_LABEL}, so only the bill's proposed text is shown (no before/after)."
        )
    verb = "adds a subdivision to" if operation == "add_subdivision" else "amends"
    if diff is None:
        return f"This bill {verb} {cite}."
    if diff.mode == "plain":
        return (
            f"This bill substantially rewrites {cite} (about {diff.changed_pct:.0f}% of "
            "the wording changes). The current and proposed text are shown side by side."
        )
    parts = []
    if diff.added_words:
        parts.append(f"adds {_words(diff.added_words)}")
    if diff.removed_words:
        parts.append(f"strikes {_words(diff.removed_words)}")
    detail = " and ".join(parts) if parts else "makes a minor wording change"
    return f"This bill {verb} {cite}: {detail}. The changed language is highlighted below."


async def build_code_context(
    bill_text: str,
    corpus: ArkansasCodeCorpus,
    *,
    max_resolved: int = MAX_RESOLVED_SECTIONS,
) -> tuple[list[CodeContextBlock], dict]:
    """Return (blocks, meta). `meta` carries counts for honest UI messaging."""
    refs = parse_code_refs(bill_text)

    wanted = {
        r.citation
        for r in refs
        if r.citation and r.form == "section" and r.operation in EXPECT_EXISTING
    }
    sections = await corpus.get_sections(wanted) if wanted else {}

    blocks: list[CodeContextBlock] = []
    resolved_count = 0
    truncated = 0

    for r in refs:
        if r.operation == "no_code_ref":
            continue

        new_text = (r.bill_new_text or None)
        if new_text:
            new_text = new_text[:CODE_TEXT_CHAR_CAP]

        if r.form == "prose" or r.operation in CREATES_NEW:
            blocks.append(
                CodeContextBlock(
                    bill_section_no=r.section_no,
                    citation=r.citation or "",
                    heading=None,
                    subdivision=r.subdivision,
                    operation=r.operation,
                    ref_state="creates_new",
                    current_code_text=None,
                    current_code_source=None,
                    bill_new_text=new_text,
                    change_summary=_change_summary(
                        r.operation, r.citation or "", r.subdivision,
                        ref_state="creates_new", diff=None,
                    ),
                    diff=None,
                    cite_token=None,
                    source_url=None,
                    edition=EDITION,
                    note="New law created by this bill; there is no prior statute. Cite the bill, not the code.",
                )
            )
            continue

        # amend / repeal / add_subdivision of an existing section
        sec = sections.get(r.citation)
        if sec and sec.has_text:
            if resolved_count >= max_resolved:
                truncated += 1
                continue
            resolved_count += 1
            current_text = sec.text[:CODE_TEXT_CHAR_CAP]
            is_repeal = r.operation == "repeal"
            # Repeals carry no new text, so there's nothing to redline; otherwise
            # diff current-vs-proposed (subdivision-scoped, suppression-gated).
            cd = (
                None
                if is_repeal
                else compute_code_diff(current_text, new_text, r.subdivision)
            )
            verb = "being repealed by" if is_repeal else "amended by"
            blocks.append(
                CodeContextBlock(
                    bill_section_no=r.section_no,
                    citation=r.citation,
                    heading=_caption(sec.heading, r.citation),
                    subdivision=r.subdivision,
                    operation=r.operation,
                    ref_state="resolved",
                    current_code_text=current_text,
                    current_code_source=sec.source,
                    bill_new_text=None if is_repeal else new_text,
                    change_summary=_change_summary(
                        r.operation, r.citation, r.subdivision,
                        ref_state="resolved", diff=cd,
                    ),
                    diff=_diff_payload(cd) if cd else None,
                    cite_token=f"[cite:code:{r.citation}]",
                    source_url=source_anchor_url(r.citation),
                    edition=EDITION,
                    note=(
                        f"Current Arkansas Code Sec. {r.citation}"
                        + (f"{r.subdivision}" if r.subdivision else "")
                        + f", {verb} this bill. Statutory text shown is from the {EDITION_LABEL}."
                    ),
                )
            )
        else:
            blocks.append(
                CodeContextBlock(
                    bill_section_no=r.section_no,
                    citation=r.citation,
                    heading=None,
                    subdivision=r.subdivision,
                    operation=r.operation,
                    ref_state="unavailable",
                    current_code_text=None,
                    current_code_source=None,
                    bill_new_text=None if r.operation == "repeal" else new_text,
                    change_summary=_change_summary(
                        r.operation, r.citation, r.subdivision,
                        ref_state="unavailable", diff=None,
                    ),
                    diff=None,
                    cite_token=None,
                    source_url=None,
                    edition=EDITION,
                    note=(
                        f"Arkansas Code Sec. {r.citation} is {r.operation}ed by this bill, but its "
                        f"current text is not available in the {EDITION_LABEL} "
                        "(section added or substantially revised after that edition). "
                        "The bill's proposed text is shown; the prior statute is not, "
                        "to avoid presenting outdated or missing text as current law."
                    ),
                )
            )

    meta = {
        "edition": EDITION,
        "refs_total": sum(1 for r in refs if r.operation != "no_code_ref"),
        "resolved": resolved_count,
        "unavailable": sum(1 for b in blocks if b.ref_state == "unavailable"),
        "creates_new": sum(1 for b in blocks if b.ref_state == "creates_new"),
        "truncated": truncated,
    }
    return blocks, meta
