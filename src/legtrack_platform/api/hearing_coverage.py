"""Live committee coverage: live alerts for tracked bills and watch-list topics.

For the signed-in person, in the session's workspace (the active organization,
else their own). Live alerts are on by default: a person is pinged when a bill
they track is called or mentioned in any live hearing, and when a committee
talks about a watch list's goals, without covering anything. They can turn
live alerts off, or only the topic alerts. Covering a hearing is the "get the
recap" choice for one meeting, and sets that meeting's channels and bills. A
coverage row is the person's own and never changes what anyone else hears.

    GET    /api/hearing-coverage                     my settings, covered hearings, monitored lists, recent pings
    PUT    /api/hearing-coverage/{hearing_key}       cover a hearing (idempotent)
    DELETE /api/hearing-coverage/{hearing_key}       stop covering it (idempotent)
    PATCH  /api/hearing-coverage/preferences         live alerts, topic alerts, default channels
    GET    /api/hearing-coverage/pings               live pings, for the in-app banner's poll
    POST   /api/hearing-coverage/pings/{id}/dismiss  dismiss one ping
    PATCH  /api/org/members/{user_id}/hearing-coverage/preferences
                                                     an admin sets a teammate's live alerts,
                                                     topic alerts and default channels

`live_alerts_enabled` and `auto_cover_tracked` are one setting under two names.
A ping is a `bill_mention` (it has a `bill_key`) or a `topic_match` (it has the
watch list, the matched topic, a one-line reason and a quote, and no bill).

`hearing_key` is whatever id the app holds for the hearing: the SLIQ content
id, the calendar meeting id or the media hearing uuid.

Service routes (header `x-stategov-service-token`, PLATFORM_SERVICE_TOKEN):

    POST /api/internal/live/bill-mention   an agenda item or transcript turn from the live service
    POST /api/internal/live/topic-window   about 45 seconds of transcript, for the topic matcher
    POST /api/internal/media/recap-ready   a cited recap was stored for a finished hearing

A ping for an operator-hidden bill is never returned, and a bill ping's quoted
text is blanked when it names one (visibility.py). A topic ping whose quote or
reason names one is not returned at all.
"""

from __future__ import annotations

import json
import re
import uuid
from datetime import UTC, date, datetime, timedelta
from typing import Annotated, Any, Literal

from fastapi import APIRouter, BackgroundTasks, Depends, HTTPException, Query, Response, status
from pydantic import BaseModel, ConfigDict, Field, model_validator
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import calendar_push as cal_push
from .. import org_audit
from ..auth import get_clerk_claims
from ..db import get_session
from ..org_roles import Workspace, workspace_for
from ..team_roles import bills_on_lists
from ..visibility import ref_key
from ..watch_list_scope import allows, visible_lists
from ..workers import live_bill_pings, live_topic_pings, recap_delivery
from ..workers.live_bill_pings import CHANNELS, DEFAULT_CHANNELS, clean_channels
from .alert_policy import _org_admin, _target_member
from .legislator_links import require_platform_service_token

DbSession = Annotated[AsyncSession, Depends(get_session)]
Claims = Annotated[dict, Depends(get_clerk_claims)]

router = APIRouter(tags=["hearing-coverage"])

NO_STORE = {"Cache-Control": "private, no-store"}
HEARING_KEY_MAX = 128
_HEARING_KEY = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:\-]{0,127}$")
# Path words under /hearing-coverage that are routes, never a hearing.
_RESERVED_KEYS = frozenset({"preferences", "pings"})
_BILL_KEY = re.compile(r"^(\d{4}[A-Z][A-Z0-9]{0,3}):([A-Z]{1,4}\d{1,6})$")
MAX_PING_BILLS = 200
MAX_COVERED = 500
RECENT_PINGS_WINDOW = timedelta(hours=24)
RECAP_PINGS_WINDOW = timedelta(days=14)
RECENT_PINGS_MAX = 50
GOALS_PREVIEW = 3
GOAL_PREVIEW_CHARS = 140


def _refuse(code: int, slug: str, message: str) -> HTTPException:
    return HTTPException(
        status_code=code, detail={"code": slug, "message": message}, headers=NO_STORE
    )


