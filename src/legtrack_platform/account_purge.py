"""Deleting an account deletes that account's follows (D22, 2026-10-26).

Two routes in, one purge:

- Clerk's `user.deleted` webhook (api/clerk_webhooks.py), the fast path.
- A daily sweep from the ingester that asks Clerk about every account the
  core holds and purges the ones Clerk no longer has. It catches a webhook
  that never arrived, or an endpoint nobody configured yet.

A purge removes the person's own follows, settings, alert history and
personal workspace (`user:<id>`), their own alert levels on any organization's
lists, takes
them off every firm and legacy notify list, and deletes their `users` row,
which cascades their tracked bills, tracked committees, alert subscriptions
and alert history. A firm's follows and workspace (`org:<id>`: positions,
notes, reports, branding, feedback requests and answers, experts, alert
routing) belong to the firm and stay when one member leaves, including that
member's personal notes; `organization.deleted` purges all of it.

The person's alert channels (PERSON_TABLES: push devices, the SMS number
with its consent record, and their Hot Bills pins in every workspace) are deleted by name before the `users` row, not left
to the cascade, so the purge says what it removes.
"""

from __future__ import annotations

import logging
import time

import httpx
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from . import mcp_revocations, usage_analytics
from .config import get_settings

logger = logging.getLogger(__name__)

SWEEP_INTERVAL_S = 24 * 3600
# A sweep that finds more deleted accounts than this refuses to purge any.
# Mass 404s mean the key points at a different Clerk instance (dev vs prod),
# not that half the users left on the same day.
SWEEP_MAX_PURGES = 5
SWEEP_MAX_FRACTION = 0.2

_last_sweep: float | None = None


# A person's own alert channels and Hot Bills pins, keyed by users.id: deleted with the account,
# exported with their personal workspace (org_export.PERSONAL_EXPORTED).
PERSON_TABLES = ("notification_devices", "user_sms_channels", "user_hot_bills")
# Live committee coverage, keyed by workspace and Clerk user id (api/hearing_coverage.py).
HEARING_COVERAGE_TABLES = (
    "hearing_coverage",
    "hearing_coverage_prefs",
    "hearing_live_pings",
    "hearing_recap_deliveries",
)


# Everything an organization (or a personal workspace) saves in StateGov,
# keyed by tenant_key (migration 20261113_org_workspace, api/org_workspace.py).
WORKSPACE_TABLES = (
    "org_bill_records",
    "org_bill_notes",
    "org_saved_reports",
    "org_branding",
    "org_feedback_requests",
    "org_experts",
    "org_feedback_positions",
    "org_alert_routing",
    "org_alert_levels",
    "org_profiles",
    "org_moves",
    # Each reader's evening digest setting (org_mail).
    "org_digest_prefs",
    # Reviewer reminders (workers/review_reminders.py): the workspace's
    # opt-out and the log of reminders claimed for it.
    "org_review_reminder_prefs",
    "review_reminder_sends",
)


# Every table that holds rows an owner saved, and how a row names its owner, in
# delete order. `:tk` is the owner key (`org:<id>` or `user:<id>`); `:org` is
# the bare Clerk organization id, NULL for a personal workspace. Rows in other
# tables that hang off these go with them by ON DELETE CASCADE:
# org_report_revisions (org_reports), review_recipients and review_comments
# (review_requests), alert_email_receipts and alert_email_cancellations
# (alert_events), org_modules (tenants). Alert digests are cleared separately
# (_purge_batches).
#
# tests/test_org_deletion.py checks this list against the live schema, so a new
# table keyed by an organization fails the suite until it is added here (or
# named in OWNER_TABLES_EXEMPT with the reason).
_OWNER_ALERTS = (
    "(tenant_key = :tk OR (event_type = 'watchlist_bill_added' "
    "AND payload ->> 'workspace' = :tk))"
)

