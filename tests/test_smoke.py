"""Smoke test for the conftest fixtures.

Verifies the app starts, the DB connection works, and the auth/session
overrides are wired correctly.
"""


def test_app_starts(client):
    # GET /health is the health-check route defined in api/health.py.
    r = client.get("/health")
    assert r.status_code == 200
    data = r.json()
    assert data["status"] == "ok"


def test_test_user_is_authenticated(test_user, client):
    # We don't have endpoints to hit yet, but the fixture should resolve cleanly.
    assert test_user.clerk_user_id == "user_test_123"
    assert test_user.email == "test@example.com"
