"""Personal-scope StateGov Study (Roll Call) progress endpoints.

Available to every authenticated StateGov account (including $0 Free accounts).
Identity comes strictly from the verified Clerk JWT (`CurrentUser`); callers
can only read, update, or clear their own study progress.
"""

from __future__ import annotations

import json
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, status
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..auth import CurrentUser
from ..db import get_session

router = APIRouter(prefix="/me/study-state", tags=["study"])

DbSession = Annotated[AsyncSession, Depends(get_session)]
NO_STORE = {"Cache-Control": "private, no-store"}
MAX_STATE_BYTES = 262_144  # 256 KiB cap (full 134-member mastery state is ~25 KiB)


class StudyStatePayload(BaseModel):
    model_config = ConfigDict(extra="forbid")
    state: dict[str, Any]


@router.get("")
async def get_study_state(user: CurrentUser, db: DbSession) -> JSONResponse:
    row = (
        await db.execute(
            text(
                """
                SELECT state_json, updated_at
                  FROM user_study_states
                 WHERE user_id = :user_id
                """
            ),
            {"user_id": user.id},
        )
    ).mappings().first()

    return JSONResponse(
        {
            "state": row["state_json"] if row else None,
            "updated_at": row["updated_at"].isoformat() if row and row["updated_at"] else None,
            "user": {"id": str(user.id), "email": user.email},
        },
        headers=NO_STORE,
    )


@router.put("")
async def put_study_state(
    body: StudyStatePayload, user: CurrentUser, db: DbSession
) -> JSONResponse:
    rate_limits.hit(("study_write", str(user.id)), 60, 120)
    encoded = json.dumps(body.state, separators=(",", ":"), ensure_ascii=False)
    if len(encoded.encode("utf-8")) > MAX_STATE_BYTES:
        raise HTTPException(
            status_code=status.HTTP_413_CONTENT_TOO_LARGE,
            detail="Study state exceeds maximum allowed size.",
        )

    row = (
        await db.execute(
            text(
                """
                INSERT INTO user_study_states (user_id, state_json, updated_at)
                VALUES (:user_id, CAST(:state_json AS jsonb), now())
                ON CONFLICT (user_id) DO UPDATE
                   SET state_json = EXCLUDED.state_json,
                       updated_at = now()
                RETURNING state_json, updated_at
                """
            ),
            {"user_id": user.id, "state_json": encoded},
        )
    ).mappings().one()
    await db.commit()

    return JSONResponse(
        {
            "state": row["state_json"],
            "updated_at": row["updated_at"].isoformat() if row["updated_at"] else None,
        },
        headers=NO_STORE,
    )


@router.delete("")
async def delete_study_state(user: CurrentUser, db: DbSession) -> JSONResponse:
    rate_limits.hit(("study_write", str(user.id)), 60, 30)
    await db.execute(
        text("DELETE FROM user_study_states WHERE user_id = :user_id"),
        {"user_id": user.id},
    )
    await db.commit()
    return JSONResponse({"cleared": True}, headers=NO_STORE)
