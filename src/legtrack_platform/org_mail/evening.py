"""The evening digest: one email per reader per Central day.

A reader turns it on for one workspace (org_digest_prefs: enabled, hour). On
each pass at or after their hour (Central), a reader who has not had today's
digest gets one covering their watch lists since their last finished digest
(or since Central midnight for the first one), so nothing between two digests
is left out, but never from before yesterday's Central midnight:

- per bill, in the owner's priority order (top, high, watch, then unset):
  actions, status changes, votes, agenda postings, and amendments, both the
  ones the ingester saw (amendment_filed, agenda_amendment) and the college
  build's finds in the same window, one line per amendment with its latest
  status (amendment_status_changed updates one already listed);
- new filings that match a list's keywords (topic_match on the list's topic
  subscription).

"Their watch lists" are the owner's lists the reader has not set to off
(sources.people_of levels; a member with no level of their own is at Right
away), and for a viewer an admin scoped to some lists, only those lists. A
member who left the organization, or is walled off from it
(org_restricted_users), gets nothing. A digest with nothing in it is not sent.

Sent once per reader per Central day: the dedupe key names the owner, the
reader and the date, and its log row's meta carries the window's end, where
the next digest starts.

When the organization has set a digest schedule in its alert policy
(org_alert_policies.digest_schedule, docs/specs/unified-alert-control.md),
that schedule decides when its readers' digests go out instead of each
reader's hour: once per slot (daily, twice daily, weekly on its weekday, or
hourly), in the schedule's timezone. A weekly digest reaches back a week. A
reader still turns the digest on and off in org_digest_prefs; personal
workspaces and organizations with no schedule keep the per-reader hour.
"""

from __future__ import annotations

import logging
import time
from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import date, datetime, timedelta
from typing import Any
from zoneinfo import ZoneInfo

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_policy import digest_slot_at, schedule_body
from ..visibility import all_hidden_refs, ref_key
from ..vote_tallies import has_vote_tally
from ..workers.list_alerts import campus_allows, list_allows
from . import sources, templates, triage
from .agenda import agenda_hits, allowed, bill_url, list_settings
from .jobs import (
    CENTRAL,
    STATUS_WORD,
    BillTitles,
    _day_label,
    _titles,
    _ts,
    amend_pdf,
    fetch_college,
    priorities,
    priority_rank,
)
from .send import FINAL, MAX_ATTEMPTS, STALE_PENDING_MINUTES, Message, deliver

logger = logging.getLogger(__name__)

DEFAULT_HOUR = 18
# Reader levels that get email; app only and off do not.
EMAIL_LEVELS = ("now", "digest")
# The preview's longest `days`.
MAX_DAYS = 7
# A sent digest never reaches back before the previous Central midnight minus
# this many days, however long since the last one.
CARRY_DAYS = 1
MAX_LINES = 8
BILL_EVENTS = (
    "important_action",
    "action_added",
    "status_changed",
    "amendment_filed",
    "agenda_amendment",
    "vote_recorded",
    "topic_match",
    # Read only to update the status of an amendment already in the digest.
    "amendment_status_changed",
)
# Line order within a bill: where it stands, then votes, agendas, amendments, actions.
_RANK = {"s": 0, "v": 1, "g": 2, "m": 3, "a": 4}


@dataclass
class Digest:
    owner: sources.Owner
    reader_id: str
    to: str
    since: datetime
    until: datetime
    bills: list[templates.DigestBill] = field(default_factory=list)
    matches: list[templates.DigestMatch] = field(default_factory=list)

    @property
    def empty(self) -> bool:
        return not self.bills and not self.matches

    @property
    def day(self) -> date:
        return self.until.astimezone(CENTRAL).date()

    def render(self, preview: bool = False) -> templates.Rendered:
        return templates.evening_digest_email(
            to=self.to,
            org_name=self.owner.org_name,
            day_label=_day_label(self.day),
            bills=self.bills,
            matches=self.matches,
            settings_url=templates.app_url("#/settings"),
            preview=preview,
        )

    def items(self) -> list[str]:
        return [b.bill_key for b in self.bills] + [f"match:{m.bill_key}" for m in self.matches]


