"""Self-serve onboarding emails: Free, Pro and Enterprise sequences.

Seven emails in three sequences, from Tal, through Resend:

    free        free_0 (day 0), free_1 (+2 days), free_2 (+5 days)
    pro         pro_0 (day 0), pro_1 (+3 days), pro_2 (+10 days)
    enterprise  enterprise_0 (day 0)

Enrolling a person writes one `self_serve_onboarding_enrollments` row and one
`self_serve_onboarding_sends` outbox row per email, each with its due time.
`dispatch_self_serve_onboarding_outbox` sends what is due (the org_mail worker
runs it every pass; the activation endpoint runs it once for the day-0 email).

Replays never restart a sequence: an enrollment is unique by its source event
(`free:<clerk user id>` for Free, the billing event id for Pro and Enterprise)
and by (person, sequence, organization).

Every send is checked again when it goes out: suppression (bounce,
complaint or unsubscribe), the onboarding opt-out for follow-ups, and the
person's live plan from D20 for the tier-specific emails. A plan that cannot
be read defers the send; it never cancels it or sends it blindly.

Calendar copy is chosen at send time in America/Chicago.

Nothing here logs a recipient address, an invitation link or a key.
"""

from __future__ import annotations

import hashlib
import html
import logging
import re
import uuid
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from typing import Any, Protocol
from urllib.parse import urlsplit
from zoneinfo import ZoneInfo

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .. import entitlements
from ..config import Settings
from ..email_links import normalize_email, onboarding_unsubscribe_url
from . import welcome

logger = logging.getLogger(__name__)

CENTRAL = ZoneInfo("America/Chicago")

FREE, PRO, ENTERPRISE = "free", "pro", "enterprise"
SEQUENCES: dict[str, tuple[tuple[str, timedelta], ...]] = {
    FREE: (
        ("free_0", timedelta(0)),
        ("free_1", timedelta(days=2)),
        ("free_2", timedelta(days=5)),
    ),
    PRO: (
        ("pro_0", timedelta(0)),
        ("pro_1", timedelta(days=3)),
        ("pro_2", timedelta(days=10)),
    ),
    ENTERPRISE: (("enterprise_0", timedelta(0)),),
}
EMAIL_KEYS = frozenset(key for steps in SEQUENCES.values() for key, _ in steps)
DAY_ZERO = frozenset({"free_0", "pro_0", "enterprise_0"})
# Follow-ups honor the onboarding opt-out and carry the RFC 8058 headers.
# Day-0 emails are transactional account messages.
FOLLOW_UPS = EMAIL_KEYS - DAY_ZERO

BACKOFF = (
    timedelta(minutes=5),
    timedelta(minutes=15),
    timedelta(hours=1),
    timedelta(hours=4),
    timedelta(hours=12),
)
MAX_ATTEMPTS = 6
# A send whose plan could not be read waits this long before the next look.
TIER_DEFER = timedelta(minutes=15)
# A claimed send is held this long; a worker that dies mid-send releases it
# then, and Resend's idempotency key stops a second delivery.
CLAIM_LEASE = timedelta(minutes=10)

APPROVED_HOSTS = frozenset({"app.stategov.io", "stategov.io", "api.stategov.io", "staging.stategov.io"})
DEFAULT_WORKSPACE_INVITE_URL = "https://app.stategov.io/?go=/settings"

RESEND_URL = "https://api.resend.com/emails"

# ── Calendar copy ─────────────────────────────────────────────────────────

FEASIBILITY_DEADLINE = date(2026, 12, 11)
SESSION_OPENS = datetime(2027, 1, 11, 12, 0, tzinfo=CENTRAL)

FREE_NOTE_BEFORE_DEADLINE = (
    "December 11 is the last day to request a feasibility study for certain health care "
    "bills. The regular session opens at noon on January 11. Get the bills you care about "
    "onto a watch list now."
)
FREE_NOTE_BEFORE_SESSION = (
    "The December 11 deadline for feasibility-study requests on certain health care bills "
    "has passed. The regular session opens at noon on January 11. Add the prefiled bills "
    "you care about to a watch list before then."
)
FREE_NOTE_IN_SESSION = (
    "The 2027 regular session opened January 11. Pull up the latest version of the bills "
    "you tracked in prefiling and check which committee has them."
)
FREE_NOTE_AFTER_SESSION = (
    "Open a bill from the 2027 session and compare its filed and final versions. "
    "It's a quick way to see what changed."
)
PRO_NOTE_BEFORE_SESSION = (
    "The regular session opens January 11 at noon. Pick the bills and committees you need "
    "to follow in week one."
)
PRO_NOTE_IN_SESSION = "Pick the bills and committees you need to follow this week."
PRO_NOTE_AFTER_SESSION = (
    "Pick a bill from the 2027 session and pull up the committee hearing where it was discussed."
)


def free_session_note(now: datetime, *, session_ended: bool) -> str:
    if session_ended:
        return FREE_NOTE_AFTER_SESSION
    ct = now.astimezone(CENTRAL)
    if ct.date() <= FEASIBILITY_DEADLINE:
        return FREE_NOTE_BEFORE_DEADLINE
    if ct < SESSION_OPENS:
        return FREE_NOTE_BEFORE_SESSION
    return FREE_NOTE_IN_SESSION


