"""Public, login-free signup, confirmation, unsubscribe and preferences pages.

The only routes in this service with no `CurrentUser`. Authorisation is the
signed token in the URL and nothing else, because the people who most need
these pages are the ones who will never have an app account: literal
`tenant_watch_settings.notify_emails` recipients, and story 3.5's email-only
subscribers. Requiring a login here would mean the recipients with no way to
leave still have no way to leave.

Three populations reach the preferences page and it renders differently for
each, because there are genuinely three states:

- an **email-only subscriber** (`email_subscribers`): full self-serve. They
  pick committees, topic terms, and a cadence per alert row, all with no
  account. This is the one population that owns its own preferences.
- an **account holder** (`users`): cadence and alert types, as before.
- a **literal tenant address**: unsubscribe only, plus a plain statement that
  the organization which added the address controls the rest. We do not render
  a control we cannot save.

Why GET renders and POST acts
-----------------------------
Corporate mail scanners and link prefetchers issue a GET against every URL in
an email. A GET that unsubscribes means a subscriber gets silently dropped by
their own security appliance, and the first anyone hears of it is a renewal
conversation. So a GET renders a one-button confirm page and changes nothing.

That costs nothing in reach: RFC 8058 one-click is itself a POST, so the
`List-Unsubscribe-Post` path a mail provider takes lands directly on the acting
route, and the human path is still one click from the email with no login.

Trust rule
----------
The pages show only what they can actually read. For an address with no user
row we say plainly that the organization that added the address controls its
cadence and alert types, rather than inventing a user, a tenant name or a
preference value to fill the page with.

No template engine, no static mount, no build step: the markup is inline here,
which is the whole reason this surface can live in the platform API at all.
"""

from __future__ import annotations

import json
import re
import uuid
from typing import Annotated, Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import HTMLResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..alert_policy import LockedError
from .. import rate_limits
from ..config import get_settings
from ..db import get_session
from ..email_links import (
    PURPOSE_CONFIRM,
    PURPOSE_ONBOARDING,
    PURPOSE_PREFERENCES,
    PURPOSE_UNSUBSCRIBE,
    confirm_url,
    normalize_email,
    verify_email_token,
)
from ..email_subscribers import (
    CADENCE_OFF,
    DEFAULT_EVENT_CADENCES,
    SUBSCRIBER_CADENCES,
    apply_pending_preferences,
    build_pending_preferences,
    clean_watch_terms,
    confirm_subscriber,
    create_subscriber,
    get_subscriber,
    get_watches,
    mark_confirmation_sent,
    set_committees,
    set_event_cadences,
    set_pending_preferences,
    set_topic_terms,
    validate_event_cadences,
)
from ..entitlements import check_feature
from ..models import User
from ..workers.notifier import _send_alert_email
from .alert_policy import known_org_tenants, sync_legacy_email_change

DbSession = Annotated[AsyncSession, Depends(get_session)]

router = APIRouter(tags=["email"])

# ── The six rows every recipient actually sees ────────────────────────────
# The engine's thirteen event types collapsed into six plain-English rows, per
# the alerts product plan. Six is scannable; thirteen is a form, and a person
# who signed up on a marketing page should never have to read `agenda_revised`
# to decide whether they want it.
#
# Used for BOTH populations that own a per-type cadence map: email-only
# subscribers and, since the per-type-cadence story converted
# `users.email_cadence` into `users.email_event_cadences`, account holders too.
# One collapse, one control, so the two cannot drift apart.
#
# Every subscribable event type appears in exactly one row (guarded by a test),
# so no type can be silently unreachable from the only surface that sets it.
ALERT_ROWS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    (
        "agendas",
        "An agenda is posted or changes",
        ("agenda_published", "agenda_revised", "agenda_changed"),
    ),
    ("hearings", "A hearing gets scheduled or moves", ("hearing_scheduled",)),
    (
        "documents",
        "Documents show up or change",
        ("document_added", "document_removed", "document_revised", "fiscal_impact_posted"),
    ),
    (
        "bill_moves",
        "A bill actually moves",
        ("status_changed", "important_action", "vote_recorded", "recommended_for_study"),
    ),
    (
        "amendments",
        "An amendment is filed",
        ("amendment_filed", "agenda_amendment"),
    ),
    (
        "topics",
        "Someone brings up a topic you care about",
        ("topic_match",),
    ),
    (
        "watchlist_additions",
        "A teammate adds a bill to a watch list",
        ("watchlist_bill_added",),
    ),
    ("new_bills", "Every new bill filed", ("new_bill_filed",)),
)

# Rows this page neither shows nor writes. They belong to signed-in accounts
# and are set on the alert-policy screen (api/alert_policy.py): an email-only
# subscriber has no organization watch lists, and "every new bill filed" is
# opt-in there, with the organization's locks applied. A save here keeps
# whatever the map already holds for them.
POLICY_ONLY_ROWS: frozenset[str] = frozenset({"watchlist_additions", "new_bills"})

# Loudness, not cadence. "Off / Right away / Once a day / Once a week" is a
# volume knob; "immediate / daily / weekly" is a scheduling decision, and only
# one of those is a thought a person actually has about their inbox.
SUBSCRIBER_CADENCE_CHOICES: tuple[tuple[str, str], ...] = (
    (CADENCE_OFF, "Off"),
    ("immediate", "Right away"),
    ("daily", "Once a day"),
    ("weekly", "Once a week"),
)


# ── Markup ────────────────────────────────────────────────────────────────
# Plain HTML, inline styles, no JavaScript. It has to render in whatever
# browser a recipient happens to open from their mail client, including the
# in-app browsers that block scripts.

_STYLE = (
    "font-family:-apple-system,BlinkMacSystemFont,'Segoe UI',sans-serif;"
    "max-width:560px;margin:0 auto;padding:32px 24px;color:#1a1a1a;"
    "line-height:1.5;"
)


def _page(title: str, body: str, *, status_code: int = 200) -> HTMLResponse:
    return HTMLResponse(
        content=(
            "<!doctype html>\n"
            f'<html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            f"<title>{_esc(title)}</title></head>"
            f'<body style="{_STYLE}">{body}</body></html>'
        ),
        status_code=status_code,
    )


def _esc(value: str) -> str:
    return (
        value.replace("&", "&amp;")
        .replace("<", "&lt;")
        .replace(">", "&gt;")
        .replace('"', "&quot;")
    )


