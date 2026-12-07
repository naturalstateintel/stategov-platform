"""Rank bill and draft stakeholders by the strongest evidence for each name and kind."""

import logging
from collections.abc import Iterable
from typing import Literal

import httpx
from pydantic import BaseModel, TypeAdapter
from sqlalchemy import Text, and_, func, or_, select
from sqlalchemy.dialects.postgresql import array
from sqlalchemy.ext.asyncio import AsyncSession

from .code_citations import CodeLocation
from .config import get_settings
from .models import Bill, Committee, CommitteeAgenda, ScheduledMeeting, StakeholderRegistration
from .semsearch.client import http_client
from .subjects import SUBJECT_CATALOG, normalize_subjects

RegistrationKind = Literal["lobbyist", "principal", "association", "agency", "university"]
DEFAULT_LIMIT = 25
log = logging.getLogger(__name__)


class Stakeholder(BaseModel):
    name: str
    kind: RegistrationKind | Literal["witness"]
    matched_via: Literal["code", "subject", "witness", "registry"]
    citation: str | None = None
    subject: str | None = None
    committee: str | None = None
    clients: list[str] | None = None


class _MediaWitness(BaseModel):
    name: str
    meeting_id: str


_media_rows = TypeAdapter(list[_MediaWitness])


async def bill_witnesses(db: AsyncSession, bill: Bill) -> list[Stakeholder]:
    settings = get_settings()
    if not settings.media_api_url or not settings.media_api_internal_token:
        return []
    meetings = await db.execute(
        select(ScheduledMeeting.id, Committee.name)
        .select_from(CommitteeAgenda)
        .join(Committee, Committee.id == CommitteeAgenda.committee_id)
        .join(
            ScheduledMeeting,
            and_(
                ScheduledMeeting.committee_id == Committee.id,
                func.date(ScheduledMeeting.meeting_date) == func.date(CommitteeAgenda.meeting_date),
            ),
        )
        .where(
            CommitteeAgenda.bill_id == bill.id,
            ScheduledMeeting.jurisdiction == "AR",
            ScheduledMeeting.is_cancelled.is_(False),
            ScheduledMeeting.meeting_date <= func.now(),
        )
    )
    committees = {str(meeting_id): name for meeting_id, name in meetings}
    if not committees:
        return []
    try:
        response = await http_client().post(
            f"{settings.media_api_url.rstrip('/')}/internal/bill-witnesses",
            headers={"Authorization": f"Bearer {settings.media_api_internal_token}"},
            json={"bill_number": bill.bill_id, "meeting_ids": list(committees)},
            timeout=2.0,
        )
        response.raise_for_status()
        rows = _media_rows.validate_json(response.content)
    except (httpx.HTTPError, ValueError):
        log.warning("Witness lookup unavailable for bill %s", bill.id)
        return []
    return [
        Stakeholder(
            name=" ".join(row.name.split()),
            kind="witness",
            matched_via="witness",
            committee=committees[row.meeting_id],
        )
        for row in rows
        if row.meeting_id in committees and row.name.strip()
    ]


async def match_stakeholders(
    db: AsyncSession,
    locations: Iterable[CodeLocation],
    subjects: Iterable[str],
    *,
    witnesses: Iterable[Stakeholder] = (),
    limit: int = DEFAULT_LIMIT,
) -> list[Stakeholder]:
    labels = [SUBJECT_CATALOG[s] for s in normalize_subjects(list(subjects))]
    chapters = {}
    titles = {}
    # Prefer a concrete section as the explanatory citation within a chapter/title.
    for ref in sorted(locations, key=lambda r: (not r.section, r.sort_key())):
        citation = f"§ {ref.citation}" if ref.section else ref.citation
        chapters.setdefault(f"{ref.title}-{ref.chapter}", citation)
        titles.setdefault(ref.title, citation)
    ranked = [(0, w, w.committee or "") for w in witnesses]
    registry = StakeholderRegistration
    filters = []
    if chapters:
        filters.append(registry.code_chapters.has_any(array([*chapters, *titles], type_=Text)))
    if labels:
        filters.append(registry.subjects.has_any(array(labels, type_=Text)))
    if filters:
        for row in await db.scalars(select(registry).where(or_(*filters))):
            fields = dict(name=" ".join(row.name.split()), kind=row.kind, clients=row.clients)
            chapter = next((v for k, v in chapters.items() if k in row.code_chapters), None)
            title = next((v for k, v in titles.items() if k in row.code_chapters), None)
            if chapter or title:
                rank = 1 if chapter else 2
                match = Stakeholder(**fields, matched_via="code", citation=chapter or title)
            else:
                rank = 3
                subject = next(label for label in labels if label in row.subjects)
                match = Stakeholder(**fields, matched_via="subject", subject=subject)
            ranked.append((rank, match, row.source_key))

    ranked.sort(key=lambda r: (r[0], r[1].name.casefold(), r[1].kind, r[2], r[1].name))
    found = {}
    for _, match, _tie in ranked:
        found.setdefault((match.name.casefold(), match.kind), match)
        if len(found) == limit:
            break
    return list(found.values())