def pro_session_note(now: datetime, *, session_ended: bool) -> str:
    if session_ended:
        return PRO_NOTE_AFTER_SESSION
    if now.astimezone(CENTRAL) < SESSION_OPENS:
        return PRO_NOTE_BEFORE_SESSION
    return PRO_NOTE_IN_SESSION


# ── Templates ─────────────────────────────────────────────────────────────


@dataclass(frozen=True)
class Template:
    subject: str
    text: str
    html: str


TEMPLATES: dict[str, Template] = {
    "free_0": Template(
        subject="Welcome to StateGov",
        text="""\
{{greeting}}

Thanks for signing up for StateGov. Wanted to check in personally and see if I can help make sure it is useful for you.

We are constantly refining the product based on user feedback ahead of the January 11 session, so a lot is getting dialed in quickly.

Quick question - how did you hear about us? And what bills or committees are you planning to watch? Happy to help get your watch lists set up or show you around if anything would help.

Open StateGov
{{welcome_url}}

Thanks!
Tal
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>{{greeting}}</p>
<p>Thanks for signing up for StateGov. Wanted to check in personally and see if I can help make sure it is useful for you.</p>
<p>We are constantly refining the product based on user feedback ahead of the January 11 session, so a lot is getting dialed in quickly.</p>
<p>Quick question - how did you hear about us? And what bills or committees are you planning to watch? Happy to help get your watch lists set up or show you around if anything would help.</p>
<p><a href="{{welcome_url}}">Open StateGov</a></p>
<p>Thanks!<br>Tal</p>
</div>
""",
    ),
    "free_1": Template(
        subject="How to catch an Arkansas shell bill",
        text="""\
A shell bill can start with a title and a one-section placeholder. Add the bill to a watch list, then check its amendments when StateGov flags a change in the app. Open the new text and compare it with the filed version.

{{free_session_note}}

See the 2027 session dates
https://stategov.io/arkansas-legislature/2027-session/

Thanks,
Records Reviewer, founder, StateGov

Email preferences
{{unsubscribe_url}}
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>A shell bill can start with a title and a one-section placeholder. Add the bill to a watch list, then check its amendments when StateGov flags a change in the app. Open the new text and compare it with the filed version.</p>
<p>{{free_session_note}}</p>
<p><a href="https://stategov.io/arkansas-legislature/2027-session/">See the 2027 session dates</a></p>
<p>Thanks,<br>Records Reviewer, founder, StateGov</p>
<p><a href="{{unsubscribe_url}}">Email preferences</a></p>
</div>
""",
    ),
    "free_2": Template(
        subject="When to move up to StateGov Pro",
        text="""\
If you need to see a filing or amendment while you're away from the app, Pro can send it by text or email. You can also keep a private whip count and cut a hearing clip with captions in Clip Studio.

Pro is $297 a month for one person.

See StateGov Pro
https://stategov.io/upgrade/pro/?src=free-onboarding

Thanks,
Records Reviewer, founder, StateGov

Unsubscribe from onboarding emails
{{unsubscribe_url}}

{{postal_address}}
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>If you need to see a filing or amendment while you're away from the app, Pro can send it by text or email. You can also keep a private whip count and cut a hearing clip with captions in Clip Studio.</p>
<p>Pro is $297 a month for one person.</p>
<p><a href="https://stategov.io/upgrade/pro/?src=free-onboarding">See StateGov Pro</a></p>
<p>Thanks,<br>Records Reviewer, founder, StateGov</p>
<p><a href="{{unsubscribe_url}}">Unsubscribe from onboarding emails</a></p>
<p>{{postal_address}}</p>
</div>
""",
    ),
    "pro_0": Template(
        subject="You're in. Pro is active.",
        text="""\
Your Pro account is active. Open StateGov with the email you used at checkout.

Start with this three-minute setup.

1. Turn on text or email alerts for a bill you follow.
2. Open your personal whip count and record a position.
3. Try Clip Studio on a hearing you follow, then open Connect your AI to link your AI tool.

Open StateGov
https://app.stategov.io/?welcome=pro

Thanks,
Records Reviewer, founder, StateGov
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>Your Pro account is active. Open StateGov with the email you used at checkout.</p>
<p>Start with this three-minute setup.</p>
<ol>
  <li>Turn on text or email alerts for a bill you follow.</li>
  <li>Open your personal whip count and record a position.</li>
  <li>Try Clip Studio on a hearing you follow, then open Connect your AI to link your AI tool.</li>
</ol>
<p><a href="https://app.stategov.io/?welcome=pro">Open StateGov</a></p>
<p>Thanks,<br>Records Reviewer, founder, StateGov</p>
</div>
""",
    ),
    "pro_1": Template(
        subject="What are you watching this session?",
        text="""\
Which bills or committees are you watching? Reply with a bill number or a committee name and we can help you get it on your list.

Thanks,
Records Reviewer, founder, StateGov

Email preferences
{{unsubscribe_url}}
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>Which bills or committees are you watching? Reply with a bill number or a committee name and we can help you get it on your list.</p>
<p>Thanks,<br>Records Reviewer, founder, StateGov</p>
<p><a href="{{unsubscribe_url}}">Email preferences</a></p>
</div>
""",
    ),
    "pro_2": Template(
        subject="A quick check on your session setup",
        text="""\
{{pro_session_note}}

Check that your text or email alerts are on for the bills that need a same-day response. Open your whip count and mark the members you still need to call.

Open StateGov
https://app.stategov.io/

Thanks,
Records Reviewer, founder, StateGov

Email preferences
{{unsubscribe_url}}
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>{{pro_session_note}}</p>
<p>Check that your text or email alerts are on for the bills that need a same-day response. Open your whip count and mark the members you still need to call.</p>
<p><a href="https://app.stategov.io/">Open StateGov</a></p>
<p>Thanks,<br>Records Reviewer, founder, StateGov</p>
<p><a href="{{unsubscribe_url}}">Email preferences</a></p>
</div>
""",
    ),
    "enterprise_0": Template(
        subject="Your StateGov workspace is live",
        text="""\
Your StateGov workspace is live. Sign in or create an account with your work email. You can use the invite link to add as many teammates on your domain as you need.

Open StateGov
https://app.stategov.io/

Invite teammates
{{workspace_invite_url}}

Open the shared whip board to start a count with your team. You can export a branded client report and send an outside reviewer a link they can open without signing in.

If you'd like single sign-on, reply here and we'll set it up with your IT team.

Thanks,
Records Reviewer, founder, StateGov
""",
        html="""\
<div style="font-family:Arial,Helvetica,sans-serif">
<p>Your StateGov workspace is live. Sign in or create an account with your work email. You can use the invite link to add as many teammates on your domain as you need.</p>
<p><a href="https://app.stategov.io/">Open StateGov</a></p>
<p><a href="{{workspace_invite_url}}">Invite teammates</a></p>
<p>Open the shared whip board to start a count with your team. You can export a branded client report and send an outside reviewer a link they can open without signing in.</p>
<p>If you'd like single sign-on, reply here and we'll set it up with your IT team.</p>
<p>Thanks,<br>Records Reviewer, founder, StateGov</p>
</div>
""",
    ),
}
assert set(TEMPLATES) == EMAIL_KEYS

