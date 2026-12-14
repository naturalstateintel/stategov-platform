"""Reconcile a reader's StateGov meetings into their dedicated secondary
"StateGov" calendar on Outlook (Microsoft Graph) or Google Calendar.

Design invariants:
- Never modifies or deletes events on the user's primary calendar. Every write
  targets the dedicated secondary calendar stored in
  `user_calendar_oauth.push_calendar_id`.
- Deterministic content-hash diffing: unchanged meetings perform zero provider
  API calls (quiet when nothing material changed).
- Self-healing: if a user deletes an individual event or the whole secondary
  "StateGov" calendar in Outlook/Google, the reconciler recreates it cleanly.
- Token refresh & error handling: a 401 refreshes once; revoked/invalid grants
  mark `last_error='reconnect'` and pause background retries until the reader
  reconnects. Transient 429/5xx errors record `last_push_error='unreachable'`
  without clearing the grant.
"""

from __future__ import annotations

import asyncio
import contextlib
import logging
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from sqlalchemy import delete, select, text
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from . import calendar_oauth as oauth
from .models import User, UserCalendarOAuth, UserCalendarPushEvent

logger = logging.getLogger(__name__)

# Push window: 2 days back (so recent edits/cancellations still reconcile) to 60 days ahead.
PUSH_PAST_DAYS = 2
PUSH_AHEAD_DAYS = 60
PUSH_MAX_EVENTS = 250


@contextlib.asynccontextmanager
async def connection_lock(
    db: AsyncSession, connection_id: uuid.UUID, *, wait_s: float = 10.0
):
    """Per-connection Postgres session-level advisory lock on a dedicated pooled
    connection so concurrent syncs, pauses, and disconnects never race."""
    bind = db.bind
    engine: AsyncEngine | None = None
    if isinstance(bind, AsyncEngine):
        engine = bind
    elif isinstance(bind, AsyncConnection):
        engine = bind.engine
    if engine is None:
        yield True
        return
    key = f"cal_push:{connection_id}"
    async with engine.connect() as lock_conn:
        deadline = asyncio.get_running_loop().time() + wait_s
        acquired = False
        while True:
            acquired = bool(
                (
                    await lock_conn.execute(
                        text("SELECT pg_try_advisory_lock(hashtext(:k))"),
                        {"k": key},
                    )
                ).scalar()
            )
            if acquired or asyncio.get_running_loop().time() >= deadline:
                break
            await asyncio.sleep(0.1)
        try:
            yield acquired
        finally:
            if acquired:
                with contextlib.suppress(Exception):
                    await lock_conn.execute(
                        text("SELECT pg_advisory_unlock(hashtext(:k))"),
                        {"k": key},
                    )
                    await lock_conn.commit()


@dataclass
class SyncResult:
    synced: bool
    provider: str | None = None
    calendar_id: str | None = None
    created: int = 0
    updated: int = 0
    deleted: int = 0
    unchanged: int = 0
    total: int = 0
    error: str | None = None
    last_pushed_at: datetime | None = None
    results: list[dict] | None = None

    def to_dict(self) -> dict:
        out: dict = {
            "synced": self.synced,
            "provider": self.provider,
            "calendar_id": self.calendar_id,
            "created": self.created,
            "updated": self.updated,
            "deleted": self.deleted,
            "unchanged": self.unchanged,
            "total": self.total,
            "error": self.error,
            "last_pushed_at": (
                self.last_pushed_at.isoformat() if self.last_pushed_at else None
            ),
        }
        if self.results is not None:
            out["results"] = self.results
        return out


def _now() -> datetime:
    return datetime.now(UTC)


async def get_access_token(
    db: AsyncSession, row: UserCalendarOAuth, *, force: bool = False
) -> str:
    """Return a valid access token for `row`, refreshing and storing it when
    expired or when `force=True`. Preserves write scope on Outlook refresh."""
    now = _now()
    if (
        not force
        and row.access_token_enc
        and row.access_expires_at is not None
        and row.access_expires_at - timedelta(seconds=oauth.EXPIRY_SKEW_S) > now
    ):
        return oauth.decrypt(row.access_token_enc)
    tokens = await oauth.refresh(
        row.provider,
        oauth.decrypt(row.refresh_token_enc),
        write=bool(row.can_write),
    )
    row.access_token_enc = oauth.encrypt(tokens.access_token)
    row.access_expires_at = tokens.expires_at
    if tokens.refresh_token:
        # Microsoft rotates refresh tokens on every refresh.
        row.refresh_token_enc = oauth.encrypt(tokens.refresh_token)
    row.last_error = None
    row.last_error_at = None
    row.updated_at = now
    await db.commit()
    return tokens.access_token