OWNER_TABLES: tuple[tuple[str, str], ...] = (
    # The unified alert ledger goes before alert_events (it would otherwise go
    # by cascade, uncounted), then the workspace alert policy and the members'
    # policy rows for that workspace.
    ("notification_deliveries", "tenant_key = :tk"),
    # A "teammate added a bill to a watch list" alert is keyed to the member
    # it was written for and names the organization in its payload
    # (workers/watchlist_additions.py); it is the organization's all the same.
    ("alert_events", _OWNER_ALERTS),
    ("org_alert_policies", "tenant_key = :tk"),
    ("user_alert_policies", "tenant_key = :tk"),
    # Each member's Hot Bills pins in the workspace (api/hot_bills.py).
    ("user_hot_bills", "tenant_key = :tk"),
    ("tenant_watch_subscriptions", "tenant_key = :tk"),
    ("org_public_trackers", "tenant_key = :tk"),
    ("tenant_watch_groups", "tenant_key = :tk"),
    ("tenant_watch_deletions", "tenant_key = :tk"),
    ("tenant_watch_group_alerts", "tenant_key = :tk"),
    ("tenant_watch_settings", "tenant_key = :tk"),
    # Constant Contact drafts name a shared report, so they go first; then the
    # shared client reports, the Word template, the Constant Contact connection and
    # the email layout.
    ("org_constant_contact_drafts", "tenant_key = :tk"),
    ("org_reports", "tenant_key = :tk"),
    ("org_report_templates", "tenant_key = :tk"),
    ("org_constant_contact", "tenant_key = :tk"),
    ("org_email_layouts", "tenant_key = :tk"),
    ("org_ai_settings", "tenant_key = :tk"),
    # The onboarding record and the log of onboarding emails sent to it.
    ("onboarding_orgs", "tenant_key = :tk"),
    ("clip_views", "tenant_key = :tk"),
    ("onboarding_sends", "tenant_key = :tk"),
    *((t, "tenant_key = :tk") for t in WORKSPACE_TABLES),
    # Feedback requests sent from the workspace, their reviewers and answers.
    ("review_requests", "sender_tenant_key = :tk"),
    # Every message StateGov sent, or meant to send, for the owner.
    ("org_mail_sends", "owner_key = :tk OR org_id = :org"),
    # Public report links (report.html?t=) and the bills members shared with teammates.
    ("report_public_snapshots", "tenant_key = :tk"),
    ("org_shares", "tenant_key = :tk"),
    ("org_review_routing_rules", "tenant_key = :tk"),
    # The review desk, keyed by the bare organization id.
    ("org_review_annotations", "org_id = :org"),
    ("org_review_entries", "org_id = :org"),
    ("org_review_bills", "org_id = :org"),
    # Watch-list "new bill" notices waiting their five minutes, and each
    # member's per-bill alert mutes.
    ("org_list_add_notices", "tenant_key = :tk"),
    ("org_bill_alert_mutes", "tenant_key = :tk"),
    # Live committee coverage: each member's covered hearings and settings, the
    # live pings they were sent and the recaps delivered to them.
    ("hearing_coverage", "tenant_key = :tk"),
    ("hearing_coverage_prefs", "tenant_key = :tk"),
    ("hearing_live_pings", "tenant_key = :tk"),
    ("hearing_recap_deliveries", "tenant_key = :tk"),
    ("org_review_desks", "org_id = :org"),
    # Members' app roles and watch-list scoping, keyed by the bare organization
    # id, and the radar hits the workspace tracked or ignored.
    ("pending_watch_list_grants", "org_id = :org"),
    ("watch_list_viewer_grants", "org_id = :org"),
    ("org_member_list_scope", "org_id = :org"),
    ("org_member_roles", "org_id = :org"),
    ("watch_list_keyword_ignores", "tenant_key = :tk"),
    # The legacy tenant row (its org_modules cascade; users.tenant_id is set NULL).
    ("tenants", "clerk_org_id = :org"),
)

