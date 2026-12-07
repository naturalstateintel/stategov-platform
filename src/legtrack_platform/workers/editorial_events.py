"""Publish desk alerts and correlate them with official source identities."""

from __future__ import annotations

import json
import re

from sqlalchemy import text

from ..action_signals import amendment_refs, classify_amendment_action, classify_important_action
from ..arkleg_links import amendment_designation
from ..editorial_overlays import canonical_event_key, event_date


async def lock_event_publication(db, *, desk_write):
    # The poll reads overlays before it fans out official alerts. A desk report
    # cannot commit between those two statements. Desk writes can run together.
    lock = "pg_advisory_xact_lock_shared" if desk_write else "pg_advisory_xact_lock"
    await db.execute(text(f"SELECT {lock}(hashtext('editorial alert publication'))"))


async def emit_editorial_alert(db, row):
    key = row["canonical_event_key"]
    if not key:
        return
    # A personal follow has no Clerk org identity. Only a self-hosted instance
    # can address those readers. Managed alerts go to this workspace's follows.
    params = {
        "id": row["target_id"],
        "operator": row["operator_id"],
        "overlay": str(row["id"]),
        "key": key,
        "reported": (row["event_changed_at"] or row["created_at"]).isoformat(),
    }
    value = row["payload"]
    kind = key.split(":")[0]
    if kind == "committee_vote":
        headline = f"{value['motion_type'].replace('_', ' ')} motion {value['outcome']}"
        if "yeas" in value and "nays" in value:
            headline += f" {value['yeas']}-{value['nays']}"
    elif kind.startswith("amendment_"):
        headline = f"Amendment {value['designation']} {kind.removeprefix('amendment_')}"
    elif kind == "disposition":
        headline = value["disposition"]
    else:
        headline = kind.replace("_", " ")
    payload = {
        "editorial_overlay_id": str(row["id"]),
        "canonical_event_key": key,
        "operator_id": row["operator_id"],
        "operator_name": row["operator_name"],
        "jurisdiction": row["jurisdiction"],
        "target_type": row["target_type"],
        "target_id": str(row["target_id"]),
        "editorial_value": row["payload"],
        "reported_at": params["reported"],
        "action_date": row["updated_at"].isoformat(),
        "kind": key.split(":")[0],
        "label": f"Desk update · {row['operator_name']} · {row['updated_at'].isoformat(timespec='minutes')} · {headline}",
    }
    if row["target_type"] == "meeting":
        payload["meeting_id"] = str(row["target_id"])
        params["bill"] = row["payload"].get("bill_id")
        watchers = """
            SELECT s.id AS subscription_item_id, s.tenant_key, NULL::uuid AS user_id,
                   CAST(:bill AS uuid) AS bill_id, m.committee_id
            FROM scheduled_meetings m JOIN tenant_watch_subscriptions s ON
                s.scheduled_meeting_id=m.id OR s.committee_id=m.committee_id
            WHERE m.id=:id
            UNION ALL
            SELECT NULL,NULL,t.user_id,CAST(:bill AS uuid),t.committee_id FROM tracked_committees t
            JOIN scheduled_meetings m ON m.committee_id=t.committee_id WHERE m.id=:id
            UNION
            SELECT subscription_item_id,tenant_key,user_id,bill_id,m.committee_id
            FROM bill_watchers JOIN scheduled_meetings m ON m.id=:id WHERE bill_id=CAST(:bill AS uuid)
        """
    else:
        bill = (
            ":id"
            if row["target_type"] == "bill"
            else "(SELECT bill_id FROM committee_agendas WHERE id=:id)"
        )
        watchers = f"""SELECT subscription_item_id,tenant_key,user_id,bill_id,NULL::uuid AS committee_id
                       FROM bill_watchers WHERE bill_id={bill}"""
    await db.execute(
        text(f"""
        INSERT INTO alert_events (user_id,tenant_key,subscription_item_id,bill_id,committee_id,event_type,payload)
        SELECT w.user_id,w.tenant_key,w.subscription_item_id,w.bill_id,w.committee_id,
               'important_action', CAST(:payload AS jsonb) FROM ({watchers}) w
        WHERE (:operator='local' OR w.tenant_key=:operator)
          AND NOT EXISTS (SELECT 1 FROM alert_events e WHERE e.payload ? 'editorial_overlay_id'
            AND e.payload->>'editorial_overlay_id'=:overlay AND e.payload->>'canonical_event_key'=:key
            AND e.payload->>'reported_at'=:reported
            AND e.user_id IS NOT DISTINCT FROM w.user_id
            AND e.subscription_item_id IS NOT DISTINCT FROM w.subscription_item_id)
    """),
        {**params, "payload": json.dumps(payload)},
    )


