"""Anomaly feed — public read endpoint.

Returns surfaced anomalies enriched with the legislator + bill context
each rule references in its payload. Designed for the web shell's
`/feed` route. No auth — surface stays public per panel verdict.

Per-rule explainer strings (`_explainer`) are the only surface where
NV / P / E positions get rendered to humans. Keep that distinction
intact (panel 2026-05-08): "non-voting" by itself is gibberish.
"""

from __future__ import annotations

import contextlib
from datetime import datetime
from typing import Annotated, Any
from uuid import UUID

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ..models import Anomaly, Bill, Legislator, Session
from ._jurisdiction import resolve_jurisdiction

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["anomalies"])


class LegislatorBrief(BaseModel):
    arkleg_member_id: str
    full_name: str
    chamber: str | None
    party: str | None
    district: str | None


class BillBrief(BaseModel):
    bill_id: str
    title: str | None
    session_code: str
    introduced_date: datetime | None


class AnomalyOut(BaseModel):
    id: UUID
    rule: str
    surfaced_at: datetime
    payload: dict[str, Any]
    legislator: LegislatorBrief | None
    legislators: list[LegislatorBrief]
    bills: list[BillBrief]
    explainer: str


def _explainer(rule: str, payload: dict[str, Any]) -> str:
    if rule == "source_snapshot_rejected":
        return (
            f"Source update held for review: {payload.get('missing_count', '?')} "
            "previously observed action occurrences were absent. Last accepted "
            "actions were retained; new actions in that update were not published. "
            "This records a past rejection, not the current health of the feed."
        )
    if rule == "blr_action_quarantine":
        held = payload.get("mode") == "live"
        return (
            f"{'Action withheld' if held else 'Action flagged'} for source review "
            f"({payload.get('blr_rule', 'BLR')}): {payload.get('detail', 'breaks a legislative sequence rule')}."
            + ("" if held else " It is still published.")
        )
    if rule == "blr_metadata_guard":
        kept = ", ".join(payload.get("kept_fields") or []) or "fields"
        return f"Kept the prior {kept}: the source update emptied, cut or changed it."
    if rule == "acts_register_reconciliation":
        approved = payload.get("approved_date")
        return (
            f"{payload.get('bill_id', 'A bill')} is Act {payload.get('act_number', '?')} in the "
            "official Acts register"
            + (f", approved {approved}" if approved else "")
            + f". The action feed left it {payload.get('previous_disposition', 'pending')}; "
            "it is now recorded as enacted."
        )
    if rule == "acts_register_conflict":
        return (
            f"{payload.get('bill_id', 'A bill')} is Act {payload.get('recorded_act_number', '?')} "
            f"on record but Act {payload.get('register_act_number', '?')} in the official Acts "
            "register. Nothing was changed."
        )
    if rule == "source_targeted_correction":
        return (
            f"Source corrected {payload.get('missing_count', '?')} previously published "
            "actions. The correction was accepted and the diff recorded."
        )
    if rule == "sponsor_surge":
        cnt = payload.get("count", "?")
        win = payload.get("window_days", "?")
        baseline = payload.get("baseline_weekly")
        observed = payload.get("baseline_observed_weeks", 0)
        if baseline is not None and observed and observed > 0:
            return (
                f"Filed {cnt} bills in {win} days · "
                f"member's active-week median is {baseline} "
                f"(over {observed} prior active weeks)"
            )
        if baseline is not None:
            return (
                f"Filed {cnt} bills in {win} days · "
                f"no prior filing history (fallback baseline {baseline}/wk)"
            )
        return f"Filed {cnt} bills in {win} days"
    if rule == "cosponsor_cluster":
        size = payload.get("cluster_size", "?")
        bcnt = payload.get("bill_count", "?")
        win = payload.get("window_days", "?")
        return (
            f"Same {size}-member cosponsor block on {bcnt} bills in {win} days"
        )
    if rule == "voted_against_own_bill":
        # Panel 2026-05-08: NV/P/E are politically distinct and "voted
        # non-voting" reads like a software bug. Render each position
        # in plain English with the political distinction intact.
        position = payload.get("position", "?")
        return {
            "N": "Voted no on their own bill",
            "P": "Voted Present (recorded abstention) on their own bill",
            "NV": "Didn't cast a vote on their own bill (present but not voting)",
            "E": "Was excused for the vote on their own bill",
        }.get(position, f"Position '{position}' on their own bill")
    if rule == "voted_against_own_caucus":
        party = payload.get("party", "?")
        member_pos = payload.get("member_position", "?")
        majority = payload.get("caucus_majority", "?")
        cy = payload.get("caucus_yeas", "?")
        cn = payload.get("caucus_nays", "?")
        party_long = {"R": "Republican", "D": "Democratic"}.get(party, party)
        pos_word = {"Y": "yes", "N": "no"}.get(member_pos, member_pos)
        maj_word = {"Y": "yes", "N": "no"}.get(majority, majority)
        return (
            f"Voted {pos_word} while {party_long} caucus voted {maj_word} "
            f"({cy}-{cn})"
        )
    return rule.replace("_", " ").capitalize()


