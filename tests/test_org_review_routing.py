"""Review desk routing from canonical bill content, scoped to the active organization."""

import pytest
from sqlalchemy import delete

from legtrack_platform import account_purge, org_audit, org_export
from legtrack_platform.models import Bill, BillCodeCitation, BillSummary, BillVersion, Session
from legtrack_platform.org_review_routing import match_routing_rules
from tests.test_org_review import ADMIN, READER, _org, as_caller  # noqa: F401

DESK = "/api/org/review"
RULES = f"{DESK}/routing-rules"


def rule(kind="keyword", value="tax", target="finance", target_type="section"):
    return {
        "match_type": kind,
        "match_value": value,
        "target_type": target_type,
        "target_value": target,
    }


@pytest.mark.parametrize(
    ("kind", "value", "bill", "expected"),
    [
        ("subject", "Taxation", {"subjects": ["TAXATION"]}, True),
        ("subject", "labor", {"subjects": ["laboratory"]}, False),
        ("code_title", "2", {"code_citations": ["26-51-201"]}, False),
        ("code_title", "26", {"code_citations": ["26-51-201"]}, True),
        ("code_title", "26-51", {"code_citations": ["26-51-201"]}, True),
        ("code_title", "26-5", {"code_citations": ["26-51-201"]}, False),
        ("keyword", "tax", {"short_title": "An income TAX."}, True),
        ("keyword", "tax", {"title": "Taxis and taxation"}, False),
        ("keyword", "tax", {"plain_caption": "Sales tax"}, True),
        ("keyword", "tax", {"summary": "Defers tax payments."}, True),
        ("keyword", "a.b", {"title": "acb"}, False),
        ("keyword", "income tax", {"title": "income", "summary": "tax"}, False),
    ],
)
def test_matches_bill_content(kind, value, bill, expected):
    candidate = rule(kind, value)
    assert match_routing_rules(bill, [candidate]) == ([candidate] if expected else [])


def test_all_matching_rules_once_in_order():
    rules = [rule("code_title", "26"), rule("subject", "taxation"), rule()]
    bill = {
        "code_citations": ["26-51-201", "26-51-202"],
        "subjects": ["Taxation"],
        "title": "Tax on tax",
    }
    assert match_routing_rules(bill, rules) == rules


async def test_digit_lanes_config_and_audit(as_caller, db):  # noqa: F811
    org = _org()
    c = as_caller(READER, org, "org:member")
    initial = c.get(DESK).json()
    assert initial["config"]["digit_lanes_enabled"] is False
    assert initial["routing_rules"] == []
    path = f"{DESK}/config"
    assert c.put(path, json={"digit_lanes_enabled": True}).status_code == 403
    c = as_caller(ADMIN, org, "org:admin")
    assert c.put(path, json={"digit_lanes_enabled": "false"}).status_code == 400
    assert c.put(path, json={"digit_lanes_enabled": True}).json()["config"]["digit_lanes_enabled"]
    legacy = {k: initial["config"][k] for k in ("session", "billTypes", "lanes")}
    assert c.put(path, json={"config": legacy}).json()["config"]["digit_lanes_enabled"]
    assert c.get(DESK).json()["config"]["digit_lanes_enabled"]
    assert c.put(path, json={"config": {**legacy, "digit_lanes_enabled": False}}).status_code == 200
    assert c.get(DESK).json()["config"]["digit_lanes_enabled"] is False
    events = await org_audit.read_events(db, f"org:{org}", action="desk.config.set")
    assert [
        e["detail"]["digit_lanes_enabled"] for e in events if "digit_lanes_enabled" in e["detail"]
    ] == [False, True]


@pytest.mark.parametrize(
    "invalid",
    [
        {},
        rule("author"),
        rule(value=" \t "),
        rule("subject", "unknown"),
        rule("code_title", "26-51-201"),
        rule(target="  "),
        rule(target_type="user"),
    ],
)
def test_invalid_rule(as_caller, invalid):  # noqa: F811
    c = as_caller(ADMIN, _org(), "org:admin")
    assert c.post(RULES, json=invalid).status_code == 422
    assert c.get(DESK).json()["routing_rules"] == []


