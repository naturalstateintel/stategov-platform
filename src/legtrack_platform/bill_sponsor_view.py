"""How a bill's sponsors read to people, with the committee filer as fallback.

ArkLeg files some bills with no individual sponsor rows: the sponsor field
names a committee ("Joint Budget Committee", "House Management") and the
ingester keeps it on bills.filed_by. Anywhere a bill shows "Sponsor", a bill
with no bill_sponsors rows shows its filer instead of nothing.

The lead sponsor pick matches api/bills.py: a primary sponsor from the bill's
own chamber first (ArkLeg marks a House bill's Senate carrier primary too),
then alphabetically by full name.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Sequence
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .party import party_code

_COMMITTEE_RE = re.compile(r"\bcommittee\b|^(house|senate|joint)\b", re.IGNORECASE)

# A LEFT JOIN LATERAL giving `lead.full_name`, the bill's lead primary sponsor.
# The query must alias bills as `b`.
LEAD_SPONSOR_JOIN = """
LEFT JOIN LATERAL (
    SELECT l.full_name FROM bill_sponsors bs JOIN legislators l ON l.id = bs.legislator_id
    WHERE bs.bill_id = b.id AND bs.sponsor_type = 'primary'
    ORDER BY (l.chamber IS DISTINCT FROM b.chamber), l.full_name
    LIMIT 1
) lead ON true
"""
# The sponsor a bill shows: its lead primary sponsor, else its filer.
SPONSOR_SQL = "COALESCE(lead.full_name, NULLIF(btrim(b.filed_by), ''))"


def is_committee_name(name: str | None) -> bool:
    """True when a filer string names a committee or chamber body, not a member.

    "Joint Budget Committee", "House Management" and "Senate Efficiency" are;
    a short member name the ingester could not match ("S. Berry") is not."""
    return bool(name and _COMMITTEE_RE.search(name.strip()))


def filer_entry(filed_by: str) -> dict[str, Any]:
    """The synthetic primary sponsor for a bill with only a filer."""
    name = filed_by.strip()
    return {
        "full_name": name,
        "sponsor_type": "primary",
        "chamber": None,
        "party": None,
        "is_committee": is_committee_name(name),
    }


async def sponsor_summaries(
    db: AsyncSession, bill_ids: Sequence[uuid.UUID]
) -> dict[uuid.UUID, dict[str, Any]]:
    """{bill uuid: {primary_sponsor, sponsors, filed_by}} for each bill asked for."""
    if not bill_ids:
        return {}
    bills = (
        await db.execute(
            text("SELECT id, chamber, filed_by FROM bills WHERE id = ANY(:ids)"),
            {"ids": list(bill_ids)},
        )
    ).mappings().all()
    rows = (
        await db.execute(
            text(
                """
                SELECT bs.bill_id, bs.sponsor_type, l.full_name, l.chamber, l.party
                FROM bill_sponsors bs JOIN legislators l ON l.id = bs.legislator_id
                WHERE bs.bill_id = ANY(:ids)
                ORDER BY bs.bill_id, (bs.sponsor_type <> 'primary'), l.full_name
                """
            ),
            {"ids": list(bill_ids)},
        )
    ).mappings().all()
    by_bill: dict[uuid.UUID, list[dict]] = {}
    for r in rows:
        by_bill.setdefault(r["bill_id"], []).append(dict(r))
    out: dict[uuid.UUID, dict[str, Any]] = {}
    for b in bills:
        sponsors = by_bill.get(b["id"], [])
        filed_by = (b["filed_by"] or "").strip() or None
        if sponsors:
            primaries = sorted(
                (s["chamber"] != b["chamber"], s["full_name"])
                for s in sponsors
                if s["sponsor_type"] == "primary" and s["full_name"]
            )
            out[b["id"]] = {
                "primary_sponsor": primaries[0][1] if primaries else None,
                "sponsors": [
                    {
                        "full_name": s["full_name"],
                        "sponsor_type": s["sponsor_type"],
                        "chamber": s["chamber"],
                        "party": party_code(s["party"]),
                        "is_committee": False,
                    }
                    for s in sponsors
                ],
                "filed_by": filed_by,
            }
        else:
            out[b["id"]] = {
                "primary_sponsor": filed_by,
                "sponsors": [filer_entry(filed_by)] if filed_by else [],
                "filed_by": filed_by,
            }
    return out