# Payload keys that name a bill by its internal UUID rather than measure number.
_UUID_BILL_KEYS = ("bill_uuid",)
# Payload keys holding a list of measure numbers.
_MEASURE_LIST_KEYS = ("bill_ids", "missing_bill_ids")


def _as_list(value: Any) -> list[Any]:
    if value is None:
        return []
    return list(value) if isinstance(value, list | tuple) else [value]


def _without_hidden(
    payload: dict[str, Any], hidden_by_measure: dict[str, bool], hidden_uuids: set[str]
) -> tuple[dict[str, Any], bool]:
    """The payload with hidden bills cut, and whether the whole anomaly goes.

    An anomaly about one bill (`bill_id` / `bill_uuid`) goes when that bill is
    hidden. A list anomaly loses its hidden bills, and goes when none are left."""
    if any(str(u) in hidden_uuids for k in _UUID_BILL_KEYS for u in _as_list(payload.get(k))):
        return payload, True
    single = payload.get("bill_id")
    if isinstance(single, str) and hidden_by_measure.get(single):
        return payload, True
    out = payload
    for key in _MEASURE_LIST_KEYS:
        values = payload.get(key)
        if not isinstance(values, list) or not values:
            continue
        kept = [
            v for v in values
            if not (isinstance(v, str) and (hidden_by_measure.get(v) or v in hidden_uuids))
        ]
        if len(kept) == len(values):
            continue
        if not kept:
            return payload, True
        out = {**out, key: kept}
    return out, False


