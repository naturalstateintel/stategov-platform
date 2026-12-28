"""The scheduled organization mail: amendment alerts, the daily digest and weekly reports.

`run_once(db, now)` does one pass of everything that is due. The worker
(workers/org_mail.py) calls it every ORG_MAIL_INTERVAL_SECONDS. Every pass is
safe to repeat: each message is claimed in org_mail_sends before it is sent.

Amendment alerts read the hourly college build StateGov publishes
(ORG_MAIL_COLLEGE_URL, window.__COLLEGE__). Its `found` map stamps each
amendment with the moment a build first saw it ("2027R:HB1001|H1": iso), so:

- right away: amendments found in the last FRESH_HOURS that the person has not
  had yet, one email per person per owner per pass;
- daily digest: at DIGEST_HOUR Central or later, the amendments found on the
  Central day before, one email per person per owner per day.

Only amendments on bills in a watch list whose alerts include amendments are
sent, narrowed by the list's campus names like every other list alert.

Weekly reports: a saved weekly report whose owner turned on "Email it every
week" is sent on its day at or after its time (Central), once per day, to the
recipients the owner listed. Its content is read from the platform record at
send time: the bills in its scope, their actions and amendments in the last
seven days, and where each stands now, in the owner's priority order (top,
high, watch, then unset).

The agenda alert (agenda.py) and the evening digest (evening.py) run in the
same pass, behind the pilot gate in send.py.
"""

from __future__ import annotations

import hashlib
import json
import logging
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any
from urllib.parse import quote
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.exc import ProgrammingError
from sqlalchemy.ext.asyncio import AsyncSession

from .. import report_access
from ..config import get_settings
from ..watch_list_scope import caller_visible_lists, list_not_found
from ..workers.list_alerts import campus_allows
from . import send as _send
from . import snapshots, sources, templates, triage
from .send import Message, already_had, deliver

logger = logging.getLogger(__name__)

CENTRAL = ZoneInfo("America/Chicago")
FRESH_HOURS = 12
DIGEST_HOUR = 7
STATUS_WORD = {
    "adopted": "Adopted",
    # A committee reported the bill "do pass as amended" (action_signals).
    "recommended": "Recommended by committee",
    "filed": "Filed",
    "withdrawn": "Withdrawn",
    "rejected": "Rejected",
}


# ---------------------------------------------------------------------------
# The college build
# ---------------------------------------------------------------------------


def parse_college(js: str) -> dict[str, Any]:
    """window.__COLLEGE__ = {...}; the object, whatever follows it."""
    i = js.index("window.__COLLEGE__")
    j = js.index("{", i)
    obj, _ = json.JSONDecoder().raw_decode(js[j:])
    return obj


async def fetch_college(url: str | None = None) -> dict[str, Any] | None:
    url = url or get_settings().org_mail_college_url
    try:
        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as c:
            r = await c.get(url)
        r.raise_for_status()
        return parse_college(r.text)
    except Exception:
        logger.exception("org mail: could not read the college build at %s", url)
        return None


def _ts(v: Any) -> datetime | None:
    try:
        t = datetime.fromisoformat(str(v).replace("Z", "+00:00"))
        return t if t.tzinfo else t.replace(tzinfo=UTC)
    except ValueError:
        return None


def amend_pdf(key: str, des: str) -> str:
    s, bid = key.split(":")
    return f"https://www.arkleg.state.ar.us/Home/FTPDocument?path=%2FAMEND%2F{s}%2FPublic%2F{bid}-{des}.pdf"


def desk_url(list_id: str, key: str, des: str) -> str:
    return templates.app_url(
        f"#/amendments?list={quote(list_id, safe='')}&range=30&focus={quote(f'amend:{key}:{des}', safe='')}"
    )


@dataclass(frozen=True)
class BillTitles:
    title: str | None = None
    subtitle: str | None = None
    plain_caption: str | None = None

    @property
    def display_title(self) -> str | None:
        return self.plain_caption or self.title