async def _call_with_refresh(db: AsyncSession, row: UserCalendarOAuth, fn):
    """Run `await fn(token)`, retrying once with a forced refresh on 401."""
    token = await get_access_token(db, row)
    try:
        return await fn(token)
    except oauth.UnauthorizedError:
        token = await get_access_token(db, row, force=True)
        try:
            return await fn(token)
        except oauth.UnauthorizedError:
            raise oauth.OAuthError(oauth.RECONNECT) from None


async def _mark_push_error(
    db: AsyncSession, row: UserCalendarOAuth, code: str
) -> None:
    now = _now()
    row.last_push_error = code
    if code == oauth.RECONNECT:
        row.last_error = code
        row.last_error_at = now
        row.access_token_enc = None
        row.access_expires_at = None
    row.updated_at = now
    await db.commit()


async def sync_connection(
    db: AsyncSession,
    connection_id: uuid.UUID,
    *,
    now: datetime | None = None,
    verify_calendar: bool = True,
) -> SyncResult:
    """Reconcile one OAuth connection's dedicated secondary "StateGov" calendar."""
    async with connection_lock(db, connection_id) as acquired:
        if not acquired:
            return SyncResult(synced=False, error="sync_in_progress")
        return await _sync_connection_locked(
            db, connection_id, now=now, verify_calendar=verify_calendar
        )


