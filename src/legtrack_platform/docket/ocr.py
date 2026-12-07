"""Text extraction for local-body source PDFs.

Two paths:

- ``pdf_text``: the PDF has a text layer (Word/Google Docs exports). We use
  ``pdftotext -layout`` when poppler is installed because it keeps column
  alignment, and fall back to pypdf otherwise.
- ``ocr``: the PDF is scanned images (Russellville council minutes, RSD board
  minutes). We rasterize with ``pdftoppm`` and run ``tesseract`` with TSV
  output, then rebuild reading-order lines ourselves. Tesseract's own layout
  analysis reads a left-margin label column ("Item 3.") as a separate block
  and emits it pages away from the paragraph it labels; merging by vertical
  position puts the label back on the same line as its text.

Both binaries are system packages (poppler-utils, tesseract-ocr). They are not
needed by the API process, only by the docket ingester.
"""

from __future__ import annotations

import csv
import io
import shutil
import subprocess
import tempfile
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path


class OcrUnavailableError(RuntimeError):
    """tesseract or pdftoppm is not installed on this machine."""


@dataclass
class Word:
    text: str
    left: int
    top: int
    width: int
    height: int
    conf: float


@dataclass
class Line:
    page: int
    top: int
    bottom: int
    words: list[Word] = field(default_factory=list)
    # Extent of the first source line, used for merge decisions so a merged
    # line cannot grow and swallow the lines below it.
    anchor_top: int = 0
    anchor_bottom: int = 0

    @property
    def left(self) -> int:
        return min(w.left for w in self.words) if self.words else 0

    @property
    def text(self) -> str:
        return " ".join(w.text for w in sorted(self.words, key=lambda w: w.left))


def pdf_text(pdf_bytes: bytes, last_page: int | None = None) -> str:
    """Text layer of a PDF (up to ``last_page``). Empty string when the PDF has none."""
    if shutil.which("pdftotext"):
        with tempfile.TemporaryDirectory() as tmp:
            src = Path(tmp) / "in.pdf"
            src.write_bytes(pdf_bytes)
            limit = ["-l", str(last_page)] if last_page else []
            out = subprocess.run(
                ["pdftotext", "-layout", *limit, str(src), "-"],
                capture_output=True,
                timeout=120,
                check=False,
            )
            if out.returncode == 0:
                return _clean(out.stdout.decode("utf-8", "replace"))
    from pypdf import PdfReader

    reader = PdfReader(io.BytesIO(pdf_bytes))
    pages = reader.pages[:last_page] if last_page else reader.pages
    return _clean("\n".join((p.extract_text() or "") for p in pages))


def pdf_created_at(pdf_bytes: bytes) -> datetime | None:
    """The PDF's CreationDate metadata, or None when it is missing or unreadable."""
    from pypdf import PdfReader

    try:
        created = PdfReader(io.BytesIO(pdf_bytes)).metadata.creation_date
    except Exception:
        return None
    if created is None or created.tzinfo is None:
        return None
    return created


def has_text_layer(text: str) -> bool:
    return len("".join(text.split())) >= 80


def ocr_available() -> bool:
    return bool(shutil.which("tesseract") and shutil.which("pdftoppm"))


@dataclass
class GrayPage:
    """A rendered page as 8-bit grayscale pixels (row-major, 0 = black)."""

    width: int
    height: int
    data: bytes

    def dark_fraction(self, left: int, top: int, right: int, bottom: int) -> float:
        left, top = max(0, left), max(0, top)
        right, bottom = min(self.width, right), min(self.height, bottom)
        if right <= left or bottom <= top:
            return 0.0
        dark = 0
        for y in range(top, bottom):
            row = self.data[y * self.width + left : y * self.width + right]
            dark += sum(1 for px in row if px < 128)
        return dark / ((right - left) * (bottom - top))


def parse_pgm(raw: bytes) -> GrayPage:
    """Parse a binary (P5) 8-bit PGM, the format ``pdftoppm -gray`` writes."""
    if not raw.startswith(b"P5"):
        raise ValueError("not a binary PGM")
    fields: list[int] = []
    pos = 2
    while len(fields) < 3:
        while raw[pos : pos + 1].isspace():
            pos += 1
        if raw[pos : pos + 1] == b"#":
            pos = raw.index(b"\n", pos) + 1
            continue
        end = pos
        while not raw[end : end + 1].isspace():
            end += 1
        fields.append(int(raw[pos:end]))
        pos = end
    pos += 1  # the single whitespace byte after maxval
    width, height, _maxval = fields
    return GrayPage(width=width, height=height, data=raw[pos : pos + width * height])


@dataclass
class OcrResult:
    lines: list[Line]
    pages: dict[int, GrayPage]

    @property
    def text(self) -> str:
        return lines_to_text(self.lines)