async def _titles(db: AsyncSession, keys: set[str]) -> dict[str, BillTitles]:
    if not keys:
        return {}
    pairs = [k.split(":") for k in keys]
    rows = (
        await db.execute(
            text(
                """
                SELECT s.code, b.bill_id, b.title, b.subtitle, b.plain_caption
                FROM bills b JOIN sessions s ON s.id = b.session_id
                WHERE (s.code || ':' || b.bill_id) = ANY(:keys)
                """
            ),
            {"keys": [f"{a}:{b}" for a, b in pairs]},
        )
    ).all()
    return {f"{r.code}:{r.bill_id}": BillTitles(r.title, r.subtitle, r.plain_caption) for r in rows}


# ---------------------------------------------------------------------------
# Amendment alerts
# ---------------------------------------------------------------------------


def _central_day(t: datetime) -> date:
    return t.astimezone(CENTRAL).date()


def _day_label(d: date) -> str:
    return f"{d.strftime('%a')}, {d.strftime('%b')} {d.day}"


async def amendment_alerts(
    db: AsyncSession, now: datetime, college: dict[str, Any]
) -> dict[str, int]:
    found: dict[str, datetime] = {}
    for k, v in (college.get("found") or {}).items():
        t = _ts(v)
        if t and t <= now:
            found[k] = t
    rows = {
        f"{a[0]}|{a[1]}": a
        for a in (college.get("amendments") or [])
        if isinstance(a, list) and len(a) >= 4
    }
    lists = [wl for wl in await sources.watch_lists(db) if wl.amend_on and wl.bills]
    mutes = await sources.alert_mutes(db, sorted({wl.owner_key for wl in lists}) or None)
    counts: dict[str, int] = defaultdict(int)
    if not found or not lists:
        return dict(counts)

    fresh_from = now - timedelta(hours=FRESH_HOURS)
    local = now.astimezone(CENTRAL)
    digest_day = (local - timedelta(days=1)).date() if local.hour >= DIGEST_HOUR else None

    want_keys = {k.split("|")[0] for k in found}
    titles = await _titles(db, want_keys & {b for wl in lists for b in wl.bills})
    owners: dict[str, sources.Owner] = {}
    # Each owner's top priority bills (org_bill_records.priority = 'top'): their
    # Hot Bills, whose amendments go out right away to digest readers too.
    hot: dict[str, set[str]] = {}

    # (owner, email, kind) -> {"person": Person, "groups": {list_id: AmendGroup}}
    batches: dict[tuple[str, str, str], dict[str, Any]] = {}
    for wl in lists:
        if wl.owner_key not in owners:
            owners[wl.owner_key] = await sources.owner(db, wl.owner_key)
            hot[wl.owner_key] = hot_bills(await priorities(db, wl.owner_key))
        o = owners[wl.owner_key]
        top = hot[wl.owner_key]
        bills = set(wl.bills)
        hits: list[tuple[str, datetime]] = []
        for aid, t in found.items():
            key = aid.split("|")[0]
            if key not in bills or aid not in rows:
                continue
            ti = titles.get(key, BillTitles())
            if wl.campuses and not campus_allows(ti.title, ti.subtitle, wl.campuses, wl.excluded):
                continue
            hits.append((aid, t))
        if not hits:
            continue
        for p in sources.people_of(wl, o):
            # A bill this person muted (one tap on the bill) sends them nothing.
            p_hits = [(aid, t) for aid, t in hits if not mutes.muted(wl.owner_key, p, aid.split("|")[0])]
            for kind in ("now", "digest"):
                if kind == "now" and p.level == "digest":
                    # A Hot Bill's amendment goes out right away to a digest
                    # reader as well; their digest still carries every other bill.
                    pick = [aid for aid, t in p_hits if t >= fresh_from and aid.split("|")[0] in top]
                elif p.level != kind:
                    continue
                elif kind == "now":
                    pick = [aid for aid, t in p_hits if t >= fresh_from]
                else:
                    pick = [aid for aid, t in p_hits if digest_day and _central_day(t) == digest_day]
                if not pick:
                    continue
                b = batches.setdefault((wl.owner_key, p.email, kind), {"person": p, "groups": {}})
                if p.me:
                    b["person"] = p
                g = b["groups"].setdefault(wl.list_id, templates.AmendGroup(wl.list_id, wl.name))
                for aid in sorted(pick, key=lambda x: found[x], reverse=True):
                    key, des = aid.split("|")
                    a = rows[aid]
                    info = titles.get(key, BillTitles())
                    g.items.append(
                        templates.AmendItem(
                            id=aid,
                            bill_key=key,
                            bill_id=key.split(":")[1],
                            des=des,
                            status=STATUS_WORD.get(str(a[3] or "").lower(), "Filed"),
                            filed=a[2],
                            title=info.display_title if kind == "digest" else info.title,
                            pdf=amend_pdf(key, des),
                            desk_url=desk_url(wl.list_id, key, des),
                        )
                    )

    # Every amendment in this pass's mail, tagged from its text in one read.
    items = [it for b in batches.values() for g in b["groups"].values() for it in g.items]
    tags = await triage.amendment_tags(db, {(it.bill_key, it.des) for it in items})
    for it in items:
        it.triage = tags.get((it.bill_key, it.des))

    for (owner_key, email, kind), b in batches.items():
        o = owners[owner_key]
        p: sources.Person = b["person"]
        mail_kind = "amend_now" if kind == "now" else "amend_digest"
        groups = [g for g in b["groups"].values() if g.items]
        if kind == "now":
            # Another workspace's delivered mail covers these items; its
            # suppressed row (a Free personal workspace) does not.
            had = await already_had(
                db, email, mail_kind, [it.id for g in groups for it in g.items], own_key=owner_key
            )
            for g in groups:
                g.items = [it for it in g.items if it.id not in had]
            groups = [g for g in groups if g.items]
            if not groups:
                continue
        else:
            # A Hot Bill amendment this reader already got right away is not
            # repeated in their digest.
            top = hot.get(owner_key, set())
            hot_ids = [it.id for g in groups for it in g.items if it.bill_key in top]
            if hot_ids:
                had = await already_had(db, email, "amend_now", hot_ids, own_key=owner_key)
                for g in groups:
                    g.items = [it for it in g.items if it.id not in had]
                groups = [g for g in groups if g.items]
                if not groups:
                    continue
        ids = sorted({it.id for g in groups for it in g.items})
        first_list = groups[0].list_id
        if p.me:
            change_url = templates.app_url(f"#/amendment-alerts?list={quote(first_list, safe='')}")
            note = None
        else:
            change_url = None
            note = (
                f"To change it, write to {o.email}."
                if o.email
                else None
            )
        r = templates.amendment_email(
            kind,
            groups,
            to=email,
            org_name=o.org_name,
            day_label=_day_label(digest_day) if kind == "digest" and digest_day else None,
            change_url=change_url,
            change_note=note,
        )
        if kind == "now":
            dk = (
                f"amend_now:{owner_key}:{email}:"
                + hashlib.sha256("|".join(ids).encode()).hexdigest()[:24]
            )
        else:
            dk = f"amend_digest:{owner_key}:{email}:{digest_day.isoformat()}"
        st = await deliver(
            db,
            Message(
                kind=mail_kind,
                dedupe_key=dk,
                to=email,
                subject=r.subject,
                html=r.html,
                text=r.text,
                owner_key=owner_key,
                org_id=o.org_id,
                org_name=o.org_name,
                reply_to=o.email if not p.me else None,
                items=ids,
                meta={"lists": [g.list_id for g in groups], "person": p.pid},
            ),
        )
        counts[f"{mail_kind}:{st}"] += 1
    return dict(counts)


