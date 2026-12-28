"""Where organization mail reads its settings from. The one seam to swap.

Today the StateGov app keeps a reader's watch lists, their amendment
routing and their saved reports on the account through SG.sync, which writes
follow groups (tenant_watch_groups):

- a watch list is group "my-<id>"; its app copy is {v: 1, list: {...}} and the
  list carries `bills` (["2027R:HB1001", ...]) and `route` ({def, people,
  added}: who hears about amendments, see app/components/amend-alerts.js).
  Its alert setting is tenant_watch_group_alerts (mode, stages, campuses).
- a saved report is group "sg1-rpt-<id>"; its app copy is {v: 1, doc: {...}}
  and a weekly report the owner chose to email carries doc.send = {on, day,
  at, to, title}.
- the report branding is group "sg1-report-brand", doc.name is the
  organization name the owner reports under.

In an organization (owner `org:<id>`), the lists are the same follow groups
under the organization's key, but the app keeps their routing in
org_alert_routing (the list's level and added people) and org_alert_levels
(each person's own level, `u:<clerk user id>` for a member, the added id for an
added person). Members come from Clerk; anyone in org_restricted_users for the
organization gets none of its mail, and a viewer an admin scoped to some lists
(watch_list_scope.py) gets none about the others. A member with no level of their own is
at Right away, the level the app shows them for themselves. Its saved reports
are rows of org_saved_reports (doc is the report itself, with the same `send`)
and its branding is the row of org_branding. A weekly report's replies go to
whoever last saved it.

The jobs read WatchList, ReportSchedule and Owner, never the tables.
"""

from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from typing import Any

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..org_roles import clerk_org_members, overlay_app_roles
from ..visibility import all_hidden_refs, ref_key
from ..watch_list_scope import scoped_viewers

logger = logging.getLogger(__name__)

LEVELS = ("now", "digest", "app", "off")
LIST_DEF = "digest"
ME_DEF = "now"
EMAIL_RE = re.compile(r"^[^\s@]+@[^\s@]+\.[^\s@]+$")
KEY_RE = re.compile(r"^(\d{4}[A-Z][A-Z0-9]{0,3}):([A-Z]{1,4}\d{1,6})$")


@dataclass
class Owner:
    key: str
    email: str | None = None
    name: str | None = None
    org_id: str | None = None
    org_name: str | None = None
    # an organization's members from Clerk: user_id, name, email
    members: list[dict] = field(default_factory=list)
    # walled off from an organization (org_restricted_users): clerk user ids, emails
    walled_ids: set[str] = field(default_factory=set)
    walled_emails: set[str] = field(default_factory=set)
    # Clerk's roster was incomplete and a person walled off by user id alone
    # has no known address: mail addressed only by email (added people,
    # weekly report recipients) could reach them, so it is held this pass.
    hold_by_address: bool = False
    # Viewers an admin scoped to some lists (watch_list_scope.py): clerk user id
    # -> the list ids they may read. A member not here reads every list.
    list_scope: dict[str, frozenset[str]] = field(default_factory=dict)

    def reads(self, user_id: str | None, list_id: str) -> bool:
        """True when this member may read the list: never a list a scoped viewer
        was not given, so its mail never reaches them."""
        scope = self.list_scope.get(user_id or "")
        return scope is None or list_id in scope

    def is_admin(self, user_id: str | None) -> bool:
        """True when Clerk's roster lists this person as an admin or owner."""
        return bool(user_id) and any(
            m.get("user_id") == user_id and m.get("role") in ("admin", "owner")
            for m in self.members
        )

    def walled(self, email: str | None, user_id: str | None = None) -> bool:
        """True for a person walled off from this organization, by user id or email."""
        return bool(user_id and user_id in self.walled_ids) or bool(
            email and email.strip().lower() in self.walled_emails
        )


@dataclass
class Person:
    pid: str
    name: str
    email: str
    level: str
    me: bool = False


