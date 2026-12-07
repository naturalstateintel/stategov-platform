"""ArkLeg bill versions: pure parsing and the LegiScan comparison.

No network, no database. `arkleg_versions_ingester` does the IO.

The ArkLeg FTPS archive keeps every version of a bill in its own folder,
/BILLS/<session>/Public/<bill>/:

    HB1150_011620250903.pdf   the Original (an underscore before the stamp)
    HB1150021120250942.pdf    V2 (no underscore)
    HB1150031820251024.pdf    V3
    HB1150040120250959.pdf    V4
    ... plus an .rtf copy of each, which is ignored.

The 12 digit stamp is MMDDYYYYHHMM in Central time: when the version was
filed. The server's own modify time (MLSD, UTC) is usually the same minute,
but a re-posted file keeps its name and gets a new modify time (HB1150 V2 of
2025R was re-posted a month later), so the stamp is the filing time and the
modify time is kept only as a check. /BILLS/<session>/Public/<bill>.pdf next
to the folder is the mutable current text and is never a version.

The PreviousVersions page orders the versions the same way ("HB1150
Original", "HB1150 V2" ...), which the ingester cross-checks.

An enacted bill also has its Act: /ACTS/<session>/Public/ACT<n>.pdf, with n
from the "Notification that HB1150 is now Act 624" action.

Labels: Original -> "Draft" (what LegiScan calls it, so the app reads the same),
Vn -> "Vn", the Act -> "Chaptered".
"""

from __future__ import annotations

import hashlib
import re
from collections import Counter, defaultdict
from collections.abc import Iterable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any
from urllib.parse import parse_qs, unquote, urlsplit
from zoneinfo import ZoneInfo

from .version_identity import archive_url

CENTRAL = ZoneInfo("America/Chicago")

ORIGINAL_LABEL = "Draft"
CHAPTERED_LABEL = "Chaptered"

_BILL = re.compile(r"[A-Z]{2,4}[0-9]{1,4}")
_SESSION = re.compile(r"[0-9]{4}(?:R|F|S[0-9]+)")
_ACT = re.compile(r"\bis now Act\s+([0-9]{1,5})\b", re.IGNORECASE)


# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------


def is_bill_number(name: str) -> bool:
    return _BILL.fullmatch(name) is not None


def is_session_code(code: str) -> bool:
    return _SESSION.fullmatch(code) is not None


def ftp_session_dir(session_code: str) -> str:
    return f"/BILLS/{session_code}/Public"


def ftp_bill_dir(session_code: str, bill_number: str) -> str:
    return f"/BILLS/{session_code}/Public/{bill_number}"


def ftp_acts_dir(session_code: str) -> str:
    return f"/ACTS/{session_code}/Public"


def bill_source_key(session_code: str, bill_number: str, filename: str) -> str:
    """The canonical key of a bill version: its archive path in the form the
    PreviousVersions page and version_identity use (/Bills/..., not /BILLS/...)."""
    return f"/Bills/{session_code}/Public/{bill_number}/{filename}"


def act_filename(act_number: int) -> str:
    return f"ACT{act_number}.pdf"


def act_source_key(session_code: str, act_number: int) -> str:
    return f"/ACTS/{session_code}/Public/{act_filename(act_number)}"


# ---------------------------------------------------------------------------
# Time
# ---------------------------------------------------------------------------


def central_stamp_to_utc(stamp: str) -> datetime | None:
    """MMDDYYYYHHMM in Central time -> aware UTC. None if not a real time.

    A time inside the spring-forward gap (02:00-02:59 on the March change
    day) never happened on a Central clock, so it is None: the file name does
    not parse and parse_folder makes the folder an anomaly rather than guess.
    A time inside the fall-back hour happened twice; the first occurrence
    (daylight time, fold=0) is used; the stamp cannot tell them apart, and
    being an hour early on a 01:xx filing changes neither its Central date
    nor, in practice, its order.
    """
    if len(stamp) != 12 or not stamp.isdigit():
        return None
    try:
        local = datetime(
            int(stamp[4:8]),
            int(stamp[0:2]),
            int(stamp[2:4]),
            int(stamp[8:10]),
            int(stamp[10:12]),
            tzinfo=CENTRAL,
        )
    except ValueError:
        return None
    utc = local.astimezone(UTC)
    # A nonexistent wall time does not survive the round trip.
    if utc.astimezone(CENTRAL).replace(tzinfo=None) != local.replace(tzinfo=None):
        return None
    return utc


def central_date(instant: datetime) -> date:
    return instant.astimezone(CENTRAL).date()