# ---------------------------------------------------------------------------
# Priority (org_bill_records.priority)
# ---------------------------------------------------------------------------


# Postgres undefined_column and undefined_table.
_NOT_MIGRATED = ("42703", "42P01")


async def priorities(db: AsyncSession, owner_key: str) -> dict[str, str]:
    """bill key: 'top', 'high' or 'watch' for the bills this owner gave a priority.

    Empty (every bill unset) when the priority column is not there yet: the
    mail service can restart on new code before the web service migrates, and
    the pass must not stop for it. A savepoint keeps the failed read from
    aborting the rest of the pass's transaction.
    """
    try:
        async with db.begin_nested():
            rows = (
                await db.execute(
                    text(
                        "SELECT bill_ref, priority FROM org_bill_records "
                        "WHERE tenant_key = :k AND priority IS NOT NULL"
                    ),
                    {"k": owner_key},
                )
            ).all()
    except ProgrammingError as exc:
        code = getattr(exc.orig, "sqlstate", None) or getattr(exc.orig, "pgcode", None)
        if code not in _NOT_MIGRATED:
            raise
        logger.warning("org mail: bill priority not migrated yet; sorting without it")
        return {}
    out: dict[str, str] = {}
    for ref, p in rows:
        ref = str(ref)
        out[ref[5:] if ref.startswith("bill:") else ref] = p
    return out


