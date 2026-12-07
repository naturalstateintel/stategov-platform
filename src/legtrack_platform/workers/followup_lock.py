"""One runner at a time for the version followups, across processes.

Version-text extraction and bill summaries may be started by more than one
process (the LegiScan ingester, the version_followups process, the manual
version_text_ingester loop) while a deploy moves them from one to the other.
Each pass first takes a lease, a row in `worker_leases`, and skips the pass if
another process holds it. So running two is safe and stopping one never stops
the work.

A lease is only ever touched in short transactions; no connection is held
across the slow work (Railway's TCP proxy reaps idle connections, see
version_text_ingester.extract_pending_versions). The holder renews it before
each work item and stops the pass if renewal fails. A holder that dies or
hangs loses the lease when it expires (TTL, 30 minutes by default), and all
times come from the database clock. Results are written only in a
transaction that first confirms, and holds, the lease (owns()), so a holder
that lost it can never overwrite its successor's work.
"""

from __future__ import annotations

import asyncio
import logging
import os
import socket
import time
import uuid
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from typing import Any

from sqlalchemy import text

from ..db import session_scope

logger = logging.getLogger(__name__)

TEXT_LEASE = "version-text"
SUMMARY_LEASE = "bill-summaries"
TTL_S = 1800

_ACQUIRE = text(
    """
    INSERT INTO worker_leases (name, owner, expires_at, acquired_at)
    VALUES (:name, :owner, now() + make_interval(secs => :ttl), now())
    ON CONFLICT (name) DO UPDATE
      SET owner = EXCLUDED.owner, expires_at = EXCLUDED.expires_at,
          acquired_at = EXCLUDED.acquired_at
      WHERE worker_leases.expires_at < now() OR worker_leases.owner = EXCLUDED.owner
    RETURNING owner
    """
)
_RENEW = text(
    "UPDATE worker_leases SET expires_at = now() + make_interval(secs => :ttl) "
    "WHERE name = :name AND owner = :owner RETURNING owner"
)
# FOR SHARE keeps a successor from taking the row until the write commits;
# clock_timestamp(), not now(), since the transaction may be old.
_OWNS = text(
    "SELECT 1 FROM worker_leases WHERE name = :name AND owner = :owner "
    "AND expires_at > clock_timestamp() FOR SHARE"
)
_RELEASE = text("DELETE FROM worker_leases WHERE name = :name AND owner = :owner RETURNING owner")


class LeaseLostError(RuntimeError):
    """Another process took the lease; this pass must stop."""


class Lease:
    def __init__(
        self,
        name: str,
        *,
        ttl_s: int = TTL_S,
        scope: Callable[[], Any] | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.name = name
        self.ttl_s = ttl_s
        self.owner = f"{socket.gethostname()}:{os.getpid()}:{uuid.uuid4().hex}"
        self._scope = scope
        self._clock = clock
        self._renewed: float | None = None
        self.held = False

    def _db(self):
        return (self._scope or session_scope)()

    async def _run(self, stmt) -> bool:
        params = {"name": self.name, "owner": self.owner, "ttl": self.ttl_s}
        async with self._db() as db:
            return (await db.execute(stmt, params)).first() is not None

    async def acquire(self) -> bool:
        self.held = await self._run(_ACQUIRE)
        self._renewed = self._clock() if self.held else None
        return self.held

    async def renew(self) -> bool:
        """Extend the lease before the next work item. Hits the database at
        most every TTL/10 seconds; False once the lease is gone."""
        if not self.held:
            return False
        if self._renewed is not None and self._clock() - self._renewed < self.ttl_s / 10:
            return True
        try:
            self.held = await self._run(_RENEW)
        except Exception:
            logger.warning("lease %s: renewal failed", self.name, exc_info=True)
            self.held = False
        if self.held:
            self._renewed = self._clock()
        else:
            logger.warning("lease %s: lost; stopping this pass", self.name)
        return self.held

    async def owns(self, db: Any) -> bool:
        """Call inside the transaction that writes results: True (and the
        lease row locked until commit) only while this holder owns it."""
        params = {"name": self.name, "owner": self.owner}
        ok = (await db.execute(_OWNS, params)).first() is not None
        if not ok:
            self.held = False
            logger.warning("lease %s: lost before writing; result dropped", self.name)
        return ok

    async def check(self) -> None:
        """renew(), raising LeaseLostError when the lease is gone."""
        if not await self.renew():
            raise LeaseLostError(self.name)

    async def release(self) -> None:
        """Best effort, always tried (an owner-qualified delete is harmless
        when not held): on any failure the lease simply expires."""
        self.held = False
        try:
            await self._run(_RELEASE)
        except asyncio.CancelledError:
            logger.warning("lease %s: release cancelled; it will expire", self.name)
            raise
        except Exception:
            logger.warning("lease %s: release failed; it will expire", self.name, exc_info=True)


@asynccontextmanager
async def exclusive(
    name: str, *, ttl_s: int = TTL_S, scope: Callable[[], Any] | None = None
) -> AsyncIterator[Lease | None]:
    """Yield the held Lease, or None when another process holds it. Released
    on the way out, also on cancellation."""
    lease = Lease(name, ttl_s=ttl_s, scope=scope)
    try:
        got = await lease.acquire()
    except Exception:
        logger.warning("lease %s: could not be taken; skipping", name, exc_info=True)
        got = False
    try:
        yield lease if got else None
    finally:
        await lease.release()
