"""The pure alert policy engine (alert_policy.py): categories, precedence,
locks, consent gates, presets, validation and delivery timing.

No database: every function under test is pure.
"""

from __future__ import annotations

import re
from datetime import UTC, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from legtrack_platform import alert_policy as ap
from legtrack_platform.alert_policy import (
    ACTOR_ADMIN,
    ACTOR_USER,
    CATEGORY_EVENT_TYPES,
    CATEGORY_KEYS,
    CHANNEL_KEYS,
    ConsentState,
    LockedError,
    PolicyError,
    apply_member_patch,
    apply_org_patch,
    category_for,
    diff_paths,
    next_digest_at,
    quiet_hours_release,
    resolve_alert_policy,
    scheduled_for,
    validate_schedule,
)
from legtrack_platform.api.email_prefs import ALERT_ROWS
from legtrack_platform.models import AlertEvent
from legtrack_platform.workers.notifier import SUBSCRIBABLE_EVENT_TYPES

SRC = Path(ap.__file__).resolve().parent
TEAM_TYPES = {"review_comment", "guest_review_comment", "review_nudge"}


def _check_constraint_types() -> set[str]:
    for constraint in AlertEvent.__table__.constraints:
        if getattr(constraint, "name", None) == "ck_alert_events_type":
            return set(re.findall(r"'([a-z_]+)'", str(constraint.sqltext)))
    raise AssertionError("ck_alert_events_type not found")


def _emitted_types() -> set[str]:
    """Every literal event type the emitter source names."""
    source = (SRC / "workers" / "alert_events.py").read_text()
    found = set(re.findall(r"""event_type\s*[=:]\s*["']([a-z_]+)["']""", source))
    found |= set(re.findall(r"""["']([a-z_]+)["']\s*,?\s*#\s*event""", source))
    return found


# ── Categories ────────────────────────────────────────────────────────────


def test_every_emittable_event_type_belongs_to_exactly_one_category():
    emittable = (
        _check_constraint_types()
        | _emitted_types()
        | set(SUBSCRIBABLE_EVENT_TYPES)
        | {t for _k, _l, types in ALERT_ROWS for t in types}
        | TEAM_TYPES
        | {"fiscal_impact_posted"}
    )
    assert len(emittable) >= 21
    for event_type in sorted(emittable):
        owners = [c for c, types in CATEGORY_EVENT_TYPES.items() if event_type in types]
        assert len(owners) == 1, (event_type, owners)
        assert category_for(event_type) == owners[0]


def test_no_event_type_is_listed_twice_and_categories_are_the_nine():
    flat = [t for types in CATEGORY_EVENT_TYPES.values() for t in types]
    assert len(flat) == len(set(flat))
    # The seven original categories, in their original order, then the two
    # wave 106Q added.
    assert CATEGORY_KEYS == (
        "agendas",
        "hearings",
        "bill_moves",
        "amendments",
        "documents",
        "topics",
        "team",
        "watchlist_additions",
        "new_bills",
    )
    assert category_for("watchlist_bill_added") == "watchlist_additions"
    assert category_for("new_bill_filed") == "new_bills"
    assert CHANNEL_KEYS == ("in_app", "email", "sms", "push")
    assert category_for("fiscal_impact_posted") == "documents"
    assert {category_for(t) for t in TEAM_TYPES} == {"team"}
    assert category_for("not_a_type") is None


def test_legacy_rows_match_the_email_preferences_page():
    assert {k: tuple(types) for k, _l, types in ALERT_ROWS} == ap.LEGACY_ROW_EVENT_TYPES


# ── Precedence ────────────────────────────────────────────────────────────


def _org(cadence: str, locked: bool = False, cat: str = "hearings", ch: str = "email") -> dict:
    return {"rules": {cat: {ch: {"cadence": cadence, "locked": locked}}}, "digest_schedule": {}}


def _member(
    cadence: str,
    *,
    set_by: str = "user",
    locked: bool = False,
    cat: str = "hearings",
    ch: str = "email",
) -> dict:
    return {
        "rules": {cat: {ch: {"cadence": cadence, "set_by": set_by, "locked_by_admin": locked}}},
        "digest_schedule": None,
        "digest_schedule_locked_by_admin": False,
    }