def check_hearing_key(raw: str) -> str:
    key = (raw or "").strip()
    if not _HEARING_KEY.fullmatch(key) or key.lower() in _RESERVED_KEYS:
        raise _refuse(422, "bad_hearing_key", "That is not a hearing reference.")
    try:
        # A media hearing uuid is one key however the app cased it.
        return str(uuid.UUID(key)) if len(key) == 36 else key
    except ValueError:
        return key


def check_channels(raw: list[str]) -> list[str]:
    bad = [c for c in raw if c not in CHANNELS]
    if bad:
        raise _refuse(422, "bad_channel", f"Channels are {', '.join(CHANNELS)}.")
    return clean_channels(raw)


def check_ping_bills(raw: list[str]) -> list[str]:
    if len(raw) > MAX_PING_BILLS:
        raise _refuse(422, "too_many_bills", f"A hearing can ping on up to {MAX_PING_BILLS} bills.")
    out: list[str] = []
    for ref in raw:
        key = ref_key(ref)
        if not _BILL_KEY.match(key):
            raise _refuse(422, "bad_ref", "That is not a bill reference.")
        if key not in out:
            out.append(key)
    return out


async def _workspace(claims: dict) -> Workspace:
    ws = await workspace_for(claims)
    if ws.is_org and not ws.membership_verified:
        raise _refuse(
            status.HTTP_403_FORBIDDEN,
            "org_membership_required",
            "Your membership in this organization could not be confirmed.",
        )
    return ws


class CoverageIn(BaseModel):
    """Every field is optional: one left out keeps its saved value, or takes
    the default when the hearing was not covered yet."""

    model_config = ConfigDict(extra="ignore")

    committee_name: str | None = Field(default=None, max_length=300)
    meeting_date: date | None = None
    ping_bills: list[str] | None = None
    ping_any_tracked: bool | None = None
    deliver_recap: bool | None = None
    channels: list[str] | None = None


class PrefsIn(BaseModel):
    """Any subset. `live_alerts_enabled` and `auto_cover_tracked` are the same
    setting; sending both with different values is refused."""

    model_config = ConfigDict(extra="ignore")

    auto_cover_tracked: bool | None = None
    live_alerts_enabled: bool | None = None
    topic_alerts_enabled: bool | None = None
    default_channels: list[str] | None = None


def _iso(value: datetime | None) -> str | None:
    return value.isoformat() if value else None


def _item(row: Any) -> dict:
    return {
        "id": str(row.id),
        "hearing_key": row.hearing_key,
        "committee_name": row.committee_name,
        "meeting_date": row.meeting_date.isoformat() if row.meeting_date else None,
        "ping_bills": list(row.ping_bills or []),
        "ping_any_tracked": bool(row.ping_any_tracked),
        "deliver_recap": bool(row.deliver_recap),
        "channels": clean_channels(row.channels),
        "created_at": _iso(row.created_at),
        "updated_at": _iso(row.updated_at),
    }


_COVERAGE_COLUMNS = (
    "id, hearing_key, committee_name, meeting_date, ping_bills, ping_any_tracked, "
    "deliver_recap, channels, created_at, updated_at"
)


def _prefs_doc(live: bool, topics: bool, channels: list[str]) -> dict:
    return {
        "auto_cover_tracked": live,
        "live_alerts_enabled": live,
        "topic_alerts_enabled": topics,
        "default_channels": channels,
    }


async def _prefs(db: AsyncSession, ws: Workspace) -> dict:
    """The person's settings. With no row saved, everything is on."""
    return await _prefs_of(db, ws.tenant_key, ws.user_id)


async def _prefs_of(db: AsyncSession, tenant_key: str, user_id: str) -> dict:
    """One person's settings in one workspace. With no row saved, everything is on."""
    row = (
        await db.execute(
            text(
                "SELECT auto_cover_tracked, topic_alerts_enabled, default_channels "
                "FROM hearing_coverage_prefs WHERE tenant_key = :tk AND user_id = :u"
            ),
            {"tk": tenant_key, "u": user_id},
        )
    ).first()
    if row is None:
        return _prefs_doc(True, True, list(DEFAULT_CHANNELS))
    return _prefs_doc(
        bool(row.auto_cover_tracked),
        bool(row.topic_alerts_enabled),
        clean_channels(row.default_channels),
    )


