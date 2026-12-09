"""On the agenda: a watch-list bill newly placed on a committee agenda.

Reads the alert events the ingester writes for watch-list bills (tenant keyed,
one per list the bill is on):

- `agenda_changed` with change 'added': the bill appeared on a meeting's agenda;
- `hearing_scheduled`: the bill is on an agenda within 72 hours, the fallback
  when the first was never emitted for that meeting.

Each is one item, "<bill key>@<meeting key>". The meeting key is the
scheduled meeting's id, or the committee and time when no meeting row
matches, so both kinds of event for the same bill and meeting are one item
and a reader hears about it once per workspace (send.already_had). An item in
an unfinished send (pending, or failed with attempts left) is retried only in
that same item set (send.open_batches), so a lost provider answer never sends
it again inside a bigger batch. Items of a send that is out of attempts or too
old to retry stay reserved. A batch whose items no longer all qualify is
superseded, and its items that still qualify go out in a new batch.

Who hears, by each list's existing routing (sources.people_of), the same
levels amendment alerts use:

- right away: an `agenda_now` email per person per owner per pass (two when an
  unfinished batch is retried beside new items);
- digest: the item is in that reader's evening digest, when they turned it on;
- app only and off: no email.

The list's own alert setting applies as well (workers/list_alerts): a list set
to off, or to stages without hearings, sends nothing, and campus names narrow
by the bill's title. A person walled off from an organization
(org_restricted_users) gets none of its mail (sources.people_of). Only events created in the last
WINDOW_HOURS, for meetings that have not started, are not cancelled, and
still list the bill (no later 'removed' for it).
"""

from __future__ import annotations

import hashlib
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any
from urllib.parse import quote

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..agenda_positions import agenda_position, agenda_rank_join
from ..meeting_filters import real_meeting_sql
from ..workers.list_alerts import list_allows
from . import sources, templates
from .jobs import CENTRAL
from .send import Message, already_had, deliver, open_batches, supersede

logger = logging.getLogger(__name__)

# Events older than this are not announced. The pass runs every 10 minutes and
# every item is checked against what the person already had, so the overlap is
# safe; the window rides out a restart without replaying old agendas.
WINDOW_HOURS = 3
AGENDA_TYPES = ("agenda_changed", "hearing_scheduled")


@dataclass
class AgendaHit:
    """One agenda event for one list, as the jobs read it."""

    owner_key: str
    list_id: str
    event_type: str
    payload: dict[str, Any]
    created_at: datetime
    item: templates.AgendaItem
    subtitle: str | None
    plain_caption: str | None = None


def bill_url(key: str) -> str:
    return templates.app_url(f"#/bill/{quote(key, safe=':')}")


def _ts(v: Any) -> datetime | None:
    if isinstance(v, datetime):
        return v
    try:
        return datetime.fromisoformat(str(v))
    except ValueError:
        return None


_EVENT_COMMITTEE = "coalesce(e.committee_id, CAST(NULLIF(e.payload->>'committee_id', '') AS uuid))"
_LIVE_COMMITTEE = f"coalesce(m.committee_id, {_EVENT_COMMITTEE})"
_EVENT_DATE = "coalesce(m.meeting_date, CAST(e.payload->>'meeting_date' AS timestamptz))"