async def test_rules_roles_tenant_isolation_export_purge_and_audit(as_caller, db):  # noqa: F811
    org, other = _org(), _org()
    c = as_caller(READER, org, "org:viewer")
    assert c.post(RULES, json=rule()).status_code == 403
    c = as_caller(READER, org, "org:editor")
    response = c.post(RULES, json=rule(value=" income tax "))
    assert response.status_code == 201, response.text
    created = response.json()
    assert created["match_value"] == "income tax"
    path = f"{RULES}/{created['id']}"
    assert c.get(DESK).json()["routing_rules"] == [created]
    duplicate = c.post(RULES, json=rule(value="INCOME TAX", target="Finance"))
    assert duplicate.status_code == 409
    assert duplicate.json() == {"code": "duplicate_routing_rule"}
    c = as_caller(ADMIN, other, "org:admin")
    assert c.get(DESK).json()["routing_rules"] == []
    assert c.delete(path).status_code == 404
    other_rule = c.post(RULES, json=rule(value="income tax"))
    assert other_rule.status_code == 201

    data = await org_export.export_workspace(db, f"org:{org}")
    (exported,) = data["review_desk_routing_rules"]
    assert (exported["id"], exported["created_by"]) == (created["id"], READER)
    assert as_caller(READER, org, "org:viewer").delete(path).status_code == 403
    c = as_caller(READER, org, "org:editor")
    assert c.delete(path).json() == {"ok": True}
    assert c.delete(path).status_code == 404
    assert c.get(DESK).json()["routing_rules"] == []
    events = await org_audit.read_events(db, f"org:{org}", action="desk.routing_rule")
    assert [(e["action"], e["object_id"], e["actor_id"]) for e in events] == [
        ("desk.routing_rule.delete", created["id"], READER),
        ("desk.routing_rule.set", created["id"], READER),
    ]
    assert c.post(RULES, json=rule()).status_code == 201
    deleted = await account_purge.purge_clerk_org(db, org)
    await db.commit()
    assert deleted["org_review_routing_rules"] == 1
    assert c.get(DESK).json()["routing_rules"] == []
    c = as_caller(ADMIN, other, "org:admin")
    assert c.get(DESK).json()["routing_rules"] == [other_rule.json()]


@pytest.fixture
async def routing_session(db):
    session = Session(
        code="2098S7", year=2098, session_type="special", name="Routing test", jurisdiction="AR"
    )
    bill = Bill(
        session=session,
        bill_id="HB1",
        chamber="H",
        bill_type="HB",
        bill_number=1,
        title="Taxi rules",
        subjects=["transportation"],
    )
    version = BillVersion(bill=bill, version_label="Filed")
    db.add_all(
        [
            version,
            Bill(
                session=session,
                bill_id="HR2",
                chamber="H",
                bill_type="HR",
                bill_number=2,
                title="Tax",
                subjects=["transportation"],
            ),
        ]
    )
    await db.flush()
    db.add(
        BillSummary(
            bill_id=bill.id,
            bill_version_id=version.id,
            sentences=[{"text": "Collect a tax."}],
            source_sha256="a" * 64,
            prompt_version="test",
            status="ok",
        )
    )
    for section in ("201", "202"):
        db.add(
            BillCodeCitation(
                bill_id=bill.id,
                bill_version_id=version.id,
                title="26",
                chapter="51",
                section=section,
                citation=f"26-51-{section}",
                action_verb="amends",
            )
        )
    await db.commit()
    try:
        yield session
    finally:
        await db.execute(delete(Session).where(Session.id == session.id))
        await db.commit()


