"""Discover official Arkansas fiscal statements and extract their reported impact."""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
import textwrap
import time
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from datetime import date, datetime
from urllib.parse import parse_qs, quote, unquote, urlencode, urljoin, urlsplit
from uuid import UUID

import httpx
from bs4 import BeautifulSoup
from sqlalchemy import case, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import session_scope
from ..models import Bill, BillFiscalImpact, Session
from . import arkleg_ftp
from .agenda_pdf_extractor import extract_text
from .alert_events import emit_fiscal_impact_events
from .arkleg_bill_pdf import is_real_pdf
from .arkleg_versions import is_bill_number, is_session_code, mlsd_time
from .version_identity import biennium_session

logger = logging.getLogger(__name__)
ORIGIN = "https://arkleg.state.ar.us"
TITLE = "Fiscal Impact Statement"
_BATCH = 40
# A restart costs a repeat probe. File identity and alert history live in Postgres.
_last_checked: dict[UUID, float] = {}
_FISCAL = re.compile(r"fiscal[\s_+-]*(?:impact|note)", re.I)
_AGENCIES = (
    (
        "Department of Finance and Administration",
        r"Department of Finance and Administration|\bDFA(?=\d|\b)",
    ),
    ("Bureau of Legislative Research", r"Bureau of Legislative Research|\bBLR(?=\d|\b)"),
    ("Department of Education", r"Department of Education|\bADE(?=\d|\b)"),
)
_DATE = re.compile(
    r"\b(?:\d{4}-\d{2}-\d{2}|\d{1,2}/\d{1,2}/\d{4}|"
    r"(?:Jan\w*|Feb\w*|Mar\w*|Apr\w*|May|Jun\w*|Jul\w*|Aug\w*|Sep\w*|Oct\w*|Nov\w*|Dec\w*) "
    r"\d{1,2},? \d{4})\b",
    re.I,
)


@dataclass(frozen=True)
class Filing:
    source_key: str
    pdf_url: str
    agency: str | None = None
    posted_at: date | None = None
    modified_at: datetime | None = None  # FTPS listing timestamp, never the publication date


def _agency(value: str) -> str | None:
    # Prefer the letterhead at the start of the document over agencies
    # mentioned later in the bill description.
    matches = [
        (m.start(), name) for name, pattern in _AGENCIES if (m := re.search(pattern, value, re.I))
    ]
    if matches:
        return min(matches)[1]
    named = re.search(r"(?im)^\s*(?:agency|prepared by|issued by)\s*:\s*([^\n]{3,100})$", value)
    return named[1].strip() if named else None


def _date(value: str) -> date | None:
    for match in _DATE.finditer(value):
        for fmt in ("%Y-%m-%d", "%m/%d/%Y", "%B %d %Y", "%b %d %Y"):
            try:
                return datetime.strptime(match[0].replace(",", ""), fmt).date()
            except ValueError:
                continue
    return None


def _pdf_link(href: str, page_url: str) -> Filing | None:
    """Normalize both direct PDFs and ArkLeg's FTPDocument archive wrapper."""
    try:
        u = urlsplit(urljoin(page_url, href))
        if (
            u.scheme not in ("http", "https")
            or u.hostname not in ("arkleg.state.ar.us", "www.arkleg.state.ar.us")
            or u.username is not None
            or u.password is not None
            or u.port not in (None, 443)
        ):
            return None
        wrapped = u.path.lower() == "/home/ftpdocument"
        if wrapped:
            paths = parse_qs(u.query).get("path", [])
            if len(paths) != 1:
                return None
            # ArkLeg's HTML renders the space in 'Fiscal Impacts' as a literal +.
            path = paths[0].replace("+", " ")
        else:
            path = unquote(u.path)
    except ValueError:
        return None
    if (
        not path.lower().endswith(".pdf")
        or not path.startswith("/")
        or "//" in path
        or any(part in (".", "..") for part in path.split("/"))
        or re.search(r"[\\%?#\x00-\x1f\x7f]", path)
    ):
        return None
    url = ORIGIN + ("/Home/FTPDocument?" + urlencode({"path": path}) if wrapped else quote(path))
    return Filing(path, url)


def discover_filings(html: str, page_url: str) -> list[Filing]:
    soup = BeautifulSoup(html, "html.parser")
    found: dict[str, Filing] = {}
    for a in soup.select("a[href]"):
        link = _pdf_link(a["href"], page_url)
        if not link:
            continue
        row = a.find_parent(attrs={"role": "row"}) or a.find_parent(["tr", "li", "p"])
        label = " ".join((a.get_text(" ", strip=True), a.get("title", ""), a.get("aria-label", "")))
        context = row.get_text(" ", strip=True) if row else label
        # ArkLeg puts the section heading in the sibling immediately above its
        # ARIA grid. A page-wide previous-heading lookup mislabels footer PDFs.
        grid = a.find_parent(attrs={"role": "grid"}) or a.find_parent("table")
        heading = grid.find_previous_sibling() if grid else None
        if heading and heading.name not in ("h2", "h3", "h4", "h5"):
            heading = heading.find(["h2", "h3", "h4", "h5"])
        section = heading.get_text(" ", strip=True) if heading else ""
        if not _FISCAL.search(" ".join((link.source_key, label, context, section))):
            continue
        found[link.source_key] = Filing(
            link.source_key,
            link.pdf_url,
            _agency(label) or _agency(link.source_key) or _agency(section) or _agency(context),
            _date(context),
        )
    return list(found.values())