def dedupe_key(owner_key: str, reader_id: str, day: date) -> str:
    return f"evening:{owner_key}:{reader_id}:{day.isoformat()}"


def slot_dedupe_key(
    owner_key: str, reader_id: str, schedule: dict[str, Any], slot: datetime
) -> str:
    """The dedupe key for one slot of an org schedule.

    Daily and weekly slots keep the plain per-day key, so a day already sent
    on the reader's hour is not sent again when the org sets a schedule.
    Twice-daily and hourly slots add the slot's local time.
    """
    local = slot.astimezone(ZoneInfo(schedule["timezone"]))
    base = dedupe_key(owner_key, reader_id, local.date())
    if schedule["frequency"] in ("daily", "weekly"):
        return base
    return f"{base}T{local.strftime('%H:%M')}"


def midnight(t: datetime) -> datetime:
    return datetime.combine(t.astimezone(CENTRAL).date(), datetime.min.time(), CENTRAL)


# ---------------------------------------------------------------------------
# The college build, for previews (the pass reads it once for everything)
# ---------------------------------------------------------------------------

_COLLEGE: dict[str, Any] = {"at": 0.0, "obj": None}
COLLEGE_TTL_S = 600.0


async def college_cached() -> dict[str, Any] | None:
    if _COLLEGE["obj"] is None or time.monotonic() - _COLLEGE["at"] > COLLEGE_TTL_S:
        obj = await fetch_college()
        if obj is not None:
            _COLLEGE.update(at=time.monotonic(), obj=obj)
    return _COLLEGE["obj"]


# ---------------------------------------------------------------------------
# Preferences
# ---------------------------------------------------------------------------


async def get_pref(db: AsyncSession, owner_key: str, reader_id: str) -> dict[str, Any]:
    row = (
        (
            await db.execute(
                text(
                    "SELECT enabled, hour, updated_at FROM org_digest_prefs "
                    "WHERE tenant_key = :k AND clerk_user_id = :u"
                ),
                {"k": owner_key, "u": reader_id},
            )
        )
        .mappings()
        .first()
    )
    if row is None:
        return {"enabled": False, "hour": DEFAULT_HOUR, "updated_at": None}
    return {
        "enabled": bool(row["enabled"]),
        "hour": int(row["hour"]),
        "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
    }


# ---------------------------------------------------------------------------
# Building one reader's digest
# ---------------------------------------------------------------------------


async def last_until(db: AsyncSession, owner_key: str, reader_id: str) -> datetime | None:
    """Where the reader's last finished digest window ended, from its log row.

    Only a final row counts. A failed or pending attempt (today's, being
    retried) did not deliver its window, so the retry covers it again.
    """
    v = (
        await db.execute(
            text(
                """
                SELECT meta->>'until' FROM org_mail_sends
                WHERE kind = 'evening_digest' AND owner_key = :o AND meta->>'reader' = :r
                  AND status = ANY(:final)
                ORDER BY created_at DESC LIMIT 1
                """
            ),
            {"o": owner_key, "r": reader_id, "final": list(FINAL)},
        )
    ).scalar()
    return _ts(v) if v else None


def _reader(
    o: sources.Owner, reader_id: str, fallback_email: str | None
) -> tuple[str, str, bool] | None:
    """(person key, email, is the owner) for this reader, or None when they get nothing here."""
    if o.key.startswith("user:"):
        if o.key[5:] != reader_id:
            return None
        email = o.email or fallback_email
        return ("me", email, True) if email else None
    if o.walled(None, reader_id):
        return None
    # Only a current member on the organization's roster; the fallback only
    # fills in a member's missing email, never membership itself.
    m = next((m for m in o.members if m.get("user_id") == reader_id), None)
    if m is None:
        return None
    email = str(m.get("email") or "").strip().lower() or (fallback_email or "").strip().lower()
    if not sources.EMAIL_RE.match(email):
        return None
    if o.walled(email):
        return None
    return f"u:{reader_id}", email, False