async def _monitored_lists(db: AsyncSession, ws: Workspace) -> list[dict]:
    """The workspace's watch lists the topic matcher listens for (they have
    goals or keywords), leaving out any a scoped viewer was not given."""
    visible = await visible_lists(db, ws)
    return [
        {
            "list_id": wl.list_id,
            "name": wl.name,
            "goal_count": len(wl.goals),
            "keyword_count": len(wl.keywords),
            "goals_preview": [g[:GOAL_PREVIEW_CHARS] for g in wl.goals[:GOALS_PREVIEW]],
        }
        for wl in await live_topic_pings.tenant_watch_lists(db, ws.tenant_key)
        if allows(visible, wl.list_id)
    ]


async def _pings(
    db: AsyncSession,
    ws: Workspace,
    since: datetime,
    limit: int,
    *,
    recap_since: datetime | None = None,
) -> list[dict]:
    """The person's undismissed in-app pings after `since`, newest first, with
    hidden bills left out and any quote that names one blanked."""
    recap_floor = recap_since if recap_since is not None else since
    rows = (
        await db.execute(
            text(
                """
                SELECT p.id, p.hearing_key, p.committee_name, p.ping_kind, p.bill_key,
                       p.watchlist_id, p.watchlist_name, p.matched_topic, p.match_reason,
                       p.session_code, p.source, p.excerpt, p.hearing_offset_sec, p.live_url,
                       p.channels_sent, p.fired_at
                  FROM hearing_live_pings p
                 WHERE p.tenant_key = :tk AND p.user_id = :u
                   AND p.dismissed_at IS NULL
                   AND (
                       (p.ping_kind <> 'recap_ready' AND p.fired_at > :since)
                       OR (p.ping_kind = 'recap_ready' AND p.fired_at > :recap_since)
                   )
                   AND p.channels_sent ? 'in_app'
                   AND (p.bill_key IS NULL OR NOT bill_ref_is_hidden(p.bill_key))
                 ORDER BY p.fired_at DESC, p.id
                 LIMIT :n
                """
            ),
            {
                "tk": ws.tenant_key,
                "u": ws.user_id,
                "since": since,
                "recap_since": recap_floor,
                "n": limit,
            },
        )
    ).all()
    bill_rows = [r for r in rows if r.bill_key]
    quoted = [(r.bill_key.partition(":")[0], r.excerpt or "") for r in bill_rows]
    blanked = await live_bill_pings.excerpts_naming_hidden(db, quoted)
    blank = {bill_rows[i].id for i in blanked}
    recap_rows = [r for r in rows if r.ping_kind == "recap_ready"]
    if recap_rows:
        recap_blanked = await live_bill_pings.excerpts_naming_hidden(
            db, [(r.session_code or "", r.excerpt or "") for r in recap_rows]
        )
        blank.update(recap_rows[i].id for i in recap_blanked)
    # A topic ping is its quote and its reason: when either names a bill hidden
    # since, the ping is left out, and so is one for a list the person may no
    # longer read.
    topic_rows = [r for r in rows if r.ping_kind == "topic_match"]
    named = await live_bill_pings.excerpts_naming_hidden(
        db,
        [
            (r.session_code or "", f"{r.excerpt} | {r.match_reason} | {r.matched_topic}")
            for r in topic_rows
        ],
    )
    visible = await visible_lists(db, ws) if rows else None
    drop = {r.id for i, r in enumerate(topic_rows) if i in named or not allows(visible, r.watchlist_id)}
    if visible is not None and bill_rows:
        # The same for a ping on a bill that is on none of a scoped viewer's lists.
        on_lists = await bills_on_lists(db, ws.tenant_key, visible)
        drop |= {r.id for r in bill_rows if ref_key(r.bill_key) not in on_lists}
    out = []
    for r in rows:
        if r.id in drop:
            continue
        session_code, _, measure = (r.bill_key or "").partition(":")
        session_code = session_code or r.session_code
        out.append(
            {
                "id": str(r.id),
                "hearing_key": r.hearing_key,
                "committee_name": r.committee_name,
                "ping_kind": r.ping_kind,
                "bill_key": r.bill_key,
                "bill": measure or None,
                "session_code": session_code or None,
                "watchlist_id": r.watchlist_id,
                "watchlist_name": r.watchlist_name,
                "matched_topic": r.matched_topic,
                "match_reason": r.match_reason,
                "source": r.source,
                "excerpt": "" if r.id in blank else r.excerpt,
                "hearing_offset_sec": r.hearing_offset_sec,
                "live_url": r.live_url,
                "channels_sent": clean_channels(r.channels_sent),
                "fired_at": _iso(r.fired_at),
            }
        )
    return out