def _cost_summary(value: str) -> str | None:
    # The bill description often quotes tax brackets or eligibility amounts.
    # Read the reported impact section before considering any monetary figure.
    heading = re.search(
        r"(?im)^\s*(?:estimated\s+)?(?:fiscal impact(?:\s+(?:summary|on the state))?|"
        r"revenue impact|cost estimate|estimated cost)\s*(?::|\n)",
        value,
    )
    if heading:
        section = re.split(
            r"(?im)^\s*(?:Taxpayer Impact|Resources Required|Time Required|"
            r"Assumptions|Methodology|Rationale|Other Comments|Additional Comments)\b",
            value[heading.end() :],
            maxsplit=1,
        )[0].strip()
        # Do not fold the explanatory assumptions into the reported estimate.
        paragraphs = re.split(r"\n\s*\n|\n\s*\[|\n\s*-{4,}", section)
        first = paragraphs[0]
        for paragraph in paragraphs[1:]:
            if not re.match(r"\s*FY\s*\d{2,4}\b", paragraph, re.I):
                break
            first += " " + paragraph
        lines = [first]
        # BLR sometimes marks Revenue Impact N/A and qualifies the agency's
        # costs under Additional Comments. N/A alone says nothing about cost.
        comment = re.search(r"(?im)^\s*Additional Comments\s*:?\s*\n([^\n]+)", value)
        if comment:
            lines.append(comment[1])
    else:
        lines = [
            line
            for line in value.splitlines()
            if re.search(
                r"fiscal impact|estimated cost|costs? (?:of|increase|decrease)|"
                r"revenue (?:reduction|increase|loss)|one.time|annually|per year",
                line,
                re.I,
            )
        ]
    for line in lines:
        line = " ".join(line.strip(" √•\t\n").split())
        if re.fullmatch(
            r"(?:(?:this bill (?:has|will have|would have)|there (?:is|will be)) )?"
            r"(?:no (?:fiscal |financial )?impact|none)[. ]*",
            line,
            re.I,
        ):
            return "No fiscal impact"
        if re.fullmatch(
            r"(?:undetermined|unknown|(?:the )?(?:fiscal )?impact (?:is unknown|"
            r"cannot be determined)(?: at this time)?)[. ]*",
            line,
            re.I,
        ):
            return "Undetermined"
        if re.search(
            r"\$\s*\d|\b(?:no (?:fiscal |financial )?impact|undetermined|indeterminable|"
            r"cannot be (?:determined|estimated)|no additional costs?|unknown)\b",
            line,
            re.I,
        ):
            return textwrap.shorten(line, width=160, placeholder="…")
    return None


def extract_fields(text: str, filing: Filing) -> tuple[str | None, date | None, str | None]:
    # Only dated document metadata counts. Effective dates in bill prose do not.
    labelled = re.search(
        r"(?im)^\s*(?:date(?: issued| prepared)?|posted(?: on)?|issued|prepared on)"
        r"\s*:\s*([^\n]+)",
        text,
    )
    footer = re.search(r"(?m)^\s*(\d{1,2}/\d{1,2}/\d{4})\s+\d{1,2}:\d\d", text)
    posted = filing.posted_at or (labelled and _date(labelled[1])) or (footer and _date(footer[1]))
    return filing.agency or _agency(text[:1200]), posted, _cost_summary(text)