def hot_bills(pri: dict[str, str]) -> set[str]:
    """The bill keys given top priority: the owner's Hot Bills."""
    return {k for k, p in pri.items() if p == "top"}


def priority_rank(p: str | None) -> int:
    return templates.PRIORITY_RANK.get(p or "", 4)


# ---------------------------------------------------------------------------
# Weekly reports
# ---------------------------------------------------------------------------


_CALLER: Any = object()


async def report_bills(
    db: AsyncSession,
    owner_key: str,
    scope: str | list[str],
    visible: frozenset[str] | None = _CALLER,
) -> tuple[list[str], str | None]:
    """The bill keys a report covers, and its list name when it is one list.

    `visible` is the list ids the reader may see (None for every list). Left
    out, it is the person behind the current request's (a scoped viewer
    previewing a report), and every list outside a request (the weekly send,
    which editors set up). A report on one list the reader was not given
    answers 404 as a missing list does; a report on every list covers only
    the reader's lists."""
    if visible is _CALLER:
        visible = await caller_visible_lists(db, owner_key)
    lists = [wl for wl in await sources.watch_lists(db) if wl.owner_key == owner_key]
    # Several lists (doc.scopes): the bills on any of them. One list or "all"
    # reads exactly as before.
    if isinstance(scope, list):
        wanted = [s for s in scope if s] or ["all"]
        if len(wanted) == 1:
            scope = wanted[0]
        elif "all" in wanted:
            scope = "all"
        else:
            if visible is not None:
                if any(wl.list_id in wanted and wl.list_id not in visible for wl in lists):
                    raise list_not_found()
                lists = [wl for wl in lists if wl.list_id in visible]
            picked = [wl for wl in lists if wl.list_id in wanted]
            names = [wl.name for wl in picked]
            return sorted({b for wl in picked for b in wl.bills}), (", ".join(names) if names else None)
    if visible is not None:
        if any(wl.list_id == scope for wl in lists) and scope not in visible:
            raise list_not_found()
        lists = [wl for wl in lists if wl.list_id in visible]
    if scope in ("all", "every", "", None):
        return sorted({b for wl in lists for b in wl.bills}), None
    one = next((wl for wl in lists if wl.list_id == scope), None)
    if one:
        return sorted(set(one.bills)), one.name
    return [], None


async def week_of(
    db: AsyncSession,
    keys: list[str],
    start: date,
    end: date,
    list_id: str | None,
    owner_key: str | None = None,
) -> tuple[list[templates.ReportBill], int]:
    """The bills that moved, top priority first and unset last, and how many did not."""
    moved, quiet = await week_report(db, keys, start, end, owner_key)
    return moved, len(quiet)