def action_keys(description, chamber, day):
    """Read the same structured identities from ArkLeg's action language."""
    description = description or ""
    signal = classify_important_action(description, chamber)
    if signal and signal.kind == "withdrawn":
        yield canonical_event_key("status_override", {"disposition": "withdrawn"}, day)
    if signal and signal.kind == "placed_on_calendar":
        yield canonical_event_key("manual_event", {"event_type": "floor_pickup"}, day)
    status = classify_amendment_action(description)
    if not status and re.search(r"\bfiled\b", description, re.I):
        status = "filed"
    if status:
        for amending_chamber, number in amendment_refs(description, chamber):
            if designation := amendment_designation(amending_chamber, number):
                yield canonical_event_key(
                    "manual_event",
                    {"event_type": f"amendment_{status}", "designation": designation},
                    day,
                )
    if "committee" in description.lower() and (
        m := re.search(r"\b(do not pass|do pass as amended|do pass)\b", description, re.I)
    ):
        yield canonical_event_key(
            "manual_event",
            {
                "event_type": "committee_vote",
                "motion_type": m[1].lower().replace(" ", "_"),
                "outcome": "failed" if re.search(r"motion failed", description, re.I) else "passed",
            },
            day,
        )


async def official_matches(db, overlay):
    key = overlay["canonical_event_key"]
    payload = overlay["payload"]
    target = overlay["target_type"]
    params = {
        "id": overlay["target_id"],
        "state": overlay["jurisdiction"],
        "start": overlay["event_changed_at"] or overlay["created_at"],
    }
    if target == "meeting" and "is_cancelled" in payload:
        m = (
            await db.execute(
                text("""
            SELECT id,is_cancelled FROM scheduled_meetings WHERE id=:id AND jurisdiction=:state
        """),
                params,
            )
        ).first()
        return (
            [f"scheduled_meeting:{m.id}"] if m and m.is_cancelled == payload["is_cancelled"] else []
        )
    bill_id = (
        overlay["target_id"]
        if target == "bill"
        else await db.scalar(text("SELECT bill_id FROM committee_agendas WHERE id=:id"), params)
    )
    if target == "meeting":
        bill_id = payload["bill_id"]
    params["bill"] = bill_id
    matches = []
    if "is_deferred" in payload:
        agenda = await db.scalar(
            text("""
            SELECT a.id FROM committee_agendas a JOIN scheduled_meetings m ON m.committee_id=a.committee_id
              AND m.meeting_date::date=a.meeting_date::date
            WHERE m.id=CAST(:meeting AS uuid) AND m.jurisdiction=:state AND a.is_deferred=:deferred
              AND ((CAST(:target AS text)='agenda_item' AND a.id=:id)
                   OR (CAST(:target AS text)='bill' AND a.bill_id=:bill))
            ORDER BY a.id LIMIT 1
        """),
            {
                **params,
                "target": target,
                "meeting": payload["meeting_id"],
                "deferred": payload["is_deferred"],
            },
        )
        if agenda:
            matches.extend([f"committee_agenda:{agenda}", f"{key}:{agenda}"])
        return matches

    if not bill_id:
        return []
    # An action's legislative date can be midnight even when scraped at 2 PM.
    # Compare ingestion time to the report time, and retain the source UUID.
    actions = await db.execute(
        text("""
        SELECT a.*, CASE WHEN b.status=a.action_description AND b.last_action_date=a.action_date
            THEN b.disposition END AS derived_disposition FROM bill_actions a JOIN bills b ON b.id=a.bill_id JOIN sessions s ON s.id=b.session_id
        WHERE a.bill_id=:bill AND s.jurisdiction=:state AND a.created_at >= :start
          AND NOT EXISTS (SELECT 1 FROM bill_action_import_baselines bl WHERE bl.action_id=a.id)
        ORDER BY a.created_at, a.id
    """),
        params,
    )
    for action in actions:
        keys = list(
            action_keys(
                action.action_description,
                action.chamber,
                event_date(action.action_date, overlay["jurisdiction"]),
            )
        )
        if action.derived_disposition:
            keys.append("disposition:" + action.derived_disposition)
        if key in keys:
            matches.append(f"bill_action:{action.id}")
            if action.arkleg_rcs:
                matches.append(f"roll_call:{action.chamber}:{action.arkleg_rcs}")
    if "disposition" in payload:
        disposition = await db.scalar(text("SELECT disposition FROM bills WHERE id=:bill"), params)
        if disposition == payload["disposition"]:
            matches.extend([f"bill:{bill_id}", key])
    if key.startswith("amendment_"):
        for a in await db.execute(text("SELECT * FROM amendments WHERE bill_id=:bill"), params):
            designation = amendment_designation(a.chamber, a.amendment_number)
            if not designation:
                continue
            for state in {a.status, "filed"}:
                candidate = canonical_event_key(
                    "manual_event",
                    {"event_type": f"amendment_{state}", "designation": designation},
                    overlay["created_at"].date(),
                )
                if key == candidate:
                    matches.extend([f"amendment:{a.id}", f"{key}:{a.id}"])
    return matches