async def _sync_connection_locked(
    db: AsyncSession,
    connection_id: uuid.UUID,
    *,
    now: datetime | None = None,
    verify_calendar: bool = True,
) -> SyncResult:
    # Lazy import avoids a circular dependency between api.calendar and calendar_push.
    from .api.calendar import mine_meetings, push_events

    now = now or _now()
    row = (
        await db.execute(
            select(UserCalendarOAuth).where(UserCalendarOAuth.id == connection_id)
        )
    ).scalar_one_or_none()
    if row is None or not row.push_enabled or not row.can_write:
        return SyncResult(synced=False, error="push_not_enabled")
    if row.last_error == oauth.RECONNECT:
        return SyncResult(synced=False, provider=row.provider, error=oauth.RECONNECT)
    if row.provider not in oauth.configured():
        return SyncResult(synced=False, provider=row.provider, error=oauth.NOT_CONFIGURED)

    user_id = row.user_id
    user = (
        await db.execute(select(User).where(User.id == user_id))
    ).scalar_one_or_none()
    if user is None:
        return SyncResult(synced=False, error="user_not_found")

    mine = await mine_meetings(
        db,
        user,
        now,
        org_id=row.push_org_id,
        scope=row.push_scope or "tracked",
        past_days=PUSH_PAST_DAYS,
        ahead_days=PUSH_AHEAD_DAYS,
    )
    desired_list = push_events(mine, now)[:PUSH_MAX_EVENTS]
    desired: dict[uuid.UUID, tuple[oauth.PushEvent, str]] = {
        ev.meeting_id: (ev, ev.content_hash()) for ev in desired_list
    }

    # Fast path for periodic worker: when nothing changed and we already have a
    # secondary calendar ID, make zero provider HTTP calls.
    if not verify_calendar and row.push_calendar_id:
        pre_rows = (
            await db.execute(
                select(UserCalendarPushEvent).where(
                    UserCalendarPushEvent.connection_id == row.id,
                    UserCalendarPushEvent.calendar_id == row.push_calendar_id,
                )
            )
        ).scalars().all()
        pre_map = {r.meeting_id: r for r in pre_rows}
        if set(pre_map) == set(desired) and all(
            pre_map[mid].content_hash == digest for mid, (_, digest) in desired.items()
        ):
            finished = _now()
            row.last_pushed_at = finished
            row.last_push_error = None
            row.last_push_count = len(desired)
            row.updated_at = finished
            await db.commit()
            return SyncResult(
                synced=True,
                provider=row.provider,
                calendar_id=row.push_calendar_id,
                unchanged=len(desired),
                total=len(desired),
                last_pushed_at=finished,
            )

    try:
        cal_id = await _call_with_refresh(
            db,
            row,
            lambda tok: oauth.ensure_secondary_calendar(
                row.provider, tok, row.push_calendar_id
            ),
        )
    except oauth.OAuthError as exc:
        await _mark_push_error(db, row, exc.code)
        return SyncResult(synced=False, provider=row.provider, error=exc.code)

    if cal_id != row.push_calendar_id:
        # Either first sync or the previous secondary calendar was deleted.
        await db.execute(
            delete(UserCalendarPushEvent).where(
                UserCalendarPushEvent.connection_id == row.id
            )
        )
        row.push_calendar_id = cal_id
        row.updated_at = now
        await db.commit()

    existing_rows = (
        await db.execute(
            select(UserCalendarPushEvent).where(
                UserCalendarPushEvent.connection_id == row.id,
                UserCalendarPushEvent.calendar_id == cal_id,
            )
        )
    ).scalars().all()
    existing: dict[uuid.UUID, UserCalendarPushEvent] = {
        r.meeting_id: r for r in existing_rows
    }

    created = updated = deleted = unchanged = 0
    recreated_calendar = False

    try:
        # 1. Create or update desired events. If the secondary calendar was
        #    deleted mid-sync, recreate it once and restart from the beginning
        #    so earlier unchanged events are also populated on the new calendar.
        while True:
            restart = False
            for meeting_id, (ev, digest) in desired.items():
                prev = existing.get(meeting_id)
                if prev is not None and prev.content_hash == digest:
                    unchanged += 1
                    continue
                ext_id = prev.external_event_id if prev is not None else None
                try:
                    new_ext_id = await _call_with_refresh(
                        db,
                        row,
                        lambda tok, _prov=row.provider, _eid=ext_id, _ev=ev, _cid=cal_id: oauth.upsert_event(
                            _prov, tok, _cid, _eid, _ev
                        ),
                    )
                except oauth.CalendarNotFoundError:
                    if recreated_calendar:
                        raise oauth.OAuthError(oauth.UNREACHABLE) from None
                    # Verify the connection still exists and is enabled before recreating.
                    still_live = (
                        await db.execute(
                            select(UserCalendarOAuth).where(
                                UserCalendarOAuth.id == connection_id,
                                UserCalendarOAuth.push_enabled.is_(True),
                                UserCalendarOAuth.can_write.is_(True),
                            )
                        )
                    ).scalar_one_or_none()
                    if still_live is None:
                        return SyncResult(synced=False, error="push_not_enabled")
                    row = still_live
                    recreated_calendar = True
                    cal_id = await _call_with_refresh(
                        db,
                        row,
                        lambda tok, _prov=row.provider: oauth.ensure_secondary_calendar(
                            _prov, tok, None
                        ),
                    )
                    await db.execute(
                        delete(UserCalendarPushEvent).where(
                            UserCalendarPushEvent.connection_id == row.id
                        )
                    )
                    row.push_calendar_id = cal_id
                    await db.commit()
                    existing.clear()
                    created = updated = unchanged = 0
                    restart = True
                    break

                await db.execute(
                    pg_insert(UserCalendarPushEvent)
                    .values(
                        connection_id=row.id,
                        user_id=user_id,
                        meeting_id=meeting_id,
                        provider=row.provider,
                        calendar_id=cal_id,
                        external_event_id=new_ext_id,
                        content_hash=digest,
                        synced_at=now,
                    )
                    .on_conflict_do_update(
                        index_elements=["connection_id", "meeting_id"],
                        set_={
                            "provider": row.provider,
                            "calendar_id": cal_id,
                            "external_event_id": new_ext_id,
                            "content_hash": digest,
                            "synced_at": now,
                        },
                    )
                )
                await db.commit()
                if prev is None:
                    created += 1
                else:
                    updated += 1
            if not restart:
                break

        # 2. Delete events no longer in the reader's desired set.
        for meeting_id, prev in list(existing.items()):
            if meeting_id in desired:
                continue
            await _call_with_refresh(
                db,
                row,
                lambda tok, _eid=prev.external_event_id, _cid=cal_id: oauth.delete_event(
                    row.provider, tok, _cid, _eid
                ),
            )
            await db.execute(
                delete(UserCalendarPushEvent).where(
                    UserCalendarPushEvent.connection_id == row.id,
                    UserCalendarPushEvent.meeting_id == meeting_id,
                )
            )
            await db.commit()
            deleted += 1

    except (oauth.OAuthError, oauth.CalendarNotFoundError) as exc:
        err_code = exc.code if isinstance(exc, oauth.OAuthError) else oauth.UNREACHABLE
        await _mark_push_error(db, row, err_code)
        return SyncResult(
            synced=False,
            provider=row.provider,
            calendar_id=cal_id,
            created=created,
            updated=updated,
            deleted=deleted,
            unchanged=unchanged,
            total=len(desired),
            error=err_code,
        )

    finished = _now()
    row.last_pushed_at = finished
    row.last_push_error = None
    row.last_push_count = len(desired)
    row.updated_at = finished
    await db.commit()
    return SyncResult(
        synced=True,
        provider=row.provider,
        calendar_id=cal_id,
        created=created,
        updated=updated,
        deleted=deleted,
        unchanged=unchanged,
        total=len(desired),
        last_pushed_at=finished,
    )


