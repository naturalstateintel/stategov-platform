"""GET /api/docket/photos/{sha256}.{ext}: our copy of an approved member photo.

Public, no auth. The name is the SHA-256 of the bytes a person approved
(docket/photos.py), so an answer never changes: it is cached for a year as
immutable. A copy is served only while a member points at it, and only when
its bytes still hash to its name; anything else is 404 and the app shows
initials. ``Cross-Origin-Resource-Policy: cross-origin`` lets square.stategov.io
(and the app's native image loader) show it; the CORS middleware answers
browser origins as for every other docket route.
"""

from __future__ import annotations

import hashlib
import logging
import re

from fastapi import APIRouter, Depends, Request, Response
from sqlalchemy import select

from ..docket.models import LocalMember, LocalPhotoCopy
from ..docket.photos import PHOTO_TYPES
from .docket import DbSession, _err, rate_limit

log = logging.getLogger(__name__)

router = APIRouter(prefix="/docket", tags=["docket"], dependencies=[Depends(rate_limit)])

_NAME = re.compile(r"^([0-9a-f]{64})\.([a-z]{3,4})$")
CACHE_FOREVER = "public, max-age=31536000, immutable"


@router.get("/photos/{name}")
async def docket_photo(name: str, request: Request, db: DbSession) -> Response:
    m = _NAME.fullmatch(name)
    if m is None:
        raise _err(404, "not_found", "No such photo.")
    sha, ext = m.groups()
    in_use = select(LocalMember.id).where(LocalMember.photo_sha256 == sha).exists()
    row = (
        await db.execute(
            select(LocalPhotoCopy.content_type, LocalPhotoCopy.data).where(
                LocalPhotoCopy.sha256 == sha, in_use
            )
        )
    ).first()
    if row is None or PHOTO_TYPES.get(row.content_type) != ext:
        raise _err(404, "not_found", "No such photo.")
    if hashlib.sha256(row.data).hexdigest() != sha:
        log.error("docket photo copy %s does not match its digest; not served", sha)
        raise _err(404, "not_found", "No such photo.")
    headers = {
        "Cache-Control": CACHE_FOREVER,
        "ETag": f'"{sha}"',
        "Cross-Origin-Resource-Policy": "cross-origin",
        "X-Content-Type-Options": "nosniff",
    }
    if request.headers.get("if-none-match", "").strip() in (f'"{sha}"', f'W/"{sha}"'):
        return Response(status_code=304, headers=headers)
    return Response(content=row.data, media_type=row.content_type, headers=headers)