async def upsert_filing(db: AsyncSession, bill_id: UUID, filing: Filing, pdf: bytes) -> bool:
    text = extract_text(pdf).replace("\x00", "").strip()
    agency, posted, summary = extract_fields(text, filing)
    table = BillFiscalImpact.__table__
    stmt = insert(table).values(
        bill_id=bill_id,
        source_key=filing.source_key,
        title=TITLE,
        agency=agency,
        posted_at=posted,
        cost_summary=summary,
        pdf_url=filing.pdf_url,
        content_hash=hashlib.sha256(pdf).hexdigest(),
        extracted_text=text or None,
    )
    new = stmt.excluded
    values = {
        col: new[col] for col in ("content_hash", "cost_summary", "extracted_text", "pdf_url")
    }
    # A temporary page outage leaves only the FTPS file and the PDF footer.
    # Do not replace an official page issue date with a print date on a rerun.
    posted_at = func.coalesce(new.posted_at, table.c.posted_at)
    if filing.posted_at is None:
        posted_at = case(
            (
                table.c.content_hash == new.content_hash,
                func.coalesce(table.c.posted_at, new.posted_at),
            ),
            else_=posted_at,
        )
    values.update(agency=func.coalesce(new.agency, table.c.agency), posted_at=posted_at)
    changed = or_(*(table.c[col].is_distinct_from(val) for col, val in values.items()))
    written = await db.scalar(
        stmt.on_conflict_do_update(
            index_elements=[table.c.bill_id, table.c.source_key],
            # Alerts reach anyone watching before updated_at, so only a new file
            # moves it. Reading the same PDF differently is not a new posting.
            set_={
                **values,
                "updated_at": case(
                    (table.c.content_hash == new.content_hash, table.c.updated_at),
                    else_=func.now(),
                ),
            },
            where=changed,
        ).returning(table.c.id)
    )
    if written:
        await emit_fiscal_impact_events(db, bill_id)
    return written is not None


def ftp_filings(
    session: str, entries: Iterable[tuple[str, dict[str, str]]]
) -> dict[str, list[Filing]]:
    folder = f"/Assembly/{biennium_session(session)}/Fiscal Impacts"
    result: dict[str, list[Filing]] = defaultdict(list)
    for name, facts in entries:
        match = re.fullmatch(r"([a-z]{2,4}\d{1,4})[-_]([\w-]+)\.pdf", name, re.I)
        if match and facts.get("type") == "file":
            path = f"{folder}/{name}"
            result[match[1].upper()].append(
                Filing(
                    path,
                    ORIGIN + "/Home/FTPDocument?" + urlencode({"path": path}),
                    _agency(name),
                    modified_at=mlsd_time(facts.get("modify")),
                )
            )
    return result


async def ingest_bill(
    client: httpx.AsyncClient, measure: str, session: str, bill_id: UUID, archive: list[Filing]
) -> int:
    page = (
        ORIGIN
        + "/Bills/Detail?"
        + urlencode({"id": measure, "ddBienniumSession": biennium_session(session)})
    )
    filings = {f.source_key: f for f in archive}
    try:
        resp = await client.get(page)
        resp.raise_for_status()
        filings.update((f.source_key, f) for f in discover_filings(resp.text, page))
    except httpx.HTTPError as exc:
        logger.warning("fiscal impact page %s %s: %s", session, measure, exc)
    written = 0
    for f in filings.values():
        try:
            resp = await client.get(f.pdf_url)
            resp.raise_for_status()
            if not is_real_pdf(resp.headers.get("content-type"), resp.content):
                logger.warning("fiscal impact is not a PDF: %s", f.pdf_url)
                continue
        except httpx.HTTPError as exc:
            logger.warning("fiscal impact PDF %s: %s", f.pdf_url, exc)
            continue
        async with session_scope() as db:
            written += await upsert_filing(db, bill_id, f, resp.content)
    return written


async def run_pass(session: str, connect: Callable) -> None:
    """Scan a bounded rotating batch, prioritizing new/modified files in the FTPS directory."""
    if not is_session_code(session):
        return
    async with session_scope() as db:
        rows = await db.execute(
            select(Bill.bill_id, Bill.id)
            .join(Session)
            .where(
                Session.jurisdiction == "AR",
                Session.code == session,
            )
        )
        bills = dict(rows.all())
    if not bills:
        return
    entries = []
    try:
        with connect() as ftp:
            entries = arkleg_ftp.mlsd(ftp, f"/Assembly/{biennium_session(session)}/Fiscal Impacts")
    except Exception:
        logger.warning(
            "fiscal impact listing unavailable for %s; checking measure pages",
            session,
            exc_info=True,
        )
    archive = ftp_filings(session, entries)
    measures = sorted(
        (m for m in bills if is_bill_number(m)), key=lambda m: (_last_checked.get(bills[m], 0), m)
    )
    priority = [
        m
        for m in measures
        if any(
            f.modified_at and f.modified_at.timestamp() > _last_checked.get(bills[m], 0)
            for f in archive.get(m, ())
        )
    ]
    # Reserve half the batch for the page sweep even during a directory backfill.
    batch = list(dict.fromkeys(priority[: _BATCH // 2] + measures[:_BATCH]))[:_BATCH]
    written = 0
    async with httpx.AsyncClient(
        timeout=15, headers={"User-Agent": "StateLegBot/0.1 (+https://stategov.io)"}
    ) as client:
        for i in range(0, len(batch), 4):
            chunk = batch[i : i + 4]
            counts = await asyncio.gather(
                *(ingest_bill(client, m, session, bills[m], archive.get(m, [])) for m in chunk)
            )
            written += sum(counts)
            for m in chunk:
                _last_checked[bills[m]] = time.time()
    logger.info(
        "fiscal impacts: %s checked %d bills, wrote %d statements", session, len(batch), written
    )
