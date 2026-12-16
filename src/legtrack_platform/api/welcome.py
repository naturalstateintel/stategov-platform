"""POST-only exchange for the Free welcome email. No account or session writes."""

from typing import Annotated

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field, SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import rate_limits
from ..config import get_settings
from ..db import get_session
from ..onboarding import welcome

router = APIRouter(tags=["onboarding"])
NO_STORE = {"Cache-Control": "private, no-store"}


class WelcomeLink(BaseModel):
    model_config = ConfigDict(extra="forbid")
    token: SecretStr
    active_user: str | None = Field(None, max_length=128)


@router.post("/onboarding/welcome")
async def welcome_recipient(
    request: Request, body: WelcomeLink, db: Annotated[AsyncSession, Depends(get_session)]
) -> JSONResponse:
    """Release only the original recipient to the holder of the one-use link.

    Never accept an arbitrary email, issue a code here or treat possession
    as authentication. Expiry starts at successful delivery to the mailer.
    """
    rate_limits.hit(("welcome", rate_limits.client_ip(request)), 60, 30)
    send_id = welcome.verify(body.token.get_secret_value(), get_settings().email_link_secret)
    if send_id is not None and body.active_user:
        # An already signed-in browser can continue without using up the
        # shortcut or learning which other address the message went to.
        matches = await db.scalar(
            text(
                """
                SELECT clerk_user_id = :active FROM self_serve_onboarding_sends
                 WHERE id = :id AND email_key = 'free_0' AND status = 'sent'
                   AND sent_at BETWEEN now() - interval '72 hours' AND now()
                """
            ),
            {"id": send_id, "active": body.active_user},
        )
        if matches is not None:
            return JSONResponse({"matches": matches}, headers=NO_STORE)
    elif send_id is not None:
        email = await db.scalar(
            text(
                """
                UPDATE self_serve_onboarding_sends
                   SET welcome_claimed_at = now()
                 WHERE id = :id AND email_key = 'free_0' AND status = 'sent'
                   AND welcome_claimed_at IS NULL
                   AND sent_at BETWEEN now() - interval '72 hours' AND now()
                RETURNING recipient_email
                """
            ),
            {"id": send_id},
        )
        if email:
            await db.commit()
            return JSONResponse({"email": email}, headers=NO_STORE)
    return JSONResponse({"detail": "Link unavailable"}, status_code=410, headers=NO_STORE)
