"""Tests for Phase 2 data-loss guardrails:
- BEFORE DELETE trigger populating tenant_row_archive
- scripts/restore_from_archive.py dry-run + apply (cache-busting updated_at/revision, preserved subscription created_at)
- Server-side delete velocity circuit breaker (429 bulk_delete_blocked + audit + alert)
- X-SG-Delete-Reason enforcement toggle (409 delete_reason_required)
- data_watchdog.run_pass() anomaly detection, cooldown, and 90-day archive prune
"""

from __future__ import annotations

import importlib.util
import uuid
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from legtrack_platform import delete_guard, org_audit
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import Settings
from legtrack_platform.db import get_session
from legtrack_platform.main import app
from legtrack_platform.workers import data_watchdog

# Load restore_from_archive helper directly from scripts/.
_RESTORE_PATH = Path(__file__).resolve().parents[1] / "scripts" / "restore_from_archive.py"
_spec = importlib.util.spec_from_file_location("restore_from_archive", _RESTORE_PATH)
assert _spec and _spec.loader
_restore_mod = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(_restore_mod)
restore_from_archive = _restore_mod.restore_from_archive


def _org_client(db: AsyncSession, *, user_id: str, org_id: str, role: str = "org:admin") -> TestClient:
    async def _claims():
        return {"sub": user_id, "org_id": org_id, "org_role": role}

    async def _db():
        yield db

    app.dependency_overrides[get_clerk_claims] = _claims
    app.dependency_overrides[get_session] = _db
    return TestClient(app)


@pytest.mark.asyncio
async def test_before_delete_trigger_archives_and_restores_watchlists(db: AsyncSession) -> None:
    org_id = f"org_grd_{uuid.uuid4().hex[:8]}"
    tk = f"org:{org_id}"
    actor = f"user_{uuid.uuid4().hex[:8]}"
    old_ts = datetime(2026, 12, 1, 12, 0, 0, tzinfo=UTC)
    sub_id = uuid.uuid4()

    await db.execute(
        text(
            "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label, app_state, created_at, updated_at) "
            "VALUES (:tk, 'my-list-1', 'Campus Finance', CAST(:app AS jsonb), :ts, :ts)"
        ),
        {"tk": tk, "app": '{"v": 1, "list": {"id": "my-list-1", "name": "Campus Finance"}}', "ts": old_ts},
    )
    await db.execute(
        text(
            "INSERT INTO tenant_watch_subscriptions "
            "(id, tenant_key, watchlist_id, item_type, jurisdiction, topic_terms, label, created_at, updated_at) "
            "VALUES (:id, :tk, 'my-list-1', 'topic', 'AR', '[\"tuition\"]'::jsonb, 'Tuition', :ts, :ts)"
        ),
        {"id": sub_id, "tk": tk, "ts": old_ts},
    )
    await db.execute(
        text(
            "INSERT INTO tenant_watch_group_alerts (tenant_key, watchlist_id, mode, stages, campuses, excluded) "
            "VALUES (:tk, 'my-list-1', 'stages', ARRAY['amended'], ARRAY[]::text[], ARRAY[]::text[])"
        ),
        {"tk": tk},
    )
    await db.execute(
        text(
            "INSERT INTO org_saved_reports (tenant_key, report_id, doc, revision, created_by, updated_by) "
            "VALUES (:tk, 'rpt-1', CAST(:doc AS jsonb), 3, :u, :u)"
        ),
        {"tk": tk, "doc": '{"id": "rpt-1", "title": "Weekly Brief"}', "u": actor},
    )

    since = datetime.now(UTC) - timedelta(seconds=5)
    await delete_guard.set_archive_context(db, actor_id=actor, delete_reason="manual")
    await db.execute(text("DELETE FROM tenant_watch_subscriptions WHERE tenant_key = :tk"), {"tk": tk})
    await db.execute(text("DELETE FROM tenant_watch_group_alerts WHERE tenant_key = :tk"), {"tk": tk})
    await db.execute(text("DELETE FROM tenant_watch_groups WHERE tenant_key = :tk"), {"tk": tk})
    await db.execute(text("DELETE FROM org_saved_reports WHERE tenant_key = :tk"), {"tk": tk})

    archived = (
        await db.execute(
            text("SELECT table_name, actor_id, delete_reason FROM tenant_row_archive WHERE tenant_key = :tk"),
            {"tk": tk},
        )
    ).mappings().all()
    assert {r["table_name"] for r in archived} == {
        "tenant_watch_groups",
        "tenant_watch_subscriptions",
        "tenant_watch_group_alerts",
        "org_saved_reports",
    }
    assert all(r["actor_id"] == actor and r["delete_reason"] == "manual" for r in archived)

    dry = await restore_from_archive(db, tenant_key=tk, since=since, apply=False)
    assert dry == {
        "tenant_watch_groups": 1,
        "tenant_watch_subscriptions": 1,
        "tenant_watch_group_alerts": 1,
        "org_saved_reports": 1,
    }

    applied = await restore_from_archive(db, tenant_key=tk, since=since, apply=True)
    assert applied == dry

    grp = (
        await db.execute(
            text("SELECT label, updated_at FROM tenant_watch_groups WHERE tenant_key = :tk AND watchlist_id = 'my-list-1'"),
            {"tk": tk},
        )
    ).mappings().one()
    assert grp["label"] == "Campus Finance"
    assert grp["updated_at"] > old_ts

    sub = (
        await db.execute(
            text("SELECT id, created_at FROM tenant_watch_subscriptions WHERE tenant_key = :tk"),
            {"tk": tk},
        )
    ).mappings().one()
    assert sub["id"] == sub_id
    assert sub["created_at"] == old_ts

    rep = (
        await db.execute(
            text("SELECT revision FROM org_saved_reports WHERE tenant_key = :tk AND report_id = 'rpt-1'"),
            {"tk": tk},
        )
    ).mappings().one()
    assert rep["revision"] == 4


