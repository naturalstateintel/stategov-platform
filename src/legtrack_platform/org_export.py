"""One organization's data, read out for an export (scripts/export_org.py, and
GET /api/org/export for the organization's admins).

`export_workspace` returns every row the workspace owns, table by table, as
plain JSON-ready dicts. It reads, never writes. What it holds:

- the organization's record, its modules and its onboarding record
- watch lists: each group's own fields, its follows, its alert setting, and
  the workspace's alert settings and alert history, and deleted list IDs and
  actors without their private Undo receipts
- the workspace tables (account_purge.WORKSPACE_TABLES): positions, status,
  notes (organization and personal, each marked; an admin's own download holds
  organization notes and only that admin's personal ones), saved reports, branding,
  feedback requests, experts, the positions written from answers, alert
  routing and each person's level, and the log of one-time moves
- feedback requests sent in the workspace, who was asked (never the private
  link), and every answer
- client reports with every saved version, and the Word template (its file
  as report_template.docx beside the tables)
- the Constant Contact connection (who and when, never its tokens) and the
  drafts made from reports
- the organization's email layout, when it has one
- the review desk: its setup, each bill's position and referral, every
  member's review, and every annotation
- the organization's alert policy, its members' alert policies and Hot Bills
  pins for it, and the per-channel alert delivery ledger
- the organization's mail log and onboarding mail
- the audit log

`EXPORTED` names every table read, and a test holds it to account_purge's
list, so a new organization table cannot be purged without being exported.
A personal workspace (`user:<id>`) exports the same way, plus the person's
own alert channels (`PERSONAL_EXPORTED`): their push devices and SMS number,
both masked, the number's consent dates, and their personal Hot Bills pins. An organization's export never
holds a member's phone or devices.
"""

from __future__ import annotations

import csv
import hashlib
import io
import json
import shutil
import zipfile
from datetime import UTC, date, datetime
from decimal import Decimal
from pathlib import Path
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from .account_purge import PERSON_TABLES, WORKSPACE_TABLES
from .alert_transports import mask_phone, mask_token

# Columns never exported: a reviewer's private link token, its hash and its
# sealed copy.
_SKIP = {"token", "token_hash", "token_sealed"}

# Every table an export reads (kept equal to account_purge.OWNER_TABLES plus
# the audit log by tests/test_org_export_complete.py).
EXPORTED = {
    "tenants", "org_modules", "onboarding_orgs", "onboarding_sends", "clip_views",
    "org_public_trackers", "tenant_watch_groups", "tenant_watch_subscriptions", "tenant_watch_group_alerts",
    "tenant_watch_deletions", "tenant_watch_settings", "alert_events", "alert_email_receipts", "alert_email_cancellations",
    "alert_email_batches", "notification_deliveries", "org_alert_policies", "user_alert_policies",
    "user_hot_bills",
    *WORKSPACE_TABLES,
    "review_requests", "review_recipients", "review_comments",
    "org_reports", "org_report_revisions", "org_report_templates",
    "org_constant_contact", "org_constant_contact_drafts", "org_email_layouts",
    "org_review_desks", "org_review_bills", "org_review_entries", "org_review_annotations",
    "org_review_routing_rules", "org_mail_sends", "org_audit_events", "org_ai_settings",
    "report_public_snapshots", "org_shares",
    "pending_watch_list_grants", "org_member_roles", "org_member_list_scope", "watch_list_viewer_grants",
    "watch_list_keyword_ignores", "org_list_add_notices", "org_bill_alert_mutes",
    "hearing_coverage", "hearing_coverage_prefs", "hearing_live_pings", "hearing_recap_deliveries",
}

# Read for a personal workspace only (account_purge.PERSON_TABLES).
PERSONAL_EXPORTED = set(PERSON_TABLES)


def _plain(v: Any) -> Any:
    if isinstance(v, (datetime, date)):
        return v.isoformat()
    if isinstance(v, UUID):
        return str(v)
    if isinstance(v, Decimal):
        return float(v)
    return v


async def _rows(db: AsyncSession, sql: str, params: dict) -> list[dict]:
    res = (await db.execute(text(sql), params)).mappings().all()
    return [{k: _plain(v) for k, v in r.items() if k not in _SKIP} for r in res]


