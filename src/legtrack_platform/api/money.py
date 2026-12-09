"""Money API: campaign finance from the core's cached copy of Arkansas Watch.

specs/legacy-feature-port.md section 5. Arkansas Watch is the system of
record; the core fronts one cached copy (money/watch.py) and every app and the
paid MCP read money data here. Public disclosure data, so these reads are
open like the rest of the core's record reads; the paid-tier gate lives in
the apps.

Two surfaces:

- `/api/money/...` shaped reads for the apps: a legislator's money, a filer
  ledger, a donor and who they fund, search, and cache status.
- `/api/money/watch/api/...` a read-only mirror of the four Arkansas Watch
  endpoints the paid MCP uses, same paths and payload shapes, served from the
  cache. The MCP switches over by pointing ARKANSAS_WATCH_API_BASE at
  `<core>/api/money/watch` with no code change.

Every response carries `fetchedAt` (when the core last pulled the record from
Arkansas Watch), `stale` (served past freshness because upstream was down) and
`source` (the Arkansas Watch record it came from).
"""

from __future__ import annotations

import uuid
from datetime import UTC, date, datetime
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query
from sqlalchemy import func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..config import get_settings
from ..db import get_session
from ..models import Legislator, MoneyLegislatorFiler, MoneyWatchCache
from ..money import shape, watch
from ..money.refresh import legislator_match
from ..party import party_code

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(prefix="/money", tags=["money"])

Segment = Literal["donors", "receipts", "spending", "trends"]
Sort = Literal["amount", "recent", "name"]
Kind = Literal["organization", "person"]

TOP_DONORS = 10
RECENT_RECEIPTS = 25


async def _read(db: AsyncSession, path: str) -> watch.Cached:
    try:
        return await watch.read_through(db, path)
    except watch.WatchNotFoundError as e:
        raise HTTPException(status_code=404, detail="Not in Arkansas Watch") from e
    except watch.WatchUnavailableError as e:
        raise HTTPException(
            status_code=502, detail="Arkansas Watch is unavailable and nothing is cached"
        ) from e


def _bad(e: watch.BadInputError) -> HTTPException:
    return HTTPException(status_code=400, detail=str(e))


async def _legislators_by_filer(
    db: AsyncSession, filer_ids: list[int]
) -> dict[int, dict[str, Any]]:
    if not filer_ids:
        return {}
    rows = (
        await db.execute(
            select(MoneyLegislatorFiler.filer_id, Legislator)
            .join(Legislator, Legislator.id == MoneyLegislatorFiler.legislator_id)
            .where(MoneyLegislatorFiler.filer_id.in_(filer_ids))
        )
    ).all()
    out: dict[int, dict[str, Any]] = {}
    for filer_id, leg in rows:
        out[filer_id] = {
            "id": str(leg.id),
            "name": leg.full_name,
            "party": party_code(leg.party),
            "chamber": leg.chamber,
            "district": leg.district,
        }
    return out


def _filer_header(cached: watch.Cached) -> dict[str, Any]:
    detail = cached.payload
    f = detail.get("filer") or {}
    lo, hi = shape.year_range(detail)
    return {
        "alpha": True,
        "filer": {**shape.filer_summary(f), "minYear": lo, "maxYear": hi},
        "totals": shape.totals(f),
        "provenance": shape.provenance_split(detail),
        "snapshot": {
            "firstSeen": f.get("first_seen_snapshot"),
            "lastSeen": f.get("last_seen_snapshot"),
        },
        **cached.meta(),
    }