@pytest.mark.asyncio
async def test_delete_circuit_breaker_blocks_burst_and_sends_alert(db: AsyncSession) -> None:
    org_id = f"org_brk_{uuid.uuid4().hex[:8]}"
    tk = f"org:{org_id}"
    actor = f"user_{uuid.uuid4().hex[:8]}"
    sent: list[dict] = []

    async def fake_post(settings, to, subject, text_body, html_body, idem):
        sent.append({"to": to, "subject": subject, "text": text_body})
        return "msg_1"

    # Seed 5 watch lists and 3 recent list.delete audit rows within 10s.
    for i in range(5):
        await db.execute(
            text("INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label) VALUES (:tk, :lid, :lbl)"),
            {"tk": tk, "lid": f"my-l{i}", "lbl": f"List {i}"},
        )
    for i in range(delete_guard.LIST_LIMIT_10S):
        await org_audit.record(
            db, tk, actor, "list.delete", role="admin", object_type="list", object_id=f"my-old{i}"
        )

    cfg = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_guardrails_test",
        resend_api_key="re_test_key",
        ops_alert_email="ops@stategov.io",
        delete_guard_enabled=True,
    )
    with pytest.raises(Exception) as exc:
        await delete_guard.guard_org_delete(
            db,
            tenant_key=tk,
            actor_id=actor,
            actor_role="admin",
            action="list.delete",
            object_type="list",
            object_id="my-l4",
            remaining_before=5,
            settings=cfg,
            post=fake_post,
        )
    assert getattr(exc.value, "status_code", None) == 429
    assert exc.value.detail["code"] == "bulk_delete_blocked"
    assert len(sent) == 1
    assert "RED ALERT" in sent[0]["subject"]

    blocked_rows = int(
        (
            await db.execute(
                text("SELECT count(*) FROM org_audit_events WHERE tenant_key = :tk AND action = 'guard.bulk_delete_blocked'"),
                {"tk": tk},
            )
        ).scalar_one()
    )
    assert blocked_rows == 1


@pytest.mark.asyncio
async def test_delete_reason_header_enforced_when_enabled(db: AsyncSession) -> None:
    org_id = f"org_hdr_{uuid.uuid4().hex[:8]}"
    tk = f"org:{org_id}"
    actor = f"user_{uuid.uuid4().hex[:8]}"
    cfg = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_guardrails_test",
        require_delete_reason_header=True,
    )
    with pytest.raises(Exception) as exc:
        await delete_guard.guard_org_delete(
            db,
            tenant_key=tk,
            actor_id=actor,
            actor_role="admin",
            action="list.delete",
            object_type="list",
            object_id="my-l1",
            settings=cfg,
        )
    assert getattr(exc.value, "status_code", None) == 409
    assert exc.value.detail["code"] == "delete_reason_required"


@pytest.mark.asyncio
async def test_data_watchdog_alerts_on_drop_and_prunes_old_archive(db: AsyncSession) -> None:
    org_id = f"org_wd_{uuid.uuid4().hex[:8]}"
    tk = f"org:{org_id}"
    sent: list[dict] = []

    async def fake_post(settings, to, subject, text_body, html_body, idem):
        sent.append({"to": to, "subject": subject, "text": text_body})
        return "msg_wd"

    await db.execute(
        text("INSERT INTO org_profiles (tenant_key, name) VALUES (:tk, 'Test Campus System')"),
        {"tk": tk},
    )
    for i in range(4):
        await db.execute(
            text("INSERT INTO tenant_watch_groups (tenant_key, watchlist_id, label) VALUES (:tk, :lid, :lbl)"),
            {"tk": tk, "lid": f"my-wd{i}", "lbl": f"Watch {i}"},
        )
    # Seed an expired >90d archive row to verify retention cleanup.
    await db.execute(
        text(
            "INSERT INTO tenant_row_archive (archived_at, table_name, tenant_key, row_data) "
            "VALUES (:old, 'tenant_watch_groups', :tk, '{}'::jsonb)"
        ),
        {"old": datetime.now(UTC) - timedelta(days=95), "tk": tk},
    )

    cfg = Settings(
        database_url="postgresql+asyncpg://postgres:postgres@localhost:5433/legtrack_guardrails_test",
        resend_api_key="re_test_key",
        ops_alert_email="ops@stategov.io",
        data_watchdog_enabled=True,
    )
    t0 = datetime.now(UTC)
    r1 = await data_watchdog.run_pass(db, settings=cfg, now=t0, post=fake_post)
    assert r1["alerted"] == []
    assert r1["archive_pruned"] >= 1
    assert sent == []

    # Wipe all 4 watch lists (triggering BEFORE DELETE archive).
    await db.execute(text("DELETE FROM tenant_watch_groups WHERE tenant_key = :tk"), {"tk": tk})

    r2 = await data_watchdog.run_pass(db, settings=cfg, now=t0 + timedelta(minutes=5), post=fake_post)
    assert tk in r2["alerted"]
    assert len(sent) == 1
    assert "Test Campus System" in sent[0]["subject"]
    assert "restore_from_archive.py" in sent[0]["text"]

    # Immediate re-run inside 30-min cooldown does not re-alert.
    r3 = await data_watchdog.run_pass(db, settings=cfg, now=t0 + timedelta(minutes=10), post=fake_post)
    assert tk not in r3["alerted"]
    assert len(sent) == 1