async def export_workspace(
    db: AsyncSession, tenant_key: str, viewer_id: str | None = None
) -> dict[str, list[dict]]:
    """`viewer_id` is the member asking (GET /api/org/export): notes are then
    held to the rule every other read path keeps, organization notes plus the
    viewer's own personal ones. Staff exports pass None and get every note."""
    org = tenant_key[4:] if tenant_key.startswith("org:") else None
    p = {"tk": tenant_key, "org": org, "u": viewer_id}
    out: dict[str, list[dict]] = {}
    out["organization"] = await _rows(
        db, "SELECT clerk_org_id, name, created_at, updated_at FROM tenants WHERE clerk_org_id = :org", p
    )
    out["modules"] = await _rows(
        db,
        "SELECT m.module_name, m.enabled, m.enabled_at, m.created_at FROM org_modules m "
        "JOIN tenants t ON t.id = m.tenant_id WHERE t.clerk_org_id = :org ORDER BY m.module_name",
        p,
    )
    out["org_ai_settings"] = await _rows(db, "SELECT * FROM org_ai_settings WHERE tenant_key = :tk", p)
    out["onboarding"] = await _rows(db, "SELECT * FROM onboarding_orgs WHERE tenant_key = :tk", p)
    out["clip_views"] = await _rows(db, "SELECT * FROM clip_views WHERE tenant_key = :tk ORDER BY viewed_at", p)
    out["onboarding_mail"] = await _rows(
        db, "SELECT email_key, recipient, sent_at FROM onboarding_sends WHERE tenant_key = :tk ORDER BY sent_at", p
    )
    out["public_trackers"] = await _rows(
        db, "SELECT * FROM org_public_trackers WHERE tenant_key = :tk ORDER BY org_slug, slug", p
    )
    out["watch_lists"] = await _rows(
        db,
        "SELECT watchlist_id, label, goals, dismissed, muted_terms, app_state, created_by, updated_by, "
        "created_at, updated_at FROM tenant_watch_groups WHERE tenant_key = :tk ORDER BY created_at",
        p,
    )
    out["watch_list_deletions"] = await _rows(
        db,
        "SELECT watchlist_id, deleted_by FROM tenant_watch_deletions "
        "WHERE tenant_key = :tk ORDER BY watchlist_id",
        p,
    )
    out["watch_list_items"] = await _rows(
        db,
        """
        SELECT s.watchlist_id, s.watchlist_label, s.item_type, s.label, s.jurisdiction,
               b.bill_id AS bill, se.code AS session_code, s.committee_id, s.scheduled_meeting_id,
               s.topic_terms, s.legislator_ref, s.created_at
        FROM tenant_watch_subscriptions s
        LEFT JOIN bills b ON b.id = s.bill_id
        LEFT JOIN sessions se ON se.id = b.session_id
        WHERE s.tenant_key = :tk
        ORDER BY s.watchlist_id, s.created_at
        """,
        p,
    )
    out["watch_list_alerts"] = await _rows(
        db,
        "SELECT watchlist_id, mode, stages, campuses, excluded, updated_by, updated_at "
        "FROM tenant_watch_group_alerts WHERE tenant_key = :tk ORDER BY watchlist_id",
        p,
    )
    out["alert_settings"] = await _rows(
        db,
        "SELECT notify_emails, notify_clerk_user_ids, notify_cadence, notify_event_types, "
        "notify_last_digest_at, updated_at FROM tenant_watch_settings WHERE tenant_key = :tk",
        p,
    )
    out["alert_history"] = await _rows(
        db,
        """
        SELECT a.id AS alert_id, a.created_at, a.event_type, b.bill_id AS bill, a.payload, a.dispatched_at
        FROM alert_events a LEFT JOIN bills b ON b.id = a.bill_id
        WHERE a.tenant_key = :tk
        ORDER BY a.created_at
        """,
        p,
    )
    # Who each alert was emailed to, and when. Not the email itself: one digest
    # can carry several workspaces' alerts, and alert_history holds this one's.
    out["alert_deliveries"] = await _rows(
        db,
        """
        SELECT r.event_id AS alert_id, r.recipient, m.created_at AS queued_at, m.sent_at
        FROM alert_email_receipts r
        JOIN alert_events a ON a.id = r.event_id
        JOIN alert_email_batches m ON m.id = r.batch_id
        WHERE a.tenant_key = :tk
        ORDER BY m.created_at, r.recipient
        """,
        p,
    )
    out["alert_cancellations"] = await _rows(
        db,
        "SELECT c.event_id AS alert_id, c.canceled_at FROM alert_email_cancellations c "
        "JOIN alert_events a ON a.id = c.event_id WHERE a.tenant_key = :tk ORDER BY c.canceled_at",
        p,
    )
    out["alert_policy"] = await _rows(
        db,
        "SELECT rules, digest_schedule, revision, updated_by, updated_at "
        "FROM org_alert_policies WHERE tenant_key = :tk",
        p,
    )
    out["member_alert_policies"] = await _rows(
        db,
        "SELECT user_id, rules, digest_schedule, digest_schedule_locked_by_admin, revision, "
        "updated_by, updated_at FROM user_alert_policies WHERE tenant_key = :tk ORDER BY user_id",
        p,
    )
    # Each member's Hot Bills pins in this workspace.
    out["member_hot_bills"] = await _rows(
        db,
        "SELECT user_id, bill_ref, created_at FROM user_hot_bills WHERE tenant_key = :tk "
        "ORDER BY user_id, created_at, bill_ref",
        p,
    )
    # The unified delivery ledger: which channel each alert went to, for whom,
    # and when. No message bodies are stored there.
    out["alert_channel_deliveries"] = await _rows(
        db,
        "SELECT alert_event_id AS alert_id, user_id, channel, cadence, status, scheduled_for, "
        "sent_at, created_at FROM notification_deliveries WHERE tenant_key = :tk "
        "ORDER BY created_at",
        p,
    )
    for table in WORKSPACE_TABLES:
        where = "tenant_key = :tk"
        if table == "org_bill_notes" and viewer_id is not None:
            where += " AND (visibility = 'organization' OR author_id = :u)"
        out[table] = await _rows(db, f"SELECT * FROM {table} WHERE {where}", p)
    out["review_requests"] = await _rows(
        db,
        """
        SELECT r.id, r.created_at, r.sender_name, b.bill_id AS bill, s.code AS session_code,
               r.version_label, r.note, r.question
        FROM review_requests r
        JOIN bills b ON b.id = r.bill_id
        JOIN sessions s ON s.id = b.session_id
        WHERE r.sender_tenant_key = :tk
        ORDER BY r.created_at
        """,
        p,
    )
    out["review_recipients"] = await _rows(
        db,
        """
        SELECT rr.id, rr.request_id, rr.email, rr.name, rr.status, rr.expires_at, rr.revoked_at,
               rr.opened_at, rr.created_at
        FROM review_recipients rr JOIN review_requests r ON r.id = rr.request_id
        WHERE r.sender_tenant_key = :tk
        ORDER BY rr.created_at
        """,
        p,
    )
    out["review_answers"] = await _rows(
        db,
        """
        SELECT c.id, c.request_id, c.recipient_id, c.reviewer_name, c.anchor_kind, c.anchor_page,
               c.anchor_line, c.anchor_section, c.quote, c.body, c.created_at
        FROM review_comments c JOIN review_requests r ON r.id = c.request_id
        WHERE r.sender_tenant_key = :tk
        ORDER BY c.created_at
        """,
        p,
    )
    out["client_reports"] = await _rows(
        db, "SELECT * FROM org_reports WHERE tenant_key = :tk ORDER BY created_at", p
    )
    out["client_report_versions"] = await _rows(
        db,
        """
        SELECT v.report_id, v.revision, v.action, v.title, v.sections, v.by_user, v.by_name, v.at
        FROM org_report_revisions v JOIN org_reports r ON r.id = v.report_id
        WHERE r.tenant_key = :tk
        ORDER BY v.report_id, v.revision
        """,
        p,
    )
    out["report_template"] = await _rows(
        db,
        "SELECT name, filename, octet_length(docx) AS bytes, uploaded_by, uploaded_at "
        "FROM org_report_templates WHERE tenant_key = :tk",
        p,
    )
    out["constant_contact"] = await _rows(
        db,
        "SELECT connected_by, connected_at, updated_at FROM org_constant_contact WHERE tenant_key = :tk",
        p,
    )
    out["constant_contact_drafts"] = await _rows(
        db,
        "SELECT report_id, revision, campaign_id, activity_id, campaign_name, made_by, made_by_name, made_at "
        "FROM org_constant_contact_drafts WHERE tenant_key = :tk ORDER BY made_at",
        p,
    )
    out["email_layout"] = await _rows(
        db, "SELECT layout, updated_at FROM org_email_layouts WHERE tenant_key = :tk", p
    )
    for name, table, order in (
        ("review_desk", "org_review_desks", "org_id"),
        ("review_desk_bills", "org_review_bills", "bill_key"),
        ("review_desk_reviews", "org_review_entries", "bill_key, user_id"),
        ("review_desk_annotations", "org_review_annotations", "bill_key, created_at"),
        ("pending_watch_list_grants", "pending_watch_list_grants", "email_lower, list_id"),
        ("member_roles", "org_member_roles", "user_id"),
        ("member_list_scope", "org_member_list_scope", "user_id"),
        ("watch_list_viewer_grants", "watch_list_viewer_grants", "user_id, list_id"),
    ):
        out[name] = await _rows(db, f"SELECT * FROM {table} WHERE org_id = :org ORDER BY {order}", p)
    out["watch_list_radar_dismissals"] = await _rows(
        db, "SELECT * FROM watch_list_keyword_ignores WHERE tenant_key = :tk "
        "ORDER BY list_id, created_at", p
    )
    out["review_desk_routing_rules"] = await _rows(
        db, "SELECT * FROM org_review_routing_rules WHERE tenant_key = :tk ORDER BY created_at, id", p
    )
    out["mail_log"] = await _rows(
        db,
        "SELECT id, kind, to_email, subject, status, error, attempts, items, meta, sent_at, created_at "
        "FROM org_mail_sends WHERE owner_key = :tk OR org_id = :org ORDER BY created_at",
        p,
    )
    # Public report links, without the token's hash: a link is never rebuilt from an export.
    out["report_links"] = await _rows(
        db,
        "SELECT id, report_id, org_name, title, kind, week_label, statement, payload_json, "
        "created_by, created_at, expires_at, revoked_at "
        "FROM report_public_snapshots WHERE tenant_key = :tk ORDER BY created_at, id",
        p,
    )
    out["shares"] = await _rows(
        db, "SELECT * FROM org_shares WHERE tenant_key = :tk ORDER BY created_at, id", p
    )
    out["list_add_notices"] = await _rows(
        db,
        "SELECT id, list_id, bill_key, requested_by, origin, due_at, status, created_at "
        "FROM org_list_add_notices WHERE tenant_key = :tk ORDER BY created_at, id",
        p,
    )
    out["alert_mutes"] = await _rows(
        db,
        "SELECT user_id, bill_key, created_at FROM org_bill_alert_mutes WHERE tenant_key = :tk "
        "ORDER BY created_at, user_id, bill_key",
        p,
    )
    # Live committee coverage: the hearings each member covers, their settings,
    # the live pings they were sent and the recaps delivered to them.
    out["hearing_coverage"] = await _rows(
        db,
        "SELECT user_id, hearing_key, committee_name, meeting_date, ping_bills, ping_any_tracked, "
        "deliver_recap, channels, created_at, updated_at FROM hearing_coverage "
        "WHERE tenant_key = :tk ORDER BY created_at, user_id, hearing_key",
        p,
    )
    out["hearing_coverage_settings"] = await _rows(
        db,
        "SELECT user_id, auto_cover_tracked, topic_alerts_enabled, default_channels, updated_at "
        "FROM hearing_coverage_prefs WHERE tenant_key = :tk ORDER BY user_id",
        p,
    )
    out["hearing_live_pings"] = await _rows(
        db,
        "SELECT user_id, hearing_key, committee_name, ping_kind, bill_key, watchlist_id, "
        "watchlist_name, matched_topic, match_reason, session_code, source, excerpt, "
        "hearing_offset_sec, live_url, channels_sent, dismissed_at, fired_at "
        "FROM hearing_live_pings WHERE tenant_key = :tk "
        "ORDER BY fired_at, user_id, bill_key, watchlist_id",
        p,
    )
    out["hearing_recap_deliveries"] = await _rows(
        db,
        "SELECT user_id, hearing_id, hearing_key, channels_sent, delivered_at "
        "FROM hearing_recap_deliveries WHERE tenant_key = :tk ORDER BY delivered_at, user_id",
        p,
    )
    out["audit_log"] = await _rows(
        db,
        "SELECT id, at, actor_id, actor_role, action, object_type, object_id, detail, ip, user_agent "
        "FROM org_audit_events WHERE tenant_key = :tk ORDER BY id",
        p,
    )
    if tenant_key.startswith("user:"):
        out.update(await _personal_channels(db, tenant_key[5:]))
    return out