def test_step_1_org_lock_beats_every_member_override():
    cell = resolve_alert_policy(
        _org("immediate", locked=True), _member("off", set_by="admin", locked=True), None
    ).cell("hearings", "email")
    assert (cell.cadence, cell.source, cell.locked) == ("immediate", "org_locked", True)


def test_step_2_admin_lock_on_member():
    cell = resolve_alert_policy(
        _org("digest"), _member("immediate", set_by="admin", locked=True), None
    ).cell("hearings", "email")
    assert (cell.cadence, cell.source, cell.locked) == ("immediate", "admin_locked", True)


@pytest.mark.parametrize(("set_by", "source"), [("user", "user_override"), ("admin", "admin_set")])
def test_step_3_member_override(set_by, source):
    cell = resolve_alert_policy(_org("digest"), _member("off", set_by=set_by), None).cell(
        "hearings", "email"
    )
    assert (cell.cadence, cell.source, cell.locked) == ("off", source, False)


def test_step_4_org_default():
    cell = resolve_alert_policy(_org("digest"), None, None).cell("hearings", "email")
    assert (cell.cadence, cell.source, cell.locked) == ("digest", "org_default", False)


def test_step_5_system_default_is_daily_brief():
    policy = resolve_alert_policy(None, None, None)
    assert policy.cell("hearings", "email").cadence == "immediate"
    assert policy.cell("hearings", "email").source == "system_default"
    assert policy.cell("bill_moves", "email").cadence == "digest"
    assert policy.cell("bill_moves", "in_app").cadence == "immediate"
    assert policy.cell("documents", "email").cadence == "off"
    assert all(policy.cell(c, "sms").cadence == "off" for c in CATEGORY_KEYS)
    assert policy.digest_schedule == ap.SYSTEM_DEFAULT_SCHEDULE
    assert policy.digest_schedule_source == "system_default"


def _sched(frequency="daily", times=("07:30",), **extra) -> dict:
    return {
        "frequency": frequency,
        "times": list(times),
        "weekday": 1,
        "timezone": "America/Chicago",
        "quiet_hours": {"enabled": False, "start": "21:00", "end": "07:00"},
        **extra,
    }


def test_schedule_precedence_all_five_steps():
    org_locked = {"rules": {}, "digest_schedule": _sched("hourly", (), locked=True)}
    org_open = {"rules": {}, "digest_schedule": _sched("weekly")}
    admin_locked = {
        "rules": {},
        "digest_schedule": _sched("twice_daily", ("08:00", "17:00"), set_by="admin"),
        "digest_schedule_locked_by_admin": True,
    }
    admin_set = {**admin_locked, "digest_schedule_locked_by_admin": False}
    user_set = {**admin_set, "digest_schedule": _sched("daily", ("06:00",), set_by="user")}

    p = resolve_alert_policy(org_locked, admin_locked, None)
    assert (p.digest_schedule["frequency"], p.digest_schedule_source) == ("hourly", "org_locked")
    assert p.digest_schedule_locked
    p = resolve_alert_policy(org_open, admin_locked, None)
    assert (p.digest_schedule_source, p.digest_schedule_locked) == ("admin_locked", True)
    p = resolve_alert_policy(org_open, admin_set, None)
    assert (p.digest_schedule_source, p.digest_schedule_locked) == ("admin_set", False)
    p = resolve_alert_policy(org_open, user_set, None)
    assert (p.digest_schedule_source, p.digest_schedule["times"]) == ("user_override", ["06:00"])
    p = resolve_alert_policy(org_open, None, None)
    assert (p.digest_schedule_source, p.digest_schedule["frequency"]) == ("org_default", "weekly")
    p = resolve_alert_policy(None, None, None)
    assert p.digest_schedule_source == "system_default"


# ── Consent ───────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("consent", "channel", "reason"),
    [
        (ConsentState(email_suppressed=True), "email", "email_suppressed"),
        (ConsentState(), "sms", "no_verified_phone"),
        (ConsentState(phone_present=True, phone_verified=False), "sms", "no_verified_phone"),
        (
            ConsentState(
                phone_present=True, phone_verified=True, sms_opted_in=True, sms_opted_out=True
            ),
            "sms",
            "sms_opted_out",
        ),
        (ConsentState(), "push", "no_push_device"),
    ],
)
def test_consent_gate_beats_an_org_lock(consent, channel, reason):
    org = _org("immediate", locked=True, ch=channel)
    cell = resolve_alert_policy(org, None, consent).cell("hearings", channel)
    assert cell.cadence == "immediate"
    assert cell.locked is True
    assert cell.source == "org_locked"
    assert cell.deliverable is False
    assert cell.blocked_reason == reason