@router.get("/status")
async def money_status(db: DbSession) -> dict[str, Any]:
    """Cache recency and source-snapshot age, explicitly different clocks.

    ``datasetAsOf`` remains the latest snapshot date observed in the top-filer
    response, not an assertion that every filing or warehouse table is current.
    ``sourceFreshness`` makes that basis and its limitations machine-readable.
    Its optional threshold is an operator policy, not a provider SLA.
    """
    cached_records, last_refreshed = (
        await db.execute(
            select(func.count(), func.max(MoneyWatchCache.fetched_at)).where(
                MoneyWatchCache.status == 200
            )
        )
    ).one()
    matched, last_match = (
        await db.execute(
            select(
                func.count(MoneyLegislatorFiler.filer_id),
                func.max(MoneyLegislatorFiler.matched_at),
            )
        )
    ).one()
    total_legislators = await db.scalar(
        select(func.count()).select_from(Legislator).where(Legislator.jurisdiction == "AR")
    )
    checked_at = datetime.now(UTC)
    threshold = get_settings().money_source_stale_after_days
    top = None
    unavailable = False
    try:
        top = await watch.read_through(db, watch.top_filers_path())
    except (watch.WatchNotFoundError, watch.WatchUnavailableError):
        unavailable = True
    dataset_as_of, source_freshness = _source_freshness(
        top, checked_at=checked_at, stale_after_days=threshold, unavailable=unavailable
    )
    return {
        "source": {"name": watch.SOURCE_NAME, "url": watch.watch_base()},
        "lastRefreshedAt": last_refreshed.isoformat() if last_refreshed else None,
        "datasetAsOf": dataset_as_of,
        "sourceFreshness": source_freshness,
        "cachedRecords": cached_records,
        "legislatorsMatched": matched,
        "legislatorsTotal": total_legislators,
        "lastMatchAt": last_match.isoformat() if last_match else None,
    }


def _source_freshness(
    cached: watch.Cached | None,
    *,
    checked_at: datetime,
    stale_after_days: int | None,
    unavailable: bool,
) -> tuple[str | None, dict[str, Any]]:
    """Describe the observed sample without upgrading missing dates to fresh.

    Watch exposes snapshot dates on individual filers, not a complete-dataset
    manifest. Reject malformed/future dates and retain the latest valid date
    as partial evidence; incomplete samples cannot claim ``within_threshold``.
    """
    payload = cached.payload if cached else None
    rows = payload if isinstance(payload, list) else []
    dates: list[date] = []
    missing = invalid = future = 0
    today = checked_at.date()
    for row in rows:
        if not isinstance(row, dict):
            invalid += 1
            continue
        raw = row.get("last_seen_snapshot")
        if raw is None or raw == "":
            missing += 1
            continue
        try:
            # The provider contract is a date, not a timestamp. Python also
            # accepts compact/week dates; require the canonical date format.
            parsed = date.fromisoformat(raw) if isinstance(raw, str) else None
            if parsed is None or parsed.isoformat() != raw:
                raise ValueError("non-canonical date")
        except ValueError:
            invalid += 1
            continue
        if parsed > today:
            future += 1
            continue
        dates.append(parsed)
    latest = max(dates, default=None)
    oldest = min(dates, default=None)
    age = (today - latest).days if latest else None
    oldest_age = (today - oldest).days if oldest else None
    state = "unknown"
    reason = None
    if unavailable:
        reason = "source_unavailable"
    elif not isinstance(payload, list):
        reason = "invalid_payload"
    elif missing or invalid or future:
        reason = "incomplete_snapshot_dates"
    elif latest is None:
        reason = "no_snapshot_dates"
    elif stale_after_days is None:
        state = "dated"
    else:
        # A newly observed filer must not hide older rows in the same sample.
        state = "stale" if oldest_age > stale_after_days else "within_threshold"
    return latest.isoformat() if latest else None, {
        "state": state,
        "reason": reason,
        "ageDays": age,
        "newestSnapshotDate": latest.isoformat() if latest else None,
        "oldestSnapshotDate": oldest.isoformat() if oldest else None,
        "newestAgeDays": age,
        "oldestAgeDays": oldest_age,
        "staleAfterDays": stale_after_days,
        "checkedAt": checked_at.isoformat(),
        "basis": "latest_snapshot_among_top_filers",
        "thresholdBasis": "oldest_snapshot_among_top_filers",
        "completeDatasetVerified": False,
        "sampleRecords": len(rows),
        "datedRecords": len(dates),
        "missingDates": missing,
        "invalidDates": invalid,
        "futureDates": future,
        "cacheFetchedAt": cached.fetched_at.isoformat() if cached else None,
        "cacheStale": cached.stale if cached else None,
    }