# Tables with an owner-looking column that a purge deliberately leaves alone.
OWNER_TABLES_EXEMPT: dict[str, str] = {
    "email_subscribers": "keyed `sub:<id>`, a public email signup, never an organization",
    "users": "a person's account; it goes with the person (purge_clerk_user)",
    "org_audit_events": "the audit log, purged on its own retention schedule (org_audit.py)",
    "org_restricted_users": "StateGov's firewall entries (auth.drop_restricted_org), not the organization's data; never exported",
    "self_serve_onboarding_enrollments": "a person's onboarding email sequence, deleted by purge_clerk_org and purge_clerk_user (_purge_self_serve_onboarding)",
    "org_state_watermarks": "internal data-loss watchdog watermarks, purged explicitly in _purge_owner; never exported",
    "tenant_row_archive": "internal 90-day deleted-row recovery archive, purged explicitly in _purge_owner; never exported",
    "user_calendar_links": "personal user calendar link row; org binding cleared explicitly in purge_clerk_org and remove_org_member",
    "user_calendar_oauth": "personal user OAuth calendar row; org binding cleared explicitly in purge_clerk_org and remove_org_member",
    "calendar_oauth_tickets": "ephemeral 5-minute OAuth handshake ticket; org_id cleared explicitly in purge_clerk_org",
    "user_attributions": "first-touch signup campaign attribution for one user, deleted by purge_clerk_user",
    "signup_join_notices": "idempotency log of internal signup join notices for one user, deleted by purge_clerk_user",
    "usage_events": "product usage events keyed by bare org_id and a salted user hash, deleted by purge_clerk_org and purge_clerk_user (usage_analytics.py); never exported",
}


async def _purge_self_serve_onboarding(db: AsyncSession, column: str, value: str) -> dict[str, int]:
    """Self-serve onboarding enrollments and their outbox rows (D22), by
    `clerk_user_id` or `org_id`. Only non-zero counts are returned."""
    assert column in ("clerk_user_id", "org_id")
    p = {"v": value}
    sends = (
        await db.execute(
            text(
                "DELETE FROM self_serve_onboarding_sends WHERE enrollment_id IN "
                f"(SELECT id FROM self_serve_onboarding_enrollments WHERE {column} = :v)"
                + (" OR clerk_user_id = :v" if column == "clerk_user_id" else "")
            ),
            p,
        )
    ).rowcount or 0
    enrollments = (
        await db.execute(
            text(f"DELETE FROM self_serve_onboarding_enrollments WHERE {column} = :v"), p
        )
    ).rowcount or 0
    out = {"self_serve_onboarding_sends": sends, "self_serve_onboarding_enrollments": enrollments}
    return {k: v for k, v in out.items() if v}


def _params(owner: str) -> dict[str, str | None]:
    return {"tk": owner, "org": owner[4:] if owner.startswith("org:") else None}


# Alert digests (alert_email_batches: recipient, subject and full email body)
# name their alerts only through alert_email_receipts, so they have no owner
# column. These are the digests that carried any of the owner's alerts.
_OWNER_BATCHES = (
    "SELECT DISTINCT r.batch_id FROM alert_email_receipts r "
    "JOIN alert_events e ON e.id = r.event_id "
    "WHERE (e.tenant_key = :tk OR (e.event_type = 'watchlist_bill_added' "
    "AND e.payload ->> 'workspace' = :tk))"
)


async def owner_footprint(db: AsyncSession, owner: str) -> dict[str, int]:
    """How many rows each owner table holds for the owner. Reads only."""
    p = _params(owner)
    out = {
        table: int((await db.execute(text(f"SELECT count(*) FROM {table} WHERE {where}"), p)).scalar_one())
        for table, where in OWNER_TABLES
    }
    out["alert_email_batches"] = int(
        (await db.execute(text(f"SELECT count(*) FROM ({_OWNER_BATCHES}) b"), p)).scalar_one()
    )
    return out


async def _purge_owner(db: AsyncSession, owner: str) -> dict[str, int]:
    """Every row the owner holds, table by table: rows deleted per table."""
    await db.execute(text("SELECT set_config('app.skip_row_archive', 'on', true)"))
    p = _params(owner)
    batches = list((await db.execute(text(_OWNER_BATCHES), p)).scalars())
    out = {
        table: (await db.execute(text(f"DELETE FROM {table} WHERE {where}"), p)).rowcount or 0
        for table, where in OWNER_TABLES
    }
    out["alert_email_batches"] = await _purge_batches(db, batches)
    await db.execute(text("DELETE FROM org_state_watermarks WHERE tenant_key = :tk"), p)
    await db.execute(
        text("DELETE FROM tenant_row_archive WHERE tenant_key = :tk OR org_id = CAST(:org AS text)"),
        p,
    )
    return out


