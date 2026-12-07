"""Full real-archive rehearsal, ONLY a socket-only disposable local database.

Requires local full migrations first. All seeded records and test mutations roll
back. No FTP, production connection, notification send, or commit is performed.
"""

import asyncio
import json
import os
import re
from datetime import datetime
from pathlib import Path
from uuid import UUID, uuid4

from sqlalchemy import insert, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

from legtrack_platform.models import Bill, BillAction, Session
from legtrack_platform.workers.alert_events import emit_action_added_events
from legtrack_platform.workers.ar_archive_recovery import insert_missing_archive, plan_archive
from legtrack_platform.workers.arkleg_ingester import _decode, _ingest_bill_actions


async def run():
    socket = Path(os.environ["AR_ARCHIVE_VALIDATION_SOCKET"]).resolve()
    assert str(socket).startswith("/private/tmp/stategov-ar-archive-") and socket.is_dir()
    source = Path(os.environ["AR_ARCHIVE_SOURCE_DIR"])
    bills = json.loads(Path(os.environ["AR_ARCHIVE_BILLS_JSON"]).read_text())
    actions = (source / "ChamberActions.txt").read_bytes()
    measures = (source / "LegislativeMeasures.txt").read_bytes()
    plan = plan_archive(
        actions,
        measures,
        bills,
        expected_actions_sha256=os.environ["AR_ARCHIVE_ACTION_SHA256"],
        expected_measures_sha256=os.environ["AR_ARCHIVE_MEASURES_SHA256"],
    )
    report = dict(plan["summary"])
    engine = create_async_engine(
        "postgresql+asyncpg:///ar_archive_test",
        connect_args={
            "host": str(socket),
            "port": 55489,
            "server_settings": {"statement_timeout": "120000", "lock_timeout": "3000"},
        },
    )
    try:
        async with AsyncSession(engine) as db:

            async def scalar(sql):
                return (await db.execute(text(sql))).scalar_one()

            assert await scalar("SHOW listen_addresses") == ""
            assert await scalar("SELECT count(*) FROM bills") == 0
            assert (
                await scalar("SELECT version_num FROM alembic_version")
                == "0046_ar_action_import_baselines"
            )
            sessions = {b["session_code"]: UUID(b["session_id"]) for b in bills}
            for code, sid in sessions.items():
                await db.execute(
                    insert(Session).values(
                        id=sid,
                        code=code,
                        jurisdiction="AR",
                        name="Local archive rehearsal",
                        year=int(code[:4]),
                        session_type="regular",
                    )
                )
            seeded = []
            for b in bills:
                kind, number = re.fullmatch(r"([A-Z]+)([0-9]+)", b["bill_id"]).groups()
                seeded.append(
                    dict(
                        id=UUID(b["id"]),
                        bill_id=b["bill_id"],
                        session_id=UUID(b["session_id"]),
                        chamber=kind[0],
                        bill_type=kind,
                        bill_number=int(number),
                        status=b["status"],
                        disposition=b["disposition"],
                        last_action_date=datetime.fromisoformat(b["last_action_date"])
                        if b["last_action_date"]
                        else None,
                    )
                )
            await db.execute(insert(Bill), seeded)
            ms_session, ms_bill, ms_action = uuid4(), uuid4(), uuid4()
            await db.execute(
                insert(Session).values(
                    id=ms_session,
                    code="MS2026",
                    jurisdiction="MS",
                    name="Synthetic MS preservation",
                    year=2026,
                    session_type="regular",
                )
            )
            await db.execute(
                insert(Bill).values(
                    id=ms_bill,
                    session_id=ms_session,
                    bill_id="HB999999",
                    chamber="H",
                    bill_type="HB",
                    bill_number=999999,
                )
            )
            await db.execute(
                insert(BillAction).values(
                    id=ms_action,
                    bill_id=ms_bill,
                    action_date=datetime.fromisoformat("2026-01-01T12:00:00+00:00"),
                    action_description="Synthetic MS sentinel",
                    sequence=0,
                )
            )
            uid = uuid4()
            await db.execute(
                text("INSERT INTO users(id,clerk_user_id,email_enabled) VALUES (:id,:clerk,false)"),
                {"id": uid, "clerk": "synthetic-archive-" + str(uid)},
            )
            await db.execute(
                text("INSERT INTO tracked_bills(user_id,bill_id) SELECT :id,id FROM bills"),
                {"id": uid},
            )
            metadata_sql = (
                "SELECT md5(string_agg(row_to_json(b)::text,'' ORDER BY b.id)) FROM bills b"
            )
            before = await scalar(metadata_sql)
            assert await insert_missing_archive(
                db,
                plan,
                source_uri="arkleg-ftps:/Assembly/2025/2026F/SessionInformation/ChamberActions.txt",
            ) == len(plan["rows"])
            assert await scalar(metadata_sql) == before
            assert await scalar("SELECT count(*) FROM bill_action_import_baselines") == len(
                plan["rows"]
            )
            # Existing synthetic MS action is the ONLY unsuppressed event.
            assert await emit_action_added_events(db) == 1
            assert await emit_action_added_events(db) == 0
            report["recovery_action_alerts"] = 0
            report["metadata_preserved"] = True
            try:
                await insert_missing_archive(
                    db,
                    plan,
                    source_uri="arkleg-ftps:/Assembly/2025/2026F/SessionInformation/ChamberActions.txt",
                )
            except ValueError:
                report["repeat_import_refused_without_writes"] = True
            else:
                raise AssertionError("Recovery overwrote existing history")
            index = {"_session_codes": sessions}
            index.update({(UUID(b["session_id"]), b["bill_id"]): UUID(b["id"]) for b in bills})

            async def ids():
                return set(
                    (
                        await db.execute(
                            text(
                                "SELECT a.id FROM bill_actions a JOIN bills b ON b.id=a.bill_id JOIN sessions s ON s.id=b.session_id WHERE s.jurisdiction='AR'"
                            )
                        )
                    ).scalars()
                )

            original = await ids()
            await _ingest_bill_actions(db, _decode(actions), index)
            assert await ids() == original
            assert await emit_action_added_events(db) == 0
            await _ingest_bill_actions(db, _decode(actions), index)
            assert await ids() == original
            assert await emit_action_added_events(db) == 0
            report["two_normal_replays_preserve_ids_and_suppression"] = True
            assert (
                await scalar(
                    "SELECT count(*) FROM bill_actions a JOIN bills b ON b.id=a.bill_id JOIN sessions s ON s.id=b.session_id WHERE s.jurisdiction='MS'"
                )
                == 1
            )
            # A genuinely new action still creates exactly one event.
            lines = _decode(actions).splitlines()
            fields = lines[0].split("|")
            fields[6] = "Synthetic new action for notification regression"
            await _ingest_bill_actions(db, _decode(actions) + "\n" + "|".join(fields), index)
            assert await emit_action_added_events(db) == 1
            assert await emit_action_added_events(db) == 0
            report["one_new_action_one_event"] = True
            await db.rollback()
            assert await scalar("SELECT count(*) FROM bills") == 0
            report["all_mutations_rolled_back"] = True
        report["passed"] = True
        print(json.dumps(report, indent=2))
    finally:
        await engine.dispose()


if __name__ == "__main__":
    asyncio.run(run())