async def test_live_counts_queue_and_report(as_caller, db, routing_session):  # noqa: F811
    org = _org()
    c = as_caller(ADMIN, org, "org:admin")
    session = routing_session.code
    c.put(f"{DESK}/config", json={"session": session}).raise_for_status()
    c.put(
        f"{DESK}/sections", json={"sections": [{"id": "finance", "name": "Finance"}]}
    ).raise_for_status()
    c.put(f"{DESK}/bills/{session}/HB1/referral", json={"sections": ["finance"]}).raise_for_status()
    candidates = [
        rule("subject", "Transportation"),
        rule("code_title", "26-51", "Sue", "analyst"),
        rule(),
    ]
    matches = []
    for candidate in candidates:
        resp = c.post(RULES, json=candidate)
        assert resp.status_code == 201, resp.text
        created = resp.json()
        assert created.pop("match_count") == 1
        matches.append(created)
    queue = c.get(f"{DESK}/queue").json()["bills"]
    assert [(row["billId"], row["matched_routes"]) for row in queue] == [("HB1", matches)]
    (reported,) = c.get(f"{DESK}/sections/finance/report").json()["bills"]
    assert reported["matched_routes"] == matches
    db.add(
        Bill(
            session=routing_session,
            bill_id="HB3",
            chamber="H",
            bill_type="HB",
            bill_number=3,
            title="Licensing",
            subtitle="An income tax",
        )
    )
    await db.commit()
    counts = c.get(DESK).json()["routing_rules"]
    assert [r["match_count"] for r in counts] == [1, 1, 2]
    assert c.get(f"{DESK}/queue?digit=3").json()["bills"][0]["matched_routes"] == [matches[-1]]
    c = as_caller(READER, _org(), "org:viewer")
    assert all(
        b["matched_routes"] == [] for b in c.get(f"{DESK}/queue?session={session}").json()["bills"]
    )


async def test_audit_failure_rolls_back_writes(as_caller, monkeypatch):  # noqa: F811
    c = as_caller(ADMIN, _org(), "org:admin")
    created = c.post(RULES, json=rule())
    assert created.status_code == 201

    async def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(org_audit, "record", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        c.post(RULES, json=rule(target="finance2"))
    with pytest.raises(RuntimeError, match="audit unavailable"):
        c.delete(f"{RULES}/{created.json()['id']}")
    assert c.get(DESK).json()["routing_rules"] == [created.json()]


@pytest.fixture
async def prod_shaped_session(db):
    """Bills shaped as the Arkansas ingester stores them, plus one legacy row."""
    session = Session(
        code="2097S3", year=2097, session_type="special", name="Bill type test", jurisdiction="AR"
    )
    rows = [
        ("HB1015", "H", "B", 1015, "Income tax relief"),
        ("SB10", "S", "B", 10, "Sales tax holiday"),
        ("HJR1001", "H", "JR", 1001, "A tax amendment"),
        ("SR5", "S", "R", 5, "Tax day"),
        ("HB2", "H", "HB", 2, "Property tax"),  # legacy shape
        ("HB3", "H", "B", 3, "Fishing licenses"),
    ]
    db.add_all(
        [
            Bill(
                session=session,
                bill_id=bill_id,
                chamber=chamber,
                bill_type=kind,
                bill_number=number,
                title=title,
            )
            for bill_id, chamber, kind, number, title in rows
        ]
    )
    await db.commit()
    try:
        yield session
    finally:
        await db.execute(delete(Session).where(Session.id == session.id))
        await db.commit()


async def test_counts_match_chamber_and_measure_type(as_caller, prod_shaped_session):  # noqa: F811
    c = as_caller(ADMIN, _org(), "org:admin")
    session = prod_shaped_session.code
    c.put(f"{DESK}/config", json={"session": session}).raise_for_status()
    created = c.post(RULES, json=rule())
    assert created.status_code == 201, created.text
    # Default types HB and SB: HB1015, SB10 and the legacy HB2.
    assert created.json()["match_count"] == 3
    queue = {b["billId"]: b["matched_routes"] for b in c.get(f"{DESK}/queue").json()["bills"]}
    assert set(queue) == {"HB2", "HB3", "HB1015", "SB10"}
    assert [r["id"] for r in queue["HB1015"]] == [created.json()["id"]]
    assert queue["HB3"] == []

    lanes = [{"digit": d, "reviewer": {"label": "[Reviewer]"}} for d in range(10)]
    for bill_types, expected in [
        (["HB"], 2),
        (["SB"], 1),
        (["HJR"], 1),
        (["HJR", "SR"], 2),
        (["SJR", "HR"], 0),
        (["HB", "SB", "HJR", "SR"], 5),
    ]:
        r = c.put(
            f"{DESK}/config",
            json={"config": {"session": session, "billTypes": bill_types, "lanes": lanes}},
        )
        assert r.status_code == 200, r.text
        (counted,) = c.get(DESK).json()["routing_rules"]
        assert counted["match_count"] == expected, bill_types