async def _purge_batches(db: AsyncSession, ids: list) -> int:
    """Clear the owner's alert digests, after their alert_events (and so their
    receipts) are gone. A digest that carried only the owner's alerts is
    deleted. One that also carried another workspace's alerts is shared: if it
    was sent, its stored copy is blanked and its receipts stay (they stop a
    resend); if not, it is dropped with its receipts, and the notifier renders
    the other alerts again without the owner's."""
    if not ids:
        return 0
    p = {"ids": ids}
    await db.execute(
        text(
            "DELETE FROM alert_email_receipts WHERE batch_id IN "
            "(SELECT id FROM alert_email_batches WHERE id = ANY(:ids) AND sent_at IS NULL)"
        ),
        p,
    )
    await db.execute(
        text(
            "UPDATE alert_email_batches SET subject = '', html_body = '', text_body = '' "
            "WHERE id = ANY(:ids) AND sent_at IS NOT NULL"
        ),
        p,
    )
    await db.execute(
        text(
            "DELETE FROM alert_email_batches b WHERE b.id = ANY(:ids) "
            "AND NOT EXISTS (SELECT 1 FROM alert_email_receipts r WHERE r.batch_id = b.id)"
        ),
        p,
    )
    return len(ids)


async def purge_clerk_user(db: AsyncSession, clerk_user_id: str) -> dict[str, int]:
    """Remove everything follow-shaped the core holds for one Clerk user."""
    # Out of every firm first: that needs the addresses on the rows deleted below.
    orgs = (
        await db.execute(
            text(
                """
                SELECT org_id FROM org_member_roles WHERE user_id = :uid
                UNION
                SELECT substr(tenant_key, 5) FROM tenant_watch_settings
                WHERE tenant_key LIKE 'org:%' AND notify_clerk_user_ids ? :uid
                ORDER BY 1
                """
            ),
            {"uid": clerk_user_id},
        )
    ).scalars().all()
    # Counted before the firms' lists are cleaned, so the total stays every list.
    firm_lists = (
        await db.execute(
            text(
                "SELECT count(*) FROM tenant_watch_settings "
                "WHERE tenant_key LIKE 'org:%' AND notify_clerk_user_ids ? :uid"
            ),
            {"uid": clerk_user_id},
        )
    ).scalar_one()
    addresses = 0
    for org in orgs:
        addresses += sum((await remove_org_member(db, org, clerk_user_id)).values())
    await mcp_revocations.enqueue(db, user=clerk_user_id)
    follows = (await _purge_owner(db, f"user:{clerk_user_id}"))["tenant_watch_subscriptions"]
    await db.execute(text("DELETE FROM clip_views WHERE clerk_user_id = :uid"), {"uid": clerk_user_id})
    # Their own alert level on each organization's lists is theirs, and goes with them.
    await db.execute(
        text("DELETE FROM org_alert_levels WHERE person_key = :pk"), {"pk": f"u:{clerk_user_id}"}
    )
    # So is their evening digest setting in every workspace.
    await db.execute(
        text("DELETE FROM org_digest_prefs WHERE clerk_user_id = :uid"), {"uid": clerk_user_id}
    )
    # And the hearings they cover, their pings and recap deliveries, in every workspace.
    for table in HEARING_COVERAGE_TABLES:
        await db.execute(
            text(f"DELETE FROM {table} WHERE user_id = :uid"), {"uid": clerk_user_id}
        )
    lists = (
        await db.execute(
            text(
                """
                UPDATE tenant_watch_settings
                SET notify_clerk_user_ids = notify_clerk_user_ids - :uid,
                    updated_at = now()
                WHERE notify_clerk_user_ids ? :uid
                """
            ),
            {"uid": clerk_user_id},
        )
    ).rowcount or 0
    lists += firm_lists
    # Their push devices and SMS number go with them.
    for table in PERSON_TABLES:
        await db.execute(
            text(
                f"DELETE FROM {table} "
                "WHERE user_id IN (SELECT id FROM users WHERE clerk_user_id = :uid)"
            ),
            {"uid": clerk_user_id},
        )
    # Best-effort remove remote StateGov secondary calendars + Google OAuth grants
    # and clear any cached external events before cascading the `users` row.
    uid = (
        await db.execute(
            text("SELECT id FROM users WHERE clerk_user_id = :uid"),
            {"uid": clerk_user_id},
        )
    ).scalar_one_or_none()
    if uid is not None:
        from .api import calendar as calendar_api

        try:
            await calendar_api._drop_oauth(db, uid)
        except Exception:
            logger.warning("calendar oauth cleanup failed during user purge for %s", clerk_user_id, exc_info=True)
        calendar_api.clear_cache(uid)
    await db.execute(
        text("""
            DELETE FROM pending_watch_list_grants
            WHERE claimed_user_id = :uid OR email_lower IN (
                SELECT lower(btrim(email)) FROM users WHERE clerk_user_id = :uid
                UNION SELECT lower(btrim(recipient_email))
                    FROM self_serve_onboarding_enrollments WHERE clerk_user_id = :uid
            )
        """),
        {"uid": clerk_user_id},
    )
    accounts = (
        await db.execute(
            text("DELETE FROM users WHERE clerk_user_id = :uid"), {"uid": clerk_user_id}
        )
    ).rowcount or 0
    await db.execute(
        text("DELETE FROM user_attributions WHERE clerk_user_id = :uid"), {"uid": clerk_user_id}
    )
    await db.execute(
        text("DELETE FROM signup_join_notices WHERE clerk_user_id = :uid"), {"uid": clerk_user_id}
    )
    # Their product usage events, which name them only by a salted hash.
    await usage_analytics.purge_user(db, clerk_user_id)
    # Their onboarding emails, queued or sent, and the address they went to.
    onboarding = await _purge_self_serve_onboarding(db, "clerk_user_id", clerk_user_id)
    return {
        "follows": follows, "notify_lists": lists, "accounts": accounts,
        **({"addresses": addresses} if addresses else {}), **onboarding,
    }