@dataclass
class WatchList:
    owner_key: str
    list_id: str
    name: str
    bills: list[str]
    amend_on: bool
    campuses: list[str]
    excluded: list[str]
    route_def: str
    route_people: dict[str, str]
    added: list[dict[str, str]]


@dataclass
class ReportSchedule:
    owner_key: str
    report_id: str
    title: str
    scope: str
    statement: str | None
    day: int  # ISO weekday, Monday 1 to Sunday 7
    at: str  # "HH:MM" Central
    to: list[str] = field(default_factory=list)
    reply_to: str | None = None
    # Who last saved an organization's report. None for a report kept as a group.
    saved_by: str | None = None
    # A report on several lists (the app's doc.scopes). Empty: `scope` alone.
    scopes: list[str] = field(default_factory=list)


def norm_route(r: Any) -> tuple[str, dict[str, str], list[dict[str, str]]]:
    """The app's norm() for routing (amend-alerts.js), on the server."""
    x = r if isinstance(r, dict) else {}
    people = (
        {str(k)[:80]: v for k, v in (x.get("people") or {}).items() if v in LEVELS}
        if isinstance(x.get("people"), dict)
        else {}
    )
    added = []
    for p in (x.get("added") or [])[:50] if isinstance(x.get("added"), list) else []:
        if isinstance(p, dict) and p.get("id") and p.get("name"):
            added.append(
                {
                    "id": str(p["id"])[:40],
                    "name": str(p["name"])[:80],
                    "email": str(p.get("email") or "").strip().lower()[:160],
                }
            )
    d = x.get("def")
    return (d if d in LEVELS and d != "off" else LIST_DEF), people, added


def people_of(wl: WatchList, owner: Owner) -> list[Person]:
    """Everyone with an email address and their level on this list.

    Leaves out anyone walled off from the organization (org_restricted_users),
    a member by user id or email, an added person by email, and a viewer an
    admin scoped to other lists (owner.reads). Added people are left out
    altogether while owner.hold_by_address is set.
    """
    out: list[Person] = []
    if owner.email and owner.key.startswith("user:"):
        out.append(
            Person(
                "me", owner.name or "You", owner.email, wl.route_people.get("me", ME_DEF), me=True
            )
        )
    for m in owner.members:
        email = str(m.get("email") or "").strip().lower()
        if owner.walled(email, str(m.get("user_id") or "")):
            continue
        if not owner.reads(str(m.get("user_id") or ""), wl.list_id):
            continue
        if EMAIL_RE.match(email):
            pid = f"u:{m['user_id']}"
            out.append(Person(pid, m.get("name") or email, email, wl.route_people.get(pid, ME_DEF)))
    for p in [] if owner.hold_by_address else wl.added:
        if p["email"] and EMAIL_RE.match(p["email"]) and not owner.walled(p["email"]):
            out.append(
                Person(p["id"], p["name"], p["email"], wl.route_people.get(p["id"], wl.route_def))
            )
    return out


def person_user_id(owner_key: str, p: Person) -> str | None:
    """The Clerk user id behind a list person: a member's `u:<id>`, or the owner
    of a personal workspace. None for an added person with no account."""
    if p.pid.startswith("u:"):
        return p.pid[2:]
    if p.me and owner_key.startswith("user:"):
        return owner_key[5:]
    return None


@dataclass
class AlertMutes:
    """Bills each person muted in each workspace (org_bill_alert_mutes): the
    one-tap mute on a bill. A muted bill sends that person no alert, digest
    line or watch-list notice; their reports still list it."""

    rows: dict[tuple[str, str], set[str]] = field(default_factory=dict)

    def for_user(self, owner_key: str, user_id: str | None) -> set[str]:
        return self.rows.get((owner_key, user_id or ""), set())

    def muted(self, owner_key: str, p: Person, bill_key: str) -> bool:
        return bill_key.upper() in self.for_user(owner_key, person_user_id(owner_key, p))