def _short(v: Any) -> str | None:
    t = _ts(v)
    if t is None:
        return None
    d = t.date() if len(str(v)) <= 10 else t.astimezone(CENTRAL).date()
    return f"{d.strftime('%b')} {d.day}"


def _amend_name(des: str) -> str:
    return f"{'Senate' if des[:1] == 'S' else 'House'} amendment {des[1:]}"


async def build(
    db: AsyncSession,
    owner_key: str,
    reader_id: str,
    now: datetime,
    college: dict[str, Any] | None,
    *,
    since: datetime | None = None,
    lists_all: list[sources.WatchList] | None = None,
    owner: sources.Owner | None = None,
    fallback_email: str | None = None,
) -> Digest | None:
    """One reader's digest up to `now`, or None when this reader gets no digest here."""
    o = owner or await sources.owner(db, owner_key)
    who = _reader(o, reader_id, fallback_email)
    if who is None:
        return None
    pid, email, _me = who
    if lists_all is None:
        lists_all = await sources.watch_lists(db)
    mine = [
        wl
        for wl in lists_all
        if wl.owner_key == owner_key
        and wl.route_people.get(pid, sources.ME_DEF) in EMAIL_LEVELS
        # A viewer an admin scoped never gets a list they were not given.
        and (_me or o.reads(reader_id, wl.list_id))
    ]
    if since is None:
        prev = await last_until(db, owner_key, reader_id)
        # Carries on from the last digest, so what happened after it is in
        # this one, but never from before yesterday's Central midnight.
        floor = midnight(now) - timedelta(days=CARRY_DAYS)
        since = max(prev, floor) if prev else midnight(now)
    d = Digest(owner=o, reader_id=reader_id, to=email, since=since, until=now)
    # Bills this reader muted (one tap on the bill) are left out of their digest.
    muted = (await sources.alert_mutes(db, [owner_key])).for_user(owner_key, reader_id)
    # Every line source below (alert events, agenda postings, college finds) is
    # checked against these at the end: a bill an operator hid, or this reader
    # muted, gets no line in their digest whichever source named it.
    blocked = {ref_key(k) for k in muted} | {ref_key(k) for k in await all_hidden_refs(db)}
    if muted:
        mine = [replace(wl, bills=[b for b in wl.bills if b.upper() not in muted]) for wl in mine]
    if not mine:
        return d
    names = {wl.list_id: wl.name for wl in mine}
    on_lists: dict[str, list[str]] = defaultdict(list)
    for wl in mine:
        for k in wl.bills:
            on_lists[k].append(wl.name)
    # Each list's own alert setting (mode, stages, campuses), applied per item
    # the same way the notifier and the agenda alert apply it.
    setting = await list_settings(db, [owner_key])

    bills: dict[str, templates.DigestBill] = {}
    seen: dict[str, set[tuple[str, str]]] = defaultdict(set)
    lines: dict[str, list[tuple[int, int, templates.DigestLine]]] = defaultdict(list)

    def bill(key: str, number: str, title: str | None) -> templates.DigestBill:
        if key not in bills:
            bills[key] = templates.DigestBill(
                bill_key=key, bill_id=number, title=title, url=bill_url(key)
            )
        return bills[key]

    def add(key: str, ident: tuple[str, str], line: templates.DigestLine, order: int = 0) -> None:
        if ident in seen[key]:
            return
        seen[key].add(ident)
        lines[key].append((_RANK[ident[0]], order, line))

    # One line per amendment, with its latest known status: a later event or
    # the college build's status replaces an earlier one, and a missing
    # status ("Filed" by default) never replaces a known one.
    amends: dict[str, dict[str, str]] = defaultdict(dict)

    def amend(key: str, des: str, raw: Any) -> None:
        word = STATUS_WORD.get(str(raw or "").lower())
        if word or des not in amends[key]:
            amends[key][des] = word or "Filed"

    def amend_des(p: dict) -> str | None:
        num = str(p.get("amendment_number") or "").strip()
        return (str(p.get("chamber") or "").upper()[:1] or "H") + num if num else None

    # The latest status change the ingester saw for each amendment in the
    # window. It never adds a line; it only updates one already here.
    changed: dict[tuple[str, str], str] = {}

    rows = (
        (
            await db.execute(
                text(
                    """
                SELECT e.event_type, e.payload, e.created_at, s.watchlist_id,
                       ses.code || ':' || b.bill_id AS key, b.bill_id AS number,
                       b.title, b.subtitle, b.status, b.plain_caption
                FROM alert_events e
                JOIN tenant_watch_subscriptions s ON s.id = e.subscription_item_id
                JOIN bills b ON b.id = e.bill_id
                JOIN sessions ses ON ses.id = b.session_id
                WHERE e.tenant_key = :tk
                  AND NOT bill_is_hidden(b.id)
                  AND NOT COALESCE((e.payload->>'baseline')::boolean, false)
                  AND NOT EXISTS (
                      SELECT 1 FROM bill_action_import_baselines baseline
                      WHERE baseline.action_id::text = e.payload->>'action_id'
                  )
                  AND e.created_at >= :since AND e.created_at < :until
                  AND s.watchlist_id = ANY(:lists)
                  AND e.event_type = ANY(:types)
                  AND (e.event_type <> 'important_action' OR e.payload ? 'editorial_overlay_id')
                ORDER BY e.created_at
                """
                ),
                {
                    "tk": owner_key,
                    "since": since,
                    "until": now,
                    "lists": list(names),
                    "types": list(BILL_EVENTS),
                },
            )
        )
        .mappings()
        .all()
    )
    matches: dict[str, templates.DigestMatch] = {}
    for i, r in enumerate(rows):
        p = r["payload"] if isinstance(r["payload"], dict) else {}
        key, et = r["key"], r["event_type"]
        if key.upper() in blocked:
            continue
        if et == "amendment_status_changed":
            des = amend_des(p)
            word = STATUS_WORD.get(str(p.get("new_status") or "").lower())
            if des and word:
                changed[(key, des)] = word
            continue
        if not list_allows(
            setting.get((owner_key, r["watchlist_id"])) or {},
            et,
            p,
            has_bill=True,
            title=r["title"],
            subtitle=r["subtitle"],
        ):
            continue
        display_title = r["plain_caption"] or r["title"]
        if et == "topic_match":
            m = matches.setdefault(
                key,
                templates.DigestMatch(
                    bill_key=key, bill_id=r["number"], title=display_title, url=bill_url(key)
                ),
            )
            for t in p.get("matched_terms") or []:
                if isinstance(t, str) and t not in m.terms:
                    m.terms.append(t)
            nm = names.get(r["watchlist_id"])
            if nm and nm not in m.lists:
                m.lists.append(nm)
            continue
        bill(key, r["number"], display_title)
        if et == "important_action":
            add(key, ("a", p["editorial_overlay_id"]),
                templates.DigestLine(str(p["label"])), -i)
        elif et == "action_added":
            desc = str(p.get("action_description") or "").strip()
            if desc:
                day = _short(p.get("action_date"))
                add(
                    key,
                    ("a", str(p.get("action_id") or desc)),
                    templates.DigestLine(f"{day}: {desc[:200]}" if day else desc[:200]),
                    -i,
                )
        elif et == "status_changed":
            st = r["status"] or p.get("status") or p.get("new_disposition")
            if st:
                add(
                    key,
                    ("s", str(p.get("new_disposition") or st)),
                    templates.DigestLine(f"Now: {st}"),
                )
        elif et in ("amendment_filed", "agenda_amendment"):
            des = amend_des(p)
            if des:
                amend(key, des, p.get("amendment_status"))
        elif et == "vote_recorded":
            ch = str(p.get("chamber") or "").upper()[:1]
            house = {"H": "House", "S": "Senate"}.get(ch, "Floor")
            yeas, nays = p.get("yeas"), p.get("nays")
            details = []
            if has_vote_tally(yeas, nays):
                details.append(f"{yeas} yeas, {nays} nays")
            if p.get("result") in ("passed", "failed"):
                details.append(p["result"])
            if not details:
                continue
            tally = ", ".join([f"{house} vote", *details])
            add(
                key,
                ("v", str(p.get("vote_id") or tally)),
                templates.DigestLine(tally, p.get("source_url") or None, "Roll call"),
            )

    # Agenda postings, the same events the agenda alert reads.
    for h in await agenda_hits(db, [owner_key], since, now, midnight(since), list(names)):
        if not allowed(h, setting.get((h.owner_key, h.list_id))):
            continue
        bill(h.item.bill_key, h.item.bill_id, h.plain_caption or h.item.title)
        where = ", ".join(
            x for x in (h.item.committee, templates.when_label(h.item.when), h.item.location) if x
        )
        add(
            h.item.bill_key,
            ("g", h.item.id),
            templates.DigestLine(
                f"On the agenda: {where}" if where else "On a committee agenda",
                h.item.agenda_url,
                "Agenda",
            ),
        )
        for doc in h.item.documents[:5]:
            if doc.url.startswith("https://"):
                add(
                    h.item.bill_key,
                    ("gd", h.item.id, doc.url),
                    templates.DigestLine(
                        f"Exhibit: {doc.label}",
                        doc.url,
                        "Document",
                    ),
                )

    # The college build's amendment finds in the same window.
    if college:
        rows_c = {
            f"{a[0]}|{a[1]}": a
            for a in (college.get("amendments") or [])
            if isinstance(a, list) and len(a) >= 4
        }
        finds = []
        for aid, v in (college.get("found") or {}).items():
            t = _ts(v)
            key, _, des = aid.partition("|")
            if t and since <= t < now and key in on_lists and des and aid in rows_c:
                finds.append((key, des, rows_c[aid]))
        titles = await _titles(db, {k for k, _d, _a in finds}) if finds else {}

        def amend_ok(key: str) -> bool:
            # A list that keeps amendments (its mode and stages) and whose
            # campus names, if any, the bill's title matches.
            ti = titles.get(key, BillTitles())
            return any(
                key in wl.bills
                and wl.amend_on
                and (not wl.campuses or campus_allows(ti.title, ti.subtitle, wl.campuses, wl.excluded))
                for wl in mine
            )

        finds = [f for f in finds if amend_ok(f[0])]
        if finds:
            for key, des, a in finds:
                bill(key, key.split(":")[1], titles.get(key, BillTitles()).display_title)
                amend(key, des, a[3])

    for (key, des), word in changed.items():
        if des in amends.get(key, {}):
            amends[key][des] = word

    # The digest's amendments, tagged from their text in one read.
    tags = await triage.amendment_tags(
        db, {(key, des) for key, by_des in amends.items() for des in by_des}
    )
    for key, by_des in amends.items():
        for des, stw in by_des.items():
            add(
                key,
                ("m", des),
                templates.DigestLine(
                    f"{_amend_name(des)}, {stw.lower()}",
                    amend_pdf(key, des),
                    "Amendment PDF",
                    triage=tags.get((key, des)),
                ),
            )

    pri = await priorities(db, owner_key)
    for key, b in bills.items():
        if key.upper() in blocked:
            continue
        got = [x for _r, _o, x in sorted(lines[key], key=lambda t: (t[0], t[1]))]
        if not got:
            continue
        b.lines = got[:MAX_LINES]
        if len(got) > MAX_LINES:
            more = len(got) - MAX_LINES
            b.lines.append(
                templates.DigestLine(
                    f"{more} more {'update' if more == 1 else 'updates'}", b.url, "Open in StateGov"
                )
            )
        b.priority = pri.get(key)
        b.lists = list(dict.fromkeys(on_lists.get(key) or []))
        d.bills.append(b)
    d.bills.sort(key=lambda b: (priority_rank(b.priority), b.bill_id))
    d.matches = sorted(
        (m for m in matches.values() if m.bill_key.upper() not in blocked),
        key=lambda m: m.bill_id,
    )
    return d


