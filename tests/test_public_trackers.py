"""Publish and read a tenant's watch list through the real routes and PostgreSQL."""

from datetime import datetime
from uuid import uuid4

import asyncpg
import pytest
from fastapi import Response
from sqlalchemy import text

from legtrack_platform import account_purge, org_audit, org_export
from legtrack_platform.api.public_trackers import public_tracker
from legtrack_platform.auth import get_clerk_claims
from legtrack_platform.config import get_settings
from legtrack_platform.main import app
from tests.conftest import TEST_DB_DSN
from tests.test_org_audit import as_member  # noqa: F401

ADMIN = "/api/org/public-trackers"
PUBLIC = "/api/public/trackers"
DENIED = {"code": "entitlement_required", "feature": "public_tracker"}


@pytest.fixture
async def conn():
    connection = await asyncpg.connect(TEST_DB_DSN)
    try:
        yield connection
    finally:
        await connection.close()


@pytest.fixture
async def publication(conn, monkeypatch):
    slug = "association-" + uuid4().hex
    org = "org_" + slug
    tenant = "org:" + org
    await conn.execute(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id) VALUES ($1, 'agenda')", tenant
    )
    monkeypatch.setattr(get_settings(), "public_tracker_tenants", {tenant})
    body = dict(
        org_slug=slug,
        slug="2027-bills",
        organization_name="Municipal Association",
        title="Municipal Tracker",
        watch_list_id="agenda",
    )
    return org, tenant, body, f"{PUBLIC}/{slug}/2027-bills"


def create(client, body):
    response = client.post(ADMIN, json=body)
    assert response.status_code == 201, response.text
    return response.json()


async def test_lifecycle_export_and_audit(publication, as_member, conn, db):  # noqa: F811
    org, tenant, body, url = publication
    client = as_member("user_publisher", org, "org:admin")
    tracker = create(client, body)
    edit = f"{ADMIN}/{tracker['id']}"
    assert client.post(ADMIN, json=body).status_code == 409
    assert client.patch(edit, json={"watch_list_id": "missing"}).status_code == 422
    for changes in ({}, {"enabled": None}, {"slug": "replace-address"}, {"title": "  "}):
        assert client.patch(edit, json=changes).status_code == 422
    await conn.execute(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id) VALUES ($1, 'other')", tenant
    )
    changed = client.patch(
        edit,
        json={
            "title": "New title",
            "enabled": False,
            "watch_list_id": "other",
            "show_positions": False,
        },
    )
    assert changed.status_code == 200
    assert datetime.fromisoformat(changed.json()["published_at"]) > datetime.fromisoformat(
        tracker["published_at"]
    )
    assert client.get(url).status_code == 404
    listed = as_member("reader", org, "org:viewer").get(ADMIN)
    assert listed.headers["cache-control"] == "private, no-store"
    assert listed.json()["trackers"] == [changed.json()]
    exported = (await org_export.export_workspace(db, tenant))["public_trackers"]
    assert [(row["id"], row["title"], row["watch_list_id"]) for row in exported] == [
        (tracker["id"], "New title", "other")
    ]
    client = as_member("user_publisher", org, "org:admin")
    assert client.patch(edit, json={"enabled": True}).status_code == 200
    assert client.get(url).json()["categories"] == []
    assert client.delete(edit).status_code == 204
    assert client.get(url).status_code == 404
    assert client.delete(edit).status_code == 404
    events = await conn.fetch(
        "SELECT action, actor_id, object_id FROM org_audit_events WHERE tenant_key=$1 ORDER BY id",
        tenant,
    )
    assert [tuple(e) for e in events] == [
        ("public_tracker." + action, "user_publisher", tracker["id"])
        for action in ("created", "updated", "updated", "deleted")
    ]


@pytest.mark.parametrize(
    ("field", "bad"),
    [
        ("org_slug", "demo"),
        ("org_slug", "MixedCase"),
        ("org_slug", "a--b"),
        ("slug", ""),
        ("slug", "-bad"),
        ("slug", "trailing-"),
        ("slug", "a/b"),
        ("slug", "new\n"),
    ],
)
def test_invalid_slug(publication, as_member, field, bad):  # noqa: F811
    org, _, body, _ = publication
    client = as_member("admin", org, "org:admin")
    assert client.post(ADMIN, json={**body, field: bad}).status_code == 422