_HITS_SQL = f"""
    SELECT e.event_type, e.payload, e.created_at, e.tenant_key, s.watchlist_id,
           ses.code || ':' || b.bill_id AS key, b.bill_id AS number, b.title, b.subtitle, b.plain_caption,
           coalesce(e.payload->>'committee_name', c.name) AS committee,
           {_LIVE_COMMITTEE} AS committee_id,
           -- The meeting's current time: a reschedule moves it after the event.
           {_EVENT_DATE} AS meeting_date,
           live_agenda.position AS live_position,
           m.id AS meeting_id, m.location, m.agenda_pdf_url, m.is_cancelled,
           -- The latest add or remove this list got for the bill on this
           -- meeting; 'removed' means it is off the agenda now.
           (SELECT r.payload->>'change' FROM alert_events r
            WHERE r.event_type = 'agenda_changed'
              AND NOT COALESCE((r.payload->>'baseline')::boolean, false)
              AND r.tenant_key = e.tenant_key
              AND r.subscription_item_id = e.subscription_item_id
              AND r.bill_id = e.bill_id
              AND r.payload->>'meeting_id' = m.id::text
            ORDER BY r.seq DESC
            LIMIT 1) AS last_change
    FROM alert_events e
    JOIN tenant_watch_subscriptions s ON s.id = e.subscription_item_id
    JOIN bills b ON b.id = e.bill_id
    JOIN sessions ses ON ses.id = b.session_id
    LEFT JOIN LATERAL (
        SELECT sm.id, sm.committee_id, sm.meeting_date, sm.location, sm.description, sm.agenda_pdf_url, sm.is_cancelled
        FROM scheduled_meetings sm
        WHERE sm.id = CAST(NULLIF(e.payload->>'meeting_id', '') AS uuid)
           OR (NULLIF(e.payload->>'meeting_id', '') IS NULL
               AND sm.committee_id = {_EVENT_COMMITTEE}
               AND sm.meeting_date = CAST(e.payload->>'meeting_date' AS timestamptz))
        ORDER BY sm.is_cancelled, sm.id
        LIMIT 1
    ) m ON true
    LEFT JOIN committees c ON c.id = {_LIVE_COMMITTEE}
    {agenda_rank_join(_LIVE_COMMITTEE, _EVENT_DATE, "b.id")}
    WHERE e.tenant_key = ANY(:owners)
      AND NOT COALESCE((e.payload->>'baseline')::boolean, false)
      AND NOT coalesce(live_agenda.is_deferred,
                       (e.payload->>'is_deferred')::boolean AND
                       NOT coalesce((e.payload->>'pulled_from_deferred')::boolean, false), false)
      AND e.created_at >= :since AND e.created_at < :until
      AND (e.event_type = 'hearing_scheduled'
           OR (e.event_type = 'agenda_changed' AND e.payload->>'change' = 'added'))
      AND {_EVENT_DATE} >= :from_day
      -- ArkLeg parks placeholder meetings years out (2030-12-25).
      AND {_EVENT_DATE} < CAST(:from_day AS timestamptz) + interval '1 year'
      AND {real_meeting_sql("m")}
    ORDER BY e.created_at
"""


async def agenda_hits(
    db: AsyncSession,
    owners: list[str],
    since: datetime,
    until: datetime,
    from_day: datetime,
    lists: list[str] | None = None,
) -> list[AgendaHit]:
    """Agenda events for these owners' list bills in [since, until), one per list and item."""
    if not owners:
        return []
    q = _HITS_SQL
    params: dict[str, Any] = {
        "owners": owners,
        "since": since,
        "until": until,
        "from_day": from_day,
    }
    if lists is not None:
        q = q.replace(
            "ORDER BY e.created_at", "AND s.watchlist_id = ANY(:lists) ORDER BY e.created_at"
        )
        params["lists"] = lists
    rows = (await db.execute(text(q), params)).mappings().all()
    meeting_ids = sorted({r["meeting_id"] for r in rows if r["meeting_id"] is not None})
    docs_by_meeting: dict[Any, list[templates.AgendaDocument]] = defaultdict(list)
    if meeting_ids:
        doc_rows = (
            await db.execute(
                text(
                    "SELECT meeting_id, label, url, file_type "
                    "FROM meeting_documents "
                    "WHERE meeting_id = ANY(:mids) "
                    "ORDER BY meeting_id, item_order, created_at"
                ),
                {"mids": meeting_ids},
            )
        ).mappings().all()
        for d in doc_rows:
            if d["url"]:
                docs_by_meeting[d["meeting_id"]].append(
                    templates.AgendaDocument(
                        label=d["label"],
                        url=d["url"],
                        file_type=d["file_type"],
                    )
                )
    out: list[AgendaHit] = []
    seen: set[tuple[str, str, str]] = set()
    for r in rows:
        if r["is_cancelled"] or r["last_change"] == "removed":
            continue
        p = r["payload"] if isinstance(r["payload"], dict) else {}
        when = r["meeting_date"]
        if r["meeting_id"]:
            meeting = str(r["meeting_id"])
        elif r["committee_id"] and when:
            meeting = f"{r['committee_id']}@{when.astimezone(CENTRAL).isoformat()}"
        else:
            meeting = str(p.get("meeting_id") or "unknown")
        key = r["key"]
        item_id = f"{key}@{meeting}"
        if (r["tenant_key"], r["watchlist_id"], item_id) in seen:
            continue
        seen.add((r["tenant_key"], r["watchlist_id"], item_id))
        pos = (
            r["live_position"]
            or agenda_position(p.get("position_on_agenda"))
            or agenda_position(p.get("item_order"))
        )
        out.append(
            AgendaHit(
                owner_key=r["tenant_key"],
                list_id=r["watchlist_id"] or "",
                event_type=r["event_type"],
                payload=p,
                created_at=r["created_at"],
                subtitle=r["subtitle"],
                plain_caption=r["plain_caption"],
                item=templates.AgendaItem(
                    id=item_id,
                    bill_key=key,
                    bill_id=r["number"],
                    title=r["title"],
                    committee=r["committee"],
                    when=when or _ts(p.get("meeting_date")),
                    url=bill_url(key),
                    location=r["location"] or p.get("location"),
                    position=pos,
                    agenda_url=r["agenda_pdf_url"] or p.get("agenda_url"),
                    documents=list(docs_by_meeting.get(r["meeting_id"], ())),
                ),
            )
        )
    return out


