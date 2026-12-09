"""Resolve mutable ArkLeg bill links without inferring a publication date.

A LegiScan Draft label does not make /Public/HB1001.pdf the filed text. The
official PreviousVersions page must identify one exact Original link. Other
mutable stages remain unresolved; V2 is not a synonym for Engrossed.

One exception: until a bill is first amended ArkLeg lists no versions at all
("No previous versions found for SB4."), and /Public/SB4.pdf is the only copy
of the filed text. Once amended, the page lists the Original and every later
version together. A Draft whose page is empty both before and after the
download is recorded as "single_version"; the worker re-checks it, so the
Original archive link replaces it as soon as one appears.
"""

from __future__ import annotations

import re
from urllib.parse import parse_qs, unquote, urlencode, urljoin, urlsplit

from bs4 import BeautifulSoup
from sqlalchemy import and_, func, not_, or_

from ..models import BillVersion, BillVersionText

ORIGIN = "https://www.arkleg.state.ar.us"
_HOSTS = {"www.arkleg.state.ar.us", "arkleg.state.ar.us"}
_BILL = re.compile(r"[A-Z]{2,4}[0-9]{1,4}")
_SESSION = re.compile(r"[0-9]{4}(?:R|F|S[0-9]+)")
_SQL_MUTABLE = r"/bills/[0-9]{4}(r|f|s[0-9]+)/public/[a-z]{2,4}[0-9]{1,4}\.pdf([&#].*)?$"
_OFFICIAL_URL = r"^https?://([^/]*@)?(www\.)?arkleg\.state\.ar\.us(:[0-9]+)?/"


def mutable_arkleg_url(url: str | None) -> bool:
    """Mutable or conservatively unclassified official URL requiring proof."""
    if not url:
        return False
    decoded = url.lower().replace("%2f", "/").replace("%2e", ".")
    if not re.search(_OFFICIAL_URL, decoded):
        return False
    # Only known separator encodings are decoded here and in SQL. Any other
    # percent escape fails closed instead of making legacy SQL trust a URL
    # that Python would decode to a mutable path (including double encoding).
    return "%" in decoded or re.search(_SQL_MUTABLE, decoded) is not None


def stable_link(url: str | None) -> str | None:
    """A version link to show: never a mutable URL, whose bytes can change,
    and never a non-HTTPS URL."""
    if not url or not url.startswith("https://"):
        return None
    return None if mutable_arkleg_url(url) else url


def public_pdf_url(url: str, bill_number: str, session_code: str) -> bool:
    """The official mutable /Public/<bill>.pdf link of exactly this bill."""
    try:
        u = urlsplit(url)
        query = parse_qs(u.query, keep_blank_values=True)
        port = u.port
    except ValueError:
        return False
    if (
        u.scheme != "https" or u.hostname not in _HOSTS or u.username or u.password
        or port not in (None, 443) or u.fragment
    ):
        return False
    if u.path == "/Home/FTPDocument":
        if set(query) != {"path"} or len(query["path"]) != 1:
            return False
        path = query["path"][0]
    else:
        path = "" if u.query else u.path
    return path == f"/Bills/{session_code}/Public/{bill_number}.pdf"


def biennium_session(session_code: str) -> str | None:
    """ArkLeg's `ddBienniumSession` value: the biennium starts in the odd year.

    2025R -> 2025/2025R, 2026F -> 2025/2026F, 2026S1 -> 2025/2026S1.
    Return None when the code does not identify an ArkLeg session.
    """
    if not _SESSION.fullmatch(session_code):
        return None
    year = int(session_code[:4])
    return f"{year if year % 2 else year - 1}/{session_code}"


def listing_url(bill_number: str, session_code: str) -> str:
    session = biennium_session(session_code)
    if not _BILL.fullmatch(bill_number) or session is None:
        raise ValueError("Unsupported ArkLeg bill/session identity")
    return (
        ORIGIN
        + "/Bills/PreviousVersions?"
        + urlencode({"id": bill_number, "ddBienniumSession": session})
    )


def _archive_path(href: str, page: str, bill_number: str, session_code: str) -> str | None:
    """The archive path an anchor points at, if it is an official link to a
    file inside exactly this bill's version folder; otherwise None.

    Rejects foreign hosts, credentials, fragments, extra query keys, other
    folders, traversal, second-layer encoding and mutable targets.
    """
    try:
        url = urljoin(page, href)
        u = urlsplit(url)
        query = parse_qs(u.query)
        port = u.port
    except ValueError:
        return None
    if (
        u.scheme != "https"
        or u.hostname not in _HOSTS
        or u.username
        or u.password
        or port not in (None, 443)
        or u.path != "/Home/FTPDocument"
        or u.fragment
        or set(query) != {"path"}
        or len(query["path"]) != 1
    ):
        return None
    path = query["path"][0]
    prefix = f"/Bills/{session_code}/Public/{bill_number}/"
    filename = path.removeprefix(prefix)
    if not path.startswith(prefix) or "/" in filename or "\\" in filename:
        return None
    if not re.fullmatch(re.escape(bill_number) + r"[_0-9]+\.pdf", filename):
        return None
    # Reject second-layer encoding and traversal even if a server decodes twice.
    if unquote(path) != path or ".." in path:
        return None
    return path