def mlsd_time(value: str | None) -> datetime | None:
    """An MLSD modify fact (YYYYMMDDHHMMSS[.fff], UTC) as an aware datetime."""
    if not value:
        return None
    head, _, frac = value.partition(".")
    try:
        t = datetime.strptime(head, "%Y%m%d%H%M%S").replace(tzinfo=UTC)
    except ValueError:
        return None
    if frac.isdigit():
        t = t.replace(microsecond=int((frac + "000000")[:6]))
    return t


def mlsd_size(value: str | None) -> int | None:
    return int(value) if value and value.isdigit() else None


# ---------------------------------------------------------------------------
# Folders
# ---------------------------------------------------------------------------


Entries = list[tuple[str, dict[str, str]]]


@dataclass(frozen=True)
class FolderVersion:
    sequence: int
    label: str
    filename: str
    source_key: str
    filed_at: datetime
    filed_date: date
    file_size: int | None
    file_modified_at: datetime | None

    @property
    def pdf_url(self) -> str:
        return archive_url(self.source_key)


@dataclass(frozen=True)
class FolderParse:
    versions: list[FolderVersion]
    # Why the folder could not be read; when set, `versions` is empty.
    anomaly: str | None = None


def listing_fingerprint(entries: Entries) -> str:
    """sha256 over every entry's name, type, size and modify time, order-free.
    A new file, a removed file or a re-posted file all change it."""
    lines = sorted(
        "|".join((name, f.get("type", ""), f.get("size", ""), f.get("modify", "")))
        for name, f in entries
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def parse_folder(session_code: str, bill_number: str, entries: Entries) -> FolderParse:
    """The versions in one bill folder listing, oldest first.

    Hide, don't fake: a PDF whose name does not parse, a folder with no
    Original or more than one, or an Original that is not the oldest file
    makes the whole folder an anomaly with no versions, because the V numbers
    could not be trusted.
    """
    pattern = re.compile(re.escape(bill_number) + r"(_?)([0-9]{12})\.pdf", re.IGNORECASE)
    found: list[tuple[datetime, str, bool, dict[str, str]]] = []
    for name, facts in entries:
        if facts.get("type", "file") != "file" or not name.lower().endswith(".pdf"):
            continue
        m = pattern.fullmatch(name)
        filed_at = central_stamp_to_utc(m.group(2)) if m else None
        if m is None or filed_at is None:
            return FolderParse([], f"unparsed file {name}")
        found.append((filed_at, name, m.group(1) == "_", facts))
    if not found:
        return FolderParse([], "no versions")
    found.sort(key=lambda x: (x[0], x[1]))
    originals = [name for _t, name, is_original, _f in found if is_original]
    if len(originals) != 1:
        return FolderParse([], f"{len(originals)} originals")
    if not found[0][2]:
        return FolderParse([], f"original {originals[0]} is not the oldest file")
    versions = [
        FolderVersion(
            sequence=i,
            label=ORIGINAL_LABEL if i == 1 else f"V{i}",
            filename=name,
            source_key=bill_source_key(session_code, bill_number, name),
            filed_at=filed_at,
            filed_date=central_date(filed_at),
            file_size=mlsd_size(facts.get("size")),
            file_modified_at=mlsd_time(facts.get("modify")),
        )
        for i, (filed_at, name, _o, facts) in enumerate(found, start=1)
    ]
    return FolderParse(versions)


def bill_folders(entries: Entries) -> dict[str, datetime | None]:
    """Bill folder name -> folder modify time, from a session's Public listing.
    Files there (the mutable <bill>.pdf / .rtf) and non-bill folders
    (Searchable) are ignored."""
    return {
        name.upper(): mlsd_time(f.get("modify"))
        for name, f in entries
        if f.get("type") == "dir" and is_bill_number(name.upper())
    }


def act_files(entries: Entries) -> dict[int, dict[str, str]]:
    """Act number -> facts, from an /ACTS/<session>/Public listing."""
    out: dict[int, dict[str, str]] = {}
    for name, f in entries:
        m = re.fullmatch(r"ACT([0-9]{1,5})\.pdf", name, re.IGNORECASE)
        if m and f.get("type", "file") == "file":
            out[int(m.group(1))] = f
    return out


def act_number(descriptions: Iterable[str]) -> int | None:
    """The Act a bill became, from its action texts ("... is now Act 624").
    None when no action says so or two actions disagree."""
    numbers = {int(m.group(1)) for d in descriptions if d for m in _ACT.finditer(d)}
    return numbers.pop() if len(numbers) == 1 else None


def crosscheck(
    ours: Iterable[tuple[int, str]], listed: list[tuple[str, str]] | None
) -> tuple[str, str | None]:
    """Compare a folder's versions, as (sequence, source_key), with what the
    PreviousVersions page lists.

    Returns (status, note): "agree", "disagree" (with what differs) or
    "error" (the page told us nothing).
    """
    if listed is None:
        return "error", "page not recognized"
    mine = {("Original" if seq == 1 else f"V{seq}"): key for seq, key in ours}
    theirs = dict(listed)
    if mine == theirs:
        return "agree", None
    if not theirs:
        return "disagree", f"page lists no versions; folder has {len(mine)}"
    diffs = [
        f"{label}: folder={_name(mine.get(label))} page={_name(theirs.get(label))}"
        for label in sorted(set(mine) | set(theirs), key=_label_order)
        if mine.get(label) != theirs.get(label)
    ]
    return "disagree", "; ".join(diffs)


def _label_order(label: str) -> int:
    return 1 if label == "Original" else int(label[1:])


def _name(path: str | None) -> str:
    return path.rsplit("/", 1)[-1] if path else "-"


# ---------------------------------------------------------------------------
# The LegiScan comparison
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class LegiscanRow:
    session_code: str
    bill_number: str
    doc_id: int | None
    version_label: str
    pdf_url: str | None
    filed_date: date | None
    resolution_status: str | None = None
    resolved_url: str | None = None


@dataclass(frozen=True)
class ShadowRow:
    session_code: str
    bill_number: str
    source_key: str
    kind: str
    sequence: int | None
    version_label: str
    filed_date: date | None


def _official_path(url: str | None) -> str | None:
    """The archive path an official ArkLeg document link names, or None.

    Handles /Home/FTPDocument?path=<file> and the Acts form
    /Acts/FTPDocument?path=/ACTS/<s>/Public/&file=<n>.pdf (LegiScan's Act links;
    the file there is "<n>.pdf", on the FTP it is ACT<n>.pdf).
    """
    if not url:
        return None
    try:
        u = urlsplit(url)
        q = parse_qs(u.query)
    except ValueError:
        return None
    if u.hostname not in ("www.arkleg.state.ar.us", "arkleg.state.ar.us"):
        return None
    path = unquote((q.get("path") or [""])[0])
    if u.path.lower() == "/acts/ftpdocument":
        m = re.fullmatch(r"/ACTS/([^/]+)/Public/?", path, re.IGNORECASE)
        f = re.fullmatch(r"(?:ACT)?([0-9]{1,5})\.pdf", (q.get("file") or [""])[0], re.IGNORECASE)
        if m and f:
            return act_source_key(m.group(1), int(f.group(1)))
        return None
    if u.path.lower() != "/home/ftpdocument" or not path:
        return None
    m = re.fullmatch(r"/ACTS/([^/]+)/Public/(?:ACT)?([0-9]{1,5})\.pdf", path, re.IGNORECASE)
    if m:
        return act_source_key(m.group(1), int(m.group(2)))
    m = re.fullmatch(
        r"/Bills/([^/]+)/Public/([A-Za-z]{2,4}[0-9]{1,4})(?:/([^/]+))?", path, re.IGNORECASE
    )
    if not m:
        return None
    session, bill, filename = m.group(1), m.group(2).upper(), m.group(3)
    if filename is None:
        return None  # the mutable current text: not one version
    return bill_source_key(session, bill, filename)


MUTABLE = "mutable"


def legiscan_target(row: LegiscanRow) -> tuple[str | None, str]:
    """Which ArkLeg version a LegiScan row stands for: (source_key, how).

    source_key is MUTABLE for a Draft that only has the mutable current-text
    link: it stands for the bill's Original. (None, "unmappable") otherwise.
    """
    if row.resolution_status == "verified":
        key = _official_path(row.resolved_url)
        if key:
            return key, "resolved_url"
    key = _official_path(row.pdf_url)
    if key:
        return key, "act_url" if key.startswith("/ACTS/") else "pdf_url"
    if row.pdf_url and row.version_label.strip().lower() in ("draft", "introduced", "filed"):
        try:
            path = unquote((parse_qs(urlsplit(row.pdf_url).query).get("path") or [""])[0])
        except ValueError:
            path = ""
        if re.fullmatch(
            rf"/Bills/{re.escape(row.session_code)}/Public/{re.escape(row.bill_number)}\.pdf",
            path,
            re.IGNORECASE,
        ):
            return MUTABLE, "mutable_original"
    return None, "unmappable"


@dataclass
class DiffReport:
    bills: int = 0
    legiscan_rows: int = 0
    shadow_rows: int = 0
    matched: Counter = field(default_factory=Counter)
    legiscan_only: Counter = field(default_factory=Counter)
    arkleg_only: Counter = field(default_factory=Counter)
    date_mismatch: int = 0
    by_session: dict[str, Counter] = field(default_factory=lambda: defaultdict(Counter))
    samples: dict[str, list[dict[str, Any]]] = field(default_factory=lambda: defaultdict(list))

    def as_dict(self) -> dict[str, Any]:
        return {
            "bills": self.bills,
            "legiscan_rows": self.legiscan_rows,
            "shadow_rows": self.shadow_rows,
            "matched": dict(self.matched),
            "matched_total": sum(self.matched.values()),
            "legiscan_only": dict(self.legiscan_only),
            "legiscan_only_total": sum(self.legiscan_only.values()),
            "arkleg_only": dict(self.arkleg_only),
            "arkleg_only_total": sum(self.arkleg_only.values()),
            "date_mismatch": self.date_mismatch,
            "by_session": {k: dict(v) for k, v in sorted(self.by_session.items())},
            "samples": dict(self.samples),
        }


def _arkleg_bucket(row: ShadowRow) -> str:
    if row.kind == "act":
        return "chaptered"
    return "original" if row.sequence == 1 else "amended"


def compare(
    legiscan: Iterable[LegiscanRow], shadow: Iterable[ShadowRow], *, samples: int = 5
) -> DiffReport:
    """Classify every row of both sides, bill by bill: matched, LegiScan only,
    or ArkLeg only. Amended versions (V2+) are expected to be ArkLeg only:
    LegiScan never carried them for Arkansas."""
    report = DiffReport()
    by_bill_l: dict[tuple[str, str], list[LegiscanRow]] = defaultdict(list)
    by_bill_s: dict[tuple[str, str], list[ShadowRow]] = defaultdict(list)
    for r in legiscan:
        by_bill_l[(r.session_code, r.bill_number)].append(r)
    for s in shadow:
        by_bill_s[(s.session_code, s.bill_number)].append(s)

    def sample(bucket: str, item: dict[str, Any]) -> None:
        if len(report.samples[bucket]) < samples:
            report.samples[bucket].append(item)

    for bill in sorted(set(by_bill_l) | set(by_bill_s)):
        session = bill[0]
        report.bills += 1
        l_rows = sorted(by_bill_l.get(bill, []), key=lambda r: r.doc_id or 0)
        s_rows = by_bill_s.get(bill, [])
        report.legiscan_rows += len(l_rows)
        report.shadow_rows += len(s_rows)
        by_key = {s.source_key: s for s in s_rows}
        original = next((s for s in s_rows if s.kind == "bill" and s.sequence == 1), None)
        claimed: set[str] = set()
        for r in l_rows:
            key, how = legiscan_target(r)
            target = original if key == MUTABLE else by_key.get(key) if key else None
            base = {
                "session": session,
                "bill": bill[1],
                "doc_id": r.doc_id,
                "label": r.version_label,
            }
            if target is None or target.source_key in claimed:
                reason = (
                    "unmappable"
                    if key is None
                    else "duplicate"
                    if target is not None
                    else "bill_not_in_arkleg"
                    if not s_rows
                    else "version_not_in_arkleg"
                )
                report.legiscan_only[reason] += 1
                report.by_session[session]["legiscan_only"] += 1
                sample(f"legiscan_only:{reason}", base | {"pdf_url": r.pdf_url})
                continue
            claimed.add(target.source_key)
            report.matched[how] += 1
            report.by_session[session]["matched"] += 1
            if r.filed_date != target.filed_date:
                report.date_mismatch += 1
                sample(
                    "date_mismatch",
                    base
                    | {
                        "legiscan_date": _iso(r.filed_date),
                        "arkleg_date": _iso(target.filed_date),
                        "source_key": target.source_key,
                    },
                )
            sample(
                f"matched:{how}",
                base | {"source_key": target.source_key, "arkleg_label": target.version_label},
            )
        for s in s_rows:
            if s.source_key in claimed:
                continue
            bucket = _arkleg_bucket(s)
            report.arkleg_only[bucket] += 1
            report.by_session[session]["arkleg_only"] += 1
            sample(
                f"arkleg_only:{bucket}",
                {
                    "session": session,
                    "bill": bill[1],
                    "label": s.version_label,
                    "source_key": s.source_key,
                    "filed_date": _iso(s.filed_date),
                },
            )
    return report


def _iso(d: date | None) -> str | None:
    return d.isoformat() if d else None


def report_lines(report: DiffReport) -> list[str]:
    """The report for a terminal."""
    d = report.as_dict()
    out = [
        f"bills compared: {d['bills']}   legiscan rows: {d['legiscan_rows']}   "
        f"arkleg rows: {d['shadow_rows']}",
        f"matched: {d['matched_total']} {d['matched']}",
        f"legiscan only: {d['legiscan_only_total']} {d['legiscan_only']}",
        f"arkleg only: {d['arkleg_only_total']} {d['arkleg_only']}",
        f"matched with a different filed date: {d['date_mismatch']}",
    ]
    for session, counts in d["by_session"].items():
        out.append(f"  {session}: {counts}")
    for bucket, items in sorted(d["samples"].items()):
        out.append(f"-- {bucket}")
        out.extend(f"   {item}" for item in items)
    return out