_PLACEHOLDER = re.compile(r"\{\{\s*([A-Za-z0-9_]+)\s*\}\}")
_UNRESOLVED = re.compile(r"\{\{.*?\}\}", re.S)
_URL_FORBIDDEN = re.compile(r"[\s\"'<>\\`\x00-\x1f\x7f]")


@dataclass(frozen=True)
class RenderedEmail:
    subject: str
    text: str
    html: str
    headers: dict[str, str]


def _host(url: str) -> str | None:
    try:
        return (urlsplit(url).hostname or "").lower() or None
    except ValueError:
        return None


def approved_hosts(settings: Settings) -> frozenset[str]:
    """StateGov hosts a dynamic link may point at.

    The fixed StateGov hosts, the app (web_base_url, the onboarding app URL),
    and this API's public origin, which serves the signed unsubscribe page.
    """
    extra = {
        _host(u)
        for u in (
            settings.web_base_url,
            settings.self_serve_onboarding_app_url,
            settings.api_public_base_url,
        )
        if u
    }
    return APPROVED_HOSTS | {h for h in extra if h}


def validate_url(url: str, settings: Settings) -> str:
    """The URL, if it is an absolute https link on an approved StateGov host.

    Raises ValueError otherwise. The message never carries the URL, which can
    hold an invitation or unsubscribe token.
    """
    if not isinstance(url, str) or not url or _URL_FORBIDDEN.search(url):
        raise ValueError("link is empty or has characters a link cannot carry")
    try:
        parts = urlsplit(url)
        port = parts.port
    except ValueError as exc:
        raise ValueError("link does not parse") from exc
    if parts.scheme != "https":
        raise ValueError("link must use https")
    if parts.username is not None or parts.password is not None:
        raise ValueError("link must not carry credentials")
    if port not in (None, 443):
        raise ValueError("link must use the default https port")
    host = (parts.hostname or "").lower()
    if not host or host not in approved_hosts(settings):
        raise ValueError("link host is not an approved StateGov host")
    return url


def _substitute(template: str, values: dict[str, str]) -> str:
    return _PLACEHOLDER.sub(lambda m: values.get(m.group(1), m.group(0)), template)




_CONTROL_NAME_RE = re.compile(r"[\x00-\x1f\x7f]+")


def is_test_account(email: str | None) -> bool:
    """Exclude Tal's internal plus-addressed test accounts (tal+*)."""
    return normalize_email(email or "").startswith("tal+")


def clean_first_name(raw: str | None) -> str | None:
    if not isinstance(raw, str):
        return None
    cleaned = _CONTROL_NAME_RE.sub("", raw).strip()
    if not cleaned:
        return None
    return cleaned.split()[0][:60]


def greeting_for(first_name: str | None) -> str:
    name = clean_first_name(first_name)
    return f"Hey {name}," if name else "Hey there,"