async def sync_user_calendar(
    db: AsyncSession,
    user_id: uuid.UUID,
    *,
    connection_id: uuid.UUID | None = None,
    now: datetime | None = None,
) -> SyncResult:
    """Reconcile one connection (when `connection_id` is given) or all enabled
    live-push connections for `user_id`."""
    if connection_id is not None:
        owned = (
            await db.execute(
                select(UserCalendarOAuth.id).where(
                    UserCalendarOAuth.id == connection_id,
                    UserCalendarOAuth.user_id == user_id,
                )
            )
        ).scalar_one_or_none()
        if owned is None:
            return SyncResult(synced=False, error="push_not_enabled")
        return await sync_connection(db, connection_id, now=now)
    conn_ids = list(
        (
            await db.execute(
                select(UserCalendarOAuth.id)
                .where(
                    UserCalendarOAuth.user_id == user_id,
                    UserCalendarOAuth.push_enabled.is_(True),
                    UserCalendarOAuth.can_write.is_(True),
                )
                .order_by(UserCalendarOAuth.connected_at.asc(), UserCalendarOAuth.id.asc())
            )
        ).scalars()
    )
    if not conn_ids:
        return SyncResult(synced=False, error="push_not_enabled")
    if len(conn_ids) == 1:
        return await sync_connection(db, conn_ids[0], now=now)
    results: list[SyncResult] = []
    per_conn: list[dict] = []
    for cid in conn_ids:
        try:
            res = await sync_connection(db, cid, now=now)
        except Exception:
            logger.exception("calendar push sync unexpected error for connection %s", cid)
            await db.rollback()
            res = SyncResult(synced=False, error=oauth.UNREACHABLE)
        results.append(res)
        per_conn.append({"connection_id": str(cid), **res.to_dict()})
    ok = all(r.synced for r in results)
    first_err = next((r.error for r in results if r.error), None)
    latest = max((r.last_pushed_at for r in results if r.last_pushed_at), default=None)
    return SyncResult(
        synced=ok,
        provider=results[0].provider,
        calendar_id=results[0].calendar_id,
        created=sum(r.created for r in results),
        updated=sum(r.updated for r in results),
        deleted=sum(r.deleted for r in results),
        unchanged=sum(r.unchanged for r in results),
        total=max((r.total for r in results), default=0),
        error=first_err,
        last_pushed_at=latest,
        results=per_conn,
    )


async def clear_user_push_calendar(
    db: AsyncSession,
    row: UserCalendarOAuth,
    *,
    delete_calendar: bool = False,
) -> None:
    """Best-effort remove StateGov's pushed events (or secondary calendar) for
    one connection when the reader pauses push sync or disconnects. Never raises."""
    async with connection_lock(db, row.id):
        if row.can_write and row.push_calendar_id and row.provider in oauth.configured():
            cal_id = row.push_calendar_id
            with contextlib.suppress(oauth.OAuthError, Exception):
                if delete_calendar:
                    await _call_with_refresh(
                        db,
                        row,
                        lambda tok, _cid=cal_id: oauth.delete_secondary_calendar(
                            row.provider, tok, _cid
                        ),
                    )
                else:
                    events = (
                        await db.execute(
                            select(UserCalendarPushEvent).where(
                                UserCalendarPushEvent.connection_id == row.id,
                                UserCalendarPushEvent.calendar_id == cal_id,
                            )
                        )
                    ).scalars().all()
                    for ev in events:
                        with contextlib.suppress(oauth.OAuthError, Exception):
                            await _call_with_refresh(
                                db,
                                row,
                                lambda tok, _eid=ev.external_event_id, _cid=cal_id: oauth.delete_event(
                                    row.provider, tok, _cid, _eid
                                ),
                            )
        await db.execute(
            delete(UserCalendarPushEvent).where(UserCalendarPushEvent.connection_id == row.id)
        )
        if delete_calendar:
            row.push_calendar_id = None
        row.last_push_count = 0