async def reconcile_editorial_events(db):
    """Remember confirmed source IDs only on the outbox rows that reported them.

    Keep checking recently confirmed reports: the amendment table and the
    action journal can arrive in different polls. Source identifiers keep a
    retry from re-alerting even after the 24-hour matching window closes.
    """
    await lock_event_publication(db, desk_write=False)
    overlays = (
        (
            await db.execute(
                text("""
        SELECT * FROM editorial_overlays WHERE canonical_event_key IS NOT NULL
          AND status IN ('active','reconciled') AND coalesce(event_changed_at,created_at) BETWEEN statement_timestamp()-interval '24 hours' AND statement_timestamp()
          AND (status='reconciled' OR expires_at IS NULL OR expires_at > statement_timestamp())
        ORDER BY id FOR UPDATE
    """)
            )
        )
        .mappings()
        .all()
    )
    for row in overlays:
        sources = await official_matches(db, row)
        if not sources:
            continue
        params = {
            "id": row["id"],
            "source": sources[0],
            "sources": json.dumps(sources),
            "key": row["canonical_event_key"],
            "reported": (row["event_changed_at"] or row["created_at"]).isoformat(),
        }
        if row["status"] == "active":
            await db.execute(
                text("""
                UPDATE editorial_overlays SET status='reconciled', reconciled_at=statement_timestamp(),
                    updated_at=statement_timestamp(),updated_by='official',reconciled_by_source=:source WHERE id=:id
            """),
                params,
            )
        await db.execute(
            text("""
            UPDATE alert_events SET payload=jsonb_set(payload,'{official_sources}',(
                SELECT jsonb_agg(DISTINCT v) FROM jsonb_array_elements(
                    coalesce(payload->'official_sources','[]') || CAST(:sources AS jsonb)) v))
            WHERE payload ? 'editorial_overlay_id' AND payload->>'editorial_overlay_id'=CAST(CAST(:id AS uuid) AS text)
              AND payload->>'canonical_event_key'=:key AND payload->>'reported_at'=:reported
              AND NOT coalesce(payload->'official_sources','[]') @> CAST(:sources AS jsonb)
        """),
            params,
        )
