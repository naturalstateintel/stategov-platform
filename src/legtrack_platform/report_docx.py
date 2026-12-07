"""Client reports as files: Word (.docx) and plain text.

A report here is plain text: a title, a subtitle line and sections of
`{"heading", "text"}`. Paragraphs are separated by a blank line, a single
newline is a line break, and a line that is only an `https://` address becomes
a link.

Word export has two shapes:

- With the organization's own template (an uploaded .docx), the template's
  body is replaced by the report and everything else in the package is kept:
  page size and margins, first-page and later-page headers and footers, the
  letterhead images and the styles. Ported from the earlier app's report export
  (earlier app apps/api/src/report-export.ts, `reportDocx`).
- Without one, a plain letter-size document.

Templates are checked on upload (`check_template`): a real .docx package, not
macro-enabled, of bounded size, with a body and a page setup.
"""

from __future__ import annotations

import io
import re
import zipfile
from dataclasses import dataclass, field

TEMPLATE_MAX_BYTES = 4_000_000
# Unpacked size and entry count caps, so an upload cannot be a zip bomb.
TEMPLATE_MAX_UNPACKED = 40_000_000
TEMPLATE_MAX_ENTRIES = 400

_MAIN_PART = "word/document.xml"
_RELS_PART = "word/_rels/document.xml.rels"
_HYPERLINK_TYPE = "http://schemas.openxmlformats.org/officeDocument/2006/relationships/hyperlink"
_R_NS = "http://schemas.openxmlformats.org/officeDocument/2006/relationships"
_URL_LINE = re.compile(r"^https://\S+$")
# Characters XML 1.0 does not allow at all.
_BAD_XML = re.compile("[\x00-\x08\x0b\x0c\x0e-\x1f\ufffe\uffff]")


class TemplateError(ValueError):
    """The upload is not a usable Word template. The message is shown to the reader."""


@dataclass
class ReportDoc:
    title: str
    subtitle: str
    sections: list[dict] = field(default_factory=list)


@dataclass
class Block:
    kind: str  # "title" | "subtitle" | "heading" | "para"
    text: str


def blocks(doc: ReportDoc) -> list[Block]:
    out = [Block("title", doc.title)]
    if doc.subtitle.strip():
        out.append(Block("subtitle", doc.subtitle))
    for s in doc.sections:
        text = str(s.get("text") or "").strip()
        if not text:
            continue
        out.append(Block("heading", str(s.get("heading") or "").strip()))
        for para in re.split(r"\n\s*\n", text):
            if para.strip():
                out.append(Block("para", para.strip()))
    return out


def report_text(doc: ReportDoc) -> str:
    """The report as plain text, for any email client or a note."""
    lines: list[str] = []
    for b in blocks(doc):
        if b.kind == "title":
            lines += [b.text, "=" * min(len(b.text), 72), ""]
        elif b.kind == "subtitle":
            lines += [b.text, ""]
        elif b.kind == "heading":
            lines += [b.text.upper(), ""]
        else:
            lines += [b.text, ""]
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Word
# ---------------------------------------------------------------------------


def _x(s: str) -> str:
    s = _BAD_XML.sub("", s)
    return (
        s.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
        .replace("'", "&apos;")
    )


# Sizes are half-points: 36 = 18pt.
_STYLE = {
    "title": {"size": 36, "bold": True, "after": 80},
    "subtitle": {"size": 20, "bold": False, "after": 240},
    "heading": {"size": 26, "bold": True, "after": 100},
    "para": {"size": 21, "bold": False, "after": 140},
}


