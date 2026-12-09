"""GET /api/changes — a fingerprint of the public legislative record.

One cheap read that says whether anything a reader can see has changed:
bills (status, last action, disposition, title, filer), their sponsors,
actions, amendments, versions and their text, roll calls and each member's
vote, and the posted meetings and committee agendas from yesterday on. Each
part is a row count plus a hash of the fields that matter, and ``mark`` hashes
the parts together, so a client polls this and does its expensive work only
when ``mark`` moves. The StateGov data publisher uses it in place of paging
through /api/bills.

It reads only public tables and varies by nothing but its query, so it is
cacheable for 30 seconds: the ingester's fastest cadence is minutes.
"""

from __future__ import annotations

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Response
from pydantic import BaseModel
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..db import get_session
from ._jurisdiction import resolve_jurisdiction

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["changes"])

CACHE_SECONDS = 30

# Bills in scope: the jurisdiction (NULL spans all), optionally narrowed to
# the listed session codes.
_SCOPE = """
    FROM bills b
    JOIN sessions s ON s.id = b.session_id
    WHERE (CAST(:juris AS text) IS NULL OR s.jurisdiction = :juris)
      AND (CAST(:codes AS text[]) IS NULL OR s.code = ANY(CAST(:codes AS text[])))
      AND NOT bill_is_hidden(b.id)
"""

_PARTS: dict[str, str] = {
    "bills": f"""
        SELECT count(*), md5(coalesce(string_agg(
            concat_ws('|', s.code, b.bill_id, b.status, b.last_action_date, b.disposition,
                      b.title, b.subtitle, b.current_committee_id, b.filed_by),
            ',' ORDER BY s.code, b.bill_id), ''))
        {_SCOPE}
    """,
    "sponsors": f"""
        SELECT count(sp.*), md5(coalesce(string_agg(
            concat_ws('|', s.code, b.bill_id, l.arkleg_member_id, sp.sponsor_type,
                      l.full_name, l.sponsor_name, l.party, l.chamber, l.district),
            ',' ORDER BY s.code, b.bill_id, l.arkleg_member_id, sp.sponsor_type), ''))
        {_SCOPE.replace("FROM bills b", "FROM bill_sponsors sp JOIN legislators l ON l.id = sp.legislator_id JOIN bills b ON b.id = sp.bill_id")}
    """,
    "actions": f"""
        SELECT count(a.*), md5(coalesce(string_agg(
            concat_ws('|', b.bill_id, a.action_date, a.sequence, a.action_description, a.arkleg_rcs),
            ',' ORDER BY s.code, b.bill_id, a.action_date, a.sequence), ''))
        {_SCOPE.replace("FROM bills b", "FROM bill_actions a JOIN bills b ON b.id = a.bill_id")}
          AND a.validation_status IN ('clean', 'approved')
    """,
    "amendments": f"""
        SELECT count(m.*), md5(coalesce(string_agg(
            concat_ws('|', b.bill_id, m.amendment_number, m.chamber, m.status, m.filed_date),
            ',' ORDER BY b.bill_id, m.amendment_number, m.chamber), ''))
        {_SCOPE.replace("FROM bills b", "FROM amendments m JOIN bills b ON b.id = m.bill_id")}
    """,
    "versions": f"""
        SELECT count(v.*), md5(coalesce(string_agg(
            concat_ws('|', b.bill_id, v.doc_id, v.version_label, v.filed_date, v.pdf_url,
                      t.extract_status, t.source_url, t.source_resolution::text, t.pdf_sha256),
            ',' ORDER BY b.bill_id, v.doc_id, v.version_label), ''))
        {_SCOPE.replace("FROM bills b", "FROM bill_versions v LEFT JOIN bill_version_texts t ON t.bill_version_id = v.id JOIN bills b ON b.id = v.bill_id")}
    """,
    "votes": f"""
        SELECT count(r.*), md5(coalesce(string_agg(
            concat_ws('|', r.chamber, r.arkleg_rcs, r.yeas, r.nays, r.present, r.non_voting, r.excused),
            ',' ORDER BY r.chamber, r.arkleg_rcs), ''))
        {_SCOPE.replace("FROM bills b", "FROM roll_call_votes r JOIN bills b ON b.id = r.bill_id")}
    """,
    # Each member's position on each roll call: the vote ingester fills in
    # missing members without changing the tallies.
    "vote_members": f"""
        SELECT count(lv.*), md5(coalesce(string_agg(
            concat_ws('|', r.chamber, r.arkleg_rcs, l.arkleg_member_id, lv.position),
            ',' ORDER BY r.chamber, r.arkleg_rcs, l.arkleg_member_id), ''))
        {_SCOPE.replace("FROM bills b", "FROM legislator_votes lv JOIN roll_call_votes r ON r.id = lv.vote_id JOIN legislators l ON l.id = lv.legislator_id JOIN bills b ON b.id = r.bill_id")}
    """,
    "meetings": """
        SELECT count(*), md5(coalesce(string_agg(
            concat_ws('|', m.arkleg_meeting_id, m.meeting_date, m.location, m.description,
                      m.is_cancelled, m.committee_id, m.agenda_pdf_url, m.agenda_pdf_content_hash),
            ',' ORDER BY m.meeting_date, m.arkleg_meeting_id), ''))
        FROM scheduled_meetings m
        WHERE (CAST(:juris AS text) IS NULL OR m.jurisdiction = :juris)
          AND m.meeting_date >= now() - interval '1 day'
    """,
    # The bills on each committee's agenda. Rows are replaced every poll, so
    # the hash uses the committee code and the bill number, never row ids.
    "agendas": """
        SELECT count(*), md5(coalesce(string_agg(
            concat_ws('|', c.arkleg_committee_id, g.meeting_date, g.item_order, b.bill_id,
                      g.bill_subtitle, g.source, g.is_deferred, g.pulled_from_deferred),
            ',' ORDER BY g.meeting_date, c.arkleg_committee_id, g.item_order, g.source, b.bill_id), ''))
        FROM committee_agendas g
        JOIN committees c ON c.id = g.committee_id
        JOIN sessions s ON s.id = c.session_id
        LEFT JOIN bills b ON b.id = g.bill_id
        WHERE (CAST(:juris AS text) IS NULL OR s.jurisdiction = :juris)
          AND g.meeting_date >= now() - interval '1 day'
    """,
}


