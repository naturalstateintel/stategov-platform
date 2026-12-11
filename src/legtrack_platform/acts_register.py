"""The official register of Arkansas Acts: which bill became which Act.

The Secretary of State numbers an Act when the signed bill is filed there. That
office publishes no list online (sos.arkansas.gov has no Acts page; checked
2026-12-10). The register the public can read is the General Assembly's Acts
list, which pairs every Act number with its bill:

    https://www.arkleg.state.ar.us/Acts/SearchByRange
        ?ddBienniumSession=2025%2F2025R&startAct=1&endAct=9999&start=0

Twenty rows a page ("Page 1 of 52"), `start` is the row offset. The approval
date is not on the list. It is printed at the end of the Act itself
("APPROVED: 2/25/25"):

    https://www.arkleg.state.ar.us/Acts/FTPDocument
        ?path=%2FACTS%2F2025R%2FPublic%2F&file=159.pdf&ddBienniumSession=2025%2F2025R

This module is the parsing and the ledger. workers/sos_acts_reconciler.py
fetches and writes. A reconciled bill is one `anomalies` row (rule ACTS_RULE):
the public record of what the register said, when, and what the bill's status
was before. `_refresh_bill_disposition` reads that row, so the bill stays
enacted on every later poll. No column is overwritten.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import date
from typing import Any
from urllib.parse import quote, urlencode
from uuid import UUID

from bs4 import BeautifulSoup
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

ACTS_RULE = "acts_register_reconciliation"
ACTS_CONFLICT_RULE = "acts_register_conflict"

ARKLEG_BASE = "https://www.arkleg.state.ar.us"
LIST_PATH = "/Acts/SearchByRange"
PAGE_SIZE = 20
# An ordinary session passes about a thousand Acts. Past this many pages the
# list is not the list we know, so stop instead of walking it.
MAX_PAGES = 150

# Written for both `re` and Postgres ARE (see bill_outcome).
ACT_NOTICE_PATTERN = r"is\s+now\s+act\s+[0-9]+"
_ACT_NOTICE = re.compile(r"is\s+now\s+act\s+([0-9]+)", re.I)
_BILL_NUMBER = re.compile(r"\s*([HS](?:B|R|JR|CR|MR|CMR))\s*0*([1-9][0-9]{0,3})\s*", re.I)
_ACT_LABEL = re.compile(r"\bACT\s+([0-9]{1,5})\b", re.I)
_PAGE_OF = re.compile(r"Page\s+([0-9]+)\s+of\s+([0-9]+)", re.I)
_APPROVED = re.compile(r"APPROVED:\s*([0-9]{1,2})/([0-9]{1,2})/([0-9]{2,4})", re.I)
_ACT_HEADING = re.compile(r"\bAct\s+([0-9]{1,5})\s+of\s+the\b", re.I)
_BILL_HEADING = re.compile(
    r"\b(HOUSE|SENATE)\s+(BILL|JOINT\s+RESOLUTION|CONCURRENT\s+RESOLUTION|RESOLUTION)\s+([0-9]{1,4})\b"
)
_HEADING_TYPE = {
    "BILL": "B",
    "JOINT RESOLUTION": "JR",
    "CONCURRENT RESOLUTION": "CR",
    "RESOLUTION": "R",
}


@dataclass(frozen=True)
class RegisterAct:
    act_number: int
    bill_number: str  # normalized: "HB1071"


@dataclass(frozen=True)
class RegisterPage:
    acts: list[RegisterAct]
    page: int
    pages: int


def normalize_bill_number(raw: str | None) -> str | None:
    """'hb 1071' and 'HB01071' are 'HB1071'. None for anything that is not a measure."""
    m = _BILL_NUMBER.fullmatch(raw or "")
    return f"{m.group(1).upper()}{m.group(2)}" if m else None


def acts_in_actions(descriptions: Iterable[str | None]) -> frozenset[int]:
    """Every Act number a bill's own actions name ("Notification that HB1071 is
    now Act 159")."""
    return frozenset(int(m.group(1)) for d in descriptions if d for m in _ACT_NOTICE.finditer(d))


def act_in_actions(descriptions: Iterable[str | None]) -> int | None:
    """The one Act a bill's actions name. None when no action says so or two
    actions disagree."""
    numbers = acts_in_actions(descriptions)
    return next(iter(numbers)) if len(numbers) == 1 else None