async def purge_clerk_org(db: AsyncSession, clerk_org_id: str) -> dict[str, int]:
    """Everything an organization saved in StateGov: rows deleted per table.

    The caller commits. Run by Clerk's `organization.deleted` webhook, the daily
    sweep (sweep_deleted_orgs) and staff deletion (scripts/delete_org.py)."""
    await mcp_revocations.enqueue(db, org=clerk_org_id)
    counts = await _purge_owner(db, f"org:{clerk_org_id}")
    # Enterprise onboarding for the workspace (counted only when there was any).
    counts.update(await _purge_self_serve_onboarding(db, "org_id", clerk_org_id))
    # Clear any user's calendar feed/push binding to the deleted org.
    await db.execute(
        text("UPDATE user_calendar_links SET feed_org_id = NULL WHERE feed_org_id = :org"),
        {"org": clerk_org_id},
    )
    await db.execute(
        text("UPDATE user_calendar_oauth SET push_org_id = NULL WHERE push_org_id = :org"),
        {"org": clerk_org_id},
    )
    await db.execute(
        text("DELETE FROM calendar_oauth_tickets WHERE org_id = :org"),
        {"org": clerk_org_id},
    )
    # Product usage events recorded in the organization's workspace.
    await usage_analytics.purge_org(db, clerk_org_id)
    return counts


def _drop_sql(table: str, held: str, address: str, save: str) -> str:
    """Take the addresses in `:gone` (lowercase) out of one JSON list of a firm's rows.

    held: the list. address: the address in one item `e`. save: the SET clause,
    with {kept} for the list without them. A value that is not a list is left alone."""
    items = f"CASE WHEN jsonb_typeof({held}) = 'array' THEN {held} ELSE '[]'::jsonb END"
    kept = (
        "(SELECT coalesce(jsonb_agg(e ORDER BY n), '[]'::jsonb) "
        f"FROM jsonb_array_elements({items}) WITH ORDINALITY x(e, n) "
        f"WHERE coalesce(lower(btrim({address})), '') <> ALL(:gone))"
    )
    return (
        f"UPDATE {table} SET updated_at = now(), {save.replace('{kept}', kept)} "
        f"WHERE tenant_key = :tk AND EXISTS (SELECT 1 FROM jsonb_array_elements({items}) e "
        f"WHERE lower(btrim({address})) = ANY(:gone))"
    )