async def list_settings(db: AsyncSession, owners: list[str]) -> dict[tuple[str, str], dict]:
    """Each list's alert setting (mode, stages, campuses, excluded); no row is every update."""
    if not owners:
        return {}
    rows = (
        (
            await db.execute(
                text(
                    "SELECT tenant_key, watchlist_id, mode, stages, campuses, excluded "
                    "FROM tenant_watch_group_alerts WHERE tenant_key = ANY(:o)"
                ),
                {"o": owners},
            )
        )
        .mappings()
        .all()
    )
    return {(r["tenant_key"], r["watchlist_id"]): dict(r) for r in rows}


def upcoming(hit: AgendaHit, now: datetime) -> bool:
    """The meeting has not started. A date with no time (Central midnight) counts all day."""
    when = hit.item.when
    if when is None:
        return True
    local = when.astimezone(CENTRAL)
    if local.hour == 0 and local.minute == 0:
        return local.date() >= now.astimezone(CENTRAL).date()
    return when > now


def allowed(hit: AgendaHit, setting: dict | None) -> bool:
    return list_allows(
        setting or {},
        hit.event_type,
        hit.payload,
        has_bill=True,
        title=hit.item.title,
        subtitle=hit.subtitle,
    )


async def agenda_alerts(db: AsyncSession, now: datetime) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    lists = {(wl.owner_key, wl.list_id): wl for wl in await sources.watch_lists(db) if wl.bills}
    owners = sorted({k[0] for k in lists})
    if not owners:
        return dict(counts)
    today = datetime.combine(now.astimezone(CENTRAL).date(), datetime.min.time(), CENTRAL)
    hits = await agenda_hits(db, owners, now - timedelta(hours=WINDOW_HOURS), now, today)
    if not hits:
        return dict(counts)
    settings = await list_settings(db, owners)
    mutes = await sources.alert_mutes(db, sorted(owners) or None)
    people: dict[str, sources.Owner] = {}

    # (owner, email) -> {"person": Person, "groups": {list_id: AgendaGroup}}
    batches: dict[tuple[str, str], dict[str, Any]] = {}
    for h in hits:
        wl = lists.get((h.owner_key, h.list_id))
        if wl is None or h.item.bill_key not in wl.bills or not upcoming(h, now):
            continue
        if not allowed(h, settings.get((h.owner_key, h.list_id))):
            continue
        if h.owner_key not in people:
            people[h.owner_key] = await sources.owner(db, h.owner_key)
        o = people[h.owner_key]
        for p in sources.people_of(wl, o):
            if p.level != "now":
                continue
            if mutes.muted(h.owner_key, p, h.item.bill_key):
                continue
            b = batches.setdefault((h.owner_key, p.email), {"person": p, "groups": {}})
            if p.me:
                b["person"] = p
            g = b["groups"].setdefault(wl.list_id, templates.AgendaGroup(wl.list_id, wl.name))
            if all(it.id != h.item.id for it in g.items):
                g.items.append(h.item)

    for (owner_key, email), b in batches.items():
        o = people[owner_key]
        p: sources.Person = b["person"]
        groups_all = [g for g in b["groups"].values() if g.items]
        current = sorted({it.id for g in groups_all for it in g.items})
        had = await already_had(db, email, "agenda_now", current, owner_key=owner_key)
        sets: list[list[str]] = []
        taken = set(had)
        for batch in await open_batches(db, owner_key, email, "agenda_now", current):
            items = set(batch.items)
            if items & taken or not batch.retry:
                # In flight, out of attempts, or too old to retry safely: its
                # items are reserved and never go out under another key.
                taken |= items
            elif items <= set(current):
                sets.append(sorted(items))
                taken |= items
            else:
                # Some of its items no longer qualify, so it can never be
                # retried as the same set. Close it; its items that still
                # qualify go out in a new batch below.
                await supersede(db, batch.id)
        rest = sorted(set(current) - taken)
        if rest:
            sets.append(rest)
        for ids in sets:
            keep = set(ids)
            groups = [
                templates.AgendaGroup(
                    g.list_id, g.list_name, [it for it in g.items if it.id in keep]
                )
                for g in groups_all
            ]
            groups = [g for g in groups if g.items]
            st = await _send_agenda(db, o, p, owner_key, email, groups, ids)
            counts[f"agenda_now:{st}"] += 1
    return dict(counts)