async def week_report(
    db: AsyncSession,
    keys: list[str],
    start: date,
    end: date,
    owner_key: str | None = None,
) -> tuple[list[templates.ReportBill], list[templates.ReportBill]]:
    """The bills that moved and the bills that did not, each top priority first and unset last."""
    if not keys:
        return [], []
    pri = await priorities(db, owner_key) if owner_key else {}
    rows = (
        (
            await db.execute(
                text(
                    """
                SELECT s.code || ':' || b.bill_id AS key, b.id, b.bill_id, b.title, b.status
                FROM bills b JOIN sessions s ON s.id = b.session_id
                WHERE (s.code || ':' || b.bill_id) = ANY(:keys) AND NOT bill_is_hidden(b.id)
                """
                ),
                {"keys": keys},
            )
        )
        .mappings()
        .all()
    )
    by_id = {r["id"]: r for r in rows}
    acts = (
        await db.execute(
            text(
                """
                SELECT bill_id, (action_date AT TIME ZONE 'America/Chicago')::date AS day,
                       action_description
                FROM bill_actions a
                WHERE bill_id = ANY(:ids)
                  AND NOT EXISTS (SELECT 1 FROM bill_action_import_baselines baseline
                                  WHERE baseline.action_id = a.id)
                  AND (action_date AT TIME ZONE 'America/Chicago')::date BETWEEN :a AND :b
                ORDER BY action_date DESC, sequence DESC
                """
            ),
            {"ids": list(by_id), "a": start, "b": end},
        )
    ).all()
    ams = (
        await db.execute(
            text(
                """
                SELECT bill_id, chamber, amendment_number, status, filed_date FROM amendments
                WHERE bill_id = ANY(:ids) AND filed_date BETWEEN :a AND :b
                ORDER BY filed_date DESC
                """
            ),
            {"ids": list(by_id), "a": start, "b": end},
        )
    ).all()
    moved: dict[Any, templates.ReportBill] = {}

    def rb(bid: Any) -> templates.ReportBill:
        r = by_id[bid]
        if bid not in moved:
            path = f"#/bill/{quote(r['key'], safe=':')}"
            moved[bid] = templates.ReportBill(
                bill_id=r["bill_id"],
                title=r["title"],
                url=templates.app_url(path),
                status=r["status"],
                priority=pri.get(r["key"]),
                key=r["key"],
            )
        return moved[bid]

    for bid, d, desc in acts:
        if desc:
            rb(bid).moves.append((d.isoformat(), str(desc).strip()[:200]))
    tags = await triage.amendment_tags(
        db, {(by_id[bid]["key"], triage.designation(ch, num) or "") for bid, ch, num, *_ in ams}
    )
    for bid, ch, num, st, _d in ams:
        r = by_id[bid]
        c = str(ch or "").upper()[:1] or "H"
        des = f"{c}{num}"
        name = f"{'Senate' if c == 'S' else 'House'} amendment {num}"
        rb(bid).amendments.append(
            (name, STATUS_WORD.get(str(st or "").lower(), "Filed"), amend_pdf(r["key"], des))
        )
        tag = tags.get((r["key"], triage.designation(ch, num) or ""))
        if tag is not None:
            rb(bid).amendment_tags.setdefault(name, tag)
    order = lambda b: (priority_rank(b.priority), b.bill_id)  # noqa: E731
    out = sorted(moved.values(), key=order)
    quiet = sorted(
        (
            templates.ReportBill(
                bill_id=r["bill_id"],
                title=r["title"],
                url=templates.app_url(f"#/bill/{quote(r['key'], safe=':')}"),
                status=r["status"],
                priority=pri.get(r["key"]),
                key=r["key"],
            )
            for bid, r in by_id.items()
            if bid not in moved
        ),
        key=order,
    )
    return out, quiet


def report_snapshot_data(
    moved: list[templates.ReportBill], quiet: list[templates.ReportBill]
) -> dict[str, Any]:
    """The public snapshot of one week's report: every bill, moved or not."""
    return snapshots.payload(
        [snapshots.bill_out(b) for b in moved], [snapshots.bill_out(b) for b in quiet]
    )


def weekly_dedupe_key(owner_key: str, report_id: str, to: str, end: date) -> str:
    return f"weekly:{owner_key}:{report_id}:{to}:{end.isoformat()}"


async def _weekly_done(db: AsyncSession, keys: list[str]) -> bool:
    """Every one of these weekly sends is already final, so no new link is needed."""
    if not keys:
        return True
    n = (
        await db.execute(
            text(
                "SELECT count(*) FROM org_mail_sends WHERE dedupe_key = ANY(:k) AND status = ANY(:f)"
            ),
            {"k": keys, "f": list(_send.FINAL)},
        )
    ).scalar()
    return int(n or 0) >= len(keys)


