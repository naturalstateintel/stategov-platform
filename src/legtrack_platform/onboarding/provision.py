"""Provision a customer organization: Clerk organization, admin invitation,
`onboarding_orgs` row and the welcome email (scripts/provision_org.py).

The steps, in order:

1. Find the Clerk organization by exact name, or create it. An existing one is
   reused, never duplicated; two with the same exact name stop the run.
2. Reuse a pending invitation for the admin's address, or create one with role
   org:admin, notify off and the StateGov sign-in page as redirect. Clerk's
   response must carry the invitation link (`url`); without it the run stops.
3. Write the `onboarding_orgs` row.
4. Claim the welcome in `onboarding_sends`, send it through Resend with an
   idempotency key, then stamp it sent. A rerun after a crash retries the same
   claim with the same key, so Resend does not deliver it twice.

A dry run makes no writes anywhere. It still reads Clerk and the database when
it has credentials for them, so the plan it prints names the real ids.

Everything printed is an id. Names, addresses and keys never are.
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from typing import Any, Protocol

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from ..config import Settings
from ..email_links import normalize_email, onboarding_unsubscribe_url, preferences_url
from ..workers.notifier import _alert_email_allowed, is_suppressed
from . import emails

ORG_TYPES = ("lobbying_firm", "in_house", "legislator_office", "association")
ADMIN_ROLE = "org:admin"
WELCOME = "welcome"


class ProvisionError(Exception):
    """A stop the operator has to act on. The message never carries a name,
    address or key."""


@dataclass(frozen=True)
class OrgRequest:
    name: str
    org_type: str
    admin_name: str | None
    admin_email: str
    signed_on: date
    renews_on: date

    def __post_init__(self) -> None:
        if self.org_type not in ORG_TYPES:
            raise ProvisionError(f"--type must be one of {', '.join(ORG_TYPES)}")
        if "@" not in self.admin_email:
            raise ProvisionError("--admin needs an email address")
        if self.renews_on <= self.signed_on:
            raise ProvisionError("--renews must be after --signed")


@dataclass
class Outcome:
    org_id: str | None = None
    org_created: bool = False
    invitation_id: str | None = None
    invitation_created: bool = False
    send_id: str | None = None
    already_sent: bool = False
    lines: list[str] = field(default_factory=list)


# ── Clerk ─────────────────────────────────────────────────────────────────


class ClerkApi(Protocol):
    async def orgs_named(self, name: str) -> list[dict]: ...
    async def create_org(self, name: str) -> dict: ...
    async def pending_invitations(self, org_id: str) -> list[dict]: ...
    async def create_invitation(self, org_id: str, email: str, redirect_url: str) -> dict: ...


class Clerk:
    """The Clerk Backend API calls provisioning needs, on the instance the app
    signs in with (CLERK_SECRET_KEY, the same variable platform-api-web reads)."""

    def __init__(self, secret_key: str, api_url: str = "https://api.clerk.com") -> None:
        self._client = httpx.AsyncClient(
            base_url=f"{api_url.rstrip('/')}/v1",
            headers={"Authorization": f"Bearer {secret_key}"},
            timeout=15.0,
        )

    async def aclose(self) -> None:
        await self._client.aclose()

    async def _get(self, path: str, params: dict) -> Any:
        r = await self._client.get(path, params=params)
        _raise_for(r, f"GET {path}")
        return r.json()

    async def _post(self, path: str, body: dict) -> dict:
        r = await self._client.post(path, json=body)
        _raise_for(r, f"POST {path}")
        return r.json()

    async def _paged(self, path: str, params: dict) -> list[dict]:
        out: list[dict] = []
        offset = 0
        while True:
            page = await self._get(path, {**params, "limit": 100, "offset": offset})
            data = page["data"] if isinstance(page, dict) else page
            out.extend(data)
            total = page.get("total_count") if isinstance(page, dict) else None
            offset += len(data)
            if (total is None and len(data) < 100) or (total is not None and offset >= total):
                return out
            if not data:
                raise ProvisionError("Clerk returned an incomplete page")

    async def members(self, org_id: str) -> list[dict]:
        roster = await self._paged(f"/organizations/{org_id}/memberships", {})
        ids = [m["public_user_data"]["user_id"] for m in roster]
        users = {}
        for offset in range(0, len(ids), 100):
            page = await self._get("/users", {"user_id": ids[offset:offset + 100], "limit": 100})
            users.update({user["id"]: user for user in page})
        members = []
        for membership, uid in zip(roster, ids, strict=True):
            # An incomplete roster must stop evaluation, never trigger a nudge.
            user = users[uid]
            primary_id = user["primary_email_address_id"]
            email = next((a["email_address"] for a in user["email_addresses"]
                          if a["id"] == primary_id), None)
            stamp = user["last_sign_in_at"]
            members.append({"email": email, "role": membership["role"],
                            "last_sign_in": datetime.fromtimestamp(stamp / 1000, UTC) if stamp else None})
        return members

    async def orgs_named(self, name: str) -> list[dict]:
        # `query` is a partial match on name or slug; keep exact names only.
        found = await self._paged("/organizations", {"query": name})
        return [o for o in found if o.get("name") == name]

    async def create_org(self, name: str) -> dict:
        return await self._post("/organizations", {"name": name})

    async def pending_invitations(self, org_id: str) -> list[dict]:
        return await self._paged(f"/organizations/{org_id}/invitations", {"status": "pending"})

    async def create_invitation(self, org_id: str, email: str, redirect_url: str) -> dict:
        return await self._post(
            f"/organizations/{org_id}/invitations",
            {
                "email_address": email,
                "role": ADMIN_ROLE,
                "notify": False,
                "redirect_url": redirect_url,
            },
        )


def _raise_for(r: httpx.Response, what: str) -> None:
    if r.status_code < 300:
        return
    # Clerk error bodies can echo the address or name sent; print codes only.
    codes = ""
    with contextlib.suppress(Exception):
        codes = ", ".join(e.get("code", "?") for e in r.json().get("errors", []))
    raise ProvisionError(f"Clerk {what} returned {r.status_code} {codes}".strip())


def clerk_instance(secret_key: str) -> str:
    if secret_key.startswith("sk_test_"):
        return "development"
    if secret_key.startswith("sk_live_"):
        return "production"
    return "unknown"


# ── Database ──────────────────────────────────────────────────────────────


class Store(Protocol):
    async def welcome_sent(self, tenant_key: str) -> dict | None: ...
    async def write_org(self, tenant_key: str, req: OrgRequest) -> None: ...
    async def allowed(self, tenant_key: str, recipient: str) -> bool: ...
    async def claim_send(self, tenant_key: str, email_key: str, recipient: str) -> str | None: ...
    async def rejected(self, tenant_key: str, email_key: str, recipient: str) -> None: ...
    async def mark_sent(
        self, tenant_key: str, email_key: str, recipient: str, resend_id: str
    ) -> None: ...


@contextlib.asynccontextmanager
async def operation_lock(engine: AsyncEngine, key: str):
    # The separate transaction pins the lock across committed send receipts.
    async with engine.begin() as conn:
        await conn.execute(text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
                           {"k": f"onboarding/{key}"})
        yield


class PgStore:
    def __init__(self, db: AsyncSession) -> None:
        self.db = db

    async def welcome_sent(self, tenant_key: str) -> dict | None:
        row = (
            await self.db.execute(
                text(
                    "SELECT resend_id, sent_at FROM onboarding_sends "
                    "WHERE tenant_key = :tk AND email_key = :ek AND sent_at IS NOT NULL "
                    "ORDER BY sent_at LIMIT 1"
                ),
                {"tk": tenant_key, "ek": WELCOME},
            )
        ).mappings().first()
        return dict(row) if row else None

    async def write_org(self, tenant_key: str, req: OrgRequest) -> None:
        # A rerun before the welcome went out may correct the details; after
        # it went out (started_at set) the row is left alone.
        await self.db.execute(
            text(
                "INSERT INTO onboarding_orgs (tenant_key, org_type, signed_on, renews_on, "
                "  primary_contact_email, primary_contact_name) "
                "VALUES (:tk, :type, :signed, :renews, :email, :name) "
                "ON CONFLICT (tenant_key) DO UPDATE SET "
                "  org_type = EXCLUDED.org_type, signed_on = EXCLUDED.signed_on, "
                "  renews_on = EXCLUDED.renews_on, "
                "  primary_contact_email = EXCLUDED.primary_contact_email, "
                "  primary_contact_name = EXCLUDED.primary_contact_name "
                "WHERE onboarding_orgs.started_at IS NULL"
            ),
            {
                "tk": tenant_key,
                "type": req.org_type,
                "signed": req.signed_on,
                "renews": req.renews_on,
                "email": req.admin_email,
                "name": req.admin_name,
            },
        )
        params = {"tk": tenant_key, "org": tenant_key.removeprefix("org:"), "name": req.name}
        await self.db.execute(text("""
            INSERT INTO tenants (id, clerk_org_id, name) VALUES (gen_random_uuid(), :org, :name)
            ON CONFLICT (clerk_org_id) DO NOTHING
        """), params)
        await self.db.execute(text("""
            INSERT INTO org_profiles (tenant_key, name) VALUES (:tk, :name)
            ON CONFLICT DO NOTHING
        """), params)
        await self.db.execute(text("""
            INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label)
            VALUES (:tk, 'first-watch-list', 'Watch list') ON CONFLICT DO NOTHING
        """), params)
        await self.db.commit()

    async def allowed(self, tenant_key: str, recipient: str) -> bool:
        blocked = await self.db.scalar(text("""
            SELECT EXISTS (SELECT FROM onboarding_orgs WHERE tenant_key=:tk AND (paused OR stage='ended'))
                OR EXISTS (SELECT FROM onboarding_opt_outs WHERE email=:email)
        """), {"tk": tenant_key, "email": normalize_email(recipient)})
        return not blocked and not await is_suppressed(self.db, recipient)

    async def claim_send(self, tenant_key: str, email_key: str, recipient: str) -> str | None:
        # Resend remembers idempotency keys for 24h. An ambiguous older
        # attempt requires reconciliation, never an automatic second delivery.
        claimed = await self.db.scalar(text("""
            INSERT INTO onboarding_sends (tenant_key, email_key, recipient, attempted_at)
            SELECT :tk, :ek, :to, statement_timestamp() FROM onboarding_orgs
            WHERE tenant_key=:tk AND NOT paused AND
                (stage='onboarding' OR (stage='nurture' AND :ek='day14_checkin' AND checkin_due))
              AND (:ek <> 'welcome' OR NOT EXISTS (
                  SELECT FROM onboarding_sends WHERE tenant_key=:tk AND email_key='welcome'
                  AND recipient<>:to AND (attempted_at IS NOT NULL OR sent_at IS NOT NULL)
              ))
            ON CONFLICT (tenant_key, email_key, recipient) DO UPDATE
            SET attempted_at=coalesce(onboarding_sends.attempted_at, statement_timestamp())
            WHERE onboarding_sends.sent_at IS NULL AND (onboarding_sends.attempted_at IS NULL
                OR onboarding_sends.attempted_at > now() - interval '23 hours')
            RETURNING CASE WHEN attempted_at=statement_timestamp() THEN 'new' ELSE 'retry' END
        """), {"tk": tenant_key, "ek": email_key, "to": recipient})
        await self.db.commit()
        return claimed

    async def rejected(self, tenant_key: str, email_key: str, recipient: str) -> None:
        await self.db.execute(text("""
            UPDATE onboarding_sends SET attempted_at=NULL WHERE tenant_key=:tk
            AND email_key=:ek AND recipient=:to AND sent_at IS NULL
        """), {"tk": tenant_key, "ek": email_key, "to": recipient})
        await self.db.commit()

    async def mark_sent(
        self, tenant_key: str, email_key: str, recipient: str, resend_id: str
    ) -> None:
        await self.db.execute(
            text(
                "UPDATE onboarding_sends SET sent_at = now(), resend_id = :rid "
                "WHERE tenant_key = :tk AND email_key = :ek AND recipient = :to"
            ),
            {"tk": tenant_key, "ek": email_key, "to": recipient, "rid": resend_id},
        )
        if email_key == WELCOME:
            await self.db.execute(
                text(
                    "UPDATE onboarding_orgs SET started_at = now() "
                    "WHERE tenant_key = :tk AND started_at IS NULL"
                ),
                {"tk": tenant_key},
            )
        await self.db.commit()


# ── Resend ────────────────────────────────────────────────────────────────


class Mailer(Protocol):
    async def send(
        self, *, to: str, subject: str, html: str, text_body: str, idempotency_key: str
    ) -> str: ...


class RejectedEmailError(ProvisionError):
    """Provider definitively rejected this request before acceptance."""


class ResendMailer:
    """Sends as Tal, through the same Resend account and verified domain as
    the alert mail (workers/notifier.py), with replies going to Tal."""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.api_key = settings.resend_api_key
        self.from_header = f"{settings.onboarding_from_name} <{onboarding_from_email(settings)}>"
        self.reply_to = settings.onboarding_reply_to

    async def send(
        self, *, to: str, subject: str, html: str, text_body: str, idempotency_key: str
    ) -> str:
        async with httpx.AsyncClient(timeout=15.0) as client:
            r = await client.post(
                "https://api.resend.com/emails",
                headers={
                    "Authorization": f"Bearer {self.api_key}",
                    "Content-Type": "application/json",
                    "Idempotency-Key": idempotency_key,
                },
                json={
                    "from": self.from_header,
                    "to": [to],
                    "reply_to": [self.reply_to],
                    "subject": subject,
                    "html": html,
                    "text": text_body,
                    "headers": {
                        "List-Unsubscribe": f"<{onboarding_unsubscribe_url(to, secret=self.settings.email_link_secret)}>",
                        "List-Unsubscribe-Post": "List-Unsubscribe=One-Click",
                    },
                },
            )
        if r.status_code >= 300:
            name = ""
            with contextlib.suppress(Exception):
                name = r.json().get("name", "")
            error = RejectedEmailError if r.status_code in (400, 401, 403, 422, 429) else ProvisionError
            raise error(f"Resend returned {r.status_code} {name}".strip())
        return r.json()["id"]


def recipient_allowed(settings: Settings, address: str) -> bool:
    allowed = {normalize_email(a) for a in settings.org_mail_only_to.split(",") if a.strip()}
    return _alert_email_allowed(settings, address) and (not allowed or address in allowed)


async def deliver(store: Store, mailer: Mailer, settings: Settings, tenant_key: str, key: str,
                  address: str, rendered: emails.RenderedEmail, idem: str) -> str | None:
    if settings.org_mail_kill or settings.org_mail_mode != "live":
        return None
    if not recipient_allowed(settings, address) or not await store.allowed(tenant_key, address):
        return None
    unsubscribe = onboarding_unsubscribe_url(address, secret=settings.email_link_secret)
    prefs = preferences_url(address, secret=settings.email_link_secret)
    claim = await store.claim_send(tenant_key, key, address)
    if not claim:
        return None
    try:
        send_id = await mailer.send(
            to=address, subject=rendered.subject, idempotency_key=idem,
            text_body=f"{rendered.text}\nStop onboarding emails: {unsubscribe}\nEmail preferences: {prefs}",
            html=f'{rendered.html}<p><a href="{unsubscribe}">Stop onboarding emails</a> · '
                 f'<a href="{prefs}">Email preferences</a></p>',
        )
    except RejectedEmailError:
        # A rejection today cannot resolve an earlier ambiguous attempt.
        if claim == "new":
            await store.rejected(tenant_key, key, address)
        raise
    await store.mark_sent(tenant_key, key, address, send_id)
    return send_id


def onboarding_from_email(settings: Settings) -> str:
    return settings.onboarding_from_email or settings.resend_from_email


def live_run_problems(settings: Settings, *, have_database: bool) -> list[str]:
    """Everything a real run needs, checked before the first write so a
    missing setting never leaves a Clerk invitation with no welcome."""
    problems = []
    if not settings.clerk_secret_key:
        problems.append("CLERK_SECRET_KEY is not set")
    if not have_database:
        problems.append("DATABASE_URL is not set")
    if not settings.email_link_secret:
        problems.append("EMAIL_LINK_SECRET is not set")
    if settings.org_mail_kill or settings.org_mail_mode != "live":
        problems.append("live mail requires ORG_MAIL_MODE=live and ORG_MAIL_KILL off")
    if not settings.resend_api_key:
        problems.append("RESEND_API_KEY is not set")
    if not settings.onboarding_reply_to:
        problems.append("ONBOARDING_REPLY_TO is not set")
    if not settings.onboarding_booking_url:
        problems.append("ONBOARDING_BOOKING_URL is not set")
    if not settings.onboarding_welcome_enabled:
        problems.append("ONBOARDING_WELCOME_ENABLED is off (turn it on once Tal approves the copy)")
    return problems


# ── The command ───────────────────────────────────────────────────────────


async def provision(
    req: OrgRequest,
    *,
    settings: Settings,
    clerk: ClerkApi | None,
    store: Store | None,
    mailer: Mailer | None,
    dry_run: bool,
    say: Callable[[str], None] = print,
) -> Outcome:
    """Run the four steps, or with `dry_run` print what they would do.

    `clerk` and `store` may be None only on a dry run; the plan then says what
    it could not look up.
    """
    out = Outcome()

    def note(line: str) -> None:
        out.lines.append(line)
        say(line)

    email = req.admin_email.strip().lower()
    if not dry_run and (clerk is None or store is None or mailer is None):
        raise ProvisionError("a real run needs Clerk, the database and Resend")

    if not dry_run:
        problems = live_run_problems(settings, have_database=store is not None)
        if problems:
            raise ProvisionError("; ".join(problems))
        if not recipient_allowed(settings, email):
            raise ProvisionError("primary contact is outside the mail allowlist")

    # 1. Organization.
    if clerk is None:
        note("organization: not looked up (no CLERK_SECRET_KEY); would find by exact name or create")
    else:
        matches = await clerk.orgs_named(req.name)
        if len(matches) > 1:
            ids = ", ".join(o["id"] for o in matches)
            raise ProvisionError(f"more than one Clerk organization has this exact name: {ids}")
        if matches:
            out.org_id = matches[0]["id"]
            note(f"organization: {out.org_id} (existing, reused)")
        elif dry_run:
            note("organization: would create")
        else:
            out.org_id = (await clerk.create_org(req.name))["id"]
            out.org_created = True
            note(f"organization: {out.org_id} (created)")

    tenant_key = f"org:{out.org_id}" if out.org_id else None

    # Already welcomed: nothing left to do, and a second invitation would only
    # confuse the customer.
    if tenant_key and store is not None:
        sent = await store.welcome_sent(tenant_key)
        if sent:
            out.already_sent = True
            out.send_id = sent.get("resend_id")
            note(f"welcome: already sent ({out.send_id}); nothing to do")
            return out

    if not dry_run and store and not await store.allowed(tenant_key or "", email):
        raise ProvisionError("primary contact or organization is suppressed")

    # 2. Invitation.
    invite_url: str | None = None
    if clerk is None or out.org_id is None:
        note(f"invitation: would create (role {ADMIN_ROLE}, notify off)")
    else:
        pending = [
            i
            for i in await clerk.pending_invitations(out.org_id)
            if (i.get("email_address") or "").lower() == email and i.get("role", ADMIN_ROLE) == ADMIN_ROLE
        ]
        if pending:
            inv = pending[0]
            out.invitation_id = inv["id"]
            invite_url = inv.get("url")
            note(f"invitation: {out.invitation_id} (pending, reused)")
        elif dry_run:
            note(f"invitation: would create (role {ADMIN_ROLE}, notify off)")
        else:
            inv = await clerk.create_invitation(
                out.org_id, email, settings.onboarding_invite_redirect_url
            )
            out.invitation_id = inv["id"]
            out.invitation_created = True
            invite_url = inv.get("url")
            note(f"invitation: {out.invitation_id} (created)")
        if out.invitation_id and not invite_url:
            raise ProvisionError(
                f"Clerk returned no invitation link for {out.invitation_id} with notify off. "
                "Stopped before writing the onboarding row or sending anything. Fallback: "
                "resend the invitation with Clerk's own email, then send the welcome by hand."
            )

    # 3. onboarding_orgs row.
    if dry_run:
        note("workspace: would initialize the organization profile and its first watch list")
        note(f"onboarding_orgs: would write {tenant_key or 'org:<new id>'} "
             f"(type {req.org_type}, stage onboarding)")
    else:
        assert store is not None and tenant_key is not None
        await store.write_org(tenant_key, req)
        note(f"onboarding_orgs: {tenant_key} written")

    # 4. Welcome email.
    if dry_run:
        if settings.org_mail_kill or not recipient_allowed(settings, email) or (
            store and not await store.allowed(tenant_key or "", email)
        ):
            note("welcome: held by delivery gates")
            return out
        note(f"welcome: would send ({WELCOME}) with the invitation link as its button")
        return out
    assert store is not None and mailer is not None and tenant_key is not None
    assert invite_url is not None
    rendered = emails.welcome(
        org_type=req.org_type,
        contact_name=req.admin_name,
        invite_url=invite_url,
        booking_url=settings.onboarding_booking_url,
    )
    out.send_id = await deliver(store, mailer, settings, tenant_key, WELCOME, email,
                                rendered, f"onboarding/{tenant_key}/{WELCOME}")
    if not out.send_id:
        raise ProvisionError("welcome held; check the organization's gates and existing receipt")
    note(f"welcome: sent ({out.send_id})")
    return out