def render(
    email_key: str,
    *,
    settings: Settings,
    now: datetime,
    recipient_email: str,
    workspace_invite_url: str | None = None,
    send_id: uuid.UUID | None = None,
    first_name: str | None = None,
) -> RenderedEmail:
    """Render one email for one recipient at `now`.

    Every dynamic value is escaped for the HTML body, every dynamic link must
    be an approved StateGov https link, and any placeholder left unresolved
    in the subject, text or HTML raises ValueError so nothing half-rendered
    is ever sent.
    """
    template = TEMPLATES.get(email_key)
    if template is None:
        raise ValueError("unknown onboarding email")
    wanted = set(_PLACEHOLDER.findall(template.subject + template.text + template.html))
    values: dict[str, str] = {}
    if "greeting" in wanted:
        values["greeting"] = greeting_for(first_name)
    if "welcome_url" in wanted:
        base = settings.self_serve_onboarding_app_url.rstrip("/") + "/"
        # Previews and installations without link signing retain the ordinary entry.
        if send_id and settings.email_link_secret:
            token = welcome.sign(send_id, settings.email_link_secret)
            base += f"signin.html#welcome={token}"
        values["welcome_url"] = validate_url(base, settings)
    unsubscribe = None
    if "unsubscribe_url" in wanted or email_key in FOLLOW_UPS:
        if not settings.email_link_secret:
            raise ValueError("EMAIL_LINK_SECRET is not set; no unsubscribe link can be signed")
        unsubscribe = validate_url(
            onboarding_unsubscribe_url(recipient_email, secret=settings.email_link_secret),
            settings,
        )
        values["unsubscribe_url"] = unsubscribe
    if "workspace_invite_url" in wanted and workspace_invite_url:
        values["workspace_invite_url"] = validate_url(workspace_invite_url, settings)
    if "free_session_note" in wanted:
        values["free_session_note"] = free_session_note(
            now, session_ended=settings.regular_session_2027_ended
        )
    if "pro_session_note" in wanted:
        values["pro_session_note"] = pro_session_note(
            now, session_ended=settings.regular_session_2027_ended
        )
    if "postal_address" in wanted and settings.resend_postal_address.strip():
        values["postal_address"] = settings.resend_postal_address.strip()

    escaped = {k: html.escape(v, quote=True) for k, v in values.items()}
    rendered = RenderedEmail(
        subject=_substitute(template.subject, values),
        text=_substitute(template.text, values),
        html=_substitute(template.html, escaped),
        headers={},
    )
    for part in (rendered.subject, rendered.text, rendered.html):
        if _UNRESOLVED.search(part):
            raise ValueError(f"{email_key} has an unresolved placeholder")
    if email_key in FOLLOW_UPS:
        rendered.headers.update(
            {
                "List-Unsubscribe": f"<{unsubscribe}>",
                "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
            }
        )
    return rendered


def idempotency_key(enrollment_id: uuid.UUID | str, email_key: str) -> str:
    return hashlib.sha256(f"ss-onb:{enrollment_id}:{email_key}".encode()).hexdigest()


# ── Resend ────────────────────────────────────────────────────────────────


class Mailer(Protocol):
    async def send(
        self,
        *,
        to: str,
        subject: str,
        html: str,
        text_body: str,
        idempotency_key: str,
        headers: dict[str, str],
    ) -> str: ...


class TierUnknownError(Exception):
    """The person's plan could not be read, so whether Free applies is unknown."""


class SendError(Exception):
    """Resend did not accept the email. The message never carries an address."""


class ResendMailer:
    """Tal's onboarding mail through Resend's HTTP API."""

    def __init__(self, settings: Settings) -> None:
        self.api_key = settings.resend_api_key
        self.from_header = (
            f"{settings.self_serve_onboarding_from_name} "
            f"<{settings.self_serve_onboarding_from_email}>"
        )
        self.reply_to = settings.self_serve_onboarding_reply_to

    def payload(
        self, *, to: str, subject: str, html: str, text_body: str, headers: dict[str, str]
    ) -> dict[str, Any]:
        body: dict[str, Any] = {
            "from": self.from_header,
            "to": [to],
            "reply_to": self.reply_to,
            "subject": subject,
            "text": text_body,
            "html": html,
        }
        if headers:
            body["headers"] = dict(headers)
        return body

    async def send(
        self,
        *,
        to: str,
        subject: str,
        html: str,
        text_body: str,
        idempotency_key: str,
        headers: dict[str, str],
    ) -> str:
        if not self.api_key:
            raise SendError("RESEND_API_KEY is not set")
        try:
            async with httpx.AsyncClient(timeout=15.0) as client:
                r = await client.post(
                    RESEND_URL,
                    headers={
                        "Authorization": f"Bearer {self.api_key}",
                        "Content-Type": "application/json",
                        "Idempotency-Key": idempotency_key,
                    },
                    json=self.payload(
                        to=to, subject=subject, html=html, text_body=text_body, headers=headers
                    ),
                )
        except httpx.HTTPError as exc:
            raise SendError(f"Resend request failed ({type(exc).__name__})") from None
        if not 200 <= r.status_code < 300:
            raise SendError(f"Resend returned {r.status_code}")
        try:
            message_id = r.json()["id"]
        except (ValueError, KeyError, TypeError):
            raise SendError("Resend answered without a message id") from None
        if not isinstance(message_id, str) or not message_id:
            raise SendError("Resend answered without a message id")
        return message_id