async def _personal_channels(db: AsyncSession, clerk_user_id: str) -> dict[str, list[dict]]:
    """The person's push devices and SMS number, masked. Never a usable token or code."""
    p = {"uid": clerk_user_id}
    devices = await _rows(
        db,
        "SELECT d.id, d.platform, d.token AS raw_token, d.label, d.active, d.invalidated_at, "
        "d.created_at, d.updated_at FROM notification_devices d "
        "JOIN users u ON u.id = d.user_id WHERE u.clerk_user_id = :uid ORDER BY d.created_at",
        p,
    )
    for d in devices:
        d["token_masked"] = mask_token(d.pop("raw_token"))
    sms = await _rows(
        db,
        "SELECT s.phone_e164, s.verified_at, s.opted_in_at, s.opted_out_at, s.hot_bills_only "
        "FROM user_sms_channels s JOIN users u ON u.id = s.user_id "
        "WHERE u.clerk_user_id = :uid",
        p,
    )
    for row in sms:
        row["phone_masked"] = mask_phone(row.pop("phone_e164"))
    # Their Hot Bills pins in the personal workspace (an organization's pins
    # go with that organization's export).
    hot = await _rows(
        db,
        "SELECT h.bill_ref, h.created_at FROM user_hot_bills h JOIN users u ON u.id = h.user_id "
        "WHERE u.clerk_user_id = :uid AND h.tenant_key IS NULL ORDER BY h.created_at, h.bill_ref",
        p,
    )
    return {"push_devices": devices, "sms_channel": sms, "hot_bills": hot}