async def weekly_reports(db: AsyncSession, now: datetime) -> dict[str, int]:
    local = now.astimezone(CENTRAL)
    counts: dict[str, int] = defaultdict(int)
    for sch in await sources.report_schedules(db):
        hh, mm = (int(x) for x in sch.at.split(":"))
        if local.isoweekday() != sch.day or (local.hour, local.minute) < (hh, mm):
            continue
        o = await sources.owner(db, sch.owner_key)
        # Reports kept with the admins: only a report a current admin last saved
        # goes out. An unreadable roster names no admin, so it waits for the next pass.
        if await report_access.admin_only(db, sch.owner_key) and not o.is_admin(sch.saved_by):
            logger.warning(
                "org mail: weekly report %s for %s not sent, not saved by an admin",
                sch.report_id,
                o.org_id,
            )
            counts["weekly_report:not_admin"] += len(sch.to)
            continue
        keys, list_name = await report_bills(db, sch.owner_key, sch.scopes or sch.scope)
        end = local.date()
        reply_to = sch.reply_to or o.email
        if o.hold_by_address:  # sources.Owner.hold_by_address; tried again next pass
            logger.warning(
                "org mail: weekly report %s for %s held, Clerk roster incomplete",
                sch.report_id,
                o.org_id,
            )
            counts["weekly_report:held_roster"] += len(sch.to)
            continue
        to_send = []
        for to in sch.to:
            if o.walled(to):  # walled off from the organization (org_restricted_users)
                counts["weekly_report:walled"] += 1
                continue
            to_send.append(to)
        # Nothing left to send this week (every pass after the first): no new link.
        if await _weekly_done(
            db, [weekly_dedupe_key(sch.owner_key, sch.report_id, to, end) for to in to_send]
        ):
            continue
        # The plan answers before a link is made, so an outage never leaves a
        # trail of snapshots no email carries; deliver asks again per message.
        if await _send.workspace_feature(sch.owner_key, None, "alerts_email") is None:
            counts["weekly_report:plan_unknown"] += len(to_send)
            continue
        moved, quiet_bills = await week_report(
            db, keys, end - timedelta(days=6), end, sch.owner_key
        )
        week_label = f"{end.strftime('%B')} {end.day}"
        # One public snapshot of this week's report for every recipient: the
        # link opens with no StateGov login, and carries no "#".
        _token, report_url, _exp = await snapshots.create(
            db,
            tenant_key=sch.owner_key,
            report_id=sch.report_id,
            title=f"Weekly report on {sch.title}",
            data=report_snapshot_data(moved, quiet_bills),
            org_name=o.org_name,
            kind="weekly",
            week_label=week_label,
            statement=sch.statement,
            created_by="org_mail:weekly",
        )
        for to in to_send:
            r = templates.weekly_report_email(
                to=to,
                org_name=o.org_name,
                report_name=sch.title,
                week_label=week_label,
                statement=sch.statement,
                moved=moved,
                quiet=len(quiet_bills),
                report_url=report_url,
                owner_email=reply_to,
            )
            st = await deliver(
                db,
                Message(
                    kind="weekly_report",
                    dedupe_key=weekly_dedupe_key(sch.owner_key, sch.report_id, to, end),
                    to=to,
                    subject=r.subject,
                    html=r.html,
                    text=r.text,
                    owner_key=sch.owner_key,
                    org_id=o.org_id,
                    org_name=o.org_name,
                    reply_to=reply_to,
                    items=[sch.report_id],
                    meta={
                        "report": sch.report_id,
                        "scope": sch.scope,
                        "list": list_name,
                        "bills": len(keys),
                    },
                ),
            )
            counts[f"weekly_report:{st}"] += 1
    return dict(counts)


# ---------------------------------------------------------------------------
# One pass
# ---------------------------------------------------------------------------


async def run_once(
    db: AsyncSession, now: datetime | None = None, college: dict[str, Any] | None = None
) -> dict[str, int]:
    now = now or datetime.now(UTC)
    out: dict[str, int] = {}
    if college is None:
        college = await fetch_college()
    if college is not None:
        out.update(await amendment_alerts(db, now, college))
    out.update(await weekly_reports(db, now))
    # Imported here: both read helpers from this module.
    from . import agenda, evening

    # The newer kinds run last and on their own: a failure in either is logged
    # and rolled back, so it never holds up the mail above or the pass's lock.
    for name, job in (
        ("agenda_now", lambda: agenda.agenda_alerts(db, now)),
        ("evening_digest", lambda: evening.evening_digest(db, now, college)),
    ):
        try:
            out.update(await job())
        except Exception:
            logger.exception("org mail: %s failed", name)
            await db.rollback()
            out[f"{name}:error"] = 1
    return out