# ---------------------------------------------------------------------------
# The pass
# ---------------------------------------------------------------------------


async def _due(db: AsyncSession, dk: str) -> bool:
    """False when today's digest for this key is already claimed, unless it may be retried."""
    row = (
        await db.execute(
            text(
                """
                SELECT 1 FROM org_mail_sends
                WHERE dedupe_key = :dk
                  AND NOT (attempts < :most
                           AND (status = 'failed'
                                OR (status = 'pending'
                                    AND updated_at < now() - make_interval(mins => :stale))))
                """
            ),
            {"dk": dk, "most": MAX_ATTEMPTS, "stale": STALE_PENDING_MINUTES},
        )
    ).first()
    return row is None


async def evening_digest(
    db: AsyncSession, now: datetime, college: dict[str, Any] | None
) -> dict[str, int]:
    counts: dict[str, int] = defaultdict(int)
    local = now.astimezone(CENTRAL)
    rows = (
        await db.execute(
            text(
                """
                SELECT p.tenant_key, p.clerk_user_id, p.hour, oap.digest_schedule
                FROM org_digest_prefs p
                LEFT JOIN org_alert_policies oap ON oap.tenant_key = p.tenant_key
                WHERE p.enabled
                ORDER BY p.tenant_key, p.clerk_user_id
                """
            )
        )
    ).all()
    due: list[tuple[str, str, str, datetime | None]] = []
    for owner_key, reader_id, hour, stored in rows:
        schedule = schedule_body(stored) if not owner_key.startswith("user:") else None
        if schedule is None:
            # No org schedule: the reader's own hour, Central.
            if hour <= local.hour:
                due.append(
                    (owner_key, reader_id, dedupe_key(owner_key, reader_id, local.date()), None)
                )
            continue
        slot = digest_slot_at(schedule, now)
        if slot is None:
            continue
        since = None
        if schedule["frequency"] == "weekly":
            prev = await last_until(db, owner_key, reader_id)
            floor = midnight(now) - timedelta(days=7)
            since = max(prev, floor) if prev else floor
        due.append(
            (owner_key, reader_id, slot_dedupe_key(owner_key, reader_id, schedule, slot), since)
        )
    if not due:
        return dict(counts)
    lists_all: list[sources.WatchList] | None = None
    owners: dict[str, sources.Owner] = {}
    for owner_key, reader_id, dk, since in due:
        if not await _due(db, dk):
            continue
        if lists_all is None:
            lists_all = await sources.watch_lists(db)
        if owner_key not in owners:
            owners[owner_key] = await sources.owner(db, owner_key)
        d = await build(
            db,
            owner_key,
            reader_id,
            now,
            college,
            since=since,
            lists_all=lists_all,
            owner=owners[owner_key],
        )
        if d is None or d.empty:
            continue
        r = d.render()
        o = d.owner
        st = await deliver(
            db,
            Message(
                kind="evening_digest",
                dedupe_key=dk,
                to=d.to,
                subject=r.subject,
                html=r.html,
                text=r.text,
                owner_key=owner_key,
                # Only organization mail carries the org id: the org's send log
                # and export select by it, and a personal digest is not theirs.
                org_id=sources.org_of(owner_key),
                org_name=o.org_name,
                items=d.items(),
                meta={
                    "reader": reader_id,
                    "since": d.since.isoformat(),
                    "until": d.until.isoformat(),
                    "bills": len(d.bills),
                    "matches": len(d.matches),
                },
            ),
        )
        counts[f"evening_digest:{st}"] += 1
    return dict(counts)