async def _batch_key(db: AsyncSession, base: str) -> str:
    """The dedupe key for an item set: `base`, or the first generation of it
    (`base:g2`, `base:g3`, ...) not held by a superseded send. A superseded
    row never sends again, so the same set qualifying later needs a new key;
    a live row keeps its key, and with it the dedupe guarantee."""
    n = 1
    while True:
        dk = base if n == 1 else f"{base}:g{n}"
        row = (
            await db.execute(
                text("SELECT meta ? 'superseded' FROM org_mail_sends WHERE dedupe_key = :dk"),
                {"dk": dk},
            )
        ).first()
        if row is None or not row[0]:
            return dk
        n += 1


async def _send_agenda(
    db: AsyncSession,
    o: sources.Owner,
    p: sources.Person,
    owner_key: str,
    email: str,
    groups: list[templates.AgendaGroup],
    ids: list[str],
) -> str:
    """One agenda_now email for exactly these items; the dedupe key hashes the item set."""
    dk = await _batch_key(
        db,
        f"agenda_now:{owner_key}:{email}:"
        + hashlib.sha256("|".join(ids).encode()).hexdigest()[:24],
    )
    if p.me or p.pid.startswith("u:"):
        change_url = templates.app_url(
            f"#/amendment-alerts?list={quote(groups[0].list_id, safe='')}"
        )
        note = None
    else:
        change_url = None
        note = f"To change it, write to {o.email}." if o.email else None
    r = templates.agenda_email(
        groups, to=email, org_name=o.org_name, change_url=change_url, change_note=note
    )
    return await deliver(
        db,
        Message(
            kind="agenda_now",
            dedupe_key=dk,
            to=email,
            subject=r.subject,
            html=r.html,
            text=r.text,
            owner_key=owner_key,
            # Only organization mail carries the org id: the org's send log
            # and export select by it, and a personal alert is not theirs.
            org_id=sources.org_of(owner_key),
            org_name=o.org_name,
            reply_to=o.email if not p.me else None,
            items=ids,
            meta={"lists": [g.list_id for g in groups], "person": p.pid},
        ),
    )