@router.get("/legislators/{legislator_id}")
async def legislator_money(legislator_id: uuid.UUID, db: DbSession) -> dict[str, Any]:
    """A legislator's campaign money: totals, the SoS-vs-recovered split, top
    donors and recent receipts. `matched: false` means no confident filer
    match; the app shows an empty state, never a guess."""
    leg = await db.get(Legislator, legislator_id)
    if leg is None:
        raise HTTPException(status_code=404, detail="Legislator not found")
    if leg.jurisdiction != "AR":
        return {"matched": False, "reason": "jurisdiction", "legislatorId": str(leg.id)}
    try:
        match = await legislator_match(db, legislator_id)
    except watch.WatchUnavailableError as e:
        raise HTTPException(
            status_code=502, detail="Arkansas Watch is unavailable and nothing is cached"
        ) from e
    if match is None or match.filer_id is None:
        return {"matched": False, "reason": "no_filer", "legislatorId": str(leg.id)}

    cached = await _read(db, watch.filer_path(match.filer_id))
    detail = cached.payload
    fs = detail.get("fundingSummary") or {}
    return {
        "matched": True,
        "legislatorId": str(leg.id),
        "confidence": match.confidence,
        "alternateFilers": match.alternates,
        **_filer_header(cached),
        "nonItemized": {
            "total": shape._num(fs.get("non_itemized_total")),
            "count": shape._int(fs.get("non_itemized_count")),
        },
        "sourceTypes": shape.source_types(detail),
        "byYear": shape.rollup_by_year(detail.get("timeseries") or []),
        "topDonors": shape.donors(detail)[:TOP_DONORS],
        "recentReceipts": shape.receipts(detail)[:RECENT_RECEIPTS],
    }


@router.get("/filers/{filer_id}")
async def filer_ledger(
    filer_id: int,
    db: DbSession,
    segment: Segment = "donors",
    q: str | None = Query(None, max_length=80),
    kind: Kind | None = None,
    source_type: str | None = Query(None, alias="sourceType", max_length=80),
    category: str | None = Query(None, max_length=80),
    min_amount: float | None = Query(None, alias="minAmount", ge=0),
    year: int | None = Query(None, ge=1990, le=2100),
    recovered_only: bool = Query(False, alias="recoveredOnly"),
    sort: Sort | None = None,
    limit: int = Query(100, ge=1, le=500),
) -> dict[str, Any]:
    """One filer's ledger segment, filtered and sorted server-side."""
    try:
        fid = watch.valid_filer_id(filer_id)
    except watch.BadInputError as e:
        raise _bad(e) from e
    cached = await _read(db, watch.filer_path(fid))
    detail = cached.payload
    legislator = (await _legislators_by_filer(db, [fid])).get(fid)
    base = {**_filer_header(cached), "legislator": legislator, "segment": segment}

    if segment == "donors":
        rows = shape.filter_donors(
            shape.donors(detail),
            query=q,
            kind=kind,
            source_type=source_type,
            min_amount=min_amount,
            sort=sort,
            limit=limit,
        )
        return {
            **base,
            "rows": rows,
            "matchedTotal": sum(r["total"] for r in rows),
            "matchedCount": len(rows),
        }
    if segment == "receipts":
        all_rows = shape.receipts(detail)
        rows = shape.filter_receipts(
            all_rows,
            query=q,
            min_amount=min_amount,
            year=year,
            recovered_only=recovered_only,
            source_type=source_type,
            sort=sort,
            limit=limit,
        )
        return {
            **base,
            "rows": rows,
            "matchedTotal": sum(r["amount"] for r in rows),
            "matchedCount": len(rows),
            # The cache holds the most recent FILER_TXN_LIMIT receipts.
            "receiptsCovered": len(all_rows),
        }
    if segment == "spending":
        rows = shape.filter_spending(
            shape.spending(detail),
            query=q,
            category=category,
            min_amount=min_amount,
            sort=sort,
            limit=limit,
        )
        return {
            **base,
            "rows": rows,
            "matchedTotal": sum(r["amount"] for r in rows),
            "matchedCount": len(rows),
            "categories": [
                {
                    "category": c.get("category"),
                    "group": c.get("categoryGroup"),
                    "total": shape._num(c.get("total")),
                    "count": shape._int(c.get("n_transactions")),
                }
                for c in detail.get("spendingCategories") or []
            ],
        }
    return {
        **base,
        "byMonth": [
            {"month": p.get("date"), "amount": shape._num(p.get("amount"))}
            for p in detail.get("timeseries") or []
        ],
        "spentByMonth": [
            {"month": p.get("date"), "amount": shape._num(p.get("amount"))}
            for p in detail.get("expenditureTimeseries") or []
        ],
        "byYear": shape.rollup_by_year(detail.get("timeseries") or []),
        "sourceTypes": shape.source_types(detail),
    }