def list_url(biennium: str, start: int = 0) -> str:
    """One page of a session's Acts list. `biennium` is ArkLeg's '2025/2025R'."""
    query = {"ddBienniumSession": biennium, "startAct": 1, "endAct": 9999, "start": start}
    return f"{ARKLEG_BASE}{LIST_PATH}?{urlencode(query)}"


def act_pdf_url(session_code: str, biennium: str, act_number: int) -> str:
    path = quote(f"/ACTS/{session_code}/Public/", safe="")
    return (
        f"{ARKLEG_BASE}/Acts/FTPDocument?path={path}&file={act_number}.pdf"
        f"&ddBienniumSession={quote(biennium, safe='')}"
    )


def parse_register_page(html: str) -> RegisterPage:
    """The Acts on one list page. A row that does not name both an Act and a
    measure is skipped, never guessed."""
    soup = BeautifulSoup(html, "html.parser")
    acts: list[RegisterAct] = []
    seen: set[int] = set()
    for link in soup.find_all("a", attrs={"aria-label": re.compile(r"^Bill Number\s", re.I)}):
        row = link.find_parent("div", attrs={"role": "row"})
        bill = normalize_bill_number(link.get_text(strip=True))
        label = _ACT_LABEL.search(row.get_text(" ", strip=True)) if row is not None else None
        if bill is None or label is None:
            continue
        number = int(label.group(1))
        if number not in seen:
            seen.add(number)
            acts.append(RegisterAct(number, bill))
    footer = _PAGE_OF.search(soup.get_text(" ", strip=True))
    page, pages = (int(footer.group(1)), int(footer.group(2))) if footer else (1, 1)
    return RegisterPage(acts, page, pages)


def approval_date(act_text: str, act: RegisterAct) -> date | None:
    """The 'APPROVED:' date printed in an Act, when the document is the Act for
    this bill. None when it names another Act or bill, or carries no date (an
    Act that became law without a signature)."""
    heading = _ACT_HEADING.search(act_text)
    if heading is None or int(heading.group(1)) != act.act_number:
        return None
    bill = _BILL_HEADING.search(act_text)
    if bill is None:
        return None
    kind = _HEADING_TYPE[re.sub(r"\s+", " ", bill.group(2))]
    if f"{bill.group(1)[0]}{kind}{int(bill.group(3))}" != act.bill_number:
        return None
    stamps = _APPROVED.findall(act_text)
    if not stamps:
        return None
    month, day, year = (int(part) for part in stamps[-1])
    try:
        return date(year + 2000 if year < 100 else year, month, day)
    except ValueError:
        return None


@dataclass(frozen=True)
class ActRecord:
    act_number: int
    approved_date: date | None
    source: str  # "acts_register" or "bill_actions"


async def acts_for_bills(db: AsyncSession, bill_ids: list[UUID]) -> dict[UUID, ActRecord]:
    """Each bill's Act: the register's ledger row first, else the bill's own
    "is now Act N" action. One query for a page of bills."""
    if not bill_ids:
        return {}
    rows = await db.execute(
        text(
            """
            SELECT b.id,
                   (SELECT jsonb_build_object('n', ar.payload->'act_number',
                                              'd', ar.payload->'approved_date')
                    FROM anomalies ar
                    WHERE ar.rule = :rule AND ar.payload->>'bill_uuid' = CAST(b.id AS text)
                    ORDER BY ar.surfaced_at, ar.id LIMIT 1) AS ledger,
                   (SELECT array_agg(a.action_description)
                    FROM bill_actions a
                    WHERE a.bill_id = b.id AND a.validation_status IN ('clean','approved')
                      AND a.action_description ~* :notice) AS notices
            FROM bills b
            WHERE b.id = ANY(CAST(:ids AS uuid[]))
            """
        ),
        {"rule": ACTS_RULE, "ids": bill_ids, "notice": ACT_NOTICE_PATTERN},
    )
    out: dict[UUID, ActRecord] = {}
    for bill_id, ledger, notices in rows:
        if ledger and isinstance(ledger.get("n"), int):
            out[bill_id] = ActRecord(ledger["n"], _date(ledger.get("d")), "acts_register")
        elif (number := act_in_actions(notices or [])) is not None:
            out[bill_id] = ActRecord(number, None, "bill_actions")
    return out


def _date(value: Any) -> date | None:
    try:
        return date.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None