@router.get("/hearing-coverage")
async def list_coverage(claims: Claims, db: DbSession, response: Response) -> dict:
    response.headers.update(NO_STORE)
    ws = await _workspace(claims)
    # Read-only: defaults (live alerts + topic alerts ON) apply without writing a
    # row, so a removed org member's stale JWT can never re-insert a prefs row.
    rows = (
        await db.execute(
            text(
                f"SELECT {_COVERAGE_COLUMNS} FROM hearing_coverage "
                "WHERE tenant_key = :tk AND user_id = :u "
                "ORDER BY meeting_date DESC NULLS FIRST, created_at DESC, hearing_key "
                "LIMIT :n"
            ),
            {"tk": ws.tenant_key, "u": ws.user_id, "n": MAX_COVERED},
        )
    ).all()
    now = datetime.now(UTC)
    return {
        "items": [_item(r) for r in rows],
        **await _prefs(db, ws),
        "monitored_watch_lists": await _monitored_lists(db, ws),
        "recent_pings": await _pings(
            db, ws, now - RECENT_PINGS_WINDOW, RECENT_PINGS_MAX, recap_since=now - RECAP_PINGS_WINDOW
        ),
    }


# Declared before the /{hearing_key} routes so "preferences" and "pings" are
# never read as a hearing.
@router.patch("/hearing-coverage/preferences")
async def patch_preferences(
    body: PrefsIn, claims: Claims, db: DbSession, response: Response
) -> dict:
    response.headers.update(NO_STORE)
    ws = await _workspace(claims)
    _before, after = await _save_prefs(db, ws.tenant_key, ws.user_id, body)
    await db.commit()
    return after


async def _save_prefs(
    db: AsyncSession, tenant_key: str, user_id: str, body: PrefsIn
) -> tuple[dict, dict]:
    """Apply `body` to one person's settings in one workspace. Returns the
    settings (before, after); the caller commits."""
    channels = None if body.default_channels is None else check_channels(body.default_channels)
    live = body.live_alerts_enabled
    if live is None:
        live = body.auto_cover_tracked
    elif body.auto_cover_tracked is not None and body.auto_cover_tracked != live:
        raise _refuse(
            422,
            "conflicting_live_alerts",
            "live_alerts_enabled and auto_cover_tracked are the same setting and must agree.",
        )
    have = await _prefs_of(db, tenant_key, user_id)
    live = have["live_alerts_enabled"] if live is None else live
    topics = (
        have["topic_alerts_enabled"]
        if body.topic_alerts_enabled is None
        else body.topic_alerts_enabled
    )
    chosen = have["default_channels"] if channels is None else channels
    await db.execute(
        text(
            """
            INSERT INTO hearing_coverage_prefs
                (tenant_key, user_id, auto_cover_tracked, topic_alerts_enabled, default_channels)
            VALUES (:tk, :u, :live, :topics, CAST(:ch AS jsonb))
            ON CONFLICT (tenant_key, user_id) DO UPDATE SET
                auto_cover_tracked = EXCLUDED.auto_cover_tracked,
                topic_alerts_enabled = EXCLUDED.topic_alerts_enabled,
                default_channels = EXCLUDED.default_channels,
                updated_at = now()
            """
        ),
        {"tk": tenant_key, "u": user_id, "live": live, "topics": topics, "ch": _json(chosen)},
    )
    return have, _prefs_doc(live, topics, chosen)


ACTION_MEMBER_LIVE_ALERTS = "org.alerts.member_live_alerts_updated"