async def alert_mutes(db: AsyncSession, owner_keys: list[str] | None = None) -> AlertMutes:
    rows = (
        await db.execute(
            text(
                "SELECT tenant_key, user_id, upper(bill_key) FROM org_bill_alert_mutes "
                "WHERE CAST(:k AS text[]) IS NULL OR tenant_key = ANY(CAST(:k AS text[]))"
            ),
            {"k": owner_keys},
        )
    ).all()
    out = AlertMutes()
    for tk, uid, key in rows:
        out.rows.setdefault((tk, uid), set()).add(key)
    return out


def org_of(owner_key: str) -> str | None:
    """The organization a workspace key belongs to: its id for `org:<id>`, else None."""
    return owner_key[4:] if owner_key.startswith("org:") else None


async def walled(
    db: AsyncSession, org_id: str, members: list[dict] | None = None
) -> tuple[set[str], set[str], set[str]]:
    """Clerk user ids and emails walled off from this organization (org_restricted_users),
    and the ids walled by id alone that the Clerk roster does not resolve to an address.

    A row that names a person only by Clerk user id also walls off every
    address known for that id (their `users` row and their Clerk membership),
    so the same person added to a list or a report by email gets nothing. A
    stored `users` address may be stale, so only the roster resolves such a row.
    """
    rows = (
        await db.execute(
            text(
                "SELECT r.clerk_user_id, r.email, u.email FROM org_restricted_users r "
                "LEFT JOIN users u ON u.clerk_user_id = r.clerk_user_id "
                "WHERE r.clerk_org_id = :o"
            ),
            {"o": org_id},
        )
    ).all()
    ids = {r[0] for r in rows if r[0]}
    emails = {e.strip().lower() for r in rows for e in (r[1], r[2]) if e and e.strip()}
    id_only = {r[0] for r in rows if r[0] and not (r[1] or "").strip()}
    found: set[str] = set()
    for m in members or []:
        email = str(m.get("email") or "").strip().lower()
        if email and str(m.get("user_id") or "") in ids:
            emails.add(email)
            found.add(str(m.get("user_id")))
    return ids, emails, id_only - found


def _clean_org_name(raw: Any, limit: int = 120) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = re.sub(r"[\r\n]+", " ", raw).strip()
    return cleaned[:limit] if cleaned else None


async def org_display_name(db: AsyncSession, org_id: str | None) -> str | None:
    """The name an organization's mail goes out under: its report branding name,
    else the tenant name, else the name Clerk has. None when nothing says."""
    if not org_id:
        return None
    brand = (
        await db.execute(
            text("SELECT doc FROM org_branding WHERE tenant_key = :k"), {"k": f"org:{org_id}"}
        )
    ).scalar()
    name = _clean_org_name(brand.get("name") if isinstance(brand, dict) else None)
    if name:
        return name
    row = (
        await db.execute(text("SELECT name FROM tenants WHERE clerk_org_id = :c"), {"c": org_id})
    ).first()
    if row:
        tenant_name = _clean_org_name(row[0])
        if tenant_name:
            return tenant_name
    try:
        from ..org_roles import clerk_org_name

        return _clean_org_name(await clerk_org_name(org_id))
    except Exception:  # pragma: no cover - network trouble never blocks mail
        logger.exception("org name lookup failed")
        return None