# Every place a firm's workspace keeps an address it sends to. The revision goes up
# where the row has one, so an editor with an older copy open gets a conflict
# instead of saving the address back.
_ADDRESS_LISTS: dict[str, str] = {
    "alert_list": _drop_sql(
        "tenant_watch_settings", "notify_emails", "e #>> '{}'", "notify_emails = {kept}"
    ),
    "added_people": _drop_sql(
        "org_alert_routing", "added", "e ->> 'email'", "revision = revision + 1, added = {kept}"
    ),
    "reports": _drop_sql(
        "org_saved_reports", "doc #> '{send,to}'", "e #>> '{}'",
        "revision = revision + 1, doc = jsonb_set(doc, '{send,to}', {kept})",
    ),
}


async def _drop_addresses(
    db: AsyncSession, clerk_org_id: str, clerk_user_id: str, address: str | None
) -> dict[str, int]:
    """Take a leaver's email addresses off everything the firm sends.

    Reads them from their account and role row, so it runs before either is
    deleted; `address` is one the caller knows. An address another current
    member also uses stays. Returns the rows changed, only where there were any."""
    gone = (
        await db.execute(
            text(
                """
                WITH mine AS (
                    SELECT lower(btrim(email)) AS e FROM users WHERE clerk_user_id = :uid
                    UNION
                    SELECT lower(btrim(email)) FROM org_member_roles
                    WHERE org_id = :org AND user_id = :uid
                    UNION
                    SELECT lower(btrim(CAST(:address AS text)))
                )
                SELECT e FROM mine
                WHERE e <> '' AND NOT EXISTS (
                    SELECT 1 FROM org_member_roles r
                    LEFT JOIN users u ON u.clerk_user_id = r.user_id
                    WHERE r.org_id = :org AND r.user_id <> :uid
                      AND mine.e IN (lower(btrim(r.email)), lower(btrim(u.email))))
                """
            ),
            {"org": clerk_org_id, "uid": clerk_user_id, "address": address},
        )
    ).scalars().all()
    counts: dict[str, int] = {}
    if gone:
        for name, sql in _ADDRESS_LISTS.items():
            n = (
                await db.execute(text(sql), {"tk": f"org:{clerk_org_id}", "gone": list(gone)})
            ).rowcount
            if n:
                counts[name] = n
    return counts