@router.patch("/org/members/{user_id}/hearing-coverage/preferences")
async def patch_member_preferences(
    user_id: str, body: PrefsIn, claims: Claims, db: DbSession, response: Response
) -> dict:
    """An organization admin sets a teammate's live alerts, topic alerts and
    default channels (the Team Notifications screen). Any subset; a field left
    out keeps its value. `user_id` is the member's Clerk user id or their
    internal users.id. 403 for anyone below admin, 404 for someone who is not
    an active member of the admin's organization. Recorded in the audit log
    when something changed."""
    response.headers.update(NO_STORE)
    ws = await _org_admin(claims)
    target = await _target_member(db, ws, user_id)
    before, after = await _save_prefs(db, ws.tenant_key, target.clerk_user_id, body)
    changes = [
        {"path": key, "before": before[key], "after": after[key]}
        for key in ("live_alerts_enabled", "topic_alerts_enabled", "default_channels")
        if before[key] != after[key]
    ]
    if changes:
        await org_audit.record(
            db,
            ws.tenant_key,
            ws.user_id,
            ACTION_MEMBER_LIVE_ALERTS,
            role=ws.role,
            object_type="hearing_coverage_prefs",
            object_id=target.clerk_user_id,
            detail={
                "org": ws.tenant_key,
                "at": datetime.now(UTC).isoformat(),
                "target_user_id": target.clerk_user_id,
                "changes": changes,
            },
        )
    await db.commit()
    return {"user_id": target.clerk_user_id, **after}


@router.get("/hearing-coverage/pings")
async def list_pings(
    claims: Claims,
    db: DbSession,
    response: Response,
    since: Annotated[datetime | None, Query()] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict:
    response.headers.update(NO_STORE)
    ws = await _workspace(claims)
    now = datetime.now(UTC)
    if since is not None and since.tzinfo is None:
        since = since.replace(tzinfo=UTC)
    floor = now - RECENT_PINGS_WINDOW
    recap_floor = now - RECAP_PINGS_WINDOW
    after = max(since, floor) if since is not None else floor
    recap_after = max(since, recap_floor) if since is not None else recap_floor
    return {
        "pings": await _pings(db, ws, after, limit, recap_since=recap_after),
        "server_time": now.isoformat(),
    }


@router.post("/hearing-coverage/pings/{ping_id}/dismiss")
async def dismiss_ping(
    ping_id: uuid.UUID, claims: Claims, db: DbSession, response: Response
) -> dict:
    response.headers.update(NO_STORE)
    ws = await _workspace(claims)
    row = (
        await db.execute(
            text(
                "UPDATE hearing_live_pings SET dismissed_at = coalesce(dismissed_at, now()) "
                "WHERE id = :id AND tenant_key = :tk AND user_id = :u RETURNING dismissed_at"
            ),
            {"id": ping_id, "tk": ws.tenant_key, "u": ws.user_id},
        )
    ).first()
    if row is None:
        # The same answer for another person's ping as for one that never existed.
        raise _refuse(404, "ping_not_found", "That ping does not exist.")
    await db.commit()
    return {"ok": True, "id": str(ping_id), "dismissed_at": _iso(row.dismissed_at)}


@router.put("/hearing-coverage/{hearing_key}")
async def put_coverage(
    hearing_key: str,
    body: CoverageIn,
    claims: Claims,
    db: DbSession,
    response: Response,
    background_tasks: BackgroundTasks,
) -> dict:
    response.headers.update(NO_STORE)
    key = check_hearing_key(hearing_key)
    ws = await _workspace(claims)
    who = {"tk": ws.tenant_key, "u": ws.user_id}
    have = (
        await db.execute(
            text(
                f"SELECT {_COVERAGE_COLUMNS} FROM hearing_coverage "
                "WHERE tenant_key = :tk AND user_id = :u AND hearing_key = :hk"
            ),
            {**who, "hk": key},
        )
    ).first()
    if have is None:
        count = (
            await db.execute(
                text("SELECT count(*) FROM hearing_coverage WHERE tenant_key = :tk AND user_id = :u"),
                who,
            )
        ).scalar_one()
        if count >= MAX_COVERED:
            raise _refuse(409, "coverage_cap", f"You can cover up to {MAX_COVERED} hearings.")
    ping_bills = None if body.ping_bills is None else check_ping_bills(body.ping_bills)
    channels = None if body.channels is None else check_channels(body.channels)
    if channels is None:
        channels = (
            clean_channels(have.channels)
            if have is not None
            else (await _prefs(db, ws))["default_channels"]
        )
    if ping_bills is None:
        ping_bills = list(have.ping_bills or []) if have is not None else []
    committee = body.committee_name
    if committee is None:
        committee = have.committee_name if have is not None else ""
    committee = " ".join(committee.split())[:200]
    meeting_date = body.meeting_date
    if meeting_date is None and have is not None:
        meeting_date = have.meeting_date
    any_tracked = body.ping_any_tracked
    if any_tracked is None:
        any_tracked = bool(have.ping_any_tracked) if have is not None else True
    recap = body.deliver_recap
    if recap is None:
        recap = bool(have.deliver_recap) if have is not None else True
    row = (
        await db.execute(
            text(
                f"""
                INSERT INTO hearing_coverage
                    (tenant_key, user_id, hearing_key, committee_name, meeting_date, ping_bills,
                     ping_any_tracked, deliver_recap, channels)
                VALUES (:tk, :u, :hk, :cn, :md, CAST(:pb AS jsonb), :any, :recap, CAST(:ch AS jsonb))
                ON CONFLICT (tenant_key, user_id, hearing_key) DO UPDATE SET
                    committee_name = EXCLUDED.committee_name,
                    meeting_date = EXCLUDED.meeting_date,
                    ping_bills = EXCLUDED.ping_bills,
                    ping_any_tracked = EXCLUDED.ping_any_tracked,
                    deliver_recap = EXCLUDED.deliver_recap,
                    channels = EXCLUDED.channels,
                    updated_at = now()
                RETURNING {_COVERAGE_COLUMNS}
                """
            ),
            {
                **who,
                "hk": key,
                "cn": committee,
                "md": meeting_date,
                "pb": _json(ping_bills),
                "any": any_tracked,
                "recap": recap,
                "ch": _json(channels),
            },
        )
    ).one()
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, ws.user_id)
    return _item(row)