def _invalid() -> HTMLResponse:
    """The single response for every token failure.

    Identical whether the token was malformed, truncated, tampered with, signed
    by another key, minted for another purpose, or simply not ours. A response
    that distinguished them would let someone probe the surface, and one that
    said "no such subscriber" would confirm which addresses are subscribed.
    """
    return _page(
        "Link not valid",
        "<h1 style='font-size:20px;margin:0 0 12px;'>This link is not valid</h1>"
        "<p style='color:#555;margin:0;'>It may have been altered in transit or "
        "truncated by a mail client. Open the link directly from the most recent "
        "email you received, or sign in at app.stategov.io to manage your email preferences.</p>",
        status_code=400,
    )


def _button(label: str) -> str:
    return (
        "<button type='submit' style=\"background:#B8912E;color:#fff;border:none;"
        "border-radius:4px;padding:10px 18px;font-size:15px;font-weight:600;"
        f'cursor:pointer;">{_esc(label)}</button>'
    )


# ── Suppression state ─────────────────────────────────────────────────────


async def _suppress(db: AsyncSession, email: str, source: str) -> None:
    """Record an unsubscribe and mirror it onto any matching user row.

    Idempotent: a second POST of the same link (a mail client prefetching, a
    provider retrying its one-click, a person clicking twice) keeps the
    original `suppressed_at` rather than writing a duplicate or resetting the
    date we would show in a support conversation.

    The mirror onto `users.email_enabled` is what keeps the two stores from
    disagreeing: the existing send gates and `GET /api/me/preferences` both
    read `email_enabled`, and a user who unsubscribed by email should see that
    reflected if they ever do sign in.
    """
    await db.execute(
        text(
            "INSERT INTO email_suppressions (email, source) "
            "VALUES (:email, :source) ON CONFLICT (email) DO NOTHING"
        ),
        {"email": email, "source": source},
    )
    await db.execute(
        text(
            "UPDATE users SET email_enabled = false WHERE lower(email) = :email"
        ),
        {"email": email},
    )
    await db.commit()


async def _resubscribe(db: AsyncSession, email: str) -> None:
    """Clear the suppression and mirror the opt-in back onto any user row."""
    await db.execute(
        text("DELETE FROM email_suppressions WHERE lower(email) = :email"),
        {"email": email},
    )
    await db.execute(
        text("UPDATE users SET email_enabled = true WHERE lower(email) = :email"),
        {"email": email},
    )
    await db.commit()


async def _is_suppressed(db: AsyncSession, email: str) -> bool:
    row = (
        await db.execute(
            text("SELECT 1 FROM email_suppressions WHERE lower(email) = :email"),
            {"email": email},
        )
    ).first()
    return row is not None


PLAN_NOTICE = (
    "Email alerts are part of Pro. Upgrade in StateGov to turn them back on. "
    "Nothing was changed."
)


async def account_email_entitled(db: AsyncSession, user_id: uuid.UUID) -> bool:
    """Whether any plan behind this account includes email alerts: the person's own,
    or an organization that has them (their tenant, an alert list naming them, or
    an organization alert policy that reaches them)."""
    row = (
        await db.execute(
            text("SELECT clerk_user_id FROM users WHERE id = :uid"), {"uid": user_id}
        )
    ).first()
    clerk_id = row.clerk_user_id if row else None
    if clerk_id and await check_feature(None, clerk_id, "alerts_email"):
        return True
    orgs = set(await known_org_tenants(db, user_id))
    orgs.update(
        (
            await db.execute(
                text(
                    "SELECT 'org:' || t.clerk_org_id FROM users u "
                    "JOIN tenants t ON t.id = u.tenant_id "
                    "WHERE u.id = :uid AND t.clerk_org_id IS NOT NULL "
                    "UNION "
                    "SELECT 'org:' || r.org_id FROM org_member_roles r "
                    "JOIN users u ON u.id = :uid "
                    "WHERE r.user_id = u.clerk_user_id AND r.role <> 'outside_reviewer' "
                    "AND NOT EXISTS ("
                    "  SELECT 1 FROM org_restricted_users ru "
                    "   WHERE ru.clerk_org_id = r.org_id "
                    "     AND (ru.clerk_user_id = r.user_id OR lower(ru.email) = lower(u.email))"
                    ") "
                    "UNION "
                    "SELECT s.tenant_key FROM tenant_watch_settings s "
                    "JOIN users u ON u.id = :uid "
                    "WHERE s.tenant_key LIKE 'org:%' AND s.superseded_at IS NULL "
                    "AND s.notify_clerk_user_ids @> jsonb_build_array(u.clerk_user_id)"
                ),
                {"uid": user_id},
            )
        ).scalars()
    )
    for tenant_key in sorted(orgs):
        if await check_feature(tenant_key[4:], clerk_id, "alerts_email"):
            return True
    return False


async def _load_user(db: AsyncSession, email: str) -> dict | None:
    """The user row behind an address, or None when the address has no account.

    None is the normal case for a literal tenant recipient, and will be the
    common case once story 3.5 lands. It is never an error.
    """
    row = (
        await db.execute(
            text(
                "SELECT id, email_enabled, email_event_cadences "
                "FROM users WHERE lower(email) = :email LIMIT 1"
            ),
            {"email": email},
        )
    ).first()
    if row is None:
        return None
    return {
        "id": row.id,
        "email_enabled": row.email_enabled,
        # Same key and same shape as `email_subscribers.event_cadences`, so the
        # one six-row control below renders both populations.
        "event_cadences": row.email_event_cadences or {},
    }


async def account_lacks_email_plan(db: AsyncSession, email: str) -> bool:
    """Whether this address belongs to an account no plan gives email alerts.

    An email-only subscription is not on a plan, but a Free account holder
    must not get email alerts by signing their own address up as a subscriber.
    An address with no account is never refused here. A plan that could not
    be read refuses too (account_email_entitled is only True on a yes).
    """
    row = await _load_user(db, normalize_email(email))
    return row is not None and not await account_email_entitled(db, row["id"])


# ── Email-only subscriber state ───────────────────────────────────────────


async def _committee_options(
    db: AsyncSession, selected: set, jurisdiction: str = "AR"
) -> list[dict]:
    """The committees a subscriber may pick, plus anything they already watch.

    `committees` rows are per SESSION, so the picker offers the newest
    session's roster. Already-selected committees from an older session are
    unioned in rather than dropped: a control that silently discards an
    existing choice the moment the session rolls over is worse than a slightly
    longer list, and a save that omitted it would quietly stop their alerts.
    """
    rows = (
        await db.execute(
            text(
                """
                SELECT c.id, c.name, c.chamber
                FROM committees c
                JOIN sessions s ON s.id = c.session_id
                WHERE s.jurisdiction = :j
                  AND s.id = (
                        SELECT id FROM sessions
                        WHERE jurisdiction = :j
                        ORDER BY year DESC, created_at DESC
                        LIMIT 1
                      )
                UNION
                SELECT c.id, c.name, c.chamber
                FROM committees c
                WHERE c.id = ANY(:selected)
                """
            ),
            {"j": jurisdiction, "selected": list(selected)},
        )
    ).all()
    return sorted(
        ({"id": r.id, "name": r.name, "chamber": r.chamber or ""} for r in rows),
        key=lambda c: (c["chamber"], c["name"]),
    )