@router.get("/anomalies", response_model=list[AnomalyOut])
async def list_anomalies(
    db: DbSession,
    rule: str | None = Query(None, description="Filter by rule name"),
    jurisdiction: str | None = Query(
        None,
        description="Two-letter state scope (default 'AR'; 'ALL' spans states)",
    ),
    limit: int = Query(50, ge=1, le=200),
    offset: int = Query(0, ge=0),
) -> list[AnomalyOut]:
    juris = resolve_jurisdiction(jurisdiction)
    stmt = select(Anomaly).order_by(Anomaly.surfaced_at.desc())
    if rule:
        stmt = stmt.where(Anomaly.rule == rule)
    if juris is not None:
        stmt = stmt.where(Anomaly.jurisdiction == juris)
    stmt = stmt.limit(limit).offset(offset)
    anomalies = (await db.execute(stmt)).scalars().all()

    # Collect ids referenced in payloads so we can resolve in one round-trip each.
    leg_uuids: set[UUID] = set()
    bill_ids: set[str] = set()
    bill_uuids: set[UUID] = set()
    for a in anomalies:
        leg = a.payload.get("legislator_id")
        if leg:
            with contextlib.suppress(ValueError, TypeError):
                leg_uuids.add(UUID(leg))
        # cosponsor_cluster carries an array of legislator UUIDs.
        for leg_id in a.payload.get("legislator_ids", []) or []:
            if isinstance(leg_id, str):
                with contextlib.suppress(ValueError, TypeError):
                    leg_uuids.add(UUID(leg_id))
        for bid in a.payload.get("bill_ids", []) or []:
            if isinstance(bid, str):
                bill_ids.add(bid)
        # vote-based rules carry a single bill_id rather than the array
        # form sponsor_surge / cosponsor_cluster use.
        single_bid = a.payload.get("bill_id")
        if isinstance(single_bid, str):
            bill_ids.add(single_bid)
        for raw in _as_list(a.payload.get("missing_bill_ids")):
            if not isinstance(raw, str):
                continue
            try:
                bill_uuids.add(UUID(raw))
            except ValueError:
                bill_ids.add(raw)
        for key in _UUID_BILL_KEYS:
            for raw in _as_list(a.payload.get(key)):
                with contextlib.suppress(ValueError, TypeError):
                    bill_uuids.add(UUID(str(raw)))

    leg_by_id: dict[UUID, Legislator] = {}
    if leg_uuids:
        leg_rows = (
            await db.execute(
                select(Legislator).where(Legislator.id.in_(leg_uuids))
            )
        ).scalars().all()
        leg_by_id = {row.id: row for row in leg_rows}

    bill_by_id: dict[str, tuple[Bill, str]] = {}
    hidden_by_measure: dict[str, bool] = {}
    if bill_ids:
        # Payloads carry bare measure numbers (HB1234) which collide across
        # states — hydrate within the active jurisdiction so an AR anomaly's
        # bill can't resolve to the MS bill of the same number. Under 'ALL'
        # this stays cross-state (acceptable while detectors are AR-only).
        bill_stmt = (
            select(Bill, Session.code, func.bill_is_hidden(Bill.id))
            .join(Session, Bill.session_id == Session.id)
            .where(Bill.bill_id.in_(bill_ids))
        )
        if juris is not None:
            bill_stmt = bill_stmt.where(Session.jurisdiction == juris)
        rows = (await db.execute(bill_stmt)).all()
        # If a bill exists in multiple sessions, prefer the most recent
        # by year — matches the rest of the API's resolver behavior.
        for b, code, hidden in rows:
            cur = bill_by_id.get(b.bill_id)
            if cur is None or code > cur[1]:
                bill_by_id[b.bill_id] = (b, code)
                hidden_by_measure[b.bill_id] = bool(hidden)

    # An operator-hidden bill (`hide_bill`) leaves the feed: an anomaly about
    # only hidden bills is dropped, and a hidden bill is cut from the rest.
    hidden_uuids: set[str] = set()
    if bill_uuids:
        hidden_uuids = {
            str(r[0])
            for r in (
                await db.execute(
                    select(Bill.id).where(Bill.id.in_(bill_uuids), func.bill_is_hidden(Bill.id))
                )
            ).all()
        }

    def _to_brief(leg_obj: Legislator) -> LegislatorBrief:
        return LegislatorBrief(
            arkleg_member_id=leg_obj.arkleg_member_id,
            full_name=leg_obj.full_name,
            chamber=leg_obj.chamber,
            party=leg_obj.party,
            district=leg_obj.district,
        )

    out: list[AnomalyOut] = []
    for a in anomalies:
        payload, dropped = _without_hidden(a.payload, hidden_by_measure, hidden_uuids)
        if dropped:
            continue
        leg_brief: LegislatorBrief | None = None
        leg_str = a.payload.get("legislator_id")
        if leg_str:
            try:
                leg_obj = leg_by_id.get(UUID(leg_str))
            except (ValueError, TypeError):
                leg_obj = None
            if leg_obj is not None:
                leg_brief = _to_brief(leg_obj)

        legislators: list[LegislatorBrief] = []
        for leg_id in a.payload.get("legislator_ids", []) or []:
            if not isinstance(leg_id, str):
                continue
            try:
                leg_obj = leg_by_id.get(UUID(leg_id))
            except (ValueError, TypeError):
                continue
            if leg_obj is not None:
                legislators.append(_to_brief(leg_obj))

        bills: list[BillBrief] = []
        bill_keys: list[str] = list(payload.get("bill_ids", []) or [])
        single_bid_val = payload.get("bill_id")
        if isinstance(single_bid_val, str):
            bill_keys.append(single_bid_val)
        for bid in bill_keys:
            tup = bill_by_id.get(bid) if isinstance(bid, str) else None
            if tup is None:
                continue
            b, code = tup
            bills.append(
                BillBrief(
                    bill_id=b.bill_id,
                    title=b.title,
                    session_code=code,
                    introduced_date=b.introduced_date,
                )
            )

        out.append(
            AnomalyOut(
                id=a.id,
                rule=a.rule,
                surfaced_at=a.surfaced_at,
                payload=payload,
                legislator=leg_brief,
                legislators=legislators,
                bills=bills,
                explainer=_explainer(a.rule, payload),
            )
        )

    return out
