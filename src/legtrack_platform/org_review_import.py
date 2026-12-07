"""Read an earlier review desk's stored document into the org review tables.

The earlier app kept one JSON object per organization in a private bucket
(schemaVersion 1: config, and bills keyed "2025R:SB 615", each with its
members' reviews, the organization's position, its referral and annotations).
`plan()` turns one such object into the rows api/org_review.py reads, checking
every value with the same parsers the routes use. `apply()` writes a plan in
one transaction.

A plan never carries content into logs: `summary()` is counts only.
"""

from __future__ import annotations

import json
import uuid
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fastapi import HTTPException

from .api import org_review as desk_api


@dataclass
class Plan:
    org_id: str
    desk: dict
    entries: list[dict] = field(default_factory=list)
    bills: list[dict] = field(default_factory=list)
    annotations: list[dict] = field(default_factory=list)
    skipped: dict[str, int] = field(default_factory=dict)

    def skip(self, why: str) -> None:
        self.skipped[why] = self.skipped.get(why, 0) + 1

    def summary(self) -> dict:
        return {
            "sections": len(self.desk.get("sections") or []),
            "lanes_assigned": sum(1 for lane in self.desk["lanes"] if lane["reviewer"].get("userId")),
            "bills": len({e["bill_key"] for e in self.entries} | {b["bill_key"] for b in self.bills} | {a["bill_key"] for a in self.annotations}),
            "reviews": len(self.entries),
            "positions": sum(1 for b in self.bills if b["position"]),
            "referrals": sum(1 for b in self.bills if b["referral"]),
            "annotations": len(self.annotations),
            "skipped": dict(self.skipped),
        }


def _ts(value: Any) -> datetime | None:
    if not isinstance(value, str):
        return None
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None


def _person(value: Any) -> dict | None:
    if not isinstance(value, dict) or not isinstance(value.get("userId"), str) or not isinstance(value.get("name"), str):
        return None
    return {"userId": value["userId"], "name": desk_api._tidy(value["name"])[: desk_api.LABEL_MAX] or "A member"}


def plan(doc: Any, org_id: str | None = None) -> Plan:
    """One stored document as rows. org_id overrides the document's own (a new
    Clerk instance can give the same organization a new id)."""
    if not isinstance(doc, dict) or doc.get("schemaVersion") != 1 or not isinstance(doc.get("bills"), dict):
        raise ValueError("not a version 1 review document")
    org = org_id or doc.get("orgId")
    if not isinstance(org, str) or not org.startswith("org_"):
        raise ValueError("no organization id")
    cfg = doc.get("config") if isinstance(doc.get("config"), dict) else {}
    try:
        desk = desk_api.parse_config(cfg)
        desk["sections"] = desk_api.parse_sections(cfg["sections"]) if "sections" in cfg else None
    except HTTPException as e:
        raise ValueError(f"config: {e.detail['message']}") from None
    p = Plan(org_id=org, desk=desk)
    known = [s["id"] for s in desk["sections"] or []]

    for raw_key, rec in doc["bills"].items():
        session, _, bill = str(raw_key).partition(":")
        key = desk_api.review_key(session, bill)
        if key is None or not isinstance(rec, dict):
            p.skip("bad bill key")
            continue
        for uid, rv in (rec.get("reviews") or {}).items():
            by = _person(rv.get("by")) if isinstance(rv, dict) else None
            if by is None or by["userId"] != uid:
                p.skip("bad review")
                continue
            fields = {k: rv[k] for k in ("status", "recommendation", "note", "seenActionAt", "sections", "referKind") if k in rv}
            if isinstance(fields.get("sections"), list):
                # a section removed since the pick: the earlier desk kept the id and hid it; here it is dropped
                fields["sections"] = [s for s in fields["sections"] if s in known]
            try:
                r = desk_api.merge_review(fields, None, known)
            except HTTPException:
                p.skip("bad review")
                continue
            p.entries.append({"bill_key": key, "user_id": uid, "by_name": by["name"], "at": _ts(rv.get("at")), **r})
        position = None
        bp = rec.get("barPosition") or rec.get("position")
        if bp:
            by = _person(bp.get("by")) if isinstance(bp, dict) else None
            try:
                position = desk_api.parse_position(bp, by, bp.get("at") or "") if by else None
            except HTTPException:
                position = None
            if position is None:
                p.skip("bad position")
        referral = None
        rf = rec.get("referral")
        if rf:
            by = _person(rf.get("by")) if isinstance(rf, dict) else None
            picks = [s for s in rf.get("sections") or [] if s in known] if isinstance(rf, dict) else []
            try:
                referral = desk_api.parse_referral({**rf, "sections": picks}, known, by, rf.get("at") or "", None) if by and picks else None
            except HTTPException:
                referral = None
            if referral is None:
                p.skip("bad referral")
        if position or referral:
            p.bills.append({"bill_key": key, "position": position, "referral": referral})
        for an in rec.get("annotations") or []:
            by = _person(an.get("by")) if isinstance(an, dict) else None
            try:
                a = desk_api.parse_annotation(an) if by else None
            except HTTPException:
                a = None
            if a is None:
                p.skip("bad annotation")
                continue
            try:
                aid = uuid.UUID(str(an.get("id")))
            except ValueError:
                aid = uuid.uuid4()
            p.annotations.append({"id": aid, "bill_key": key, "by": by, "at": _ts(an.get("at")), **a})
    return p