async def remove_org_member(
    db: AsyncSession, clerk_org_id: str, clerk_user_id: str, *,
    removed_at: float | None = None, address: str | None = None,
) -> dict[str, int]:
    """A member left a firm: stop sending them the firm's alerts and reports.

    Returns how many of the firm's lists and reports their address came off."""
    addresses = await _drop_addresses(db, clerk_org_id, clerk_user_id, address)
    await db.execute(
        text(
            """
            UPDATE tenant_watch_settings
            SET notify_clerk_user_ids = notify_clerk_user_ids - :uid, updated_at = now()
            WHERE tenant_key = :tk AND notify_clerk_user_ids ? :uid
            """
        ),
        {"tk": f"org:{clerk_org_id}", "uid": clerk_user_id},
    )
    await mcp_revocations.enqueue(db, org=clerk_org_id, user=clerk_user_id, removed_at=removed_at)
    # Their own amendment alert levels on the firm's lists stop with them.
    await db.execute(
        text("DELETE FROM org_alert_levels WHERE tenant_key = :tk AND person_key = :pk"),
        {"tk": f"org:{clerk_org_id}", "pk": f"u:{clerk_user_id}"},
    )
    # And so does the firm's evening digest.
    await db.execute(
        text("DELETE FROM org_digest_prefs WHERE tenant_key = :tk AND clerk_user_id = :uid"),
        {"tk": f"org:{clerk_org_id}", "uid": clerk_user_id},
    )
    # And their app role and watch-list scoping in the firm.
    for table in ("watch_list_viewer_grants", "org_member_list_scope", "org_member_roles"):
        await db.execute(
            text(f"DELETE FROM {table} WHERE org_id = :org AND user_id = :uid"),
            {"org": clerk_org_id, "uid": clerk_user_id},
        )
    # And the firm's hearings they cover, so no live ping or recap follows them out.
    for table in HEARING_COVERAGE_TABLES:
        await db.execute(
            text(f"DELETE FROM {table} WHERE tenant_key = :tk AND user_id = :uid"),
            {"tk": f"org:{clerk_org_id}", "uid": clerk_user_id},
        )
    # And their Hot Bills pins in the firm's workspace.
    await db.execute(
        text(
            "DELETE FROM user_hot_bills WHERE tenant_key = :tk "
            "AND user_id IN (SELECT id FROM users WHERE clerk_user_id = :uid)"
        ),
        {"tk": f"org:{clerk_org_id}", "uid": clerk_user_id},
    )
    # And any calendar feed/push binding to the firm, so org watchlists stop syncing.
    await db.execute(
        text(
            "UPDATE user_calendar_links SET feed_org_id = NULL "
            "WHERE feed_org_id = :org "
            "AND user_id IN (SELECT id FROM users WHERE clerk_user_id = :uid)"
        ),
        {"org": clerk_org_id, "uid": clerk_user_id},
    )
    await db.execute(
        text(
            "UPDATE user_calendar_oauth SET push_org_id = NULL "
            "WHERE push_org_id = :org "
            "AND user_id IN (SELECT id FROM users WHERE clerk_user_id = :uid)"
        ),
        {"org": clerk_org_id, "uid": clerk_user_id},
    )
    return addresses


async def _clerk_has_user(client: httpx.AsyncClient, clerk_user_id: str) -> bool | None:
    s = get_settings()
    r = await client.get(
        f"{s.clerk_api_url}/v1/users/{clerk_user_id}",
        headers={"Authorization": f"Bearer {s.clerk_secret_key}"},
    )
    if r.status_code == 200:
        return True
    if r.status_code == 404:
        return False
    return None


async def sweep_deleted_accounts(db: AsyncSession, *, force: bool = False) -> dict[str, int]:
    """Purge accounts Clerk no longer has. Throttled to once a day per process."""
    global _last_sweep
    s = get_settings()
    if not s.clerk_secret_key:
        return {"skipped": 1}
    # The secret key speaks for one Clerk instance. With a second issuer
    # accepted, its users would all read as deleted here.
    if s.clerk_extra_issuers.strip():
        logger.info("account sweep skipped: more than one Clerk issuer configured")
        return {"skipped": 1}
    now = time.monotonic()
    if not force and _last_sweep is not None and now - _last_sweep < SWEEP_INTERVAL_S:
        return {"skipped": 1}
    _last_sweep = now

    ids = (
        await db.execute(
            text(
                """
                SELECT clerk_user_id FROM users
                UNION
                SELECT substr(tenant_key, 6) FROM tenant_watch_settings
                WHERE tenant_key LIKE 'user:%'
                """
            )
        )
    ).scalars().all()
    gone: list[str] = []
    async with httpx.AsyncClient(timeout=8.0) as client:
        for uid in ids:
            try:
                has = await _clerk_has_user(client, uid)
            except Exception:
                logger.exception("account sweep: clerk lookup failed; stopping")
                return {"checked": len(ids), "purged": 0}
            if has is None:
                logger.warning("account sweep: clerk gave no answer; stopping")
                return {"checked": len(ids), "purged": 0}
            if has is False:
                gone.append(uid)
    if len(gone) > SWEEP_MAX_PURGES or (ids and len(gone) > len(ids) * SWEEP_MAX_FRACTION):
        logger.error(
            "account sweep: %d of %d accounts missing from Clerk; purging none "
            "(wrong Clerk instance?)",
            len(gone),
            len(ids),
        )
        return {"checked": len(ids), "purged": 0, "refused": len(gone)}
    for uid in gone:
        counts = await purge_clerk_user(db, uid)
        logger.info("account sweep: purged deleted Clerk account %s %s", uid, counts)
    await db.commit()
    return {"checked": len(ids), "purged": len(gone)}