# ── Plans ─────────────────────────────────────────────────────────────────


async def live_tier(clerk_user_id: str) -> str | None:
    """The person's own plan from D20: "free", "pro" or "enterprise".

    None when the plan could not be read (D20 or Clerk did not answer).
    Always a fresh read, never the 60-second cache: a person who paid seconds
    ago must not be read as the Free plan they had before.
    """
    snapshot = await entitlements.lookup(None, clerk_user_id, fresh=True)
    if snapshot is None or snapshot.source == entitlements.SOURCE_UNAVAILABLE:
        return None
    if "team" in snapshot.allowed:
        return ENTERPRISE
    if "whip" in snapshot.allowed:
        return PRO
    return FREE


async def _paid_enrollment(db: AsyncSession, clerk_user_id: str, sequences: tuple[str, ...]) -> bool:
    return bool(
        await db.scalar(
            text(
                "SELECT EXISTS (SELECT FROM self_serve_onboarding_enrollments "
                "WHERE clerk_user_id = :uid AND sequence = ANY(:seqs) AND cancelled_at IS NULL)"
            ),
            {"uid": clerk_user_id, "seqs": list(sequences)},
        )
    )


async def free_applies(db: AsyncSession, clerk_user_id: str) -> bool | None:
    """Whether the person is still on Free with no organization. None: unknown."""
    if await _paid_enrollment(db, clerk_user_id, (PRO, ENTERPRISE)):
        return False
    tier = await live_tier(clerk_user_id)
    if tier is None:
        return None
    if tier != FREE:
        return False
    orgs = await entitlements.user_org_ids(clerk_user_id, fresh=True)
    if orgs is None:
        return None
    return not orgs


async def pro_applies(db: AsyncSession, clerk_user_id: str) -> bool | None:
    """Whether the person is still on Pro (not lapsed, not moved to Enterprise)."""
    if await _paid_enrollment(db, clerk_user_id, (ENTERPRISE,)):
        return False
    tier = await live_tier(clerk_user_id)
    if tier is None:
        return None
    return tier == PRO


# ── Enrollment ────────────────────────────────────────────────────────────


async def _enroll(
    db: AsyncSession,
    *,
    clerk_user_id: str,
    sequence: str,
    source_event_id: str,
    email: str,
    now: datetime,
    org_id: str | None = None,
    workspace_invite_url: str | None = None,
    first_name: str | None = None,
) -> uuid.UUID | None:
    """Write the enrollment and its outbox rows. None when it already exists."""
    enrollment_id = await db.scalar(
        text(
            """
            INSERT INTO self_serve_onboarding_enrollments
                (clerk_user_id, sequence, source_event_id, org_id, recipient_email,
                 recipient_first_name, workspace_invite_url, started_at)
            VALUES (:uid, :seq, :src, :org, :email, :first_name, :invite, :now)
            ON CONFLICT DO NOTHING
            RETURNING id
            """
        ),
        {
            "uid": clerk_user_id,
            "seq": sequence,
            "src": source_event_id,
            "org": org_id,
            "email": email,
            "first_name": clean_first_name(first_name),
            "invite": workspace_invite_url,
            "now": now,
        },
    )
    if enrollment_id is None:
        return None
    await db.execute(
        text(
            """
            INSERT INTO self_serve_onboarding_sends
                (enrollment_id, clerk_user_id, email_key, recipient_email, due_at, idempotency_key)
            VALUES (:eid, :uid, :key, :email, :due, :idem)
            ON CONFLICT DO NOTHING
            """
        ),
        [
            {
                "eid": enrollment_id,
                "uid": clerk_user_id,
                "key": key,
                "email": email,
                "due": now + delay,
                "idem": idempotency_key(enrollment_id, key),
            }
            for key, delay in SEQUENCES[sequence]
        ],
    )
    return enrollment_id


async def _cancel_pending(
    db: AsyncSession,
    clerk_user_id: str,
    prefixes: tuple[str, ...],
    reason: str,
    *,
    only: frozenset[str] | None = None,
) -> int:
    """Cancel the person's pending sends in these sequences (`only`: just these
    emails) and mark the sequences' enrollments cancelled."""
    keys = [k for k in EMAIL_KEYS if k.split("_")[0] in prefixes and (only is None or k in only)]
    result = await db.execute(
        text(
            "UPDATE self_serve_onboarding_sends SET status = 'cancelled', skip_reason = :reason, "
            "next_attempt_at = NULL WHERE clerk_user_id = :uid AND status = 'pending' "
            "AND email_key = ANY(:keys)"
        ),
        {"uid": clerk_user_id, "keys": keys, "reason": reason},
    )
    await db.execute(
        text(
            "UPDATE self_serve_onboarding_enrollments SET cancelled_at = now(), "
            "cancel_reason = :reason WHERE clerk_user_id = :uid AND sequence = ANY(:seqs) "
            "AND cancelled_at IS NULL"
        ),
        {"uid": clerk_user_id, "seqs": list(prefixes), "reason": reason},
    )
    return result.rowcount or 0