def ocr_pdf(pdf_bytes: bytes, dpi: int = 200) -> OcrResult:
    """OCR every page; return reading-order lines plus the page images.

    The page images are kept so roll-call grids can be read by checking for
    ink in each Yes/No cell, which is far more reliable than tesseract's
    reading of hand-placed "x" marks.
    """
    if not ocr_available():
        raise OcrUnavailableError("tesseract and pdftoppm are required for scanned PDFs")
    lines: list[Line] = []
    pages: dict[int, GrayPage] = {}
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(pdf_bytes)
        subprocess.run(
            ["pdftoppm", "-r", str(dpi), "-gray", str(src), str(Path(tmp) / "p")],
            check=True,
            timeout=600,
            capture_output=True,
        )
        imgs = sorted(Path(tmp).glob("p-*.pgm"))
        for page_no, img in enumerate(imgs, start=1):
            out = subprocess.run(
                ["tesseract", str(img), "stdout", "tsv"],
                capture_output=True,
                timeout=300,
                check=True,
            )
            lines.extend(lines_from_tsv(out.stdout.decode("utf-8", "replace"), page_no))
            pages[page_no] = parse_pgm(img.read_bytes())
    return OcrResult(lines=lines, pages=pages)


def ocr_pdf_lines(pdf_bytes: bytes, dpi: int = 200) -> list[Line]:
    return ocr_pdf(pdf_bytes, dpi).lines


def ocr_pdf_until(
    pdf_bytes: bytes, done: Callable[[str], bool], max_pages: int, dpi: int = 200
) -> str:
    """OCR one page at a time, stopping once ``done`` is true of the text read
    so far or after ``max_pages``. Pages are joined with a form feed, as
    pdftotext's are.

    For long scanned packets where only the first pages (the agenda and the
    previous meeting's minutes) are read. Page images are not kept.
    """
    if not ocr_available():
        raise OcrUnavailableError("tesseract and pdftoppm are required for scanned PDFs")
    pages: list[str] = []
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp) / "in.pdf"
        src.write_bytes(pdf_bytes)
        for page_no in range(1, max_pages + 1):
            prefix = Path(tmp) / f"p{page_no}"
            subprocess.run(
                [
                    *("pdftoppm", "-r", str(dpi), "-gray"),
                    *("-f", str(page_no), "-l", str(page_no), str(src), str(prefix)),
                ],
                timeout=120,
                capture_output=True,
                check=False,
            )
            imgs = sorted(Path(tmp).glob(f"p{page_no}-*.pgm"))
            if not imgs:
                break
            out = subprocess.run(
                ["tesseract", str(imgs[0]), "stdout", "tsv"],
                capture_output=True,
                timeout=300,
                check=True,
            )
            imgs[0].unlink()
            text = lines_to_text(lines_from_tsv(out.stdout.decode("utf-8", "replace"), page_no))
            pages.append(text)
            if done("\f".join(pages)):
                break
    return "\f".join(pages)


def lines_from_tsv(tsv: str, page: int = 1) -> list[Line]:
    """Rebuild visual lines from tesseract TSV.

    Tesseract's own lines are grouped by (block, par, line). We take each of
    those, then merge any whose vertical extents overlap by more than half the
    shorter line, so a margin label and the paragraph line beside it become
    one line ordered left to right.
    """
    raw: dict[tuple[str, str, str], Line] = {}
    reader = csv.DictReader(io.StringIO(tsv), delimiter="\t", quoting=csv.QUOTE_NONE)
    for row in reader:
        if row.get("level") != "5":
            continue
        text = (row.get("text") or "").strip()
        if not text:
            continue
        try:
            w = Word(
                text=text,
                left=int(row["left"]),
                top=int(row["top"]),
                width=int(row["width"]),
                height=int(row["height"]),
                conf=float(row["conf"]),
            )
        except (KeyError, ValueError):
            continue
        key = (row["block_num"], row["par_num"], row["line_num"])
        ln = raw.get(key)
        if ln is None:
            ln = Line(page=page, top=w.top, bottom=w.top + w.height)
            raw[key] = ln
        ln.words.append(w)
        ln.top = min(ln.top, w.top)
        ln.bottom = max(ln.bottom, w.top + w.height)

    merged: list[Line] = []
    for ln in sorted(raw.values(), key=lambda line: (line.top, line.left)):
        target = None
        for cand in merged[-6:]:
            overlap = min(cand.anchor_bottom, ln.bottom) - max(cand.anchor_top, ln.top)
            shorter = min(cand.anchor_bottom - cand.anchor_top, ln.bottom - ln.top) or 1
            if overlap / shorter > 0.5:
                target = cand
                break
        if target is None:
            ln.anchor_top, ln.anchor_bottom = ln.top, ln.bottom
            merged.append(ln)
        else:
            target.words.extend(ln.words)
            target.top = min(target.top, ln.top)
            target.bottom = max(target.bottom, ln.bottom)
    for ln in merged:
        ln.words.sort(key=lambda w: w.left)
    return merged


def lines_to_text(lines: list[Line]) -> str:
    return "\n".join(ln.text for ln in lines)


def _clean(text: str) -> str:
    # Zero-width spaces and similar show up in Google Docs exports.
    for ch in ("​", "‌", "‍", "﻿"):
        text = text.replace(ch, "")
    return text.replace("\r\n", "\n")