async def existing(conn: Any, org_id: str) -> int:
    """Rows the organization already holds in the desk tables."""
    n = 0
    for t in ("org_review_desks", "org_review_bills", "org_review_entries", "org_review_annotations"):
        n += await conn.fetchval(f"SELECT count(*) FROM {t} WHERE org_id = $1", org_id)
    return n


async def apply(conn: Any, p: Plan) -> None:
    """Write a plan in one transaction. Refuses an organization that already
    has desk rows, so a second run never doubles or overwrites anything."""
    async with conn.transaction():
        if await existing(conn, p.org_id):
            raise RuntimeError("this organization already has review desk rows; nothing written")
        await conn.execute(
            "INSERT INTO org_review_desks (org_id, session_code, bill_types, lanes, sections) VALUES ($1, $2, $3::jsonb, $4::jsonb, $5::jsonb)",
            p.org_id, p.desk["session"], json.dumps(p.desk["billTypes"]), json.dumps(p.desk["lanes"]),
            None if p.desk["sections"] is None else json.dumps(p.desk["sections"]),
        )
        for e in p.entries:
            await conn.execute(
                """
                INSERT INTO org_review_entries
                    (org_id, bill_key, user_id, by_name, status, recommendation, note, sections, refer_kind, seen_action_at, created_at, updated_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, COALESCE($11, now()), COALESCE($11, now()))
                """,
                p.org_id, e["bill_key"], e["user_id"], e["by_name"], e["status"], e["recommendation"], e["note"],
                None if e["sections"] is None else json.dumps(e["sections"]), e["referKind"], e["seenActionAt"], e["at"],
            )
        for b in p.bills:
            await conn.execute(
                "INSERT INTO org_review_bills (org_id, bill_key, position, referral) VALUES ($1, $2, $3::jsonb, $4::jsonb)",
                p.org_id, b["bill_key"], None if b["position"] is None else json.dumps(b["position"]),
                None if b["referral"] is None else json.dumps(b["referral"]),
            )
        for a in p.annotations:
            await conn.execute(
                """
                INSERT INTO org_review_annotations
                    (id, org_id, bill_key, doc_id, start_block, start_offset, end_block, end_offset, quote, comment, user_id, by_name, created_at)
                VALUES ($1, $2, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, COALESCE($13, now()))
                """,
                a["id"], p.org_id, a["bill_key"], a["docId"], a["start"][0], a["start"][1], a["end"][0], a["end"][1],
                a["quote"], a["comment"], a["by"]["userId"], a["by"]["name"], a["at"],
            )