async def test_entitlement_grant_and_revocation(publication, as_member, conn, monkeypatch):  # noqa: F811
    org, tenant, body, url = publication
    client = as_member("admin", org, "org:admin")
    monkeypatch.setattr(get_settings(), "public_tracker_tenants", set())
    refused = client.post(ADMIN, json=body)
    assert (refused.status_code, refused.json()) == (403, DENIED)
    tid = await conn.fetchval(
        "INSERT INTO tenants (id, clerk_org_id, name) VALUES (gen_random_uuid(), $1, 'Firm') RETURNING id",
        org,
    )
    await conn.execute(
        "INSERT INTO org_modules (id, tenant_id, module_name, enabled) VALUES (gen_random_uuid(), $1, 'public_tracker', true)",
        tid,
    )
    tracker = create(client, body)
    edit = f"{ADMIN}/{tracker['id']}"
    assert client.get(url).status_code == 200
    monkeypatch.setattr(get_settings(), "public_tracker_tenants", {tenant})
    await conn.execute("UPDATE org_modules SET enabled=false WHERE tenant_id=$1", tid)
    for refused in (client.post(ADMIN, json=body), client.patch(edit, json={"enabled": True})):
        assert (refused.status_code, refused.json()) == (403, DENIED)
    revoked = client.get(url)
    unknown = client.get(url + "-missing")
    assert revoked.status_code == unknown.status_code == 404
    assert revoked.json() == unknown.json()
    assert revoked.headers["cache-control"] == "private, no-store"
    assert client.get(ADMIN).status_code == 200
    assert client.delete(edit).status_code == 204


async def test_role_and_tenant_boundaries(publication, as_member, conn, monkeypatch):  # noqa: F811
    org, tenant, body, url = publication
    client = as_member("admin", org, "org:admin")
    tracker = create(client, body)
    edit = f"{ADMIN}/{tracker['id']}"
    caller = as_member("member", org)
    assert caller.post(ADMIN, json=body).status_code == 403
    assert caller.patch(edit, json={"enabled": False}).status_code == 403
    assert caller.delete(edit).status_code == 403
    personal = as_member("solo")
    assert personal.get(ADMIN).status_code == 403
    assert personal.post(ADMIN, json=body).status_code == 403
    other = org + "_other"
    monkeypatch.setattr(get_settings(), "public_tracker_tenants", {tenant, "org:" + other})
    outsider = as_member("other-admin", other, "org:admin")
    assert outsider.get(ADMIN).json()["trackers"] == []
    assert outsider.patch(edit, json={"enabled": False}).status_code == 404
    assert outsider.delete(edit).status_code == 404
    assert outsider.post(ADMIN, json=body).status_code == 422
    await conn.execute(
        "INSERT INTO tenant_watch_groups (tenant_key, watchlist_id) VALUES ($1, 'agenda')",
        "org:" + other,
    )
    assert outsider.post(ADMIN, json=body).status_code == 409
    monkeypatch.delitem(app.dependency_overrides, get_clerk_claims)
    assert outsider.get(ADMIN).status_code == 401
    assert outsider.get(url).status_code == 200


async def seed_bills(conn, tenant):
    session = "tracker" + uuid4().hex[:10]
    sid = await conn.fetchval(
        "INSERT INTO sessions (id, code, year, session_type, name) VALUES (gen_random_uuid(), $1, 2027, 'regular', 'Tracker') RETURNING id",
        session,
    )
    ids = []
    for n, disposition, subjects in [
        (1, "pending", ["taxation", "banking"]),
        (2, "enacted", ["taxation"]),
        (3, "withdrawn", []),
        (4, "pending", []),
    ]:
        bid = await conn.fetchval(
            """
            INSERT INTO bills (id, session_id, bill_id, bill_number, chamber, bill_type, title, subtitle, status, disposition, subjects)
            VALUES (gen_random_uuid(), $1, $2, $3, 'H', 'HB', $4, 'Official short description', 'Passed House', $5, $6)
            RETURNING id
        """,
            sid,
            f"HB{n}",
            n,
            f"Official title {n}",
            disposition,
            subjects,
        )
        ids.append(bid)
        owner = tenant if n < 4 else tenant + "-other"
        await conn.execute(
            """
            INSERT INTO tenant_watch_subscriptions (id, tenant_key, watchlist_id, item_type, jurisdiction, bill_id, label)
            VALUES (gen_random_uuid(), $1, 'agenda', 'bill', 'AR', $2, 'PRIVATE-LABEL')
        """,
            owner,
            bid,
        )
    return session, ids


