"""Pure shaping of cached Arkansas Watch payloads into the core's money API.

Ported from the legacy app's money routes (stategov-app `finances.ts`,
`money-filer.ts`, `money-donor.ts`, `stategov-money.ts`) so every app and the
paid MCP read the same figures from one place.

Honesty rules carried over unchanged:
- A donor or payee name the OCR could not read stays None. The UI renders it as
  unreadable, never as an anonymous mega-donor.
- `recovered` marks rows recovered from scanned paper filings (Watch
  source='ocr_paper'); the rest are what the SoS itself digitized.
- Every row keeps its Watch row id and the SoS report it was disclosed on.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

LedgerSort = Literal["amount", "recent", "name"]

_HIGH = "￿"


def readable_name(raw: Any) -> str | None:
    name = (raw or "").strip() if isinstance(raw, str) else ""
    if not name or name.upper() == "UNKNOWN":
        return None
    return name


def _num(v: Any) -> float:
    try:
        return float(v) if v is not None else 0.0
    except (TypeError, ValueError):
        return 0.0


def _int(v: Any) -> int:
    try:
        return int(v) if v is not None else 0
    except (TypeError, ValueError):
        return 0


def filer_summary(filer: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "id": _int(filer.get("filer_id")),
        "name": filer.get("committee_name"),
        "type": filer.get("filer_type"),
    }


def totals(filer: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "raised": _num(filer.get("total_contributions")),
        "spent": _num(filer.get("total_expenditures")),
        "contributionCount": _int(filer.get("n_contributions")),
        "expenditureCount": _int(filer.get("n_expenditures")),
    }


def provenance_split(detail: Mapping[str, Any]) -> dict[str, Any]:
    sb = detail.get("sourceBreakdown") or {}
    return {
        "baseline": _num(sb.get("api")),
        "baselineCount": _int(sb.get("api_n")),
        "recovered": _num(sb.get("ocr_paper")),
        "recoveredCount": _int(sb.get("ocr_paper_n")),
    }


def year_range(detail: Mapping[str, Any]) -> tuple[int | None, int | None]:
    years: list[int] = []
    for key in ("timeseries", "expenditureTimeseries"):
        for p in detail.get(key) or []:
            try:
                years.append(int(str(p.get("date") or "")[:4]))
            except ValueError:
                continue
    return (min(years), max(years)) if years else (None, None)


def rollup_by_year(points: list[Mapping[str, Any]]) -> list[dict[str, Any]]:
    by_year: dict[int, float] = {}
    for p in points:
        try:
            year = int(str(p.get("date") or "")[:4])
        except ValueError:
            continue
        by_year[year] = by_year.get(year, 0.0) + _num(p.get("amount"))
    return [{"year": y, "total": t} for y, t in sorted(by_year.items())]


def source_types(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "label": s.get("source_type"),
            "total": _num(s.get("total")),
            "count": _int(s.get("n_contributions")),
        }
        for s in detail.get("sourceTypeBreakdown") or []
    ]


def donors(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "groupId": d.get("groupId"),
            "name": readable_name(d.get("name")),
            "total": _num(d.get("total")),
            "count": _int(d.get("nContributions")),
            "kind": d.get("kind"),
            "sourceType": d.get("primarySourceType"),
        }
        for d in detail.get("donors") or []
    ]


def receipts(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(t.get("id")),
            "date": t.get("date"),
            "donor": readable_name(t.get("from_name")),
            "donorGroupId": t.get("from_id") or None,
            "amount": _num(t.get("amount")),
            "sourceType": t.get("funding_source_type"),
            "recovered": t.get("source") == "ocr_paper",
            "report": (t.get("report_name") or "").strip() or None,
            "reportFiledDate": t.get("report_filed_date"),
        }
        for t in detail.get("transactions") or []
    ]


def spending(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    out = []
    for e in detail.get("expenditureItems") or []:
        payee = (e.get("payee_name") or "").strip()
        out.append(
            {
                "id": str(e.get("id")),
                "date": e.get("date"),
                "amount": _num(e.get("amount")),
                "category": e.get("category"),
                "payee": None if not payee or payee.lower().startswith("unknown") else payee,
                "payeeGroupId": (e.get("payee_group_id") or "").strip() or None,
            }
        )
    return out


def filter_donors(
    rows: list[dict[str, Any]],
    *,
    query: str | None = None,
    kind: str | None = None,
    source_type: str | None = None,
    min_amount: float | None = None,
    sort: LedgerSort | None = None,
    limit: int = 200,
) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    out = [
        d
        for d in rows
        if (not kind or d["kind"] == kind)
        and (not source_type or d.get("sourceType") == source_type)
        and (min_amount is None or d["total"] >= min_amount)
        and (not q or q in (d["name"] or "").lower())
    ]
    if (sort or "amount") == "name":
        out.sort(key=lambda d: (d["name"] is None, d["name"] or ""))
    else:
        # 'recent' has no meaning for aggregated donors
        out.sort(key=lambda d: -d["total"])
    return out[:limit]


def filter_receipts(
    rows: list[dict[str, Any]],
    *,
    query: str | None = None,
    min_amount: float | None = None,
    year: int | None = None,
    recovered_only: bool = False,
    source_type: str | None = None,
    sort: LedgerSort | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    out = [
        r
        for r in rows
        if (not recovered_only or r["recovered"])
        and (min_amount is None or r["amount"] >= min_amount)
        and (year is None or (r["date"] or "").startswith(str(year)))
        and (not source_type or r.get("sourceType") == source_type)
        and (not q or q in (r["donor"] or "").lower())
    ]
    s = sort or "recent"
    if s == "amount":
        out.sort(key=lambda r: -r["amount"])
    elif s == "name":
        out.sort(key=lambda r: r["donor"] or _HIGH)
    else:
        out.sort(key=lambda r: r["date"] or "", reverse=True)
    return out[:limit]


def filter_spending(
    rows: list[dict[str, Any]],
    *,
    query: str | None = None,
    category: str | None = None,
    min_amount: float | None = None,
    sort: LedgerSort | None = None,
    limit: int = 100,
) -> list[dict[str, Any]]:
    q = (query or "").strip().lower()
    out = [
        r
        for r in rows
        if (not category or r["category"] == category)
        and (min_amount is None or r["amount"] >= min_amount)
        and (not q or q in (r["payee"] or "").lower())
    ]
    s = sort or "recent"
    if s == "amount":
        out.sort(key=lambda r: -r["amount"])
    elif s == "name":
        out.sort(key=lambda r: r["payee"] or _HIGH)
    else:
        out.sort(key=lambda r: r["date"] or "", reverse=True)
    return out[:limit]


def filer_search_row(f: Mapping[str, Any]) -> dict[str, Any]:
    lo, hi = f.get("min_year"), f.get("max_year")
    return {
        "filerId": _int(f.get("filer_id")),
        "name": f.get("committee_name"),
        "type": f.get("filer_type"),
        "raised": _num(f.get("total_contributions")),
        "spent": _num(f.get("total_expenditures")),
        "minYear": int(lo) if lo else None,
        "maxYear": int(hi) if hi else None,
    }


def donor_search_row(g: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "groupId": g.get("group_id"),
        "name": readable_name(g.get("group_name")),
        "kind": g.get("kind"),
        "given": _num(g.get("total_contributions")),
        "nameVariants": _int(g.get("n_parties")),
    }


def donor_gifts(detail: Mapping[str, Any]) -> list[dict[str, Any]]:
    return [
        {
            "id": str(t.get("id")),
            "date": t.get("date"),
            "filerId": _int(str(t.get("to_id") or "").removeprefix("f-")) or None,
            "recipient": readable_name(t.get("to_name")),
            "amount": _num(t.get("amount")),
        }
        for t in detail.get("transactions") or []
    ]