async def enroll_free_user(
    db: AsyncSession,
    clerk_user_id: str,
    email: str | None,
    *,
    first_name: str | None = None,
    now: datetime | None = None,
) -> uuid.UUID | None:
    """Start the Free sequence for a person whose verified access is ready.

    Skipped (None) when the person already has a Pro or Enterprise sequence,
    or when D20 says they are on a paid plan or in an organization: a paying
    person must never get the Free emails. Raises TierUnknownError when the
    plan cannot be read, so the caller can retry. The caller commits.
    """
    address = normalize_email(email or "")
    if "@" not in address or is_test_account(address):
        return None
    if await _paid_enrollment(db, clerk_user_id, (PRO, ENTERPRISE)):
        return None
    applies = await free_applies(db, clerk_user_id)
    if applies is None:
        raise TierUnknownError("plan unavailable")
    if not applies:
        return None
    return await _enroll(
        db,
        clerk_user_id=clerk_user_id,
        sequence=FREE,
        source_event_id=f"free:{clerk_user_id}",
        email=address,
        first_name=first_name,
        now=now or datetime.now(UTC),
    )


async def record_pro_activation(
    db: AsyncSession,
    *,
    event_id: str,
    clerk_user_id: str,
    email: str,
    now: datetime | None = None,
) -> uuid.UUID | None:
    """Cancel every pending Free email and start the Pro sequence (idempotent).

    A Free email already being sent (status 'sending') was decided before the
    upgrade and is left alone; see `_begin_send`. Returns the new enrollment
    id, or None for a replay. The caller commits.
    """
    now = now or datetime.now(UTC)
    await _cancel_pending(db, clerk_user_id, (FREE,), "upgraded_to_pro")
    return await _enroll(
        db,
        clerk_user_id=clerk_user_id,
        sequence=PRO,
        source_event_id=event_id,
        email=normalize_email(email),
        now=now,
    )


async def record_enterprise_activation(
    db: AsyncSession,
    *,
    event_id: str,
    clerk_user_id: str,
    email: str,
    org_id: str,
    workspace_invite_url: str,
    now: datetime | None = None,
) -> uuid.UUID | None:
    """Cancel pending Free and Pro emails and start the Enterprise sequence."""
    now = now or datetime.now(UTC)
    await _cancel_pending(db, clerk_user_id, (FREE, PRO), "upgraded_to_enterprise")
    return await _enroll(
        db,
        clerk_user_id=clerk_user_id,
        sequence=ENTERPRISE,
        source_event_id=event_id,
        email=normalize_email(email),
        now=now,
        org_id=org_id,
        workspace_invite_url=workspace_invite_url,
    )


# ── The outbox ────────────────────────────────────────────────────────────


def backoff(attempts: int) -> timedelta:
    """The wait after the `attempts`-th failed attempt (1-based)."""
    return BACKOFF[min(max(attempts, 1), len(BACKOFF)) - 1]


async def _is_suppressed(db: AsyncSession, address: str) -> bool:
    from ..workers.notifier import is_suppressed

    return await is_suppressed(db, address)


def _allowlisted(settings: Settings, address: str) -> bool:
    from ..workers.notifier import _alert_email_allowed

    return _alert_email_allowed(settings, address)


async def _opted_out(db: AsyncSession, address: str) -> bool:
    return bool(
        await db.scalar(
            text("SELECT EXISTS (SELECT FROM onboarding_opt_outs WHERE email = :email)"),
            {"email": normalize_email(address)},
        )
    )


async def _claim(
    db: AsyncSession, now: datetime, limit: int, enrollment_id: uuid.UUID | None
) -> list[dict]:
    rows = (
        await db.execute(
            text(
                """
                UPDATE self_serve_onboarding_sends s
                SET next_attempt_at = :lease
                FROM self_serve_onboarding_enrollments e
                WHERE e.id = s.enrollment_id AND s.id IN (
                    SELECT id FROM self_serve_onboarding_sends
                    WHERE ((status = 'pending' AND due_at <= :now
                            AND (next_attempt_at IS NULL OR next_attempt_at <= :now))
                           -- A worker died mid-send: retry after its lease, with
                           -- the same Resend idempotency key.
                           OR (status = 'sending' AND next_attempt_at <= :now))
                      AND (CAST(:eid AS uuid) IS NULL OR enrollment_id = CAST(:eid AS uuid))
                    ORDER BY due_at
                    LIMIT :limit
                    FOR UPDATE SKIP LOCKED
                )
                RETURNING s.id, s.enrollment_id, s.clerk_user_id, s.email_key,
                          s.recipient_email, s.due_at, s.idempotency_key, s.attempts,
                          e.workspace_invite_url, e.recipient_first_name
                """
            ),
            {"now": now, "lease": now + CLAIM_LEASE, "limit": limit, "eid": enrollment_id},
        )
    ).mappings().all()
    await db.commit()
    return [dict(r) for r in rows]


async def _finish(db: AsyncSession, send_id: Any, **values: Any) -> None:
    sets = ", ".join(f"{k} = :{k}" for k in values)
    await db.execute(
        text(
            f"UPDATE self_serve_onboarding_sends SET {sets} "
            "WHERE id = :id AND status IN ('pending', 'sending')"
        ),
        {"id": send_id, **values},
    )
    await db.commit()