@router.get("/donors/{group_id}")
async def donor_detail(
    group_id: str,
    db: DbSession,
    context_filer_id: int | None = Query(None, alias="contextFilerId"),
    sitting_only: bool = Query(False, alias="sittingOnly"),
) -> dict[str, Any]:
    """One donor identity (grouped SoS name spellings) and everyone it funds,
    with recipients that are legislators linked by their matched filer id."""
    try:
        gid = watch.valid_group_id(group_id)
    except watch.BadInputError as e:
        raise _bad(e) from e
    cached = await _read(db, watch.group_path(gid))
    detail = cached.payload
    group = detail.get("group") or {}
    raw = detail.get("recipients") or []
    ids = [shape._int(r.get("filerId")) for r in raw]
    legs = await _legislators_by_filer(db, [i for i in ids if i])
    recipients = []
    for r in raw:
        fid = shape._int(r.get("filerId"))
        leg = legs.get(fid)
        if sitting_only and leg is None:
            continue
        recipients.append(
            {
                "filerId": fid,
                "name": shape.readable_name(r.get("name")),
                "total": shape._num(r.get("total")),
                "legislator": leg,
            }
        )
    to_context = None
    if context_filer_id is not None:
        to_context = next(
            (
                shape._num(r.get("total"))
                for r in raw
                if shape._int(r.get("filerId")) == context_filer_id
            ),
            None,
        )
    return {
        "alpha": True,
        "donor": {
            **shape.donor_search_row(group),
            "committeesFunded": len(raw),
            "legislatorsFunded": len(legs),
        },
        "nameVariants": [
            {
                "name": v.get("canonical_name"),
                "state": v.get("canonical_state"),
                "zip5": v.get("canonical_zip5"),
            }
            for v in detail.get("variants") or []
        ],
        "toContext": to_context,
        "recipients": recipients,
        "recentGifts": shape.donor_gifts(detail),
        **cached.meta(),
    }


