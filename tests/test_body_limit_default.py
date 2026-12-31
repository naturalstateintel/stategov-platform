"""Every path has a body cap that applies before anything is parsed (SEC-041)."""

from __future__ import annotations

import json

import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from legtrack_platform import body_limit
from legtrack_platform.body_limit import (
    DEFAULT_BODY_LIMIT_BYTES,
    EMAIL_BODY_LIMIT_BYTES,
    SIGNED_IN_BODY_LIMIT_BYTES,
)
from legtrack_platform.config import get_settings
from legtrack_platform.main import app

client = TestClient(app, raise_server_exceptions=False)
JSON = {"content-type": "application/json"}
IMPORT = "/api/org/workspace/import"


def _post(path: str, size: int, headers: dict | None = None):
    return client.post(path, content=b'"' + b"a" * (size - 2) + b'"', headers=JSON | (headers or {}))


@pytest.fixture
def session(monkeypatch):
    def verify(token: str) -> dict:
        if token != "good":
            raise HTTPException(status_code=401, detail="Token expired")
        return {"sub": "user_1"}

    monkeypatch.setattr(body_limit, "verify_claims", verify)


@pytest.mark.parametrize(
    "path", ["/api/docket/devices", "/api/docket/locate", "/api/webhooks/twilio/sms"]
)
def test_routes_without_accounts_take_a_small_body(path):
    assert _post(path, EMAIL_BODY_LIMIT_BYTES + 1).status_code == 413


@pytest.mark.parametrize("path", [IMPORT, "/api/clerk/webhooks", "/api/internal/embeddings"])
def test_a_stranger_gets_the_default_cap_everywhere_else(path):
    assert _post(path, DEFAULT_BODY_LIMIT_BYTES + 1).status_code == 413
    assert _post(path, DEFAULT_BODY_LIMIT_BYTES).status_code != 413


def test_an_undeclared_body_is_cut_off():
    chunks = (b"a" * 65536 for _ in range(64))
    r = client.post(IMPORT, content=chunks, headers=JSON | {"authorization": "Bearer good"})
    assert r.status_code in (400, 413)


def test_a_session_may_send_more_and_a_bad_one_is_told_to_sign_in(session):
    good, bad = {"authorization": "Bearer good"}, {"authorization": "Bearer old"}
    assert _post(IMPORT, DEFAULT_BODY_LIMIT_BYTES + 1, good).status_code != 413
    assert _post(IMPORT, SIGNED_IN_BODY_LIMIT_BYTES + 1, good).status_code == 413
    refused = _post(IMPORT, DEFAULT_BODY_LIMIT_BYTES + 1, bad)
    assert (refused.status_code, refused.json()["detail"]) == (401, "Token expired")
    # A session does not lift a route's own tighter cap.
    assert _post("/api/docket/devices", EMAIL_BODY_LIMIT_BYTES + 1, good).status_code == 413


def test_the_indexer_can_push_a_full_batch(monkeypatch):
    monkeypatch.setattr(get_settings(), "embed_indexer_token", "indexer-secret")
    batch = json.dumps(
        {"model": "m", "items": [{"embedding": [-0.012345678901234567] * 1024}] * 512}
    ).encode()
    assert len(batch) > SIGNED_IN_BODY_LIMIT_BYTES
    path = "/api/internal/embeddings"
    ok = client.post(path, content=batch, headers=JSON | {"x-stateleg-indexer-token": "indexer-secret"})
    assert ok.status_code == 422  # read and checked, so not refused for its size
    no = client.post(path, content=batch, headers=JSON | {"x-stateleg-indexer-token": "wrong"})
    assert no.status_code == 413


def test_a_full_follow_list_fits():
    ids = [f"{i:08d}-0000-0000-0000-000000000000" for i in range(500)]
    body = json.dumps({"expo_token": "ExponentPushToken[" + "a" * 160 + "]", "item_ids": ids})
    assert len(body) < EMAIL_BODY_LIMIT_BYTES


def test_an_unreadable_length_is_refused_not_an_error():
    r = client.post(IMPORT, content=b"{}", headers=JSON | {"content-length": "0" * 5000 + "2"})
    assert r.status_code == 413
