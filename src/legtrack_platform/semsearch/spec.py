"""The embedding contract for semantic search — model, prefixes, normalization,
chunking. Query and corpus MUST use the same model AND the same text
transforms, so every rule lives here and is mirrored byte-for-byte by:

  - modules/media/src/legtrack_media/semsearch/spec.py  (transcript side)
  - infrastructure/samson-indexer/indexer.py            (the GPU indexer)

Change one, change all three, then re-embed the corpus (the `model` column
keys every row, so a bumped model name re-indexes cleanly side-by-side).

Model choice (2026-07-06 proof, see specs/omni-semantic-search.md): local
`snowflake-arctic-embed2` on Samson — best relevant-vs-irrelevant score
separation of the four candidates on the real 2025R corpus. Two proof
lessons encoded here: ALL-CAPS ArkLeg titles must be case-normalized before
embedding (raw caps wrecked ranking), and arctic expects a `query: ` prefix
on queries and NO prefix on documents.
"""

from __future__ import annotations

import hashlib
import re
from itertools import pairwise

EMBED_DIMS = 1024
DEFAULT_EMBED_MODEL = "snowflake-arctic-embed2"

# Per-model task prefixes (ollama serves the raw model; prefixes are on us).
QUERY_PREFIXES: dict[str, str] = {
    "snowflake-arctic-embed2": "query: ",
    "nomic-embed-text": "search_query: ",
}
DOCUMENT_PREFIXES: dict[str, str] = {
    "snowflake-arctic-embed2": "",
    "nomic-embed-text": "search_document: ",
}

# Longest text ever sent to the embedder (chars). Arctic handles 8k tokens;
# 8000 chars stays comfortably under that with any tokenizer.
MAX_DOC_CHARS = 8000

# Version-text chunking. ~4k chars ≈ a page and a half of bill text — small
# enough that a hit pins a meaningful passage, large enough for context.
CHUNK_CHARS = 4000
CHUNK_OVERLAP = 400
# Safety cap: a monster appropriations bill embeds its first ~480k chars.
MAX_CHUNKS_PER_DOC = 120

# Bill version text is chunked by SECTION, packed up to BILL_CHUNK_CHARS, so a
# hit lands on one provision instead of a page and a half (2026-11-19 proof:
# 4k windows blurred multi-topic bills). A section longer than that is cut
# into overlapping windows.
BILL_CHUNK_CHARS = 1500
BILL_CHUNK_OVERLAP = 150
_SECTION_START = re.compile(r"(?=\bSECTION\s+\d+\.)")

# Summary text on a bill card is capped so it cannot drown the title.
CARD_SUMMARY_CHARS = 1200


def query_prefix(model: str) -> str:
    return QUERY_PREFIXES.get(model, "")


def document_prefix(model: str) -> str:
    return DOCUMENT_PREFIXES.get(model, "")


def smart_case(text: str) -> str:
    """ALL-CAPS ArkLeg legalese → sentence case. Proof-measured: raw caps
    collapse ranking quality (embedding models read caps as shouting/noise)."""
    t = text.strip()
    if t.isupper():
        return t.capitalize()
    return t


def bill_title_content(
    measure: str,
    title: str,
    subtitle: str | None,
    sponsor: str | None = None,
    summary: list[str] | None = None,
) -> str:
    """The exact text embedded for a bill's `title` row: the bill "card".

    Number, title and subtitle, then the lead sponsor and the bill's cited
    summary sentences when they exist. The summary only steers matching (a
    title like "To amend the law concerning higher education" says nothing
    about foreign gifts); search never shows it, the hit shows the title."""
    content = f"{measure}: {smart_case(title)}"
    if subtitle and subtitle.strip() and subtitle.strip() != title.strip():
        content += f"\n{smart_case(subtitle)}"
    if sponsor and sponsor.strip():
        content += f"\nSponsor: {sponsor.strip()}"
    if summary:
        body = " ".join(s.strip() for s in summary if s and s.strip())
        if body:
            content += f"\n{body[:CARD_SUMMARY_CHARS]}"
    return content[:MAX_DOC_CHARS]


def agenda_content(body: str) -> str:
    """Agenda/document/local-item text → the exact text that gets chunked and
    embedded. Line-wise smart_case: agenda PDFs and committee names mix
    ALL-CAPS headings with normal prose, so whole-text smart_case would leave
    the caps lines raw (the proof lesson applies per line).

    Length-preserving on purpose (lines are re-cased, never stripped or
    re-joined differently), so a matched chunk's offset in this text is also
    its offset in `body.strip()`. Global search cuts its snippet from the
    source text at that offset, so users see verbatim text."""
    return "\n".join(
        line.capitalize() if line.isupper() else line
        for line in body.strip().split("\n")
    )


def chunk_text(
    text: str, size: int = CHUNK_CHARS, overlap: int = CHUNK_OVERLAP
) -> list[str]:
    """Split text into overlapping chunks, preferring paragraph and sentence
    boundaries near the cut point. Deterministic — the sha of each chunk is
    the change-detection key. Agendas and documents use the defaults."""
    t = text.strip()
    if not t:
        return []
    if len(t) <= size:
        return [t]
    chunks: list[str] = []
    start = 0
    while start < len(t) and len(chunks) < MAX_CHUNKS_PER_DOC:
        end = min(start + size, len(t))
        if end < len(t):
            # Prefer to cut at a paragraph break, then a sentence end, inside
            # the last 20% of the window.
            window = t[start:end]
            floor = int(size * 0.8)
            cut = window.rfind("\n\n", floor)
            if cut == -1:
                cut = window.rfind(". ", floor)
            if cut != -1:
                end = start + cut + 1
        chunks.append(t[start:end].strip())
        if end >= len(t):
            break
        start = max(end - overlap, start + 1)
    return [c for c in chunks if c]


def chunk_bill_text(text: str) -> list[str]:
    """Bill version text -> section-aligned chunks. Consecutive short sections
    are packed together up to BILL_CHUNK_CHARS; a long one is windowed with
    chunk_text. Every chunk is a verbatim slice of the stripped text, so a
    chunk is also the snippet a reader sees."""
    t = text.strip()
    if not t:
        return []
    cuts = sorted({0, *(m.start() for m in _SECTION_START.finditer(t)), len(t)})
    spans = [(a, b) for a, b in pairwise(cuts) if t[a:b].strip()]
    chunks: list[str] = []
    run: tuple[int, int] | None = None  # packed sections not yet emitted

    def flush() -> None:
        nonlocal run
        if run is not None:
            chunks.append(t[run[0] : run[1]].strip())
            run = None

    for a, b in spans:
        if b - a > BILL_CHUNK_CHARS:
            flush()
            chunks.extend(chunk_text(t[a:b], BILL_CHUNK_CHARS, BILL_CHUNK_OVERLAP))
        elif run is not None and b - run[0] <= BILL_CHUNK_CHARS:
            run = (run[0], b)
        else:
            flush()
            run = (a, b)
    flush()
    return [c for c in chunks if c][:MAX_CHUNKS_PER_DOC]


def content_sha(content: str) -> str:
    return hashlib.sha256(content.encode("utf-8")).hexdigest()


def to_vector_literal(embedding: list[float]) -> str:
    """pgvector text-input form — bound as a string param and CAST in SQL,
    which avoids registering an asyncpg codec for the vector type."""
    return "[" + ",".join(f"{x:.8g}" for x in embedding) + "]"