@router.get("/search")
async def money_search(
    db: DbSession,
    q: str | None = Query(None, max_length=80),
    mode: Literal["search", "top"] = "search",
) -> dict[str, Any]:
    """Committees, donors and legislators matching `q`, or the biggest
    committees by total raised with mode=top."""
    if mode == "top":
        cached = await _read(db, watch.top_filers_path())
        filers = [shape.filer_search_row(f) for f in (cached.payload or [])[:25]]
        legs = await _legislators_by_filer(db, [f["filerId"] for f in filers])
        return {
            "filers": [{**f, "legislator": legs.get(f["filerId"])} for f in filers],
            "donors": [],
            "legislators": [],
            **cached.meta(),
        }
    try:
        term = watch.valid_search(q)
    except watch.BadInputError as e:
        raise _bad(e) from e
    if term is None:
        return {"filers": [], "donors": [], "legislators": []}

    filers_c = await _read(db, watch.filer_search_path(term))
    donors_c = await _read(db, watch.group_search_path(term))
    filers = [shape.filer_search_row(f) for f in (filers_c.payload or [])[:25]]
    legs = await _legislators_by_filer(db, [f["filerId"] for f in filers])

    pattern = f"%{term}%"
    leg_rows = (
        await db.execute(
            select(Legislator, MoneyLegislatorFiler.filer_id)
            .join(
                MoneyLegislatorFiler,
                MoneyLegislatorFiler.legislator_id == Legislator.id,
            )
            .where(
                Legislator.jurisdiction == "AR",
                MoneyLegislatorFiler.filer_id.is_not(None),
                or_(Legislator.full_name.ilike(pattern), Legislator.last_name.ilike(pattern)),
            )
            .order_by(Legislator.full_name)
            .limit(10)
        )
    ).all()
    return {
        "filers": [{**f, "legislator": legs.get(f["filerId"])} for f in filers],
        "donors": [shape.donor_search_row(g) for g in donors_c.payload or []],
        "legislators": [
            {
                "id": str(leg.id),
                "name": leg.full_name,
                "party": party_code(leg.party),
                "chamber": leg.chamber,
                "district": leg.district,
                "filerId": filer_id,
            }
            for leg, filer_id in leg_rows
        ],
        "fetchedAt": min(filers_c.fetched_at, donors_c.fetched_at).isoformat(),
        "stale": filers_c.stale or donors_c.stale,
        "source": {"name": watch.SOURCE_NAME, "url": watch.watch_base()},
    }


# ── Mirror for the paid MCP ─────────────────────────────────────────────────
# Same paths and payload shapes as the Arkansas Watch API, served from the
# cache. Inputs are validated and canonicalized, so each record has one cached
# copy no matter what limit the caller asks for.


def _limit(v: int | None, default: int, cap: int) -> int:
    return min(v if v is not None else default, cap)


@router.get("/watch/api/filers")
async def mirror_filers(
    db: DbSession,
    search: str | None = Query(None, max_length=80),
    limit: int | None = Query(None, ge=1, le=200),
) -> list[dict[str, Any]]:
    try:
        term = watch.valid_search(search) if search else None
    except watch.BadInputError as e:
        raise _bad(e) from e
    if search and term is None:
        return []
    if term:
        cached = await _read(db, watch.filer_search_path(term))
        cap = watch.FILER_SEARCH_LIMIT
    else:
        cached = await _read(db, watch.top_filers_path())
        cap = watch.TOP_FILERS_LIMIT
    return list(cached.payload or [])[: _limit(limit, cap, cap)]


@router.get("/watch/api/filers/{filer_id}")
async def mirror_filer(
    filer_id: int, db: DbSession, limit: int | None = Query(None, ge=1, le=500)
) -> dict[str, Any]:
    try:
        fid = watch.valid_filer_id(filer_id)
    except watch.BadInputError as e:
        raise _bad(e) from e
    cached = await _read(db, watch.filer_path(fid))
    n = _limit(limit, 50, watch.FILER_TXN_LIMIT)
    return {**cached.payload, "transactions": list(cached.payload.get("transactions") or [])[:n]}


@router.get("/watch/api/entity-groups")
async def mirror_groups(
    db: DbSession,
    search: str | None = Query(None, max_length=80),
    limit: int | None = Query(None, ge=1, le=200),
) -> list[dict[str, Any]]:
    try:
        term = watch.valid_search(search)
    except watch.BadInputError as e:
        raise _bad(e) from e
    if term is None:
        return []
    cached = await _read(db, watch.group_search_path(term))
    cap = watch.GROUP_SEARCH_LIMIT
    return list(cached.payload or [])[: _limit(limit, cap, cap)]


@router.get("/watch/api/entity-groups/{group_id}")
async def mirror_group(
    group_id: str, db: DbSession, limit: int | None = Query(None, ge=1, le=500)
) -> dict[str, Any]:
    try:
        gid = watch.valid_group_id(group_id)
    except watch.BadInputError as e:
        raise _bad(e) from e
    cached = await _read(db, watch.group_path(gid))
    n = _limit(limit, 50, watch.GROUP_TXN_LIMIT)
    return {**cached.payload, "transactions": list(cached.payload.get("transactions") or [])[:n]}