def _paragraphs(doc: ReportDoc) -> tuple[str, list[str]]:
    """Body XML for the report and the hyperlink relationships it needs."""
    links: list[str] = []
    out: list[str] = []
    for b in blocks(doc):
        st = _STYLE[b.kind]
        keep_next = "<w:keepNext/>" if b.kind in ("title", "heading") else ""
        rpr = f'<w:rPr>{"<w:b/>" if st["bold"] else ""}<w:sz w:val="{st["size"]}"/><w:szCs w:val="{st["size"]}"/></w:rPr>'
        runs: list[str] = []
        for i, line in enumerate(b.text.split("\n")):
            if i:
                runs.append("<w:r><w:br/></w:r>")
            run = f'<w:r>{rpr}<w:t xml:space="preserve">{_x(line)}</w:t></w:r>'
            if _URL_LINE.match(line.strip()):
                rid = f"rIdSgReportLink{len(links) + 1}"
                links.append(
                    f'<Relationship Id="{rid}" Type="{_HYPERLINK_TYPE}" '
                    f'Target="{_x(line.strip())}" TargetMode="External"/>'
                )
                run = f'<w:hyperlink r:id="{rid}">{run}</w:hyperlink>'
            runs.append(run)
        out.append(
            f'<w:p><w:pPr><w:keepLines/>{keep_next}<w:spacing w:after="{st["after"]}"/></w:pPr>'
            f"{''.join(runs)}</w:p>"
        )
    return "".join(out), links


def _unpack(data: bytes) -> list[tuple[zipfile.ZipInfo, bytes]]:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as e:
        raise TemplateError("That file is not a Word document (.docx).") from e
    infos = zf.infolist()
    if len(infos) > TEMPLATE_MAX_ENTRIES or sum(i.file_size for i in infos) > TEMPLATE_MAX_UNPACKED:
        raise TemplateError("That Word file is too large to use as a template.")
    names = {i.filename for i in infos}
    # zipfile reads a repeated name as its last entry, so every copy would
    # count once in the sizes above but unpack the largest. A real package
    # never repeats a part name.
    if len(names) != len(infos):
        raise TemplateError("That file is not a Word document (.docx).")
    if any(n.lower().endswith("vbaproject.bin") for n in names):
        raise TemplateError("Macro-enabled Word files cannot be used. Save it as a plain .docx.")
    if _MAIN_PART not in names or "[Content_Types].xml" not in names:
        raise TemplateError("That file is not a Word document (.docx).")
    out: list[tuple[zipfile.ZipInfo, bytes]] = []
    total = 0
    try:
        for i in infos:
            # Read the entry itself, never by name, and no more than it declares.
            with zf.open(i) as f:
                b = f.read(i.file_size + 1)
            if len(b) != i.file_size:
                raise TemplateError("That Word file could not be read.")
            total += len(b)
            if total > TEMPLATE_MAX_UNPACKED:
                raise TemplateError("That Word file is too large to use as a template.")
            out.append((i, b))
    except (zipfile.BadZipFile, RuntimeError, OSError) as e:
        raise TemplateError("That Word file could not be read.") from e
    return out


def _whole_name(xml: str, i: int, tag: str) -> bool:
    nxt = xml[i + len(tag) : i + len(tag) + 1]
    return not nxt or not (nxt.isalnum() or nxt in "_-.:")


def _rfind_tag(xml: str, tag: str) -> int:
    """Start of the last `<tag` as a whole name (so not `<w:sectPrChange`), or -1."""
    end = len(xml)
    while (i := xml.rfind(tag, 0, end)) >= 0:
        if _whole_name(xml, i, tag):
            return i
        end = i
    return -1


def _find_tag(xml: str, tag: str) -> int:
    """Start of the first `<tag` as a whole name, or -1."""
    start = 0
    while (i := xml.find(tag, start)) >= 0:
        if _whole_name(xml, i, tag):
            return i
        start = i + 1
    return -1


def _last_sect_pr(xml: str) -> str | None:
    """The document's own page setup: the last sectPr, which sits at the end of the body.

    A linear scan from the end. A regex here rescanned the rest of the document
    from every unclosed `<w:sectPr`, which is quadratic in a hostile template."""
    start = _rfind_tag(xml, "<w:sectPr")
    if start < 0:
        return None
    tag_end = xml.find(">", start)
    if tag_end < 0:
        return None
    if xml[tag_end - 1] == "/":
        return xml[start : tag_end + 1]
    close = xml.find("</w:sectPr>", tag_end)
    return xml[start : close + len("</w:sectPr>")] if close >= 0 else None


def _has_body(xml: str) -> bool:
    """A `<w:body ...>` start tag with a `</w:body>` after it, found in linear time."""
    start = _find_tag(xml, "<w:body")
    tag_end = xml.find(">", start) if start >= 0 else -1
    return tag_end >= 0 and xml.rfind("</w:body>") > tag_end