async def export_files(db: AsyncSession, tenant_key: str) -> dict[str, bytes]:
    """Files that go beside the tables: the uploaded Word template."""
    row = (
        await db.execute(
            text("SELECT docx FROM org_report_templates WHERE tenant_key = :tk"), {"tk": tenant_key}
        )
    ).first()
    return {"report_template.docx": bytes(row.docx)} if row else {}


def to_csv(rows: list[dict]) -> str:
    """One table as CSV. Nested values (lists, documents) are written as JSON."""
    buf = io.StringIO()
    if not rows:
        return ""
    cols: list[str] = []
    for r in rows:
        for k in r:
            if k not in cols:
                cols.append(k)
    w = csv.DictWriter(buf, fieldnames=cols)
    w.writeheader()
    for r in rows:
        w.writerow({k: json.dumps(v) if isinstance(v, (dict, list)) else v for k, v in r.items()})
    return buf.getvalue()


def export_parts(
    data: dict[str, list[dict]], owner: str, files: dict[str, bytes] | None = None
) -> tuple[dict, dict[str, bytes]]:
    """The export's files by name (workspace.json, one CSV per table that has
    rows, and any extra files), with its summary."""
    now = datetime.now(UTC)
    meta = {
        "owner": owner,
        "exported_at": now.isoformat(),
        "counts": {k: len(v) for k, v in data.items()},
    }
    parts = {
        "workspace.json": json.dumps({"export": meta, "tables": data}, indent=2, default=str).encode()
    }
    for table, rows in data.items():
        if rows:
            parts[f"{table}.csv"] = to_csv(rows).encode()
    parts.update(files or {})
    return meta, parts


def zip_parts(parts: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for name, blob in parts.items():
            z.writestr(name, blob)
    return buf.getvalue()


def write_export(
    data: dict[str, list[dict]], owner: str, out: Path, files: dict[str, bytes] | None = None
) -> dict:
    """Write an export to `<out>/<owner>-<stamp>/`: workspace.json, one CSV per
    table that has rows, any extra files, and a zip of the folder. Returns what
    was written, with the zip's SHA-256 so a receipt can name the exact file
    handed over."""
    meta, parts = export_parts(data, owner, files)
    stamp = datetime.fromisoformat(meta["exported_at"]).strftime("%Y%m%d-%H%M%S")
    folder = out / f"{owner.replace(':', '-')}-{stamp}"
    folder.mkdir(parents=True, exist_ok=False)
    for name, blob in parts.items():
        (folder / name).write_bytes(blob)
    archive = Path(shutil.make_archive(str(folder), "zip", folder))
    digest = hashlib.sha256(archive.read_bytes()).hexdigest()
    return {**meta, "folder": str(folder), "zip": str(archive), "sha256": digest}