async def owner(db: AsyncSession, key: str) -> Owner:
    o = Owner(key=key)
    if key.startswith("user:"):
        row = (
            (
                await db.execute(
                    text(
                        """
                    SELECT u.email, t.name AS org_name, t.clerk_org_id
                    FROM users u LEFT JOIN tenants t ON t.id = u.tenant_id
                    WHERE u.clerk_user_id = :c
                    """
                    ),
                    {"c": key[5:]},
                )
            )
            .mappings()
            .first()
        )
        if row:
            o.email = (row["email"] or "").strip().lower() or None
            o.org_name = _clean_org_name(row["org_name"])
            o.org_id = row["clerk_org_id"]
    elif key.startswith("org:"):
        o.org_id = key[4:]
        row = (
            await db.execute(
                text("SELECT name FROM tenants WHERE clerk_org_id = :c"), {"c": o.org_id}
            )
        ).first()
        o.org_name = _clean_org_name(row[0]) if row else None
        o.members, complete = await clerk_org_members(o.org_id)
        o.members = await overlay_app_roles(db, o.org_id, o.members)
        o.list_scope = await scoped_viewers(db, o.org_id, o.members)
        o.walled_ids, o.walled_emails, unknown = await walled(db, o.org_id, o.members)
        if unknown and not complete:
            o.hold_by_address = True
            logger.warning(
                "org mail: roster for %s incomplete and %d user(s) walled by id are not on "
                "it; mail to added people and report recipients held this pass",
                o.org_id,
                len(unknown),
            )
    if key.startswith("org:"):
        brand = (
            await db.execute(text("SELECT doc FROM org_branding WHERE tenant_key = :k"), {"k": key})
        ).scalar()
    else:
        brand = (
            await db.execute(
                text(
                    "SELECT app_state -> 'doc' FROM tenant_watch_groups "
                    "WHERE tenant_key = :k AND watchlist_id = 'sg1-report-brand'"
                ),
                {"k": key},
            )
        ).scalar()
    name = _clean_org_name(brand.get("name") if isinstance(brand, dict) else None)
    if name:
        o.org_name = name
    return o


async def watch_lists(db: AsyncSession) -> list[WatchList]:
    rows = (
        (
            await db.execute(
                text(
                    """
                SELECT g.tenant_key, g.watchlist_id, g.label, g.app_state,
                       a.mode, a.stages, a.campuses, a.excluded
                FROM tenant_watch_groups g
                LEFT JOIN tenant_watch_group_alerts a
                  ON a.tenant_key = g.tenant_key AND a.watchlist_id = g.watchlist_id
                WHERE g.watchlist_id NOT LIKE 'sg1-%'
                  AND jsonb_typeof(g.app_state -> 'list') = 'object'
                """
                )
            )
        )
        .mappings()
        .all()
    )
    org_routes = await _org_routes(db)
    # An operator-hidden bill (hide_bill) gets no list mail of any kind: no
    # alert, digest line or report row. The list's saved copy keeps it.
    hidden = {ref_key(k) for k in await all_hidden_refs(db)}
    out = []
    for r in rows:
        lst = r["app_state"]["list"]
        mode = r["mode"] or "all"
        amend_on = mode == "all" or (mode == "stages" and "amended" in (r["stages"] or []))
        if r["tenant_key"].startswith("org:"):
            d, people, added = norm_route(org_routes.get((r["tenant_key"], r["watchlist_id"])))
        else:
            d, people, added = norm_route(lst.get("route"))
        bills = [
            b
            for b in (lst.get("bills") or [])
            if isinstance(b, str) and KEY_RE.match(b) and b.upper() not in hidden
        ]
        out.append(
            WatchList(
                owner_key=r["tenant_key"],
                list_id=r["watchlist_id"],
                name=str(lst.get("name") or r["label"] or "Watch list")[:200],
                bills=bills,
                amend_on=amend_on,
                campuses=list(r["campuses"] or []),
                excluded=list(r["excluded"] or []),
                route_def=d,
                route_people=people,
                added=added,
            )
        )
    return out


async def _org_routes(db: AsyncSession) -> dict[tuple[str, str], dict[str, Any]]:
    """Each organization list's routing in the app's shape ({def, people, added})."""
    out: dict[tuple[str, str], dict[str, Any]] = {}
    for tk, lid, lv, added in (
        await db.execute(
            text("SELECT tenant_key, list_id, default_level, added FROM org_alert_routing")
        )
    ).all():
        out[(tk, lid)] = {"def": lv, "people": {}, "added": added or []}
    for tk, lid, who, lv in (
        await db.execute(
            text("SELECT tenant_key, list_id, person_key, level FROM org_alert_levels")
        )
    ).all():
        out.setdefault((tk, lid), {"def": LIST_DEF, "people": {}, "added": []})["people"][who] = lv
    return out