# The enrollments that supersede each email: a Free email never goes to someone
# with a Pro or Enterprise sequence, a Pro email never to someone with Enterprise.
SUPERSEDED_BY = {
    **{k: [PRO, ENTERPRISE] for k in EMAIL_KEYS if k.startswith("free_")},
    **{k: [ENTERPRISE] for k in EMAIL_KEYS if k.startswith("pro_")},
    "enterprise_0": [],
}


async def _begin_send(db: AsyncSession, row: dict, now: datetime) -> bool:
    """Commit to sending this row: pending (or a stale 'sending') becomes 'sending'.

    The final delivery decision and an upgrade's cancellation are serialized
    on the row lock. An activation that cancelled the row first leaves it
    'cancelled' and this returns False; one that comes after finds the row
    'sending' and leaves it alone, since `_cancel_pending` touches only
    'pending' rows. A higher-tier enrollment already committed also stops it.
    """
    got = await db.scalar(
        text(
            """
            UPDATE self_serve_onboarding_sends s
            SET status = 'sending', last_attempted_at = :now, next_attempt_at = :lease
            WHERE s.id = :id AND s.status IN ('pending', 'sending')
              AND NOT EXISTS (
                  SELECT FROM self_serve_onboarding_enrollments e
                  WHERE e.clerk_user_id = s.clerk_user_id AND e.sequence = ANY(:higher)
                    AND e.cancelled_at IS NULL)
            RETURNING s.id
            """
        ),
        {
            "id": row["id"],
            "now": now,
            "lease": now + CLAIM_LEASE,
            "higher": SUPERSEDED_BY[row["email_key"]],
        },
    )
    await db.commit()
    return got is not None


async def _process(
    db: AsyncSession, settings: Settings, mailer: Mailer, row: dict, now: datetime
) -> str:
    key, uid, address = row["email_key"], row["clerk_user_id"], row["recipient_email"]
    if now - row["due_at"] > timedelta(days=max(settings.self_serve_onboarding_stale_days, 1)):
        await _finish(db, row["id"], status="skipped", skip_reason="stale", next_attempt_at=None)
        return "skipped"
    if not _allowlisted(settings, address):
        await _finish(
            db, row["id"], status="skipped", skip_reason="not_allowlisted", next_attempt_at=None
        )
        return "skipped"
    if await _is_suppressed(db, address):
        await _finish(db, row["id"], status="skipped", skip_reason="suppressed", next_attempt_at=None)
        return "skipped"
    if key in FOLLOW_UPS and await _opted_out(db, address):
        await _finish(db, row["id"], status="skipped", skip_reason="opted_out", next_attempt_at=None)
        return "skipped"

    applies: bool | None = True
    prefixes: tuple[str, ...] = ()
    if key.startswith("free_"):
        applies = await free_applies(db, uid)
        prefixes = (FREE,)
    elif key in ("pro_1", "pro_2"):
        applies = await pro_applies(db, uid)
        prefixes = (PRO,)
    if applies is None:
        await _finish(db, row["id"], next_attempt_at=now + TIER_DEFER)
        return "deferred"
    if applies is False:
        await _cancel_pending(db, uid, prefixes, "tier_changed")
        # This row too, if a crashed send left it 'sending'.
        await _finish(db, row["id"], status="cancelled", skip_reason="tier_changed",
                      next_attempt_at=None)
        return "cancelled"

    try:
        rendered = render(
            key,
            settings=settings,
            now=now,
            recipient_email=address,
            send_id=row["id"],
            first_name=row.get("recipient_first_name"),
            workspace_invite_url=row.get("workspace_invite_url")
            or (DEFAULT_WORKSPACE_INVITE_URL if key == "enterprise_0" else None),
        )
    except ValueError as exc:
        logger.error("self-serve onboarding: %s %s not rendered (%s)", row["id"], key, exc)
        await _finish(
            db, row["id"], status="failed", skip_reason="render_error", next_attempt_at=None,
            last_attempted_at=now,
        )
        return "failed"

    if not await _begin_send(db, row, now):
        # Cancelled by an upgrade since the checks above, or superseded by a
        # higher-tier sequence that has not cancelled it yet.
        status = await db.scalar(
            text("SELECT status FROM self_serve_onboarding_sends WHERE id = :id"),
            {"id": row["id"]},
        )
        if status == "pending":
            await _finish(db, row["id"], status="cancelled", skip_reason="tier_changed",
                          next_attempt_at=None)
        return "cancelled"

    attempts = row["attempts"] + 1
    try:
        message_id = await mailer.send(
            to=address,
            subject=rendered.subject,
            html=rendered.html,
            text_body=rendered.text,
            idempotency_key=row["idempotency_key"],
            headers=rendered.headers,
        )
    except Exception as exc:
        # Provider errors can echo the address; log the type and the row only.
        logger.warning(
            "self-serve onboarding: %s %s attempt %d failed (%s)",
            row["id"], key, attempts, type(exc).__name__,
        )
        if attempts >= MAX_ATTEMPTS:
            await _finish(
                db, row["id"], status="failed", skip_reason="send_failed", attempts=attempts,
                last_attempted_at=now, next_attempt_at=None,
            )
            return "failed"
        await _finish(
            db, row["id"], status="pending", attempts=attempts, last_attempted_at=now,
            next_attempt_at=now + backoff(attempts),
        )
        return "retry"
    await _finish(
        db, row["id"], status="sent", sent_at=now, provider_message_id=message_id,
        attempts=attempts, last_attempted_at=now, next_attempt_at=None,
    )
    logger.info("self-serve onboarding: sent %s %s", row["id"], key)
    return "sent"