async def sync_all_enabled_users(db: AsyncSession) -> dict[str, int]:
    """Run one reconciliation pass across every live-push calendar connection."""
    configured = set(oauth.configured())
    if not configured:
        logger.warning("calendar_push worker: no OAuth calendar providers configured")
        return {"users": 0, "synced": 0, "failed": 0, "created": 0, "updated": 0, "deleted": 0}
    conn_ids = (
        await db.execute(
            select(UserCalendarOAuth.id).where(
                UserCalendarOAuth.push_enabled.is_(True),
                UserCalendarOAuth.can_write.is_(True),
                UserCalendarOAuth.provider.in_(configured),
                (UserCalendarOAuth.last_error.is_(None))
                | (UserCalendarOAuth.last_error != oauth.RECONNECT),
            )
        )
    ).scalars().all()
    stats = {"users": len(conn_ids), "synced": 0, "failed": 0, "created": 0, "updated": 0, "deleted": 0}
    for cid in conn_ids:
        try:
            res = await sync_connection(db, cid, verify_calendar=False)
        except Exception:
            logger.exception("calendar push sync unexpected error for connection %s", cid)
            await db.rollback()
            stats["failed"] += 1
            continue
        if res.synced:
            stats["synced"] += 1
            stats["created"] += res.created
            stats["updated"] += res.updated
            stats["deleted"] += res.deleted
        else:
            stats["failed"] += 1
    return stats


async def sync_clerk_user_if_enabled(clerk_user_id: str) -> None:
    """Best-effort push reconciliation across all enabled calendars for a user
    triggered after a tracked-state change (recap, watch list, bill, committee,
    seat, or membership). Opens its own session; never raises."""
    from .db import sessionmaker

    if not clerk_user_id or not oauth.configured():
        return
    try:
        async with sessionmaker()() as db:
            conn_ids = list(
                (
                    await db.execute(
                        select(UserCalendarOAuth.id)
                        .join(User, User.id == UserCalendarOAuth.user_id)
                        .where(
                            User.clerk_user_id == clerk_user_id,
                            UserCalendarOAuth.push_enabled.is_(True),
                            UserCalendarOAuth.can_write.is_(True),
                        )
                    )
                ).scalars()
            )
            for cid in conn_ids:
                try:
                    res = await sync_connection(db, cid)
                except Exception:
                    logger.exception("calendar push trigger unexpected error for conn=%s", cid)
                    await db.rollback()
                    continue
                logger.info(
                    "calendar push triggered: conn=%s provider=%s synced=%s created=%d updated=%d deleted=%d total=%d err=%s",
                    cid,
                    res.provider,
                    res.synced,
                    res.created,
                    res.updated,
                    res.deleted,
                    res.total,
                    res.error,
                )
    except Exception:
        logger.warning("calendar push trigger failed for %s", clerk_user_id, exc_info=True)


async def sync_org_if_enabled(clerk_org_id: str, *, limit: int = 50) -> None:
    """Best-effort push reconciliation for org members whose live-push
    calendars are bound to `clerk_org_id` after an org watch-list edit."""
    from .db import sessionmaker

    if not clerk_org_id or not oauth.configured():
        return
    try:
        async with sessionmaker()() as db:
            conn_ids = list(
                (
                    await db.execute(
                        select(UserCalendarOAuth.id)
                        .where(
                            UserCalendarOAuth.push_org_id == clerk_org_id,
                            UserCalendarOAuth.push_enabled.is_(True),
                            UserCalendarOAuth.can_write.is_(True),
                        )
                        .limit(limit)
                    )
                ).scalars()
            )
            for cid in conn_ids:
                try:
                    await sync_connection(db, cid)
                except Exception:
                    logger.exception("calendar org push trigger error for conn=%s", cid)
                    await db.rollback()
    except Exception:
        logger.warning("calendar org push trigger failed for %s", clerk_org_id, exc_info=True)