def _clock(v: Any) -> str:
    s = str(v or "16:00")
    return s if re.match(r"^([01]\d|2[0-3]):[0-5]\d$", s) else "16:00"


def report_scopes(doc: Any) -> list[str]:
    """The lists a saved report covers: doc.scopes when the app saved several
    (W105D multi-list reports), else doc.scope alone. "all" means every list.
    A report saved before scopes existed reads exactly as it did."""
    if not isinstance(doc, dict):
        return ["all"]
    raw = doc.get("scopes")
    scopes = (
        [str(x).strip() for x in raw if isinstance(x, str) and str(x).strip()][:50]
        if isinstance(raw, list)
        else []
    )
    if not scopes:
        scopes = [str(doc.get("scope") or "all")]
    return ["all"] if "all" in scopes else list(dict.fromkeys(scopes))


def schedule(
    owner_key: str,
    report_id: str,
    doc: Any,
    reply_to: str | None = None,
    saved_by: str | None = None,
) -> ReportSchedule | None:
    """A saved report as a weekly send, or None when it is not one that is on."""
    if not isinstance(doc, dict) or doc.get("kind") != "weekly":
        return None
    send = doc.get("send") or {}
    if not isinstance(send, dict) or send.get("on") is not True:
        return None
    to = sorted(
        {
            str(x).strip().lower()
            for x in (send.get("to") or [])
            if isinstance(x, str) and EMAIL_RE.match(x.strip())
        }
    )[:50]
    if not to:
        return None
    day = send.get("day")
    return ReportSchedule(
        owner_key=owner_key,
        report_id=report_id,
        title=str(send.get("title") or "your watch lists")[:160],
        scope=str(doc.get("scope") or "all"),
        scopes=report_scopes(doc),
        statement=doc.get("statement") if isinstance(doc.get("statement"), str) else None,
        day=day if isinstance(day, int) and 1 <= day <= 7 else 5,
        at=_clock(send.get("at")),
        to=to,
        reply_to=reply_to,
        saved_by=saved_by,
    )


async def report_schedules(db: AsyncSession) -> list[ReportSchedule]:
    own = (
        (
            await db.execute(
                text(
                    """
                SELECT tenant_key, watchlist_id, app_state -> 'doc' AS doc
                FROM tenant_watch_groups
                WHERE watchlist_id LIKE 'sg1-rpt-%'
                  AND app_state -> 'doc' -> 'send' ->> 'on' = 'true'
                """
                )
            )
        )
        .mappings()
        .all()
    )
    org = (
        (
            await db.execute(
                text(
                    """
                SELECT r.tenant_key, r.report_id, r.doc, r.updated_by, lower(u.email) AS reply_to
                FROM org_saved_reports r
                LEFT JOIN users u ON u.clerk_user_id = r.updated_by
                WHERE r.tenant_key LIKE 'org:%'
                  AND r.doc -> 'send' ->> 'on' = 'true'
                """
                )
            )
        )
        .mappings()
        .all()
    )
    orgs = [
        schedule(r["tenant_key"], r["report_id"], r["doc"], r["reply_to"], r["updated_by"])
        for r in org
    ]
    moved = {x.report_id for x in orgs if x}
    # Moving into an organization copies a person's reports there under the same
    # id; the organization's copy is the one that sends.
    mine = [
        schedule(
            r["tenant_key"], str((r["doc"] or {}).get("id") or r["watchlist_id"][4:]), r["doc"]
        )
        for r in own
    ]
    return [x for x in orgs if x] + [x for x in mine if x and x.report_id not in moved]