def archive_url(path: str) -> str:
    """The official link for an archive path, in the form ArkLeg's own pages use."""
    return ORIGIN + "/Home/FTPDocument?" + urlencode({"path": path})


def _heading_ok(soup: BeautifulSoup, bill_number: str) -> bool:
    heading = soup.find("h1")
    return heading is not None and heading.get_text(" ", strip=True) == f"{bill_number} Previous Versions"


def original_archive_url(html: str, bill_number: str, session_code: str) -> str | None:
    """Accept exactly one official, bill/session-scoped Original anchor.

    No filename timestamp is interpreted. Reject foreign hosts, credentials,
    fragments, traversal, mutable targets and ambiguous original links.
    """
    page = listing_url(bill_number, session_code)
    soup = BeautifulSoup(html, "html.parser")
    if not _heading_ok(soup, bill_number):
        return None
    matches: set[str] = set()
    for a in soup.select("a[href]"):
        if a.get_text(" ", strip=True) != f"{bill_number} Original":
            continue
        path = _archive_path(a["href"], page, bill_number, session_code)
        if path is not None:
            matches.add(archive_url(path))
    return next(iter(matches)) if len(matches) == 1 else None


def previous_versions(html: str, bill_number: str, session_code: str) -> list[tuple[str, str]] | None:
    """Every version the PreviousVersions page lists, as (label, archive path)
    in page order, label being "Original" or "V<n>".

    [] when the page is this bill's and says it has no previous versions (true
    of a never-amended bill and of a bill that does not exist). None when the
    page is not this bill's, lists nothing it can vouch for, or lists one label
    twice with different targets: the caller learns nothing from it. Anchors
    with a version label that point anywhere but this bill's own folder are
    skipped, never followed.
    """
    page = listing_url(bill_number, session_code)
    soup = BeautifulSoup(html, "html.parser")
    if not _heading_ok(soup, bill_number):
        return None
    label = re.compile(re.escape(bill_number) + r" (Original|V[0-9]+)")
    found: dict[str, str] = {}
    for a in soup.select("a[href]"):
        m = label.fullmatch(a.get_text(" ", strip=True))
        if not m:
            continue
        path = _archive_path(a["href"], page, bill_number, session_code)
        if path is None:
            continue
        if found.setdefault(m.group(1), path) != path:
            return None
    if found:
        return list(found.items())
    return [] if no_previous_versions(html, bill_number, session_code) else None


def no_previous_versions(html: str, bill_number: str, session_code: str) -> bool:
    """The bill's own page says it has no versions and links none.

    ArkLeg serves the same message for a bill that does not exist, so this
    only proves the listing is empty; the caller must still get a real PDF.
    """
    soup = BeautifulSoup(html, "html.parser")
    heading = soup.find("h1")
    if heading is None or heading.get_text(" ", strip=True) != f"{bill_number} Previous Versions":
        return False
    notes = [d.get_text(" ", strip=True) for d in soup.select("div.errormessage")]
    if [n for n in notes if n.startswith("No previous versions")] != [
        f"No previous versions found for {bill_number}."
    ]:
        return False
    folder = f"/Bills/{session_code}/Public/{bill_number}/".lower()
    version = re.compile(re.escape(bill_number) + r" (Original|V[0-9]+)")
    return not any(
        folder in unquote(a["href"]).lower() or version.fullmatch(a.get_text(" ", strip=True))
        for a in soup.select("a[href]")
    )


def version_identity_verified(
    metadata_url: str | None,
    label: str,
    source_url: str | None,
    resolution: dict | None,
) -> bool:
    required = mutable_arkleg_url(metadata_url) or mutable_arkleg_url(source_url)
    if resolution is None:
        return not required
    same = (
        resolution.get("metadata_url") == metadata_url
        and resolution.get("metadata_label") == label
        and resolution.get("resolved_url") == source_url
    )
    if resolution.get("status") == "single_version":
        return same and source_url == metadata_url
    return same and resolution.get("status") == "verified" and not mutable_arkleg_url(source_url)


def _mutable_sql(column):
    decoded = func.replace(func.replace(func.lower(column), "%2f", "/"), "%2e", ".")
    official = decoded.op("~")(_OFFICIAL_URL)
    return func.coalesce(
        and_(official, or_(func.strpos(decoded, "%") > 0, decoded.op("~")(_SQL_MUTABLE))), False
    )


def trusted_version_text_sql():
    """Shared read/work-list gate: unresolved historical bytes cannot leak."""
    r = BillVersionText.source_resolution
    return func.coalesce(
        or_(
            and_(
                r.is_(None),
                not_(_mutable_sql(BillVersion.pdf_url)),
                not_(_mutable_sql(BillVersionText.source_url)),
            ),
            and_(
                r["status"].astext == "verified",
                r["metadata_url"].astext == BillVersion.pdf_url,
                r["metadata_label"].astext == BillVersion.version_label,
                r["resolved_url"].astext == BillVersionText.source_url,
                not_(_mutable_sql(BillVersionText.source_url)),
            ),
            and_(
                r["status"].astext == "single_version",
                r["metadata_url"].astext == BillVersion.pdf_url,
                r["metadata_label"].astext == BillVersion.version_label,
                r["resolved_url"].astext == BillVersionText.source_url,
                BillVersionText.source_url == BillVersion.pdf_url,
            ),
        ),
        False,
    )