def _row_cadence(cadences: dict, event_types: tuple[str, ...]) -> str:
    """The cadence a six-row control should show for its event types.

    A missing key reads as `off`, matching the notifier exactly. If the types
    in one row disagree (only reachable by writing the map through something
    other than this page), the FIRST type wins and saving the form brings the
    rest into line rather than leaving an invisible split.
    """
    return cadences.get(event_types[0], CADENCE_OFF)


def _chamber_label(chamber: str) -> str:
    return {"H": "House", "S": "Senate", "J": "Joint"}.get(chamber, chamber or "Other")


def _loudness_rows(cadences: dict) -> str:
    """The six-row "how loud should each one be?" control.

    Shared by both populations that own a per-type cadence map — email-only
    subscribers and, since the per-type-cadence story, account holders. One
    control because they now store one shape; two would be two places for the
    row collapse to drift.
    """
    rows = []
    for row_key, label, event_types in ALERT_ROWS:
        if row_key in POLICY_ONLY_ROWS:
            continue
        current = _row_cadence(cadences, event_types)
        choices = "".join(
            "<label style='display:inline-block;margin:0 14px 0 0;font-size:14px;'>"
            f'<input type="radio" name="row_{_esc(row_key)}" value="{_esc(value)}"'
            f"{' checked' if value == current else ''}> {_esc(choice_label)}</label>"
            for value, choice_label in SUBSCRIBER_CADENCE_CHOICES
        )
        rows.append(
            "<div style='margin:0 0 14px;'>"
            f"<div style='font-size:15px;margin:0 0 4px;'>{_esc(label)}</div>"
            f"<div>{choices}</div></div>"
        )
    return "".join(rows)


def _read_loudness_rows(form: Any, stored: dict) -> dict[str, str] | None:
    """The posted six-row control as a cadence map, or None if it is invalid.

    A radio group with nothing selected is absent from the POST entirely.
    That is read as "leave this row alone" — the stored value — never as
    `off`, because a mail client that mangles one field must not silently turn
    somebody's alerts off.
    """
    cadences: dict[str, str] = {}
    valid = {value for value, _ in SUBSCRIBER_CADENCE_CHOICES}
    for row_key, _label, event_types in ALERT_ROWS:
        if row_key in POLICY_ONLY_ROWS:
            # Not on this page: carried over exactly, a missing key staying missing.
            cadences.update({t: stored[t] for t in event_types if t in (stored or {})})
            continue
        chosen = form.get(f"row_{row_key}")
        if chosen is None:
            chosen = _row_cadence(stored, event_types)
        if chosen not in valid:
            return None
        for event_type in event_types:
            cadences[event_type] = chosen
    return cadences


def _subscriber_form(action: str, subscriber: dict, watches: dict, committees: list[dict]) -> str:
    """The full self-serve form: what to watch, and how loud each row is.

    No JavaScript. Plain radios and checkboxes, because this renders in
    whatever browser a mail client happens to open, including in-app browsers
    that block scripts.
    """
    cadences = subscriber["event_cadences"] or {}
    selected = {str(c) for c in watches["committee_ids"]}
    cadence_rows = _loudness_rows(cadences)

    by_chamber: dict[str, list[dict]] = {}
    for committee in committees:
        by_chamber.setdefault(committee["chamber"], []).append(committee)
    committee_blocks = []
    for chamber in sorted(by_chamber):
        boxes = "".join(
            "<label style='display:block;margin:0 0 6px;font-size:14px;'>"
            f'<input type="checkbox" name="committees" value="{_esc(str(c["id"]))}"'
            f"{' checked' if str(c['id']) in selected else ''}> {_esc(c['name'])}"
            "</label>"
            for c in by_chamber[chamber]
        )
        committee_blocks.append(
            "<div style='margin:0 0 16px;'>"
            "<div style='font-size:12px;text-transform:uppercase;letter-spacing:0.5px;"
            f"color:#666;margin:0 0 6px;'>{_esc(_chamber_label(chamber))}</div>"
            f"{boxes}</div>"
        )
    committee_html = (
        "".join(committee_blocks)
        if committee_blocks
        # Trust rule: an empty roster means we have not ingested one, so say
        # that instead of rendering an empty box that reads as "no committees".
        else "<p style='color:#777;font-size:14px;margin:0;'>No committee roster "
        "is loaded right now, so there is nothing to choose from yet.</p>"
    )

    heading = (
        "<h2 style='font-size:13px;text-transform:uppercase;letter-spacing:0.5px;"
        "color:#666;margin:28px 0 10px;'>"
    )
    return (
        f"<form method='post' action='{action}'>"
        "<input type='hidden' name='action' value='save'>"
        f"{heading}How loud should each one be?</h2>"
        + cadence_rows
        + f"{heading}Words and topics</h2>"
        "<p style='color:#777;font-size:13px;margin:0 0 8px;'>One per line. We "
        "tell you when a new filing mentions any of them.</p>"
        "<textarea name='topic_terms' rows='4' style=\"width:100%;box-sizing:"
        "border-box;font-family:inherit;font-size:14px;padding:8px;border:1px "
        'solid #ddd;border-radius:4px;">'
        + _esc("\n".join(watches["topic_terms"]))
        + "</textarea>"
        # The negative half of the same thought, so it sits next to the
        # positive one. It is also the only way to REMOVE an exclusion picked
        # at signup: a choice that can be made and never unmade is a trap.
        + f"{heading}Don't tell me about</h2>"
        "<p style='color:#777;font-size:13px;margin:0 0 8px;'>One per line. A "
        "new filing that mentions any of these is skipped, even when one of "
        "your words above matches it.</p>"
        "<textarea name='exclusions' rows='3' style=\"width:100%;box-sizing:"
        "border-box;font-family:inherit;font-size:14px;padding:8px;border:1px "
        'solid #ddd;border-radius:4px;">'
        + _esc("\n".join(watches.get("exclude_terms", [])))
        + "</textarea>"
        + f"{heading}Committees</h2>"
        + committee_html
        + "<div style='margin:24px 0 0;'>"
        + _button("Save")
        + "</div></form>"
    )