def test_deliverable_when_consent_allows_and_not_off():
    consent = ConsentState(
        phone_present=True, phone_verified=True, sms_opted_in=True, push_device_count=2
    )
    policy = resolve_alert_policy(_org("immediate", ch="sms"), None, consent)
    assert policy.cell("hearings", "sms").deliverable is True
    assert policy.cell("hearings", "push").deliverable is False  # off by default
    assert policy.cell("hearings", "push").blocked_reason is None


def test_email_disabled_and_missing_address_block_email():
    assert (
        resolve_alert_policy(None, None, ConsentState(email_enabled=False))
        .cell("hearings", "email")
        .blocked_reason
        == "email_disabled"
    )
    assert (
        resolve_alert_policy(None, None, ConsentState(email_present=False))
        .cell("hearings", "email")
        .blocked_reason
        == "no_email_address"
    )


# ── Patches, locks and presets ────────────────────────────────────────────


def test_member_patch_touching_locked_cells_fails_whole():
    org = {
        "rules": {
            "hearings": {"email": {"cadence": "immediate", "locked": True}},
            "agendas": {"email": {"cadence": "digest", "locked": True}},
        },
        "digest_schedule": {},
    }
    with pytest.raises(LockedError) as err:
        apply_member_patch(
            None,
            org,
            {
                "rules": {
                    "hearings": {"email": "off"},
                    "agendas": {"email": "off"},
                    "topics": {"email": "off"},
                }
            },
            actor=ACTOR_USER,
        )
    assert err.value.paths == ["rules.agendas.email", "rules.hearings.email"]


def test_member_cannot_edit_admin_locked_cell_but_admin_can():
    doc = _member("immediate", set_by="admin", locked=True)
    with pytest.raises(LockedError):
        apply_member_patch(doc, None, {"rules": {"hearings": {"email": "off"}}}, actor=ACTOR_USER)
    out = apply_member_patch(
        doc, None, {"rules": {"hearings": {"email": "off"}}}, actor=ACTOR_ADMIN
    )
    cell = out["rules"]["hearings"]["email"]
    assert cell == {"cadence": "off", "set_by": "admin", "locked_by_admin": True}


def test_admin_cannot_bypass_an_org_lock():
    with pytest.raises(LockedError):
        apply_member_patch(
            None,
            _org("immediate", locked=True),
            {"rules": {"hearings": {"email": {"cadence": "off", "locked": True}}}},
            actor=ACTOR_ADMIN,
        )


def test_member_cannot_set_a_lock():
    with pytest.raises(PolicyError):
        apply_member_patch(
            None,
            None,
            {"rules": {"hearings": {"email": {"cadence": "off", "locked": True}}}},
            actor=ACTOR_USER,
        )


def test_locked_schedule_refuses_member_schedule_patch():
    org = {"rules": {}, "digest_schedule": _sched(locked=True)}
    with pytest.raises(LockedError) as err:
        apply_member_patch(None, org, {"digest_schedule": {"times": ["09:00"]}}, actor=ACTOR_USER)
    assert err.value.paths == ["digest_schedule"]


@pytest.mark.parametrize("preset", ["session_live", "daily_brief", "quiet"])
def test_presets_write_unlocked_cells_only(preset):
    org = _org("digest", locked=True, cat="topics", ch="email")
    out = apply_member_patch(None, org, {"preset": preset}, actor=ACTOR_USER)
    assert "email" not in out["rules"].get("topics", {})
    effective = resolve_alert_policy(org, out, None)
    assert effective.cell("topics", "email").cadence == "digest"
    assert effective.cell("topics", "email").source == "org_locked"


def test_quiet_preset_turns_external_channels_off_and_keeps_in_app():
    out = apply_member_patch(None, None, {"preset": "quiet"}, actor=ACTOR_USER)
    p = resolve_alert_policy(None, out, None)
    for cat in CATEGORY_KEYS:
        # Every new bill filed is opt-in: no preset turns it on, in-app included.
        expected = "off" if cat in ap.OPT_IN_CATEGORIES else "immediate"
        assert p.cell(cat, "in_app").cadence == expected
        for ch in ("email", "sms", "push"):
            assert p.cell(cat, ch).cadence == "off"