@router.delete("/hearing-coverage/{hearing_key}")
async def delete_coverage(
    hearing_key: str,
    claims: Claims,
    db: DbSession,
    response: Response,
    background_tasks: BackgroundTasks,
) -> dict:
    response.headers.update(NO_STORE)
    key = check_hearing_key(hearing_key)
    ws = await _workspace(claims)
    await db.execute(
        text(
            "DELETE FROM hearing_coverage "
            "WHERE tenant_key = :tk AND user_id = :u AND hearing_key = :hk"
        ),
        {"tk": ws.tenant_key, "u": ws.user_id, "hk": key},
    )
    await db.commit()
    background_tasks.add_task(cal_push.sync_clerk_user_if_enabled, ws.user_id)
    return {"ok": True, "hearing_key": key}


def _json(value: Any) -> str:
    return json.dumps(value)


# ── Service routes ────────────────────────────────────────────────────────


class BillMentionIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hearing_key: str = Field(min_length=1, max_length=HEARING_KEY_MAX)
    committee_name: str = Field(default="", max_length=300)
    meeting_date: date | None = None
    text: str = Field(min_length=1, max_length=20000)
    source: Literal["agenda_item", "transcript"]
    hearing_offset_sec: int | None = Field(default=None, ge=0, le=7 * 24 * 3600)
    live_url: str = Field(default="", max_length=500)
    session_code: str | None = Field(default=None, max_length=16)


class BillMentionOut(BaseModel):
    bills_detected: list[str]
    pings_created: int
    emails_sent: int


@router.post(
    "/internal/live/bill-mention",
    response_model=BillMentionOut,
    dependencies=[Depends(require_platform_service_token)],
)
async def post_bill_mention(body: BillMentionIn, db: DbSession, response: Response) -> dict:
    """Run the bill matcher and the ping fan-out on one piece of live text."""
    response.headers.update(NO_STORE)
    result = await live_bill_pings.process_bill_mention(
        db,
        hearing_key=check_hearing_key(body.hearing_key),
        text_in=body.text,
        source=body.source,
        committee_name=body.committee_name,
        meeting_date=body.meeting_date,
        hearing_offset_sec=body.hearing_offset_sec,
        live_url=body.live_url,
        session_code=body.session_code,
    )
    return result.as_dict()


class TopicTurnIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(max_length=8000)
    offset_sec: int | None = Field(default=None, ge=0, le=7 * 24 * 3600)


class TopicWindowIn(BaseModel):
    """A stretch of live transcript. `turns` (each final turn with the second
    it began) lets a match point at its own moment; `text` alone is the whole
    window starting at `hearing_offset_sec`. One of the two is required."""

    model_config = ConfigDict(extra="ignore")

    hearing_key: str = Field(min_length=1, max_length=HEARING_KEY_MAX)
    committee_name: str = Field(default="", max_length=300)
    text: str = Field(default="", max_length=20000)
    turns: list[TopicTurnIn] = Field(default_factory=list, max_length=400)
    hearing_offset_sec: int | None = Field(default=None, ge=0, le=7 * 24 * 3600)
    live_url: str = Field(default="", max_length=500)
    session_code: str | None = Field(default=None, max_length=16)

    @model_validator(mode="after")
    def _has_speech(self) -> TopicWindowIn:
        if not self.text.strip() and not any(t.text.strip() for t in self.turns):
            raise ValueError("text or turns is required")
        return self


class TopicWindowOut(BaseModel):
    lists_considered: int
    candidates: int
    pings_created: int
    emails_sent: int


@router.post(
    "/internal/live/topic-window",
    response_model=TopicWindowOut,
    dependencies=[Depends(require_platform_service_token)],
)
async def post_topic_window(body: TopicWindowIn, db: DbSession, response: Response) -> dict:
    """Run the watch-list topic matcher on one window of live transcript."""
    response.headers.update(NO_STORE)
    result = await live_topic_pings.process_topic_window(
        db,
        hearing_key=check_hearing_key(body.hearing_key),
        window_text=body.text,
        turns=[(t.text, t.offset_sec) for t in body.turns] or None,
        committee_name=body.committee_name,
        hearing_offset_sec=body.hearing_offset_sec,
        live_url=body.live_url,
        session_code=body.session_code,
    )
    return result.as_dict()


class RecapCitationIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    start_ms: int = Field(ge=0)


class RecapSentenceIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    text: str = Field(max_length=4000)
    citations: list[RecapCitationIn] = Field(default_factory=list, max_length=50)


class RecapReadyIn(BaseModel):
    model_config = ConfigDict(extra="ignore")

    hearing_id: str = Field(min_length=1, max_length=HEARING_KEY_MAX)
    # Every other id the app may hold for this hearing (SLIQ content id,
    # calendar meeting id), so a person who covered it under one is found.
    hearing_keys: list[str] = Field(default_factory=list, max_length=8)
    committee_name: str = Field(default="", max_length=300)
    meeting_date: date | None = None
    sentences: list[RecapSentenceIn] = Field(max_length=recap_delivery.MAX_SENTENCES)
    bills_discussed: list[str] = Field(default_factory=list, max_length=recap_delivery.MAX_BILLS)
    session_code: str | None = Field(default=None, max_length=16)


class RecapReadyOut(BaseModel):
    recipients: int
    deliveries_created: int
    in_app_created: int = 0
    emails_sent: int
    bills: list[str]


@router.post(
    "/internal/media/recap-ready",
    response_model=RecapReadyOut,
    dependencies=[Depends(require_platform_service_token)],
)
async def post_recap_ready(body: RecapReadyIn, db: DbSession, response: Response) -> dict:
    """Deliver a freshly stored cited recap to the people who covered the hearing."""
    response.headers.update(NO_STORE)
    result = await recap_delivery.deliver_recap(
        db,
        hearing_id=check_hearing_key(body.hearing_id),
        hearing_keys=[check_hearing_key(k) for k in body.hearing_keys],
        committee_name=body.committee_name,
        meeting_date=body.meeting_date,
        sentences=[s.model_dump() for s in body.sentences],
        bills_discussed=body.bills_discussed,
        session_code=body.session_code,
    )
    return result.as_dict()