# ── Unsubscribe ───────────────────────────────────────────────────────────


@router.get("/email/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_confirm(
    token: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """Render a one-button confirm page. Changes NOTHING, by design.

    See the module docstring: mail scanners GET every link in an email, and a
    GET with a side effect hands them the power to unsubscribe our subscribers.
    """
    email = verify_email_token(token, PURPOSE_UNSUBSCRIBE)
    if email is None:
        return _invalid()
    return _page(
        "Unsubscribe",
        "<h1 style='font-size:20px;margin:0 0 12px;'>Stop these emails?</h1>"
        f"<p style='color:#555;margin:0 0 20px;'>We will stop sending alerts to "
        f"<strong>{_esc(email)}</strong>.</p>"
        f"<form method='post' action='/api/email/unsubscribe?token={_esc(token)}'>"
        f"{_button('Unsubscribe me')}</form>",
    )


@router.post("/email/unsubscribe", response_class=HTMLResponse)
async def unsubscribe(
    request: Request,
    db: DbSession,
    token: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """Suppress an address. The RFC 8058 one-click target.

    The token rides the query string because a one-click POST body is fixed by
    the RFC to `List-Unsubscribe=One-Click` and leaves nowhere to put it. The
    body is not read at all, so a provider that sends it and our own confirm
    form that does not both work.
    """
    email = verify_email_token(token, PURPOSE_UNSUBSCRIBE)
    if email is None:
        return _invalid()
    # 'one_click' when a mail provider POSTed it unattended, 'link' when a
    # human came through the confirm page. Support context only.
    source = "link" if request.headers.get("referer") else "one_click"
    await _suppress(db, email, source)
    return _page(
        "Unsubscribed",
        "<h1 style='font-size:20px;margin:0 0 12px;'>You are unsubscribed</h1>"
        f"<p style='color:#555;margin:0 0 20px;'>We have stopped sending alerts to "
        f"<strong>{_esc(email)}</strong>. It can take a few minutes for anything "
        "already in flight to clear.</p>"
        "<p style='margin:0;color:#555;'>Changed your mind? Open “Change what you get” "
        "in any earlier alert email.</p>",
    )


@router.get("/email/onboarding/unsubscribe", response_class=HTMLResponse)
async def confirm_onboarding_unsubscribe(token: str = "") -> HTMLResponse:
    if verify_email_token(token, PURPOSE_ONBOARDING) is None:
        return _invalid()
    return _page("Onboarding emails", "<h1>Stop onboarding emails?</h1>"
                 f"<form method='post'>{_button('Stop onboarding emails')}</form>")


@router.post("/email/onboarding/unsubscribe", response_class=HTMLResponse)
async def unsubscribe_onboarding(db: DbSession, token: str = "") -> HTMLResponse:
    email = verify_email_token(token, PURPOSE_ONBOARDING)
    if email is None:
        return _invalid()
    await db.execute(text("INSERT INTO onboarding_opt_outs VALUES (:email) ON CONFLICT DO NOTHING"),
                     {"email": email})
    await db.commit()
    return _page("Onboarding emails", "<p>Onboarding emails are off.</p>")


# ── Preferences ───────────────────────────────────────────────────────────


def _prefs_page(
    email: str,
    token: str,
    *,
    user: dict | None,
    suppressed: bool,
    subscriber: dict | None = None,
    watches: dict | None = None,
    committees: list[dict] | None = None,
    notice: str = "",
    onboarding_off: bool | None = None,
    status_code: int = 200,
) -> HTMLResponse:
    """The preferences page for one address.

    Four shapes, because there are genuinely four states and pretending
    otherwise would mean showing a control that does nothing:

    - suppressed: a single resubscribe button, whatever else exists
    - email-only subscriber: the full self-serve form — committees, topic
      terms, and a cadence per alert row. They own these preferences outright
    - account-backed and subscribed: cadence, alert types, unsubscribe
    - literal tenant address: unsubscribe only, plus a plain statement of who
      controls the rest. We do NOT render controls we cannot save.

    The subscriber branch is checked BEFORE the user branch. An address can be
    both (someone signed up for alerts and later made an app account), and the
    subscriber form is strictly the more capable of the two, so falling through
    to the account branch would take away controls that do work.
    """
    action = f"/api/email/preferences?token={_esc(token)}"
    notice_html = (
        f"<p style='background:#f5f4ee;border-left:3px solid #B8912E;"
        f"padding:10px 14px;border-radius:4px;margin:0 0 20px;font-size:14px;'>"
        f"{_esc(notice)}</p>"
        if notice
        else ""
    )
    head = (
        "<h1 style='font-size:20px;margin:0 0 4px;'>Your email alerts</h1>"
        f"<p style='color:#777;font-size:14px;margin:0 0 20px;'>{_esc(email)}</p>"
        f"{notice_html}"
    )

    if onboarding_off is not None:
        value = "onboarding_on" if onboarding_off else "onboarding_off"
        label = "Resume onboarding emails" if onboarding_off else "Stop onboarding emails"
        head += (f"<form method='post' action='{action}'><input type='hidden' name='action' "
                 f"value='{value}'>{_button(label)}</form>")

    if suppressed:
        return _page(
            "Your email alerts",
            head
            + "<p style='color:#555;margin:0 0 20px;'>You are unsubscribed. We are "
            "not sending anything to this address.</p>"
            + f"<form method='post' action='{action}'>"
            "<input type='hidden' name='action' value='resubscribe'>"
            + _button("Turn alerts back on")
            + "</form>",
            status_code=status_code,
        )

    if subscriber is not None:
        unconfirmed = (
            ""
            if subscriber["confirmed_at"] is not None
            # Stated plainly rather than hidden: the form still saves, so
            # someone who lost the confirmation email can set everything up and
            # then find it, but they should not sit waiting for mail that the
            # send-time gate is deliberately withholding.
            else "<p style='background:#f5f4ee;border-left:3px solid #B8912E;"
            "padding:10px 14px;border-radius:4px;margin:0 0 20px;font-size:14px;'>"
            "This address is not confirmed yet, so we are not sending anything "
            "to it. Open the confirmation link in the email we sent when you "
            "signed up. You can still set your preferences below.</p>"
        )
        return _page(
            "Your email alerts",
            head
            + unconfirmed
            + _subscriber_form(
                action, subscriber, watches or {}, committees or []
            )
            + "<hr style='border:none;border-top:1px solid #e5e5e5;margin:28px 0 16px;'>"
            + f"<form method='post' action='{action}'>"
            "<input type='hidden' name='action' value='unsubscribe'>"
            "<button type='submit' style=\"background:none;border:none;padding:0;"
            "color:#888;font-size:13px;text-decoration:underline;cursor:pointer;\">"
            "Unsubscribe from everything</button></form>",
            status_code=status_code,
        )

    if user is None:
        # Trust rule: this address reaches a real person through an
        # organization's notify list, and we can read nothing about their
        # cadence or types from here. Say that, invent nothing.
        return _page(
            "Your email alerts",
            head
            + "<p style='color:#555;margin:0 0 20px;'>These alerts are sent on "
            "behalf of an organization that added this address to its list. What "
            "you receive and how often is set by that organization, so we cannot "
            "change it from here. You can stop the emails entirely below.</p>"
            + f"<form method='post' action='{action}'>"
            "<input type='hidden' name='action' value='unsubscribe'>"
            + _button("Unsubscribe me")
            + "</form>",
            status_code=status_code,
        )

    # The same six-row loudness control the subscriber branch renders. Account
    # holders own a per-type cadence map now, so the old two-question form (one
    # cadence radio plus thirteen type checkboxes) would be showing a scalar
    # that no longer exists and would flatten the map on every save.
    return _page(
        "Your email alerts",
        head
        + f"<form method='post' action='{action}'>"
        "<input type='hidden' name='action' value='save'>"
        "<h2 style='font-size:13px;text-transform:uppercase;letter-spacing:0.5px;"
        "color:#666;margin:24px 0 10px;'>How loud should each one be?</h2>"
        + _loudness_rows(user["event_cadences"] or {})
        + "<div style='margin:24px 0 0;'>"
        + _button("Save")
        + "</div></form>"
        "<hr style='border:none;border-top:1px solid #e5e5e5;margin:28px 0 16px;'>"
        f"<form method='post' action='{action}'>"
        "<input type='hidden' name='action' value='unsubscribe'>"
        "<button type='submit' style=\"background:none;border:none;padding:0;"
        "color:#888;font-size:13px;text-decoration:underline;cursor:pointer;\">"
        "Unsubscribe from everything</button></form>",
        status_code=status_code,
    )


async def _subscriber_context(db: AsyncSession, email: str) -> dict:
    """Everything the subscriber branch of the page needs, or empty.

    One helper so the GET, every POST branch and the post-save re-read all
    build the page from the same reads. A page that showed a selection the
    engine is not acting on would be the exact failure the trust rule exists
    to prevent, and the cheapest way to guarantee it cannot happen is to have
    one place that loads it.
    """
    subscriber = await get_subscriber(db, email)
    if subscriber is None:
        return {"subscriber": None, "watches": None, "committees": None}
    watches = await get_watches(db, subscriber["tenant_key"])
    return {
        "subscriber": subscriber,
        "watches": watches,
        "committees": await _committee_options(db, set(watches["committee_ids"])),
    }


@router.get("/email/preferences", response_class=HTMLResponse)
async def preferences_page(
    db: DbSession,
    token: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """Render the preferences page. Read-only, like every GET here."""
    email = verify_email_token(token, PURPOSE_PREFERENCES)
    if email is None:
        return _invalid()
    return _prefs_page(
        email,
        token,
        user=await _load_user(db, email),
        suppressed=await _is_suppressed(db, email),
        onboarding_off=bool(await db.scalar(text("SELECT 1 FROM onboarding_opt_outs WHERE email=:e"), {"e": email})),
        **await _subscriber_context(db, email),
    )


async def _save_subscriber(
    db: AsyncSession,
    email: str,
    token: str,
    subscriber: dict,
    *,
    form: Any,
    topic_terms: str,
    exclusions: str,
    committee_ids: list[str],
) -> HTMLResponse:
    """Save an email-only subscriber's rows, terms, exclusions and committees.

    Validate everything BEFORE writing anything. A half-applied save on this
    page is worse than a rejected one: the person cannot see what landed, and
    the failure mode is silence rather than an error.
    """
    stored = subscriber["event_cadences"] or {}
    cadences = _read_loudness_rows(form, stored)
    if cadences is None:
        return await _subscriber_error(db, email, token, subscriber)
    # The address of a Free account may narrow its subscription, never widen it.
    widened = any(
        cadence != "off" and stored.get(key) != cadence for key, cadence in cadences.items()
    )
    if widened and await account_lacks_email_plan(db, email):
        return _prefs_page(
            email,
            token,
            user=None,
            suppressed=await _is_suppressed(db, email),
            **await _subscriber_context(db, email),
            notice=PLAN_NOTICE,
            status_code=403,
        )

    try:
        # The same caps the public signup route enforces. This surface is
        # token-authenticated rather than anonymous, so it is not the abuse
        # vector signup is, but one set of limits means the two surfaces cannot
        # disagree about what a storable watch list is.
        clean_terms = clean_watch_terms(topic_terms.splitlines())
        clean_exclusions = clean_watch_terms(exclusions.splitlines())
    except ValueError:
        return await _subscriber_error(db, email, token, subscriber)

    parsed_committees = []
    for raw in committee_ids:
        try:
            parsed_committees.append(uuid.UUID(raw))
        except ValueError:
            return await _subscriber_error(db, email, token, subscriber)
    if parsed_committees:
        # Every id must be a real committee. Without this the form would
        # happily store a watch that no emitter can ever match, and the person
        # would see it checked on the page while receiving nothing from it.
        known = (
            await db.execute(
                text("SELECT id FROM committees WHERE id = ANY(:ids)"),
                {"ids": parsed_committees},
            )
        ).scalars().all()
        if len(set(known)) != len(set(parsed_committees)):
            return await _subscriber_error(db, email, token, subscriber)

    await set_event_cadences(db, subscriber["id"], cadences)
    await set_committees(db, subscriber["tenant_key"], parsed_committees)
    await set_topic_terms(
        db, subscriber["tenant_key"], clean_terms, clean_exclusions
    )
    await db.commit()

    # Re-read rather than echo the request back: the page a person sees after
    # saving should be what is actually stored.
    return _prefs_page(
        email,
        token,
        user=None,
        suppressed=await _is_suppressed(db, email),
        **await _subscriber_context(db, email),
        notice="Saved.",
    )


async def _subscriber_error(
    db: AsyncSession, email: str, token: str, subscriber: dict
) -> HTMLResponse:
    """Reject a save whole. Nothing was written, and the page says so."""
    return _prefs_page(
        email,
        token,
        user=None,
        suppressed=await _is_suppressed(db, email),
        **await _subscriber_context(db, email),
        notice="We could not save that. Nothing was changed.",
        status_code=400,
    )


# Field-count ceiling for the two forms parsed here (Starlette's default, made
# explicit). The preferences form is six radio rows, an action, two textareas
# and one checkbox per committee; neither form takes a file.
_FORM_MAX_FIELDS = 1000


@router.post("/email/preferences", response_class=HTMLResponse)
async def save_preferences(
    request: Request,
    db: DbSession,
    token: Annotated[str, Query()] = "",
) -> HTMLResponse:
    """Save a cadence change, unsubscribe, or resubscribe.

    Both populations that own preferences — email-only subscribers and account
    holders — post the same six-row loudness control, because both now store
    the same per-type cadence map. Validation is `validate_event_cadences`, the
    same function the API path uses: every key must be a subscribable event
    type and every value one of the four cadences. An unknown value writes
    nothing and re-renders with the reason, rather than silently dropping the
    field or half-applying the save.
    """
    # Token first, form second. The fields are read from the raw form rather
    # than declared as Form() parameters, because FastAPI parses declared form
    # fields before the handler runs, so a bad token would still make the
    # parser do its work.
    email = verify_email_token(token, PURPOSE_PREFERENCES)
    if email is None:
        return _invalid()

    form = await request.form(max_files=0, max_fields=_FORM_MAX_FIELDS)
    action = form.get("action") or "save"
    topic_terms = form.get("topic_terms")
    exclusions = form.get("exclusions")
    committees = [c for c in form.getlist("committees") if isinstance(c, str)]

    if action in ("onboarding_off", "onboarding_on"):
        sql = ("INSERT INTO onboarding_opt_outs VALUES (:e) ON CONFLICT DO NOTHING"
               if action == "onboarding_off" else "DELETE FROM onboarding_opt_outs WHERE email=:e")
        await db.execute(text(sql), {"e": email})
        await db.commit()
        return await preferences_page(db, token)

    if action == "unsubscribe":
        await _suppress(db, email, "preferences")
        return _prefs_page(
            email,
            token,
            user=await _load_user(db, email),
            suppressed=True,
            notice="You are unsubscribed. Nothing more will be sent to this address.",
        )

    if action == "resubscribe":
        # Turning mail back on for an account needs a plan with email alerts.
        # An address with no account (a subscriber, or one an organization
        # added) is not on a plan, so it is not refused here.
        account_row = await _load_user(db, email)
        if account_row is not None and not await account_email_entitled(db, account_row["id"]):
            return _prefs_page(
                email,
                token,
                user=account_row,
                suppressed=await _is_suppressed(db, email),
                notice=PLAN_NOTICE,
                status_code=403,
            )
        await _resubscribe(db, email)
        return _prefs_page(
            email,
            token,
            user=await _load_user(db, email),
            suppressed=False,
            **await _subscriber_context(db, email),
            notice="Alerts are back on for this address.",
        )

    # Email-only subscribers first, and before the user branch, for the same
    # reason the render does it in that order: an address can be both, and this
    # form is the more capable of the two.
    subscriber = await get_subscriber(db, email)
    if subscriber is not None:
        return await _save_subscriber(
            db,
            email,
            token,
            subscriber,
            # Read from the raw form rather than the typed parameter: an
            # unchecked radio group is absent from the POST entirely, and
            # FastAPI cannot declare six dynamically-named fields.
            form=form,
            topic_terms=topic_terms or "",
            exclusions=exclusions or "",
            committee_ids=committees or [],
        )

    user = await _load_user(db, email)
    if user is None:
        # No row to write to, and we will not create one: an address on an
        # organization's notify list is not an account, and inventing a user
        # here would be fabricating the very thing the page just said it could
        # not read. Story 3.5 is where an address becomes a subscriber in its
        # own right.
        return _prefs_page(
            email,
            token,
            user=None,
            suppressed=await _is_suppressed(db, email),
            notice=(
                "We could not change that. Delivery for this address is set by the "
                "organization that added it."
            ),
            status_code=400,
        )

    # The same six-row control the subscriber branch posts, read the same way.
    cadences = _read_loudness_rows(form, user["event_cadences"])
    if cadences is None:
        return _prefs_page(
            email,
            token,
            user=user,
            suppressed=False,
            notice="We could not save that. Nothing was changed.",
            status_code=400,
        )
    try:
        # Validated exactly as a subscriber's map is: an unknown key would let
        # this page turn on the clerk firehose, and an unknown cadence reads as
        # zero hours in the notifier's SQL, i.e. always due.
        cleaned = validate_event_cadences(cadences)
    except ValueError:
        return _prefs_page(
            email,
            token,
            user=user,
            suppressed=False,
            notice="We could not save that. Nothing was changed.",
            status_code=400,
        )
    # Turning a type on, or onto a new cadence, needs a plan with email alerts.
    # Turning types off never does.
    widened = any(
        cadence != "off" and user["event_cadences"].get(key) != cadence
        for key, cadence in cleaned.items()
    )
    if widened and not await account_email_entitled(db, user["id"]):
        return _prefs_page(
            email,
            token,
            user=user,
            suppressed=await _is_suppressed(db, email),
            notice=PLAN_NOTICE,
            status_code=403,
        )
    # Mirror the change into the unified alert policy (the personal workspace
    # plus any organization workspace whose policy reaches this account). A
    # change to a row an organization has locked is refused whole.
    account = await db.get(User, user["id"])
    try:
        await sync_legacy_email_change(
            db,
            account,
            user["event_cadences"],
            cleaned,
            [None, *await known_org_tenants(db, account.id)],
        )
    except LockedError:
        await db.rollback()
        return _prefs_page(
            email,
            token,
            user=await _load_user(db, email),
            suppressed=await _is_suppressed(db, email),
            notice=(
                "We could not save that. Your organization has locked one of these "
                "alerts. Nothing was changed."
            ),
            status_code=403,
        )
    await db.execute(
        text(
            "UPDATE users SET email_event_cadences = CAST(:cadences AS jsonb) "
            "WHERE id = :uid"
        ),
        {"cadences": json.dumps(cleaned), "uid": user["id"]},
    )
    await db.commit()

    # Re-read rather than echo the request back: the page a person sees after
    # saving should be what is actually stored.
    return _prefs_page(
        email,
        token,
        user=await _load_user(db, email),
        suppressed=await _is_suppressed(db, email),
        notice="Saved.",
    )


# ── Signup and confirmation (email-only subscribers) ──────────────────────
# The only WRITE surface here with no token at all, because a person signing up
# has nothing to sign a token with yet. What it can do is therefore deliberately
# tiny: create a subscriber, stash what they picked, and send exactly one
# confirmation email. It cannot read anything back, cannot change an existing
# subscriber, and cannot reveal whether an address is already subscribed.
#
# The picker on stategov.io collects committees, topic words, exclusions and a
# loudness setting per row, so this route accepts all four. None of it takes
# effect here. It is stashed on the new subscriber row and applied by the
# confirmation POST, because the click on that link is the only proof the
# person sending the form owns the mailbox. Without that split, a stranger
# could type a paying subscriber's address into a public form and silently
# repoint or mute their alerts.

# Deliberately permissive. This is a deliverability nicety, not a security
# control: the confirmation email is the real check, and a stricter pattern
# would reject valid addresses (plus-tags, long TLDs, unicode domains) that
# Resend handles fine.
_EMAIL_RE = re.compile(r"^[^@\s]+@[^@\s.]+(\.[^@\s.]+)+$")

# How long before a repeat signup may trigger another confirmation email to the
# same address. Without it this route is a mail-bomb: anyone could POST a
# stranger's address in a loop and we would send every one.
_CONFIRMATION_RESEND_MINUTES = 15


def _confirmation_email(email: str) -> tuple[str, str, str]:
    """(subject, html, text) for the one confirmation email.

    Says who we are and what they asked for, and does nothing else. A
    confirmation that also pitches is a confirmation people do not read.
    """
    link = confirm_url(email)
    subject = "Confirm your StateGov alerts"
    text_body = "\n".join(
        [
            "Someone asked us to send Arkansas legislative alerts to this address.",
            "",
            "If that was you, confirm here:",
            link,
            "",
            "If it was not, ignore this email. We will not send anything else "
            "unless you confirm.",
        ]
    )
    html = (
        f'<div style="{_STYLE}">'
        "<h1 style='font-size:20px;margin:0 0 12px;'>Confirm your alerts</h1>"
        "<p style='color:#555;margin:0 0 20px;'>Someone asked us to send "
        "Arkansas legislative alerts to this address.</p>"
        f"<p style='margin:0 0 20px;'><a href='{_esc(link)}' "
        "style=\"background:#B8912E;color:#fff;text-decoration:none;"
        "border-radius:4px;padding:10px 18px;font-size:15px;font-weight:600;"
        "display:inline-block;\">Confirm this address</a></p>"
        "<p style='color:#777;font-size:13px;margin:0;'>If it was not you, "
        "ignore this email. We will not send anything else unless you "
        "confirm.</p></div>"
    )
    return subject, html, text_body


def _as_term_list(value: Any) -> list[Any]:
    """A JSON field that may be a list of terms or one newline-joined string.

    The form encoding has only the second shape and the contract's JSON example
    uses the first, so both are read. Anything else is no terms at all rather
    than an error: a malformed field must not decide whether the address gets
    its confirmation email.
    """
    if isinstance(value, list):
        return value
    if isinstance(value, str):
        return value.splitlines()
    return []


async def _read_signup_payload(request: Request) -> dict[str, Any]:
    """The signup request in one shape, whichever encoding it arrived in.

    Form-encoded is canonical, because the signup form on stategov.io carries a
    real `action` and `method` and a browser with JavaScript off posts it
    natively. JSON is accepted with the same field names because the picker's
    fetch path is easier to read that way and the contract documents it.

    Reads only the six known row keys. The wire format is row-keyed rather than
    event-type-keyed on purpose: the six-row collapse is a product decision
    that will change, and a client that posted thirteen type names would bake
    today's grouping into every stored subscription. It also means this route
    has no field in which an unknown event type could arrive at all.
    """
    content_type = request.headers.get("content-type", "")
    if content_type.startswith("application/json"):
        try:
            body = await request.json()
        except Exception:
            body = {}
        if not isinstance(body, dict):
            body = {}
        raw_rows = body.get("rows")
        rows = raw_rows if isinstance(raw_rows, dict) else {}
        committees = body.get("committees")
        return {
            "email": body.get("email") or "",
            "rows": {
                key: rows[key]
                for key, _label, _types in ALERT_ROWS
                if isinstance(rows.get(key), str)
            },
            "committees": committees if isinstance(committees, list) else [],
            "topic_terms": _as_term_list(body.get("topic_terms")),
            "exclusions": _as_term_list(body.get("exclusions")),
            "source": body.get("source") if isinstance(body.get("source"), str) else "",
        }

    form = await request.form(max_files=0, max_fields=_FORM_MAX_FIELDS)
    return {
        "email": form.get("email") or "",
        "rows": {
            key: form[f"row_{key}"]
            for key, _label, _types in ALERT_ROWS
            if isinstance(form.get(f"row_{key}"), str)
        },
        "committees": form.getlist("committees"),
        "topic_terms": _as_term_list(form.get("topic_terms")),
        "exclusions": _as_term_list(form.get("exclusions")),
        "source": form.get("source") or "",
    }


def _signup_cadences(rows: dict[str, str]) -> dict[str, str] | None:
    """The posted loudness rows as a cadence map, or None if none were sent.

    None and an all-`off` map are genuinely different answers. None means the
    caller never showed a loudness screen, so the signup defaults stand. An
    all-`off` map means somebody looked at six rows and turned every one down,
    which we honour.

    A row that is absent while others are present takes the signup DEFAULT for
    its event types, not `off`. The stored map replaces wholesale, so reading a
    missing row as off would let one mangled field silently mute five others.

    Raises ValueError on a cadence value outside the enum. An unrecognised
    cadence is read by the notifier's SQL CASE branches as zero hours, which
    means "always due", so it must never reach storage.
    """
    if not rows:
        return None
    cadences: dict[str, str] = {}
    for row_key, _label, event_types in ALERT_ROWS:
        chosen = rows.get(row_key)
        for event_type in event_types:
            if chosen is None:
                cadences[event_type] = DEFAULT_EVENT_CADENCES[event_type]
                continue
            if chosen not in SUBSCRIBER_CADENCES:
                raise ValueError(f"unknown cadence: {chosen!r}")
            cadences[event_type] = chosen
    return cadences


@router.post("/email/subscribers")
async def signup(request: Request, db: DbSession) -> dict:
    """Sign an address up for alerts. No account, no password, no token.

    Always returns the same body, whatever happened. Any other behaviour turns
    this into an oracle for whether an address is subscribed, which is exactly
    the enumeration the signed-token design elsewhere in this file goes out of
    its way to prevent. That includes the selections: a payload we could not
    store answers identically to one we could, because the alternative is a
    response that varies with what is already on file.

    Idempotent: a repeat signup returns the existing subscriber untouched. It
    does NOT reset preferences, does NOT un-confirm, and does NOT apply the
    selections in the request, because a form resubmit must never be able to
    undo somebody's choices and anyone can type anyone's address in here.

    A suppressed address is not resurrected here either. Someone who
    unsubscribed says so on the preferences page, not by having a third party
    type their address into a signup box.
    """
    rate_limits.hit(("email_signup", rate_limits.client_ip(request)), 60.0, 20)
    pending = {"status": "pending_confirmation"}
    payload = await _read_signup_payload(request)
    normalized = normalize_email(payload["email"])
    if not normalized or not _EMAIL_RE.match(normalized):
        return pending
    if await _is_suppressed(db, normalized):
        return pending
    # An account's address follows the account's plan. Free keeps alerts in the
    # app, so a public signup for it creates nothing and sends nothing.
    if await account_lacks_email_plan(db, normalized):
        return pending

    # Read BEFORE creating, so "was this address already here?" is answered by
    # the state that existed when the request arrived rather than by the row we
    # are about to insert.
    existed = await get_subscriber(db, normalized) is not None
    subscriber = await create_subscriber(db, normalized)
    if not existed:
        try:
            selections = build_pending_preferences(
                cadences=_signup_cadences(payload["rows"]),
                committee_ids=payload["committees"],
                topic_terms=payload["topic_terms"],
                exclusions=payload["exclusions"],
                source=payload["source"],
            )
        except ValueError:
            # Over a cap, malformed, or a cadence outside the enum. The address
            # still gets its confirmation email and the defaults, and the
            # confirmation page shows exactly what landed, so nothing is
            # claimed that did not happen. Storing a truncated version of
            # somebody's choices would be the claim.
            selections = None
        if selections is not None:
            await set_pending_preferences(db, subscriber["id"], selections)

    if subscriber["confirmed_at"] is not None:
        # Already confirmed. Nothing to send, nothing to say.
        await db.commit()
        return pending

    sent_at = subscriber["confirmation_sent_at"]
    if sent_at is not None:
        elapsed = (
            await db.execute(
                text(
                    "SELECT now() - :sent > make_interval(mins => :mins) AS ready"
                ),
                {"sent": sent_at, "mins": _CONFIRMATION_RESEND_MINUTES},
            )
        ).scalar()
        if not elapsed:
            await db.commit()
            return pending

    settings = get_settings()
    # Same compliance gate the notifier applies: with no signing key we cannot
    # mint a confirmation link that verifies, so we do not send. The subscriber
    # row is still created and committed, so a later signup delivers.
    if settings.resend_api_key and settings.email_link_secret:
        subject, html, text_body = _confirmation_email(normalized)
        if await _send_alert_email(settings, normalized, subject, html, text_body):
            await mark_confirmation_sent(db, subscriber["id"])
    await db.commit()
    return pending


@router.get("/email/confirm", response_class=HTMLResponse)
async def confirm_page(token: Annotated[str, Query()] = "") -> HTMLResponse:
    """Render a one-button confirm page. Changes NOTHING, by design.

    Same reason the unsubscribe GET changes nothing: corporate mail scanners
    and link prefetchers issue a GET against every URL in an email. A GET that
    confirmed would mean the recipient's own security appliance opts them in,
    which defeats the entire point of confirming.
    """
    email = verify_email_token(token, PURPOSE_CONFIRM)
    if email is None:
        return _invalid()
    return _page(
        "Confirm your alerts",
        "<h1 style='font-size:20px;margin:0 0 12px;'>Start your alerts?</h1>"
        f"<p style='color:#555;margin:0 0 20px;'>We will send Arkansas "
        f"legislative alerts to <strong>{_esc(email)}</strong>.</p>"
        f"<form method='post' action='/api/email/confirm?token={_esc(token)}'>"
        f"{_button('Yes, start my alerts')}</form>",
    )


@router.post("/email/confirm", response_class=HTMLResponse)
async def confirm(
    db: DbSession, token: Annotated[str, Query()] = ""
) -> HTMLResponse:
    """Confirm an address, then hand them straight to their preferences.

    This is also where anything picked at signup takes effect. The click is the
    only proof the person owns the mailbox, so it is the only moment a payload
    typed into a public form may be applied. Applying it here rather than at
    signup also means the watch rows are created now, and since
    `tenant_watch_subscriptions.created_at` is every emitter's no-backfill
    anchor, someone who confirms a week later starts from the day they said
    yes instead of inheriting a week of backlog.

    Confirming also clears any suppression on the address. Clicking a
    confirmation link is an explicit, freshly-proven request for mail from the
    address itself, which is a stronger signal than an old unsubscribe. Without
    this, someone who unsubscribed and later signed up again would confirm and
    then silently receive nothing.
    """
    email = verify_email_token(token, PURPOSE_CONFIRM)
    if email is None:
        return _invalid()
    if await account_lacks_email_plan(db, email):
        return _page(
            "Email alerts need a plan",
            "<h1 style='font-size:20px;margin:0 0 12px;'>Email alerts are part of Pro</h1>"
            f"<p style='color:#555;margin:0;'><strong>{_esc(email)}</strong> belongs to a "
            "StateGov account on Free. Upgrade in StateGov to get alerts by email. "
            "Nothing was changed.</p>",
            status_code=403,
        )
    if not await confirm_subscriber(db, email):
        # No subscriber row. Do not create one from a token alone: the token
        # only proves the address, not that anybody asked for alerts.
        return _invalid()
    await _resubscribe(db, email)
    subscriber = await get_subscriber(db, email)
    if subscriber is not None:
        await apply_pending_preferences(db, subscriber)
    await db.commit()
    prefs_token = None
    try:
        from ..email_links import PURPOSE_PREFERENCES as _P
        from ..email_links import sign_email_token

        prefs_token = sign_email_token(email, _P)
    except ValueError:
        # No signing key configured. The confirmation still stands; we simply
        # cannot offer a preferences link, so we say what happened instead of
        # rendering a dead one.
        pass
    if prefs_token is None:
        return _page(
            "Alerts confirmed",
            "<h1 style='font-size:20px;margin:0 0 12px;'>You are all set</h1>"
            f"<p style='color:#555;margin:0;'>Alerts will go to "
            f"<strong>{_esc(email)}</strong>.</p>",
        )
    return _prefs_page(
        email,
        prefs_token,
        user=None,
        suppressed=False,
        **await _subscriber_context(db, email),
        notice="Confirmed. Here is what you will get. Change anything you like.",
    )