async def test_anonymous_snapshot_and_privacy(
    publication,
    as_member,  # noqa: F811
    conn,
    monkeypatch,
    test_user,
):
    org, tenant, body, url = publication
    client = as_member("publisher", org, "org:owner")
    session, ids = await seed_bills(conn, tenant)
    ref = f"bill:{session}:HB1"
    assert (
        client.put(
            f"/api/org/bills/{ref}",
            json={
                "position": "support",
                "review": {"whip_count": 15, "comments": "PRIVATE-REVIEW"},
            },
        ).status_code
        == 200
    )
    assert (
        client.put(
            "/api/org/notes/private",
            json={
                "bill_ref": ref,
                "body": "PRIVATE-NOTE",
                "visibility": "organization",
                "author_name": "PRIVATE-MEMBER",
            },
        ).status_code
        == 200
    )
    await conn.execute(
        'UPDATE tenant_watch_groups SET app_state=\'{"member":"member@example.com"}\' WHERE tenant_key=$1',
        tenant,
    )
    await conn.execute(
        "INSERT INTO org_bill_records (tenant_key, bill_ref, position) VALUES ($1, $2, 'oppose')",
        tenant + "-other",
        ref,
    )
    request_id = await conn.fetchval(
        """
        INSERT INTO review_requests (id, sender_user_id, sender_tenant_key, sender_name, bill_id)
        VALUES (gen_random_uuid(), $1, $2, 'PRIVATE-SENDER', $3) RETURNING id
    """,
        test_user.id,
        tenant,
        ids[0],
    )
    recipient = await conn.fetchval(
        """
        INSERT INTO review_recipients (id, request_id, token_hash, email, expires_at)
        VALUES (gen_random_uuid(), $1, $2, 'reviewer@example.com', now()) RETURNING id
    """,
        request_id,
        uuid4().hex,
    )
    await conn.execute(
        """
        INSERT INTO review_comments (id, request_id, recipient_id, body)
        VALUES (gen_random_uuid(), $1, $2, 'PRIVATE-COMMENT')
    """,
        request_id,
        recipient,
    )
    lid = await conn.fetchval(
        "INSERT INTO legislators (id, arkleg_member_id, full_name) VALUES (gen_random_uuid(), $1, 'Rep. Les Eaves') RETURNING id",
        uuid4().hex,
    )
    await conn.execute(
        "INSERT INTO bill_sponsors (id, bill_id, legislator_id, sponsor_type) VALUES (gen_random_uuid(), $1, $2, 'primary')",
        ids[0],
        lid,
    )
    await conn.execute(
        "INSERT INTO bill_actions (id, bill_id, action_date, action_description, sequence) VALUES (gen_random_uuid(), $1, '2026-05-05T14:00:00Z', 'Passed House', 1)",
        ids[0],
    )
    tracker = create(client, body)
    with monkeypatch.context() as anonymous:
        anonymous.delitem(app.dependency_overrides, get_clerk_claims)
        response = client.get(url)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "public, max-age=300"
    payload = response.json()
    assert set(payload) == {"organization", "title", "public_tracker", "published_at", "categories"}
    assert payload["organization"] == body["organization_name"]
    assert payload["title"] == body["title"]
    assert payload["public_tracker"] is True
    assert datetime.fromisoformat(payload["published_at"]) == datetime.fromisoformat(
        tracker["published_at"]
    )
    general, taxes = payload["categories"]
    assert set(taxes) == set(general) == {"name", "bills"}
    assert [general["name"], taxes["name"]] == ["General", "Taxation & Revenue"]
    assert [(b["id"], b["state"]) for b in general["bills"] + taxes["bills"]] == [
        ("HB3", "dead"),
        ("HB1", "open"),
        ("HB2", "law"),
    ]
    first = taxes["bills"][0]
    assert first == {
        "id": "HB1",
        "session": session,
        "title": "Official title 1",
        "plain_caption": None,
        "sponsor": "Rep. Les Eaves",
        "position": "support",
        "stage": "Passed House",
        "state": "open",
        "summary": "Official short description",
        "actions": [{"at": "2026-05-05T14:00:00+00:00", "text": "Passed House"}],
    }
    assert "position" not in taxes["bills"][1]
    assert (
        client.patch(f"{ADMIN}/{tracker['id']}", json={"show_positions": False}).status_code == 200
    )
    hidden = client.get(url)
    assert '"position"' not in hidden.text
    for leak in (
        "PRIVATE-",
        "whip_count",
        "member@example.com",
        "reviewer@example.com",
        tenant,
        "publisher",
        "review",
        "HB4",
    ):
        assert leak not in response.text and leak not in hidden.text
    await conn.execute(
        "DELETE FROM tenant_watch_subscriptions WHERE tenant_key=$1 AND bill_id=$2", tenant, ids[0]
    )
    assert "HB1" not in client.get(url).text


