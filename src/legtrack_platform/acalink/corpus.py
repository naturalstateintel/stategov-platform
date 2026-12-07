"""Current Arkansas Code statute text, fetched and annotation-stripped.

Source of record is the PUBLIC-DOMAIN Arkansas Code (statutory text is not
copyrightable per Georgia v. Public.Resource.Org, 2020):

- Primary: UniCourt's cic-code-ar structured HTML, release r78 (2020-11-06),
  one file per title. Clean for ~all titles EXCEPT the HTML transform dropped
  the statutory bodies for most of Title 26 (Taxation).
- Fallback: the original public-domain RTF the HTML was transformed from
  (archive.org/download/gov.ar.code, same r78 release), which DOES contain the
  Title 26 bodies. We recover ~99% of the Title 26 sections the HTML is missing.

LICENSING GUARDRAIL (load-bearing): we keep ONLY statutory text and drop every
annotation block (History, Case Notes, Research References, Publisher's Notes,
A.C.R.C. Notes, Cross References, Effective Dates). Those are the copyrighted
LexisNexis works-for-hire. Stripping is FAIL-CLOSED: if a section cannot be
cleanly separated from its annotations, we store nothing (status='strip_failed')
rather than risk shipping copyrighted text.

STALENESS: the r78 edition is statute as of ~Nov 2020. Every Section carries its
edition so callers can surface "statute as of {edition}" and never present
5-year-old text as today's law.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from bs4 import BeautifulSoup, NavigableString, Tag

EDITION = "cic-code-ar r78 (2020-11-06)"
EDITION_LABEL = "Arkansas Code as of the ~Nov 2020 public-domain edition"

_HTML_BASE = (
    "https://raw.githubusercontent.com/UniCourt/cic-code-ar/main"
    "/transforms/ar/ocar/r78"
)
_RTF_BASE = "https://archive.org/download/gov.ar.code/release78.2020.11.06"


def html_url(title: int) -> str:
    return f"{_HTML_BASE}/gov.ar.code.title.{title:02d}.html"


def rtf_url(title: int) -> str:
    return f"{_RTF_BASE}/gov.ar.code.title.{title:02d}.rtf"


def source_anchor_url(citation: str) -> str:
    """Deep link into the SAME public-domain edition the text was read from.

    cic-code-ar anchors are `t{TT}c{CC}s{citation}`; we know title + chapter from
    the citation. Never a LexisNexis-portal link (its ToU forbids deep-linking).
    """
    t, c, _s = citation.split("-")
    return (
        "https://unicourt.github.io/cic-code-ar/transforms/ar/ocar/r78/"
        f"gov.ar.code.title.{int(t):02d}.html#t{int(t):02d}c{int(c):02d}s{citation}"
    )


@dataclass(frozen=True)
class Section:
    citation: str
    title: int
    heading: str
    text: str  # statutory body only, annotations stripped; "" if none usable
    status: str  # active|repealed|stub_no_text|strip_failed
    source: str  # html|rtf
    edition: str = EDITION

    @property
    def has_text(self) -> bool:
        return self.status == "active" and bool(self.text)


# ---------------------------------------------------------------------------
# HTML parsing (cic-code-ar structured HTML)
# ---------------------------------------------------------------------------

_SECID = re.compile(
    r"^t(\d+)c[0-9A-Za-z.]+s(\d{1,2}-\d{1,3}[A-Za-z]?-\d{1,4}[A-Za-z0-9.]*)$"
)
# annotation labels, matched when they LEAD a paragraph in bold
_ANNO_BOLD = {
    "publisher's notes", "publishers notes", "a.c.r.c. notes", "acrc notes",
    "case notes", "research references", "history", "amendments",
    "cross references", "cross-references", "effective dates", "effective date",
    "delayed effective dates", "preambles", "preamble", "code commission notes",
    "compiler's notes", "u.s. code", "meaning of this act", "meaning of",
}
# distinctive multi-word labels safe to match as PLAIN (un-bolded) leading text,
# which is how annotations appear on repealed/reserved sections
_ANNO_PLAIN = (
    "publisher's notes.", "publishers notes.", "a.c.r.c. notes.", "acrc notes.",
    "case notes", "research references", "cross references.", "cross-references.",
    "effective dates.", "delayed effective dates.", "code commission notes.",
    "compiler's notes.", "u.s. code.",
)
_STRUCT_LEAD = re.compile(r"^(chapter|subchapter|subtitle|title|part|subpart)\b", re.I)
_REPEALED = re.compile(r"\[(repealed|transferred|repealed and reenacted|reserved|omitted)", re.I)
# tokens that must never survive in stored statute text (fail-closed backstop)
_LEAK_TOKENS = (
    "Case Notes", "Research References", "Publisher's Notes", "A.C.R.C.",
    "RESEARCH REFERENCES", "CASE NOTES", "Am. Jur.", "C.J.S.",
    "U. Ark. Little Rock L.", "Cross References.",
)
_BLOCK = {"h1", "h2", "h3", "h4", "h5", "h6", "p", "ol", "ul", "blockquote", "table"}


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", s.strip().lower())


def _walk_blocks(el: Tag, out: list[Tag]) -> None:
    """Emit block-level elements in document order, skipping <nav> (TOC) subtrees
    and not descending into emitted blocks (so nested <li> aren't double-counted).
    """
    for child in el.children:
        if not isinstance(child, Tag):
            continue
        if child.name == "nav":
            continue
        if child.name in _BLOCK:
            out.append(child)
        else:
            _walk_blocks(child, out)


def _leading_bold_label(el: Tag) -> str | None:
    for c in el.children:
        if isinstance(c, NavigableString):
            if c.strip():
                return None  # text before any bold => not a bold-led label
            continue
        if isinstance(c, Tag):
            return _norm(c.get_text()).rstrip(".") if c.name == "b" else None
    return None


def _kind(el: Tag) -> str:
    name = el.name
    if name == "h3":
        if _SECID.match(el.get("id") or ""):
            return "SECTION"
        return "STRUCT" if _STRUCT_LEAD.match(_norm(el.get_text())) else "OTHERHEAD"
    if name in ("h1", "h2"):
        return "STRUCT"
    if name in ("h4", "h5", "h6"):
        return "ANNO"
    lt = _norm(el.get_text())
    if _STRUCT_LEAD.match(lt):
        return "STRUCT"
    if _leading_bold_label(el) in _ANNO_BOLD:
        return "ANNO"
    if any(lt.startswith(lbl) for lbl in _ANNO_PLAIN):
        return "ANNO"
    return "STATUTE"


def _clean_text(parts: list[str]) -> str:
    joined = "\n".join(p.strip() for p in parts if p.strip())
    return re.sub(r"[ \t]+", " ", joined).strip()


def parse_title_html(html: str) -> dict[str, Section]:
    """Parse a cic-code-ar title HTML file into {citation: Section}."""
    soup = BeautifulSoup(html, "html.parser")
    root = soup.body or soup
    blocks: list[Tag] = []
    _walk_blocks(root, blocks)
    classified = [(b, _kind(b)) for b in blocks]
    n = len(classified)
    out: dict[str, Section] = {}
    i = 0
    while i < n:
        block, kind = classified[i]
        if kind != "SECTION":
            i += 1
            continue
        m = _SECID.match(block.get("id") or "")
        title, citation = int(m.group(1)), m.group(2)
        bold = block.find("b")
        heading = (bold.get_text() if bold else block.get_text()).strip()
        repealed = bool(_REPEALED.search(heading))
        parts: list[str] = []
        j = i + 1
        while j < n:
            b2, k2 = classified[j]
            if k2 in ("SECTION", "STRUCT", "ANNO", "OTHERHEAD"):
                break
            if k2 == "STATUTE":
                parts.append(b2.get_text())
            j += 1
        text = _clean_text(parts)
        if repealed:
            text, status = "", "repealed"
        elif text and any(tok in text for tok in _LEAK_TOKENS):
            text, status = "", "strip_failed"  # fail-closed
        elif not text:
            status = "stub_no_text"
        else:
            status = "active"
        prev = out.get(citation)
        if prev is None or (not prev.text and text):
            out[citation] = Section(
                citation=citation, title=title, heading=heading,
                text=text, status=status, source="html",
            )
        i = j
    return out


# ---------------------------------------------------------------------------
# RTF fallback (original public-domain RTF; recovers Title 26 bodies)
# ---------------------------------------------------------------------------

_RTF_ANNO_END = re.compile(
    r"\n\s*(History|A\.C\.R\.C\. Notes|Amendments|Publisher|Effective Dates|"
    r"Cross References|Case Notes|Research References|Compiler)\b"
)


def _dertf(raw: str) -> str:
    # paragraph markers first (\par and \pard together, so no stray "d" leaks)
    s = re.sub(r"\\pard?\b", " \x00 ", raw)
    s = re.sub(r"\\line\b", " \x00 ", s)
    s = re.sub(r"\\'[0-9a-fA-F]{2}", "", s)  # hex-escaped chars
    s = re.sub(r"\\[a-zA-Z]+-?\d* ?", "", s)  # control words
    # Group braces are token boundaries: turn them into spaces so an RTF bookmark
    # name does not get glued to the heading ("26-52-302}{...26-52-302. Title").
    s = s.replace("{", " ").replace("}", " ")
    # RTF source wraps lines; a raw newline mid-token joins, between tokens => space
    s = re.sub(r"(?<=\S)\n(?=\S)", "", s)
    s = re.sub(r"\s*\n\s*", " ", s)
    s = s.replace("\x00", "\n")
    return re.sub(r"[ \t]+", " ", s)


def parse_title_rtf(rtf: str, *, want: set[str] | None = None) -> dict[str, Section]:
    """Recover sections from the original RTF. The RTF marks the start of each
    statutory body with a literal 'Text' label after the heading. We capture from
    'Text' to the first annotation label. If `want` is given, only those citations
    are extracted (cheaper than the whole title).
    """
    flat = _dertf(rtf)
    out: dict[str, Section] = {}
    # heading: "T-C-S. Capitalized title." possibly followed by a 'Text' marker
    for m in re.finditer(r"\b(\d{1,2}-\d{1,3}-\d{1,4})\.\s+[A-Z]", flat):
        citation = m.group(1)
        if want is not None and citation not in want:
            continue
        if citation in out:
            continue
        seg = flat[m.start() : m.start() + 6000]
        # require the 'Text' body marker close to the heading
        tm = re.search(r"\bText\b", seg[:160])
        if not tm:
            continue
        # the heading sits between "{citation}. " and the 'Text' marker
        heading = re.sub(
            r"^\s*" + re.escape(citation) + r"\.\s*", "", seg[: tm.start()]
        ).strip().rstrip(".").strip()
        body = seg[tm.end() :]
        end = _RTF_ANNO_END.search(body)
        text = re.sub(r"\n{2,}", "\n", body[: end.start()] if end else body).strip()
        if not text or any(tok in text for tok in _LEAK_TOKENS):
            continue
        title = int(citation.split("-")[0])
        out[citation] = Section(
            citation=citation, title=title, heading=heading, text=text,
            status="active", source="rtf",
        )
    return out