async def dispatch_self_serve_onboarding_outbox(
    db: AsyncSession,
    settings: Settings,
    *,
    now: datetime | None = None,
    mailer: Mailer | None = None,
    limit: int = 50,
    enrollment_id: uuid.UUID | None = None,
) -> dict[str, int]:
    """Send the onboarding emails that are due. Counts by outcome.

    With SELF_SERVE_ONBOARDING_EMAILS_ENABLED off this returns at once and
    touches no row. `enrollment_id` limits the pass to one enrollment (the
    activation endpoint's immediate day-0 send).
    """
    if not settings.self_serve_onboarding_emails_enabled:
        return {}
    if mailer is None:
        if not settings.resend_api_key:
            logger.error("self-serve onboarding: RESEND_API_KEY is not set; nothing sent")
            return {}
        mailer = ResendMailer(settings)
    now = now or datetime.now(UTC)
    out: dict[str, int] = {}
    for row in await _claim(db, now, limit, enrollment_id):
        try:
            outcome = await _process(db, settings, mailer, row, now)
        except Exception as exc:
            # A database or plan lookup error: the lease lapses and the next pass retries.
            await db.rollback()
            logger.error(
                "self-serve onboarding: %s %s errored (%s)",
                row["id"], row["email_key"], type(exc).__name__,
            )
            outcome = "error"
        out[outcome] = out.get(outcome, 0) + 1
    return out


async def send_signup_join_alert(
    db: AsyncSession,
    settings: Settings,
    *,
    clerk_user_id: str,
    email: str,
    full_name: str | None,
    is_org_member: bool,
    org_label: str | None = None,
    welcome_status: str,
    attribution: dict[str, str] | None = None,
    sg_acquisition: str | None = None,
    mailer: Mailer | None = None,
) -> bool:
    """Send one idempotent internal join alert to Tal when a real user signs up.

    Excludes tal+* test accounts and masks raw click IDs (fbclid/gclid).
    """
    from .. import attribution as attr_mod

    address = normalize_email(email or "")
    target = normalize_email(settings.signup_join_alert_to or "")
    if (
        not address
        or is_test_account(address)
        or not settings.signup_join_alert_enabled
        or not settings.self_serve_onboarding_emails_enabled
        or not target
        or "@" not in target
    ):
        return False
    if mailer is None and not settings.resend_api_key:
        return False
    if not _allowlisted(settings, target):
        return False

    clean_attr = attr_mod.sanitize_attribution(attribution or {})
    clean_acq = attr_mod.sanitize_acquisition(sg_acquisition)
    summary = attr_mod.summarize_source(clean_attr, clean_acq)
    masked = attr_mod.mask_for_display(clean_attr)
    account_kind = "organization" if is_org_member else "free"

    inserted = await db.scalar(
        text(
            """
            INSERT INTO signup_join_notices (clerk_user_id, account_kind, source_summary)
            VALUES (:uid, :kind, :summary)
            ON CONFLICT (clerk_user_id) DO NOTHING
            RETURNING clerk_user_id
            """
        ),
        {"uid": clerk_user_id, "kind": account_kind, "summary": summary},
    )
    if inserted is None:
        return False
    await db.commit()

    display_name = _CONTROL_NAME_RE.sub("", (full_name or "")).strip()[:120]
    who = display_name or address
    kind_label = f"Org ({org_label})" if is_org_member and org_label else ("Organization" if is_org_member else "Free")
    subject = f"New StateGov signup: {who} ({kind_label} - {summary})"

    detail_lines = [
        f"Name: {display_name or '(not provided)'}",
        f"Email: {address}",
        f"Account: {kind_label}",
        f"Day 0 welcome: {welcome_status}",
        f"Source: {summary}",
    ]
    if clean_acq:
        detail_lines.append(f"sg_acquisition: {clean_acq}")
    for k, v in masked.items():
        detail_lines.append(f"{k}: {v}")

    text_body = "New StateGov account created:\n\n" + "\n".join(detail_lines) + "\n"
    html_rows = "".join(
        f"<li><strong>{html.escape(line.split(': ', 1)[0])}:</strong> "
        f"{html.escape(line.split(': ', 1)[1])}</li>"
        for line in detail_lines
    )
    html_body = (
        '<div style="font-family:Arial,Helvetica,sans-serif">'
        "<p>New StateGov account created:</p>"
        f"<ul>{html_rows}</ul>"
        "</div>"
    )

    sender = mailer or ResendMailer(settings)
    idem = hashlib.sha256(f"join-alert:{clerk_user_id}".encode()).hexdigest()
    try:
        await sender.send(
            to=target,
            subject=subject,
            html=html_body,
            text_body=text_body,
            idempotency_key=idem,
            headers={},
        )
        return True
    except SendError as exc:
        logger.warning("signup join alert failed for %s (%s)", clerk_user_id, exc)
        return False