class ChangePart(BaseModel):
    count: int
    hash: str


class Changes(BaseModel):
    mark: str
    checked_at: datetime
    jurisdiction: str | None
    session_codes: list[str] | None
    parts: dict[str, ChangePart]


@router.get("/changes", response_model=Changes)
async def changes(
    db: DbSession,
    response: Response,
    jurisdiction: str | None = Query(
        None, description="Two-letter state, default 'AR'; 'ALL' spans every state"
    ),
    session_code: list[str] | None = Query(
        None, description="Limit the bill parts to these session codes (repeatable)"
    ),
) -> Changes:
    juris = resolve_jurisdiction(jurisdiction)
    codes = sorted({c.strip() for c in session_code or [] if c and c.strip()}) or None
    params: dict[str, Any] = {"juris": juris, "codes": codes}
    parts: dict[str, ChangePart] = {}
    for name, sql in _PARTS.items():
        count, digest = (await db.execute(text(sql), params)).one()
        parts[name] = ChangePart(count=int(count or 0), hash=digest or "")
    mark = hashlib.sha256(
        json.dumps({k: [p.count, p.hash] for k, p in parts.items()}, sort_keys=True).encode()
    ).hexdigest()[:16]
    response.headers["Cache-Control"] = f"public, max-age={CACHE_SECONDS}"
    return Changes(
        mark=mark,
        checked_at=datetime.now(UTC),
        jurisdiction=juris,
        session_codes=codes,
        parts=parts,
    )