async def test_legacy_list_future_publication_purge_and_list_deletion(
    publication,
    as_member,  # noqa: F811
    conn,
    db,
):
    org, tenant, body, url = publication
    await conn.execute(
        "INSERT INTO tenant_watch_subscriptions (id, tenant_key, item_type, jurisdiction, topic_terms) VALUES (gen_random_uuid(), $1, 'topic', 'AR', '[]')",
        tenant,
    )
    client = as_member("publisher", org, "org:admin")
    tracker = create(client, {**body, "watch_list_id": "default"})
    await conn.execute(
        "UPDATE org_public_trackers SET published_at=now()+interval '1 day' WHERE id=$1",
        tracker["id"],
    )
    assert client.get(url).status_code == 404
    assert (
        client.patch(f"{ADMIN}/{tracker['id']}", json={"title": "Published now"}).status_code == 200
    )
    assert client.get(url).status_code == 200
    assert client.delete("/api/follows/groups/default?scope=org").status_code == 200
    assert client.get(url).status_code == 404
    assert client.get(ADMIN).json()["trackers"] == []
    create(client, body)
    counts = await account_purge.purge_clerk_org(db, org)
    await db.commit()
    assert counts["org_public_trackers"] == 1
    assert client.get(url).status_code == 404


async def test_optional_caption_and_verified_summary(publication, as_member, conn, db):  # noqa: F811
    org, tenant, body, _ = publication
    _, ids = await seed_bills(conn, tenant)
    create(as_member("admin", org, "org:admin"), body)
    # Transactional DDL exercises a newer bill schema without affecting other tests.
    await db.execute(text("ALTER TABLE bills ADD COLUMN IF NOT EXISTS plain_caption text"))
    await db.execute(
        text("UPDATE bills SET plain_caption='A public caption' WHERE id=:id"), {"id": ids[0]}
    )
    version = await db.scalar(
        text("""
        INSERT INTO bill_versions (id, bill_id, version_label, pdf_url)
        VALUES (gen_random_uuid(), :id, 'Filed', 'https://example.org/filed.pdf') RETURNING id
    """),
        {"id": ids[0]},
    )
    await db.execute(
        text("""
        INSERT INTO bill_version_texts (id, bill_version_id, source_url, text_content)
        VALUES (gen_random_uuid(), :version, 'https://example.org/filed.pdf', 'Public bill text')
    """),
        {"version": version},
    )
    await db.execute(
        text("""
        INSERT INTO bill_summaries (id, bill_id, bill_version_id, status, prompt_version, source_sha256, sentences, citations)
        VALUES (gen_random_uuid(), :bill, :version, 'ok', 'fixture', encode(sha256(convert_to('Public bill text', 'UTF8')), 'hex'),
                '[{"text": "Verified public summary"}]', '[{"id": "s1"}]')
    """),
        {"bill": ids[0], "version": version},
    )
    snapshot = await public_tracker(body["org_slug"], body["slug"], db, Response())
    assert snapshot["categories"][1]["bills"][0]["plain_caption"] == "A public caption"
    assert snapshot["categories"][1]["bills"][0]["summary"] == "Verified public summary"
    await db.rollback()


def test_audit_failure_rolls_back(publication, as_member, monkeypatch):  # noqa: F811
    org, _, body, url = publication
    client = as_member("admin", org, "org:admin")

    async def fail(*args, **kwargs):
        raise RuntimeError("audit unavailable")

    monkeypatch.setattr(org_audit, "record", fail)
    with pytest.raises(RuntimeError, match="audit unavailable"):
        client.post(ADMIN, json=body)
    assert client.get(ADMIN).json()["trackers"] == []
    assert client.get(url).status_code == 404