def test_session_live_preset():
    out = apply_member_patch(None, None, {"preset": "session_live"}, actor=ACTOR_USER)
    p = resolve_alert_policy(None, out, None)
    for cat in ("agendas", "hearings", "bill_moves", "amendments", "team"):
        assert p.cell(cat, "email").cadence == "immediate"
        assert p.cell(cat, "in_app").cadence == "immediate"
    assert p.cell("topics", "email").cadence == "digest"
    assert p.cell("documents", "email").cadence == "off"


def test_member_reset_keeps_admin_locks():
    doc = {
        "rules": {
            "hearings": {"email": {"cadence": "off", "set_by": "admin", "locked_by_admin": True}},
            "agendas": {"email": {"cadence": "off", "set_by": "user", "locked_by_admin": False}},
        },
        "digest_schedule": None,
        "digest_schedule_locked_by_admin": False,
    }
    out = apply_member_patch(doc, None, {"reset": True}, actor=ACTOR_USER)
    assert set(out["rules"]) == {"hearings"}


def test_null_clears_an_override_back_to_inherited():
    doc = _member("off")
    out = apply_member_patch(doc, None, {"rules": {"hearings": {"email": None}}}, actor=ACTOR_USER)
    assert out["rules"] == {}


@pytest.mark.parametrize(
    ("patch", "path"),
    [
        ({"rules": {"nope": {"email": "off"}}}, "rules.nope"),
        ({"rules": {"hearings": {"fax": "off"}}}, "rules.hearings.fax"),
        ({"rules": {"hearings": {"email": "loud"}}}, "rules.hearings.email"),
        ({"rules": {"hearings": {"in_app": "digest"}}}, "rules.hearings.in_app"),
        ({"digest_schedule": {"timezone": "Mars/Olympus"}}, "digest_schedule.timezone"),
        ({"digest_schedule": {"times": ["25:00"]}}, "digest_schedule.times[0]"),
        ({"digest_schedule": {"frequency": "weekly", "weekday": 8}}, "digest_schedule.weekday"),
        ({"preset": "loud"}, "preset"),
        ({}, "body"),
        ({"reset": False}, "body"),
    ],
)
def test_invalid_patches_raise_policy_error(patch, path):
    with pytest.raises(PolicyError) as err:
        apply_member_patch(None, None, patch, actor=ACTOR_USER)
    assert err.value.path.startswith(path.split("[")[0])


def test_validate_schedule_rules():
    assert validate_schedule(_sched("twice_daily", ("08:00", "17:00")))["times"] == [
        "08:00",
        "17:00",
    ]
    for bad in (
        _sched("twice_daily", ("08:00",)),
        _sched("twice_daily", ("08:00", "08:00")),
        _sched("daily", ("07:30", "08:00")),
        _sched(weekday=0),
        _sched(weekday=True),
        {**_sched(), "quiet_hours": {"enabled": True, "start": "21:00", "end": "21:00"}},
        {**_sched(), "extra": 1},
        {**_sched(), "frequency": "monthly"},
    ):
        with pytest.raises(PolicyError):
            validate_schedule(bad)


def test_org_patch_and_diff_paths():
    before = {"rules": {}, "digest_schedule": {}}
    after = apply_org_patch(
        before,
        {
            "rules": {"hearings": {"email": {"cadence": "immediate", "locked": True}}},
            "digest_schedule": {"frequency": "weekly", "weekday": 5, "locked": True},
        },
    )
    assert after["rules"]["hearings"]["email"] == {"cadence": "immediate", "locked": True}
    assert after["digest_schedule"]["locked"] is True
    assert after["digest_schedule"]["weekday"] == 5
    changes = {c["path"]: (c["before"], c["after"]) for c in diff_paths(before, after)}
    assert changes["rules.hearings.email.cadence"] == (None, "immediate")
    assert changes["rules.hearings.email.locked"] == (None, True)
    assert diff_paths(after, after) == []


