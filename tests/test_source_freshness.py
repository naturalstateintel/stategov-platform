"""Source-age evidence is independent of cache freshness.

The real status route runs against explicit cache/database doubles. No
upstream requests, source data changes, or configured production DB are used.
"""

from datetime import UTC, datetime

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import ValidationError

from legtrack_platform.api import money
from legtrack_platform.config import Settings
from legtrack_platform.db import get_session
from legtrack_platform.money import watch

NOW = datetime(2026, 11, 5, 21, 0, tzinfo=UTC)


@pytest.fixture
def status_response(monkeypatch):
    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return NOW

    # The old route does not import datetime, so raising=False lets the
    # pre-fix run reach the response contract and fail on missing evidence.
    monkeypatch.setattr(money, "datetime", Clock, raising=False)

    class Result:
        def one(self):
            return (135, NOW)

    class Database:
        async def execute(self, _query):
            return Result()

        async def scalar(self, _query):
            return 135

    async def db():
        yield Database()

    app = FastAPI()
    app.include_router(money.router, prefix="/api")
    app.dependency_overrides[get_session] = db

    def response(payload, *, stale_after=None, cache_stale=False, unavailable=False):
        settings = Settings(_env_file=None, money_source_stale_after_days=stale_after)
        monkeypatch.setattr(money, "get_settings", lambda: settings, raising=False)

        async def read(_db, path):
            if unavailable:
                raise watch.WatchUnavailableError("test outage")
            return watch.Cached(path=path, payload=payload, fetched_at=NOW, stale=cache_stale)

        monkeypatch.setattr(watch, "read_through", read)
        with TestClient(app) as client:
            result = client.get("/api/money/status")
        assert result.status_code == 200
        return result.json()

    return response


def test_old_snapshot_does_not_become_fresh_when_cache_refreshes(status_response):
    body = status_response(
        [
            {"last_seen_snapshot": "2026-07-13"},
            {"last_seen_snapshot": "2026-04-17"},
        ],
        stale_after=30,
    )
    assert body["lastRefreshedAt"] == NOW.isoformat()
    assert body["datasetAsOf"] == "2026-07-13"
    freshness = body["sourceFreshness"]
    assert freshness["ageDays"] == 115
    assert freshness["state"] == "stale"
    assert freshness["staleAfterDays"] == 30
    assert freshness["cacheStale"] is False
    assert freshness["basis"] == "latest_snapshot_among_top_filers"
    assert freshness["completeDatasetVerified"] is False
    assert freshness["sampleRecords"] == 2


def test_no_configured_policy_reports_age_without_a_freshness_claim(status_response):
    freshness = status_response([{"last_seen_snapshot": "2026-07-13"}])["sourceFreshness"]
    assert freshness["state"] == "dated"
    assert freshness["ageDays"] == 115
    assert freshness["staleAfterDays"] is None


def test_new_snapshot_cannot_hide_old_records_in_the_same_sample(status_response):
    body = status_response(
        [{"last_seen_snapshot": "2026-11-05"}, {"last_seen_snapshot": "2026-07-13"}],
        stale_after=30,
    )
    assert body["datasetAsOf"] == "2026-11-05"
    freshness = body["sourceFreshness"]
    assert freshness["newestSnapshotDate"] == "2026-11-05"
    assert freshness["oldestSnapshotDate"] == "2026-07-13"
    assert freshness["newestAgeDays"] == 0
    assert freshness["oldestAgeDays"] == 115
    assert freshness["state"] == "stale"
    assert freshness["thresholdBasis"] == "oldest_snapshot_among_top_filers"


@pytest.mark.parametrize(
    ("snapshot", "expected"),
    [("2026-10-06", "within_threshold"), ("2026-10-05", "stale")],
)
def test_source_age_threshold_boundary(status_response, snapshot, expected):
    freshness = status_response(
        [{"last_seen_snapshot": snapshot}], stale_after=30, cache_stale=True
    )["sourceFreshness"]
    assert freshness["state"] == expected
    assert freshness["cacheStale"] is True


@pytest.mark.parametrize(
    ("value", "counter"),
    [
        (None, "missingDates"),
        ("", "missingDates"),
        ("2026-02-30", "invalidDates"),
        ("20260713", "invalidDates"),
        (7, "invalidDates"),
        ("2030-01-01", "futureDates"),
    ],
)
def test_bad_snapshot_dates_cannot_claim_freshness(status_response, value, counter):
    body = status_response([{"last_seen_snapshot": value}], stale_after=30)
    assert body["datasetAsOf"] is None
    assert body["sourceFreshness"]["state"] == "unknown"
    assert body["sourceFreshness"]["ageDays"] is None
    assert body["sourceFreshness"][counter] == 1


def test_mixed_dates_keep_evidence_but_do_not_claim_sample_freshness(status_response):
    body = status_response(
        [{"last_seen_snapshot": "2026-11-05"}, {"last_seen_snapshot": "2030-01-01"}],
        stale_after=30,
    )
    assert body["datasetAsOf"] == "2026-11-05"
    assert body["sourceFreshness"]["ageDays"] == 0
    assert body["sourceFreshness"]["state"] == "unknown"
    assert body["sourceFreshness"]["reason"] == "incomplete_snapshot_dates"
    assert body["sourceFreshness"]["datedRecords"] == 1


@pytest.mark.parametrize("payload", [[], None, {"unexpected": "object"}, ["not a filer"]])
def test_missing_or_malformed_source_is_unknown_without_crashing(status_response, payload):
    body = status_response(payload)
    assert body["datasetAsOf"] is None
    assert body["sourceFreshness"]["state"] == "unknown"
    assert body["sourceFreshness"]["ageDays"] is None


def test_unavailable_source_keeps_cache_and_source_status_distinct(status_response):
    body = status_response([], unavailable=True)
    assert body["lastRefreshedAt"] == NOW.isoformat()
    assert body["sourceFreshness"]["state"] == "unknown"
    assert body["sourceFreshness"]["reason"] == "source_unavailable"
    assert body["sourceFreshness"]["cacheStale"] is None


def test_negative_source_age_policy_is_rejected():
    with pytest.raises(ValidationError):
        Settings(_env_file=None, money_source_stale_after_days=-1)