def check_template(data: bytes) -> None:
    """Raises TemplateError unless `data` is a .docx this module can fill."""
    if len(data) > TEMPLATE_MAX_BYTES:
        raise TemplateError("Word templates must be 4 MB or smaller.")
    parts = dict((i.filename, b) for i, b in _unpack(data))
    types = parts["[Content_Types].xml"].decode("utf-8", "replace")
    if "macroEnabled" in types:
        raise TemplateError("Macro-enabled Word files cannot be used. Save it as a plain .docx.")
    xml = parts[_MAIN_PART].decode("utf-8", "replace")
    if not re.search(r"<w:body\b", xml) or _last_sect_pr(xml) is None:
        raise TemplateError("That Word file has no page setup. Save it from Word and try again.")


def fill_template(template: bytes, doc: ReportDoc) -> bytes:
    """The template package with its body replaced by the report."""
    entries = _unpack(template)
    parts = {i.filename: b for i, b in entries}
    xml = parts[_MAIN_PART].decode("utf-8")
    sect = _last_sect_pr(xml)
    if sect is None or not _has_body(xml):
        raise TemplateError("The Word template has no page setup.")
    # Word tolerates interleaved header and footer references; other readers
    # can lose the later-page header. Keep the schema's order: headers, then footers.
    # [^<>]: a run of unclosed starts must not each scan to a distant "/>".
    headers = re.findall(r"<w:headerReference\b[^<>]*/>", sect)
    footers = re.findall(r"<w:footerReference\b[^<>]*/>", sect)
    if not sect.endswith("/>"):
        sect = re.sub(r"<w:(?:header|footer)Reference\b[^<>]*/>", "", sect)
        sect = re.sub(
            r"(<w:sectPr\b[^>]*>)", lambda m: m.group(1) + "".join(headers + footers), sect, count=1
        )
    body, links = _paragraphs(doc)
    xml = re.sub(
        r"(<w:body\b[^>]*>)[\s\S]*</w:body>",
        lambda m: f"{m.group(1)}{body}{sect}</w:body>",
        xml,
        count=1,
    )
    if links and "xmlns:r=" not in xml[: xml.find(">", xml.find("<w:document")) + 1]:
        xml = xml.replace("<w:document ", f'<w:document xmlns:r="{_R_NS}" ', 1)
    parts[_MAIN_PART] = xml.encode("utf-8")
    rels = parts.get(_RELS_PART, b"").decode("utf-8") or (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"></Relationships>'
    )
    parts[_RELS_PART] = rels.replace(
        "</Relationships>", "".join(links) + "</Relationships>"
    ).encode("utf-8")
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        seen = set()
        for info, _ in entries:
            zf.writestr(info.filename, parts[info.filename])
            seen.add(info.filename)
        for name, data in parts.items():
            if name not in seen:
                zf.writestr(name, data)
    return out.getvalue()


_W_NS = "http://schemas.openxmlformats.org/wordprocessingml/2006/main"


def plain_docx(doc: ReportDoc) -> bytes:
    """A plain letter-size Word file, for an organization with no template."""
    body, links = _paragraphs(doc)
    document = (
        '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
        f'<w:document xmlns:w="{_W_NS}" xmlns:r="{_R_NS}"><w:body>{body}'
        '<w:sectPr><w:pgSz w:w="12240" w:h="15840"/>'
        '<w:pgMar w:top="1440" w:right="1440" w:bottom="1440" w:left="1440" w:header="720" w:footer="720" w:gutter="0"/>'
        "</w:sectPr></w:body></w:document>"
    )
    parts = {
        "[Content_Types].xml": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types">'
            '<Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/>'
            '<Default Extension="xml" ContentType="application/xml"/>'
            '<Override PartName="/word/document.xml" '
            'ContentType="application/vnd.openxmlformats-officedocument.wordprocessingml.document.main+xml"/>'
            "</Types>"
        ),
        "_rels/.rels": (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            '<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">'
            '<Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="word/document.xml"/>'
            "</Relationships>"
        ),
        _MAIN_PART: document,
        _RELS_PART: (
            '<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
            f'<Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships">{"".join(links)}</Relationships>'
        ),
    }
    out = io.BytesIO()
    with zipfile.ZipFile(out, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in parts.items():
            zf.writestr(name, data)
    return out.getvalue()