def test_org_preset_skips_org_locked_cells():
    org = {"rules": {"hearings": {"email": {"cadence": "digest", "locked": True}}}}
    after = apply_org_patch(org, {"preset": "quiet"})
    assert after["rules"]["hearings"]["email"] == {"cadence": "digest", "locked": True}
    assert after["rules"]["agendas"]["email"]["cadence"] == "off"


# ── Timing ────────────────────────────────────────────────────────────────

CT = ZoneInfo("America/Chicago")


def _ct(*args) -> datetime:
    return datetime(*args, tzinfo=CT).astimezone(UTC)


def test_next_digest_daily_in_local_time():
    sched = _sched("daily", ("07:30",))
    assert next_digest_at(sched, _ct(2026, 12, 2, 6, 0)) == _ct(2026, 12, 2, 7, 30)
    assert next_digest_at(sched, _ct(2026, 12, 2, 7, 30)) == _ct(2026, 12, 3, 7, 30)


def test_next_digest_twice_daily():
    sched = _sched("twice_daily", ("08:00", "17:00"))
    assert next_digest_at(sched, _ct(2026, 12, 2, 9, 0)) == _ct(2026, 12, 2, 17, 0)
    assert next_digest_at(sched, _ct(2026, 12, 2, 18, 0)) == _ct(2026, 12, 3, 8, 0)


def test_next_digest_weekly_on_the_weekday():
    # 2026-12-02 is a Wednesday; weekday 1 is Monday.
    sched = _sched("weekly", ("07:30",))
    assert next_digest_at(sched, _ct(2026, 12, 2, 12, 0)) == _ct(2026, 12, 7, 7, 30)
    sched = {**sched, "weekday": 3}
    assert next_digest_at(sched, _ct(2026, 12, 2, 6, 0)) == _ct(2026, 12, 2, 7, 30)


def test_next_digest_hourly():
    now = datetime(2026, 12, 2, 14, 20, tzinfo=UTC)
    assert next_digest_at(_sched("hourly", ()), now) == datetime(2026, 12, 2, 15, 0, tzinfo=UTC)


def test_next_digest_respects_dst_and_other_timezones():
    # Chicago springs forward on 2027-03-14: 07:30 local is 13:30 UTC before, 12:30 after.
    sched = _sched("daily", ("07:30",))
    assert next_digest_at(sched, _ct(2027, 3, 13, 9, 0)) == datetime(
        2027, 3, 14, 12, 30, tzinfo=UTC
    )
    tokyo = {**sched, "timezone": "Asia/Tokyo"}
    assert next_digest_at(tokyo, datetime(2026, 12, 2, 0, 0, tzinfo=UTC)) == datetime(
        2026, 12, 2, 22, 30, tzinfo=UTC
    )


def test_quiet_hours_release_crossing_midnight():
    sched = {**_sched(), "quiet_hours": {"enabled": True, "start": "21:00", "end": "07:00"}}
    assert quiet_hours_release(sched, _ct(2026, 12, 2, 22, 0)) == _ct(2026, 12, 3, 7, 0)
    assert quiet_hours_release(sched, _ct(2026, 12, 3, 3, 0)) == _ct(2026, 12, 3, 7, 0)
    assert quiet_hours_release(sched, _ct(2026, 12, 3, 12, 0)) is None
    off = {**sched, "quiet_hours": {"enabled": False, "start": "21:00", "end": "07:00"}}
    assert quiet_hours_release(off, _ct(2026, 12, 2, 22, 0)) is None


def test_scheduled_for_in_app_now_external_burst_or_quiet_and_digest():
    quiet = {**_sched(), "quiet_hours": {"enabled": True, "start": "21:00", "end": "07:00"}}
    late = _ct(2026, 12, 2, 22, 0)
    assert scheduled_for("immediate", "in_app", quiet, late) == (late, "now")
    when, tag = scheduled_for("immediate", "email", quiet, late)
    assert when == _ct(2026, 12, 3, 7, 0) and tag.startswith("quiet:")
    noon = _ct(2026, 12, 2, 12, 0)
    assert scheduled_for("immediate", "email", quiet, noon) == (
        noon + timedelta(seconds=60),
        "burst",
    )
    when, tag = scheduled_for("digest", "email", quiet, noon)
    assert when == _ct(2026, 12, 3, 7, 30) and tag == f"digest:{when.isoformat()}"
