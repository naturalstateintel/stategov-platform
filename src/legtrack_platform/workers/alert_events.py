"""Change-detection → alert_events outbox.

Runs at the end of each ingester poll. Compares freshly-ingested state
against the existing event log and emits one row per *new* event.

Event types (panel-locked spec, see docs/plan.md):

1. `status_changed` — fires when a tracked bill reaches a terminal
   disposition (enacted / dead / vetoed / withdrawn). Idempotent on
   (user, bill, new_disposition) — re-running a poll won't duplicate.

2. `hearing_scheduled` — fires when a tracked bill newly appears on a
   committee_agendas row whose meeting falls in the next 72h.
   Idempotent on (user, bill, committee_id, meeting_date).

Deferred agenda items (B-07): a bill under an agenda PDF's DEFERRED BILLS
heading (`committee_agendas.is_deferred`) is not on the agenda for any
emitter here: no hearing_scheduled, no agenda_changed `added`, no
agenda_posted or agenda_amendment on its account. A bill moved back onto the
live agenda (`pulled_from_deferred`) alerts as an ordinary addition, with
`pulled_from_deferred: true` in the hearing_scheduled and agenda_changed
payloads. There is no separate event type: a new type would need its own
cadence row, and existing subscribers' maps read a missing type as off.

3. `vote_recorded` — fires when a tracked bill gets a new row in
   `roll_call_votes`. Idempotent on (user, bill, vote_id).

4. `agenda_posted` — committee-keyed. Fires when a future-dated
   `scheduled_meeting` with agenda items first appears for a
   committee the user tracks. Idempotent on
   (user, committee, scheduled_meeting_id).

`vote_recorded` is emitted from the vote ingester transaction (it owns
the writes to `roll_call_votes`), separately from the FTP path's
status / hearing / agenda emitters. Same outbox table, same notifier
dispatch path (committee events skip email until later passes).
"""

from __future__ import annotations

import datetime
import hashlib
import json
import logging
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from ..action_signals import classify_important_action
from ..agenda_positions import agenda_rank_join
from ..alert_policy import NEW_BILLS_TENANT_KEY
from ..config import get_settings
from ..editorial_overlays import event_date
from ..hidden_bill_resurface import resurface_amended_bills
from ..watch_terms import generic_sql
from .editorial_events import action_keys, reconcile_editorial_events

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Committee follows match by ArkLeg committee code
#
# `committees` holds one row per (session, ArkLeg code), and the ingester
# links meetings and agendas to the newest session's row. A follow stores the
# row the user picked, so once the first 2027R rows landed (2026-09-04) a
# follow of a 2026S1 row matched no meeting. Committee follows now reach every
# row with the same ArkLeg code in the same jurisdiction ("kin").
#
# No-backfill gate: every committee-follow match, the followed row included,
# fires only for changes first detected at or after
# _COMMITTEE_CODE_MATCH_SINCE, so this fix does not replay what was missed
# between 2026-09-04 and the ship. The followed row is gated too since the
# 2026-10-27 relink (migration 20261027c_committee_relink): it moved meetings
# and agendas onto the session rows people follow, so a match on the followed
# row can be one the old join never saw.
# ---------------------------------------------------------------------------

_COMMITTEE_CODE_MATCH_SINCE = datetime.datetime(
    2026, 10, 27, 13, 30, tzinfo=datetime.UTC
)


def _committee_kin(follow_col: str) -> str:
    """Rows `(committee_id, gated)` a committee follow reaches.

    The followed row itself plus every other row with the same
    arkleg_committee_id in the same jurisdiction. Every row is gated to
    _COMMITTEE_CODE_MATCH_SINCE (see above). Use as
    `CROSS JOIN LATERAL (...) k`.
    """
    return f"""
        SELECT {follow_col} AS committee_id, true AS gated
        UNION ALL
        SELECT c2.id, true
        FROM committees c1
        JOIN sessions s1 ON s1.id = c1.session_id
        JOIN committees c2
          ON c2.arkleg_committee_id = c1.arkleg_committee_id
         AND c2.id <> c1.id
        JOIN sessions s2
          ON s2.id = c2.session_id
         AND s2.jurisdiction = s1.jurisdiction
        WHERE c1.id = {follow_col}
    """


# The meeting `sm` first had bills on its agenda at or after the cutoff.
# Agenda snapshots are written each poll for every current meeting (empty
# lists included), so a non-empty snapshot dates when the bills appeared.
_AGENDA_FIRST_POSTED_SINCE_CUTOFF = """(
    EXISTS (
        SELECT 1 FROM agenda_snapshots a
        WHERE a.meeting_id = sm.id
          AND a.bill_ids <> '[]'::jsonb
          AND a.captured_at >= CAST(:code_match_since AS timestamptz)
    )
    AND NOT EXISTS (
        SELECT 1 FROM agenda_snapshots a
        WHERE a.meeting_id = sm.id
          AND a.bill_ids <> '[]'::jsonb
          AND a.captured_at < CAST(:code_match_since AS timestamptz)
    )
)"""


def _code_match_params() -> dict[str, Any]:
    return {"code_match_since": _COMMITTEE_CODE_MATCH_SINCE}


# The ingester sat stalled from 2026-10-20 to 2026-10-27 (ArkLeg emptied the
# measures file and the poll aborted before meetings). Its first resumed poll
# must not alert on meetings that already happened, so the meeting emitters
# below skip meetings dated (Central) before the resume day.
_MEETING_ALERT_FLOOR = datetime.date(2026, 10, 27)


def _meeting_floor_params() -> dict[str, Any]:
    return {"meeting_floor": _MEETING_ALERT_FLOOR}


# ---------------------------------------------------------------------------
# Watch-term matching
#
# A watch term matches on WORD boundaries, not as a raw substring. The
# substring rule this replaced was unusable on short terms, and the terms
# people actually save are short: `ems`, `mac`, `pbm`, `psc`, `cpa`, `row`,
# `ai`, `340b` are all live saved terms. Under `position(t in ...)`, `ems`
# fired on "items", "problems", "systems" and "themselves"; `ai` fired on
# "chair" (435 occurrences in the agenda corpus), "available", "medicaid",
# "training" and "claims"; `mac` fired on "pharmacy". Every one of those is a
# lie about why the alert was sent, and the payload's matched_terms shows the
# term, so the recipient cannot even see what went wrong.
#
# The pattern is assembled in SQL from the stored term, per row:
#
#   \m  + escape(term) + (e?s)? + \M
#
# `\m` / `\M` are Postgres's start-of-word / end-of-word assertions. They work
# on phrases as-is: `\mreal estate(e?s)?\M` matches "real estate transfer"
# and not "unreal estates", because only the outer edges are constrained.
#
# `(e?s)?` keeps plurals matching. Requiring `\M` immediately after the term
# would silently stop "data center" matching "data centers", "deed" matching
# "deeds", "tax credit" matching "tax credits" — all live saved terms, all
# things bill titles say in the plural. A silent miss is worse than a false
# positive here: it is indistinguishable from "nothing came up this week".
# Other inflections (-ed, -ing) are NOT preserved; see docs/plan.md.
#
# It is a capturing group, `(e?s)?`, and NOT the non-capturing `(?:e?s)?` it
# wants to be. SQLAlchemy's `text()` scans for `:name` bind parameters, and
# `(?:e?s)` hands it a `:e` — the query then compiles to `(?$1?s)?` and dies
# on a missing bind value. The POSIX classes above survive only because
# `[[:alnum:]]` puts another colon right after the name, which the scanner
# rejects. Nothing reads the capture; it exists to dodge the colon.
#
# ESCAPING. The term is user input from a public signup form and is treated as
# hostile. It never reaches the SQL text: it arrives as a value from
# `jsonb_array_elements_text`, so there is no SQL injection surface at all.
# What is left is regex injection, and `regexp_replace(term, '([[:punct:]])',
# '\\\1', 'g')` closes it by backslash-escaping every punctuation character
# before the term is used as a pattern. In a Postgres ARE, a backslash before a
# non-alphanumeric is that character taken literally, so `(`, `*`, `[`, `\` and
# friends all become inert. Alphanumerics are deliberately left alone, because
# `\d` / `\w` / `\m` are the escapes that DO mean something. With no
# quantifiers or alternation left from the term, catastrophic backtracking is
# not reachable either.
#
# The two CASE guards handle a term that starts or ends with punctuation (e.g.
# a stray leading hyphen). `\m` only holds at a position followed by a word
# character, so emitting it unconditionally would make such a term match
# nothing, silently. Instead the boundary is dropped on that edge and the term
# behaves as it did before.
#
# No minimum term length is enforced. See docs/plan.md — the short terms in
# production are real domain acronyms, and a length floor would delete them.
_WATCH_TERM_PATTERN = r"""(
                          CASE WHEN {term} ~ '^[[:alnum:]_]' THEN '\m' ELSE '' END
                          || regexp_replace({term}, '([[:punct:]])', '\\\1', 'g')
                          || CASE WHEN {term} ~ '[[:alnum:]_]$'
                                  THEN '(e?s)?\M' ELSE '' END
                      )"""


def _term_matches(haystack: str, term: str = "t") -> str:
    """SQL predicate: does watch term `term` occur in `haystack` as a word?

    `haystack` and `term` are SQL expressions written by this module, never
    user input. Case-insensitive via `~*`, so the caller does not have to
    lower() the haystack (callers that already do are harmless).
    """
    return f"{haystack} ~* {_WATCH_TERM_PATTERN.format(term=term)}"


# ---------------------------------------------------------------------------
# Watch-term matching reads only what changed
#
# Every term against every bill and every document's full text is minutes of
# work a pass, nearly all of it repeated. `topic_scan_state` remembers, by
# fingerprint, each follow and each bill or document a finished pass has seen.
# A pass then matches a pair only when either side is new or its fingerprint
# moved: a new bill or document meets every follow, and a new or edited follow
# meets everything its no-backfill date allows.
#
# There is no clock in this, so a row that commits late, or a pass that fails
# (its savepoint takes the state back with it), is picked up by the next pass.
# Matching and remembering are ONE statement, so both see the same rows. A row
# that leaves the candidate set is forgotten, and read again if it returns.
# ---------------------------------------------------------------------------

# In every follow's fingerprint, so a change to the matching rules rereads everything.
_MATCH_RULES = hashlib.md5(  # a fingerprint, not a secret
    (_WATCH_TERM_PATTERN + generic_sql("t")).encode()
).hexdigest()


def _changed_pairs_cte(items_sql: str) -> str:
    """The CTEs `follows`, `items`, `pairs`, `remembered` and `forgotten`.

    `items_sql` selects the candidates as (id, jurisdiction, since, fp). It must
    leave out whatever cannot alert now, and `fp` must cover every column the
    match reads. Join `pairs` (follow_id, item_id) to do the matching. Binds
    :kind and :rules."""
    return f"""
        follows AS MATERIALIZED (
            SELECT s.id, s.jurisdiction, s.created_at,
                   md5(jsonb_build_array(CAST(:rules AS text), s.jurisdiction,
                       extract(epoch FROM s.created_at), s.topic_terms, s.exclude_terms
                   )::text) AS fp
            FROM tenant_watch_subscriptions s
            WHERE s.item_type = 'topic'
        ),
        items AS MATERIALIZED ({items_sql}),
        seen AS MATERIALIZED (
            SELECT side, item_id, fp FROM topic_scan_state WHERE kind = CAST(:kind AS text)
        ),
        new_follows AS MATERIALIZED (
            SELECT f.id, f.fp FROM follows f
            WHERE NOT EXISTS (SELECT 1 FROM seen
                WHERE seen.side = 'follow' AND seen.item_id = f.id AND seen.fp = f.fp)
        ),
        new_items AS MATERIALIZED (
            SELECT i.id, i.fp FROM items i
            WHERE NOT EXISTS (SELECT 1 FROM seen
                WHERE seen.side = 'item' AND seen.item_id = i.id AND seen.fp = i.fp)
        ),
        pairs AS MATERIALIZED (
            SELECT f.id AS follow_id, i.id AS item_id
            FROM new_items n
            JOIN items i ON i.id = n.id
            JOIN follows f ON f.jurisdiction = i.jurisdiction AND i.since >= f.created_at
            UNION
            SELECT f.id, i.id
            FROM new_follows n
            JOIN follows f ON f.id = n.id
            JOIN items i ON i.jurisdiction = f.jurisdiction AND i.since >= f.created_at
        ),
        remembered AS (
            INSERT INTO topic_scan_state (kind, side, item_id, fp)
            SELECT CAST(:kind AS text), 'follow', id, fp FROM new_follows
            UNION ALL
            SELECT CAST(:kind AS text), 'item', id, fp FROM new_items
            ON CONFLICT (kind, side, item_id) DO UPDATE SET fp = EXCLUDED.fp
        ),
        forgotten AS (
            DELETE FROM topic_scan_state t
            WHERE t.kind = CAST(:kind AS text)
              AND NOT EXISTS (SELECT 1 FROM follows WHERE t.side = 'follow' AND follows.id = t.item_id)
              AND NOT EXISTS (SELECT 1 FROM items WHERE t.side = 'item' AND items.id = t.item_id)
        )"""


async def _run_topic_scan(db: AsyncSession, kind: str, sql: str, params: dict[str, Any]) -> int:
    """Run one matching statement, alone. Two at once could each miss a pair
    whose halves the other had not seen; the one that waits its turn instead
    leaves everything for the next pass."""
    alone = (
        await db.execute(
            text("SELECT pg_try_advisory_xact_lock(hashtext('topic_scan:' || CAST(:kind AS text)))"),
            {"kind": kind},
        )
    ).scalar_one()
    if not alone:
        logger.info("%s topic scan already running; left for the next pass", kind)
        return 0
    return (
        await db.execute(text(sql), {**params, "kind": kind, "rules": _MATCH_RULES})
    ).scalar_one()


async def _isolated(db: AsyncSession, emit: Callable[[AsyncSession], Awaitable[int]]) -> int:
    """Run one emitter that matches customers' own watch terms, in a savepoint.

    Postgres can reject a stored term as a pattern. That must cost this
    emitter one pass, never the other alerts or the poll they share a
    transaction with. The next pass tries again.
    """
    try:
        async with db.begin_nested():
            return await emit(db)
    except Exception:
        logger.exception("%s failed; continuing", emit.__name__)
        return 0


async def emit_alert_events(db: AsyncSession) -> None:
    # Every bill emitter joins bill_watchers (migration 0031): the union of
    # per-user tracked_bills and tenant bill subscriptions. Idempotency keys
    # compare BOTH watcher identities with IS NOT DISTINCT FROM (one side is
    # always NULL). Tenant rows get no-backfill date gates where a fact date
    # exists; per-user rows keep their historical semantics.
    await reconcile_editorial_events(db)
    # A bill hidden before its newest amendment comes back first, so the
    # emitters below (which leave hidden bills out) report that amendment.
    # Fail-isolated: a problem here must not stop the alerts.
    try:
        async with db.begin_nested():
            await resurface_amended_bills(db)
    except Exception:
        logger.exception("hidden-bill resurface failed; continuing")
    status = (
        await db.execute(
            text(
                """
                INSERT INTO alert_events
                    (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload)
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    b.id,
                    'status_changed',
                    jsonb_build_object(
                        'new_disposition', b.disposition,
                        'canonical_event_key', 'disposition:' || lower(b.disposition),
                        'status', b.status,
                        'last_action_date', b.last_action_date
                    )
                FROM bill_watchers tb
                JOIN bills b ON b.id = tb.bill_id
                WHERE b.disposition != 'pending'
                  AND NOT editorial_reported(tb.user_id,tb.subscription_item_id,b.id,'disposition:' || lower(b.disposition))
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                        AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                        AND e.bill_id = b.id
                        AND e.event_type = 'status_changed'
                        AND e.payload->>'new_disposition' = b.disposition
                  )
                """
            )
        )
    ).rowcount

    hearings = (
        await db.execute(
            text(
                f"""
                INSERT INTO alert_events
                    (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload)
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    ca.bill_id,
                    'hearing_scheduled',
                    jsonb_build_object(
                        'committee_id', ca.committee_id,
                        'meeting_date', ca.meeting_date,
                        'item_order', live_agenda.position,
                        'position_on_agenda', live_agenda.position,
                        'bill_subtitle', ca.bill_subtitle,
                        -- The meeting and bill, so an agenda email can
                        -- dedupe against agenda_changed by meeting_id.
                        'meeting_id', sm.id::text,
                        'committee_name', c.name,
                        'meeting_local', to_char(ca.meeting_date AT TIME ZONE 'America/Chicago',
                                                 'YYYY-MM-DD"T"HH24:MI'),
                        'location', sm.location,
                        'agenda_url', sm.agenda_pdf_url,
                        'bill_number', b.bill_id,
                        'session_code', s.code,
                        'bill_key', s.code || ':' || b.bill_id,
                        'pulled_from_deferred', ca.pulled_from_deferred
                    )
                FROM bill_watchers tb
                JOIN committee_agendas ca ON ca.bill_id = tb.bill_id
                JOIN bills b ON b.id = ca.bill_id
                JOIN sessions s ON s.id = b.session_id
                LEFT JOIN committees c ON c.id = ca.committee_id
                LEFT JOIN LATERAL (
                    SELECT m.id, m.location, m.agenda_pdf_url
                    FROM scheduled_meetings m
                    WHERE m.committee_id = ca.committee_id
                      AND m.meeting_date = ca.meeting_date
                    ORDER BY m.is_cancelled, m.id
                    LIMIT 1
                ) sm ON true
                {agenda_rank_join("ca.committee_id", "ca.meeting_date", "ca.bill_id")}
                WHERE ca.meeting_date BETWEEN now() AND now() + interval '72 hours'
                  -- A bill on the deferred list is not being heard.
                  AND NOT ca.is_deferred
                  AND NOT editorial_reported(tb.user_id,tb.subscription_item_id,ca.bill_id,
                      'undeferred:' || sm.id || ':' || ca.id)
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                        AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                        AND e.bill_id = ca.bill_id
                        AND e.event_type = 'hearing_scheduled'
                        AND (e.payload->>'meeting_date')::timestamptz = ca.meeting_date
                        AND (e.payload->>'committee_id')::uuid = ca.committee_id
                  )
                """
            )
        )
    ).rowcount

    agendas = await _emit_agenda_posted_events(db)
    # v1 wide-net additions (some may be no-ops until ingester catches up)
    actions = await emit_action_added_events(db)
    important = await emit_important_action_events(db)
    amend_filed = await emit_amendment_filed_events(db)
    amend_status = await emit_amendment_status_changed_events(db)
    sponsors = await emit_sponsor_changed_events(db)
    versions = await emit_version_added_events(db)
    await emit_fiscal_impact_events(db)
    referrals = await emit_committee_referred_events(db)
    agenda_changes = await emit_agenda_changed_events(db)
    agenda_amendments = await emit_agenda_amendment_events(db)
    # Tenant watch-subscription emitters (stage-2 watchlists).
    topic_matches = await _isolated(db, emit_topic_match_events)
    tenant_agendas = await emit_tenant_committee_events(db)
    # Hearing/committee follower emitters (meeting documents + agendas).
    doc_changes = await emit_document_change_events(db)
    hearing_follows = await emit_hearing_follow_events(db)
    doc_topic_matches = await _isolated(db, emit_document_topic_match_events)
    # Interim intelligence feed (tenant subscriptions only): bill-less study
    # agendas and the "recommended for study in the interim" disposition.
    study_agendas = await _isolated(db, emit_study_agenda_events)
    study_recs = await _isolated(db, emit_recommended_for_study_events)
    # Every new bill filed (wave 106Q): one row per bill, for the people who
    # opted in. Logs its own count. In a savepoint, so a problem here (its
    # table not migrated yet, say) costs this one emitter and never the
    # alerts every other emitter above just wrote.
    try:
        async with db.begin_nested():
            await emit_new_bill_filed_events(db)
    except Exception:
        logger.exception("new_bill_filed emission failed; continuing")

    await db.commit()
    if (status or hearings or agendas or actions or important or amend_filed
            or amend_status
            or sponsors or versions or referrals or agenda_changes
            or agenda_amendments or topic_matches or tenant_agendas
            or doc_changes or hearing_follows or doc_topic_matches
            or study_agendas or study_recs):
        logger.info(
            "alert events emitted: status_changed=%d hearing_scheduled=%d "
            "agenda_posted=%d action_added=%d important_action=%d amendment_filed=%d "
            "amendment_status_changed=%d sponsor_changed=%d version_added=%d "
            "committee_referred=%d agenda_changed=%d agenda_amendment=%d "
            "topic_match=%d tenant_agenda_posted=%d document_changes=%d "
            "hearing_follow=%d document_topic_match=%d study_agenda=%d "
            "recommended_for_study=%d",
            status, hearings, agendas, actions, important, amend_filed, amend_status,
            sponsors, versions, referrals, agenda_changes, agenda_amendments,
            topic_matches, tenant_agendas, doc_changes, hearing_follows,
            doc_topic_matches, study_agendas, study_recs,
        )


# ── Every new bill filed (wave 106Q) ──────────────────────────────────────

NEW_BILL_WATERMARK = "new_bill_filed"
# A bill is announced only while its row is this fresh. It bounds the scan and
# is the second fence against a replay: a bill unhidden weeks later, or a
# worker that was down for days, never turns old filings into "new" ones.
NEW_BILL_MAX_AGE_HOURS = 48
# A row inserted now for a bill introduced long ago is a backfill, not a filing.
NEW_BILL_FILED_WITHIN_DAYS = 14
# Arkansas only: the other ingesters load whole datasets at a time.
NEW_BILL_JURISDICTIONS = ("AR",)


async def emit_new_bill_filed_events(
    db: AsyncSession, bill_ids: list[UUID] | None = None
) -> int:
    """One `new_bill_filed` row for each bill the substrate first saw since the watermark.

    Nobody follows these: the row is keyed to no user and no organization
    (`alert_policy.NEW_BILLS_TENANT_KEY`), and the notification router sends
    it to whoever's `new_bills` alert policy is on (off by default).

    A bill counts as newly filed when its row was created after the durable
    watermark (`alert_emit_watermarks`, set once, when the migration ran) and
    inside the last 48 hours, in a session of this year or later that has not
    ended. So shipping this never announces a bill already in the table. A
    missing watermark row is created as "now", which announces nothing.
    Operator-hidden bills and test bills are skipped. Idempotent on the bill
    (unique index uq_alert_events_new_bill_filed). `bill_ids` narrows the pass
    to those bills; None looks at every bill.
    """
    await db.execute(
        text(
            "INSERT INTO alert_emit_watermarks (name, since) VALUES (:n, now()) "
            "ON CONFLICT (name) DO NOTHING"
        ),
        {"n": NEW_BILL_WATERMARK},
    )
    rowcount = (
        await db.execute(
            text(
                """
                INSERT INTO alert_events (tenant_key, bill_id, event_type, payload)
                SELECT
                    :tk,
                    b.id,
                    'new_bill_filed',
                    jsonb_strip_nulls(jsonb_build_object(
                        'bill_key', sess.code || ':' || b.bill_id,
                        'bill_number', b.bill_id,
                        'session_code', sess.code,
                        'jurisdiction', sess.jurisdiction,
                        'bill_title', b.title,
                        'introduced_date', b.introduced_date,
                        'filed_by', b.filed_by
                    ))
                FROM bills b
                JOIN sessions sess ON sess.id = b.session_id
                WHERE b.created_at > (
                          SELECT since FROM alert_emit_watermarks WHERE name = :n)
                  AND b.created_at >= now() - make_interval(hours => CAST(:max_age AS integer))
                  AND sess.jurisdiction = ANY(:jurisdictions)
                  AND sess.year >= extract(year FROM now() AT TIME ZONE 'America/Chicago')::int
                  AND (sess.end_date IS NULL
                       OR sess.end_date >= (now() AT TIME ZONE 'America/Chicago')::date)
                  AND b.disposition = 'pending'
                  AND (b.introduced_date IS NULL
                       OR b.introduced_date
                          >= (now() AT TIME ZONE 'America/Chicago')::date
                             - CAST(:filed_days AS integer))
                  AND coalesce(b.title, '') !~* '\\mtest bill\\M'
                  AND NOT bill_is_hidden(b.id)
                  AND (CAST(:only AS uuid[]) IS NULL OR b.id = ANY(CAST(:only AS uuid[])))
                ON CONFLICT (bill_id) WHERE event_type = 'new_bill_filed' DO NOTHING
                """
            ),
            {
                "tk": NEW_BILLS_TENANT_KEY,
                "n": NEW_BILL_WATERMARK,
                "max_age": NEW_BILL_MAX_AGE_HOURS,
                "filed_days": NEW_BILL_FILED_WITHIN_DAYS,
                "jurisdictions": list(NEW_BILL_JURISDICTIONS),
                "only": bill_ids,
            },
        )
    ).rowcount or 0
    if rowcount:
        logger.info("alert events emitted: new_bill_filed=%d", rowcount)
    return rowcount


async def _emit_agenda_posted_events(db: AsyncSession) -> int:
    """Fires for upcoming meetings on committees a user tracks.

    A meeting is "posted" once we have at least one agenda item for it
    AND its date is in the future. Idempotent on
    (user, committee, scheduled_meeting_id) — re-runs and re-ingests
    don't duplicate. `committee_agendas` uses DELETE+INSERT each poll
    (per CLAUDE.md gotchas), so the idempotency check is the only thing
    keeping noise out.
    """
    # committee_agendas links to scheduled_meetings logically via
    # (committee_id, meeting_date) — there is no FK column. We
    # require at least one matching agenda row before emitting so
    # placeholder meetings without an agenda don't fire.
    return (
        await db.execute(
            text(
                f"""
                INSERT INTO alert_events
                    (user_id, committee_id, event_type, payload)
                SELECT DISTINCT
                    tc.user_id,
                    tc.committee_id,
                    'agenda_posted',
                    jsonb_build_object(
                        'scheduled_meeting_id', sm.id::text,
                        'meeting_date', sm.meeting_date,
                        'is_cancelled', sm.is_cancelled,
                        'location', sm.location,
                        'bill_count', (
                            SELECT count(*) FROM committee_agendas ca2
                            WHERE ca2.committee_id = sm.committee_id
                              AND ca2.meeting_date = sm.meeting_date
                              AND ca2.bill_id IS NOT NULL
                              AND NOT ca2.is_deferred
                        )
                    )
                FROM tracked_committees tc
                CROSS JOIN LATERAL ({_committee_kin("tc.committee_id")}) k
                JOIN scheduled_meetings sm ON sm.committee_id = k.committee_id
                WHERE sm.meeting_date >= now()
                  AND (NOT k.gated OR {_AGENDA_FIRST_POSTED_SINCE_CUTOFF})
                  -- Filter ArkLeg sentinels: any meeting >1 year out is
                  -- a placeholder (e.g. 2030-12-25 12:37 PM CT). The
                  -- ingester doesn't yet strip these — backlog item.
                  AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
                  -- Require at least one *bill* on the agenda. Procedural
                  -- meetings (motions, rules review, no bills) aren't the
                  -- panel-wedge signal — they're noise.
                  AND EXISTS (
                      SELECT 1 FROM committee_agendas ca
                      WHERE ca.committee_id = sm.committee_id
                        AND ca.meeting_date = sm.meeting_date
                        AND ca.bill_id IS NOT NULL
                        AND NOT ca.is_deferred
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.user_id = tc.user_id
                        AND e.committee_id = tc.committee_id
                        AND e.event_type = 'agenda_posted'
                        AND (e.payload->>'scheduled_meeting_id')::uuid = sm.id
                  )
                """
            ),
            _code_match_params(),
        )
    ).rowcount


async def emit_action_added_events(db: AsyncSession) -> int:
    """For every new bill_action on a tracked bill not yet represented
    in alert_events as an 'action_added' for that watcher, insert one row
    per watcher.

    Idempotent: existing alert_events rows with the same
    (user_id, bill_id, event_type='action_added', payload->>'action_id')
    are not re-emitted.

    Column note: bill_actions uses `chamber` (not `chamber_acting`).
    """
    result = await db.execute(
        text("""
            WITH new_rows AS (
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    ba.bill_id,
                    ba.id          AS action_id,
                    ba.action_date,
                    ba.action_description,
                    s.jurisdiction,
                    ba.chamber
                FROM bill_actions ba
                JOIN bills b ON b.id=ba.bill_id JOIN sessions s ON s.id=b.session_id
                JOIN bill_watchers tb ON tb.bill_id = ba.bill_id
                -- Tenant no-backfill gate: a subscription on an old bill must
                -- not replay its action history (per-user rows unchanged).
                WHERE (tb.user_id IS NOT NULL
                       OR ba.action_date >= tb.watcher_since::date)
                  -- BLR quarantined or suppressed rows never alert.
                  AND ba.validation_status IN ('clean','approved')
                  AND NOT EXISTS (
                    SELECT 1 FROM bill_action_import_baselines baseline
                    WHERE baseline.action_id = ba.id
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM alert_events e
                    WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                      AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                      AND e.bill_id  = ba.bill_id
                      AND (
                          (e.event_type = 'action_added' AND e.payload->>'action_id' = ba.id::text)
                          OR (e.payload ? 'editorial_overlay_id'
                              AND e.tenant_key IS NOT DISTINCT FROM tb.tenant_key
                              AND (e.payload->'official_sources') ? ('bill_action:' || ba.id))
                      )
                )
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, created_at)
            SELECT
                gen_random_uuid(),
                user_id,
                tenant_key,
                subscription_item_id,
                bill_id,
                'action_added',
                jsonb_build_object(
                    'action_id',          action_id::text,
                    'jurisdiction',       jurisdiction,
                    'action_date',        action_date,
                    'action_description', action_description,
                    'chamber',            chamber
                ),
                now()
            FROM new_rows
            RETURNING id, payload
        """)
    )
    emitted = result.all()
    tags = []
    for event_id, payload in emitted:
        keys = list(action_keys(payload["action_description"], payload["chamber"],
                                event_date(datetime.datetime.fromisoformat(payload["action_date"]),payload["jurisdiction"])))
        if keys:
            tags.append({"id": event_id, "key": keys[0], "keys": json.dumps(keys)})
    if tags:
        await db.execute(text("""
            UPDATE alert_events SET payload=payload || jsonb_build_object(
                'canonical_event_key',CAST(:key AS text),'canonical_event_keys',CAST(:keys AS jsonb))
            WHERE id=:id
        """), tags)
    rowcount = len(emitted)
    if rowcount:
        logger.info("alert events emitted: action_added=%d", rowcount)
    return rowcount


async def emit_important_action_events(
    db: AsyncSession, *, now: datetime.datetime | None = None
) -> int:
    """One `important_action` per watcher for each action worth an email.

    `action_added` records every bill action and never emails. This picks out
    the few a follower must hear about (a failed or expunged vote, a
    re-referral, rules suspended, an amendment adopted, ...), using
    `action_signals.classify_important_action` on the action TEXT: ArkLeg's
    catch-all code Z1 covers expunge motions and "Objection Withdrawn" alike.

    Off unless IMPORTANT_ACTION_ALERTS_ENABLED. Arkansas bills only (other
    states' action text has none of these patterns). Only actions dated within
    `important_action_max_age_hours` of `now`, and on or after the watcher
    started watching, so neither turning the flag on nor tracking an old bill
    replays history. Archive-imported actions (bill_action_import_baselines)
    never fire. Idempotent on (watcher, bill, payload->>'action_id').

    `now` is a parameter so the SB615 replay can run the emitter at the
    simulated time of each action.
    """
    settings = get_settings()
    if not settings.important_action_alerts_enabled:
        return 0
    now = now or datetime.datetime.now(datetime.UTC)
    since = now - datetime.timedelta(hours=settings.important_action_max_age_hours)
    candidates = (
        await db.execute(
            text(
                """
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    ba.bill_id,
                    ba.id AS action_id,
                    ba.action_date,
                    ba.action_code,
                    ba.action_description,
                    ba.chamber
                FROM bill_actions ba
                JOIN bills b ON b.id = ba.bill_id
                JOIN sessions s ON s.id = b.session_id
                JOIN bill_watchers tb ON tb.bill_id = ba.bill_id
                WHERE s.jurisdiction = 'AR'
                  AND ba.validation_status IN ('clean','approved')
                  AND ba.action_date >= :since
                  AND ba.action_date <= :now
                  AND NOT editorial_reported(tb.user_id,tb.subscription_item_id,ba.bill_id,'bill_action:' || ba.id)
                  AND ba.action_date >= tb.watcher_since
                  AND NOT EXISTS (
                    SELECT 1 FROM bill_action_import_baselines baseline
                    WHERE baseline.action_id = ba.id
                  )
                  AND NOT EXISTS (
                    SELECT 1 FROM alert_events e
                    WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                      AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                      AND e.bill_id = ba.bill_id
                      AND e.event_type = 'important_action'
                      AND e.payload->>'action_id' = ba.id::text
                  )
                ORDER BY ba.action_date, ba.sequence
                """
            ),
            {"since": since, "now": now},
        )
    ).mappings().all()

    rows: list[dict[str, Any]] = []
    for c in candidates:
        signal = classify_important_action(c["action_description"], c["chamber"])
        if signal is None:
            continue
        rows.append(
            {
                "user_id": c["user_id"],
                "tenant_key": c["tenant_key"],
                "subscription_item_id": c["subscription_item_id"],
                "bill_id": c["bill_id"],
                "payload": json.dumps(
                    {
                        "action_id": str(c["action_id"]),
                        "action_date": c["action_date"].isoformat(),
                        "action_code": c["action_code"],
                        "action_description": c["action_description"],
                        "chamber": c["chamber"],
                        "kind": signal.kind,
                        "label": signal.label,
                    }
                ),
            }
        )
    if rows:
        await db.execute(
            text(
                """
                INSERT INTO alert_events
                    (id, user_id, tenant_key, subscription_item_id, bill_id,
                     event_type, payload, created_at)
                VALUES
                    (gen_random_uuid(), :user_id, :tenant_key, :subscription_item_id,
                     :bill_id, 'important_action', CAST(:payload AS jsonb), now())
                """
            ),
            rows,
        )
        logger.info("alert events emitted: important_action=%d", len(rows))
    return len(rows)


async def emit_amendment_filed_events(db: AsyncSession) -> int:
    """One alert_event per new amendment row per watcher.

    Idempotent on (user_id, bill_id, event_type='amendment_filed',
    payload->>'amendment_number', payload->>'chamber'). ArkLeg numbers
    amendments per chamber, so House Amendment 1 and Senate Amendment 1 are
    two events. Re-running never duplicates.

    Column note: amendments has no sponsor_name column. The payload carries
    amendment_number, chamber, amendment_status (filed, adopted, ...),
    filed_date, and the bill's session code so the email can link the
    amendment PDF and say whether it is adopted yet.
    """
    result = await db.execute(
        text("""
            WITH new_amendments AS (
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    a.bill_id,
                    a.id          AS amendment_uuid,
                    a.amendment_number,
                    a.chamber,
                    a.status AS amendment_status,
                    a.filed_date
                FROM amendments a
                JOIN bill_watchers tb ON tb.bill_id = a.bill_id
                -- Tenant no-backfill gate (per-user rows are covered by
                -- track_bill's registration baseline instead).
                WHERE (tb.user_id IS NOT NULL
                       OR a.filed_date IS NULL
                       OR a.filed_date >= tb.watcher_since::date)
                  AND NOT editorial_reported(tb.user_id,tb.subscription_item_id,a.bill_id,
                      'amendment_filed:' || a.chamber || a.amendment_number || ':' || a.id)
                  AND NOT EXISTS (
                    SELECT 1 FROM alert_events e
                    WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                      AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                      AND e.bill_id  = a.bill_id
                      AND e.event_type = 'amendment_filed'
                      AND e.payload->>'amendment_number' = a.amendment_number
                      AND e.payload->>'chamber' IS NOT DISTINCT FROM a.chamber
                )
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, created_at)
            SELECT
                gen_random_uuid(),
                user_id,
                tenant_key,
                subscription_item_id,
                bill_id,
                'amendment_filed',
                jsonb_build_object(
                    'amendment_number', amendment_number,
                    'chamber',          chamber,
                    'canonical_event_key', 'amendment_filed:' || chamber || amendment_number,
                    'amendment_status', amendment_status,
                    'filed_date',       filed_date
                ),
                now()
            FROM new_amendments
            RETURNING id
        """)
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: amendment_filed=%d", rowcount)
    return rowcount


async def emit_amendment_status_changed_events(db: AsyncSession) -> int:
    """One alert_event per amendment.status flip per watcher.

    Tracks 'last emitted status' by inspecting the most recent
    amendment_status_changed event for (user, bill, chamber, amendment_number).
    If amendment.status differs from that, emit a new event.
    The initial 'filed' state is the implicit baseline — no event fires
    when an amendment is created in the 'filed' state.

    Idempotent: re-running with the same amendment.status never duplicates.
    """
    result = await db.execute(
        text("""
            WITH latest_emitted AS (
                SELECT DISTINCT ON (user_id, subscription_item_id, bill_id,
                                    payload->>'chamber', payload->>'amendment_number')
                    user_id,
                    subscription_item_id,
                    bill_id,
                    payload->>'chamber'          AS chamber,
                    payload->>'amendment_number' AS amendment_number,
                    payload->>'new_status'        AS last_status
                FROM alert_events
                WHERE event_type = 'amendment_status_changed'
                ORDER BY user_id, subscription_item_id, bill_id,
                         payload->>'chamber', payload->>'amendment_number', seq DESC
            ),
            deltas AS (
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    a.bill_id,
                    a.amendment_number,
                    a.chamber,
                    COALESCE(le.last_status, 'filed') AS old_status,
                    a.status                           AS new_status
                FROM amendments a
                JOIN bill_watchers tb ON tb.bill_id = a.bill_id
                LEFT JOIN latest_emitted le
                       ON le.user_id IS NOT DISTINCT FROM tb.user_id
                      AND le.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                      AND le.bill_id        = a.bill_id
                      AND le.amendment_number = a.amendment_number
                      AND le.chamber IS NOT DISTINCT FROM a.chamber
                WHERE a.status != COALESCE(le.last_status, 'filed')
                  AND NOT editorial_reported(tb.user_id,tb.subscription_item_id,a.bill_id,
                      'amendment_' || a.status || ':' || a.chamber || a.amendment_number || ':' || a.id)
                  -- Tenant no-backfill gate: a pre-existing adopted/rejected
                  -- amendment isn't news to a brand-new subscription.
                  AND (tb.user_id IS NOT NULL
                       OR a.filed_date IS NULL
                       OR a.filed_date >= tb.watcher_since::date)
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, created_at)
            SELECT
                gen_random_uuid(),
                user_id,
                tenant_key,
                subscription_item_id,
                bill_id,
                'amendment_status_changed',
                jsonb_build_object(
                    'amendment_number', amendment_number,
                    'chamber',          chamber,
                    'canonical_event_key', 'amendment_' || new_status || ':' || chamber || amendment_number,
                    'old_status',       old_status,
                    'new_status',       new_status
                ),
                now()
            FROM deltas
            RETURNING id
        """)
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: amendment_status_changed=%d", rowcount)
    return rowcount


async def emit_sponsor_changed_events(db: AsyncSession) -> int:
    """Detect sponsor adds/removes on tracked bills.

    The 'history' of sponsorship per (user, bill) is what's been emitted
    as sponsor_changed events. The current set is derived from
    bill_sponsors JOIN legislators. The net-known-added set is computed
    from alert_events history (applying add/remove ops in seq order).
    Deltas are emitted: 'added' for current-but-not-in-net-history,
    'removed' for in-net-history-but-not-current.

    Identity key per sponsor: (bill_id, legislator_id) — the unique
    constraint on bill_sponsors. The payload carries sponsor_name and
    sponsor_type (plan template called it 'role' — schema mismatch
    corrected here).

    Two INSERT statements in sequence (adds first, removes second).

    A sponsor already on the bill when a user row started watching is written
    as a baseline row (payload.baseline = true, dispatched_at = now()), hidden
    from the activity feeds and never emailed. Baseline rows are not counted
    in the return value.
    """
    added = await db.execute(
        text("""
            WITH current_sponsors AS (
                SELECT bs.bill_id,
                       bs.legislator_id,
                       l.full_name  AS sponsor_name,
                       bs.sponsor_type,
                       bs.created_at
                FROM bill_sponsors bs
                JOIN legislators l ON l.id = bs.legislator_id
            ),
            historical AS (
                SELECT user_id,
                       subscription_item_id,
                       bill_id,
                       payload->>'sponsor_name'  AS sponsor_name,
                       payload->>'sponsor_type'  AS sponsor_type,
                       payload->>'change'         AS change,
                       seq
                FROM alert_events
                WHERE event_type = 'sponsor_changed'
            ),
            net_history AS (
                -- Sponsors that have been 'added' and never subsequently 'removed'
                SELECT DISTINCT h1.user_id, h1.subscription_item_id, h1.bill_id,
                       h1.sponsor_name, h1.sponsor_type
                FROM historical h1
                WHERE h1.change = 'added'
                  AND NOT EXISTS (
                      SELECT 1 FROM historical h2
                      WHERE h2.user_id IS NOT DISTINCT FROM h1.user_id
                        AND h2.subscription_item_id IS NOT DISTINCT FROM h1.subscription_item_id
                        AND h2.bill_id     = h1.bill_id
                        AND h2.sponsor_name IS NOT DISTINCT FROM h1.sponsor_name
                        AND h2.sponsor_type IS NOT DISTINCT FROM h1.sponsor_type
                        AND h2.change      = 'removed'
                        AND h2.seq         > h1.seq
                  )
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload,
                 created_at, dispatched_at)
            SELECT
                gen_random_uuid(),
                tb.user_id,
                tb.tenant_key,
                tb.subscription_item_id,
                cs.bill_id,
                'sponsor_changed',
                jsonb_build_object(
                    'change',        'added',
                    'sponsor_name',  cs.sponsor_name,
                    'sponsor_type',  cs.sponsor_type
                ) || CASE WHEN cs.created_at < tb.watcher_since
                          THEN jsonb_build_object('baseline', true) ELSE '{}'::jsonb END,
                now(),
                -- The roster a user row saw when it started watching is a
                -- baseline: recorded so a later removal settles, never news.
                CASE WHEN cs.created_at < tb.watcher_since THEN now() END
            FROM current_sponsors cs
            JOIN bill_watchers tb ON tb.bill_id = cs.bill_id
            -- A tenant subscription has no baseline (track_bill writes one
            -- for user rows), so without this a new subscription replays the
            -- bill's whole sponsor roster as "added".
            WHERE (tb.tenant_key IS NULL OR cs.created_at >= tb.watcher_since)
              AND NOT EXISTS (
                SELECT 1 FROM net_history nh
                WHERE nh.user_id IS NOT DISTINCT FROM tb.user_id
                  AND nh.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                  AND nh.bill_id      = cs.bill_id
                  AND nh.sponsor_name = cs.sponsor_name
                  AND nh.sponsor_type = cs.sponsor_type
            )
            RETURNING (payload ? 'baseline') AS baseline
        """)
    )
    added_count = sum(1 for r in added.all() if not r.baseline)

    removed = await db.execute(
        text("""
            WITH current_sponsors AS (
                SELECT bs.bill_id,
                       bs.legislator_id,
                       l.full_name  AS sponsor_name,
                       bs.sponsor_type
                FROM bill_sponsors bs
                JOIN legislators l ON l.id = bs.legislator_id
            ),
            historical AS (
                SELECT user_id,
                       tenant_key,
                       subscription_item_id,
                       bill_id,
                       payload->>'sponsor_name'  AS sponsor_name,
                       payload->>'sponsor_type'  AS sponsor_type,
                       payload->>'change'         AS change,
                       seq
                FROM alert_events
                WHERE event_type = 'sponsor_changed'
            ),
            net_history AS (
                -- Sponsors that have been 'added' and never subsequently 'removed'
                SELECT DISTINCT h1.user_id, h1.tenant_key, h1.subscription_item_id,
                       h1.bill_id, h1.sponsor_name, h1.sponsor_type
                FROM historical h1
                WHERE h1.change = 'added'
                  AND NOT EXISTS (
                      SELECT 1 FROM historical h2
                      WHERE h2.user_id IS NOT DISTINCT FROM h1.user_id
                        AND h2.subscription_item_id IS NOT DISTINCT FROM h1.subscription_item_id
                        AND h2.bill_id     = h1.bill_id
                        AND h2.sponsor_name IS NOT DISTINCT FROM h1.sponsor_name
                        AND h2.sponsor_type IS NOT DISTINCT FROM h1.sponsor_type
                        AND h2.change      = 'removed'
                        AND h2.seq         > h1.seq
                  )
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, created_at)
            SELECT
                gen_random_uuid(),
                nh.user_id,
                nh.tenant_key,
                nh.subscription_item_id,
                nh.bill_id,
                'sponsor_changed',
                jsonb_build_object(
                    'change',        'removed',
                    'sponsor_name',  nh.sponsor_name,
                    'sponsor_type',  nh.sponsor_type
                ),
                now()
            FROM net_history nh
            WHERE NOT EXISTS (
                SELECT 1 FROM current_sponsors cs
                WHERE cs.bill_id      = nh.bill_id
                  AND cs.sponsor_name = nh.sponsor_name
                  AND cs.sponsor_type = nh.sponsor_type
            )
            RETURNING id
        """)
    )
    removed_count = len(removed.all())

    total = added_count + removed_count
    if total:
        logger.info(
            "alert events emitted: sponsor_changed added=%d removed=%d",
            added_count,
            removed_count,
        )
    return total


async def emit_fiscal_impact_events(db: AsyncSession, bill_id: UUID | None = None) -> int:
    """Deliver each filing revision once to identities already watching the bill."""
    scope = "WHERE f.bill_id = CAST(:bill_id AS uuid)" if bill_id is not None else ""
    result = await db.execute(text(f"""
        WITH candidates AS (
            SELECT w.user_id, w.tenant_key, w.subscription_item_id, f.bill_id, f.id,
                   f.title, f.agency, f.posted_at, f.cost_summary, f.pdf_url,
                   coalesce(f.content_hash, '') AS revision
            FROM bill_fiscal_impacts f
            JOIN bill_watchers w ON w.bill_id = f.bill_id AND w.watcher_since <= f.updated_at
            {scope}
        )
        INSERT INTO alert_events (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload)
        SELECT c.user_id, c.tenant_key, c.subscription_item_id, c.bill_id, 'fiscal_impact_posted',
               jsonb_build_object('fiscal_impact_id', c.id, 'content_hash', c.revision,
                                  'title', c.title, 'agency', c.agency, 'posted_at', c.posted_at,
                                  'cost_summary', c.cost_summary, 'pdf_url', c.pdf_url)
        FROM candidates c
        WHERE NOT EXISTS (
            SELECT 1 FROM alert_events e
            WHERE e.event_type = 'fiscal_impact_posted'
              AND e.bill_id = c.bill_id
              AND e.user_id IS NOT DISTINCT FROM c.user_id
              AND e.subscription_item_id IS NOT DISTINCT FROM c.subscription_item_id
              AND e.payload->>'fiscal_impact_id' = c.id::text
              AND e.payload->>'content_hash' = c.revision
        )
        ON CONFLICT DO NOTHING
        RETURNING id
    """), {"bill_id": bill_id} if bill_id is not None else {})
    count = len(result.all())
    if count:
        logger.info("alert events emitted: fiscal_impact_posted=%d", count)
    return count


async def emit_version_added_events(db: AsyncSession) -> int:
    """One alert_event per new bill_versions row per watcher.

    Populated by the LegiScan version ingester (workers/legiscan_versions_ingester).

    Idempotent on (user_id, bill_id, event_type='version_added',
    payload->>'doc_id'). Re-running never duplicates.

    Column note: bill_versions is keyed on doc_id (the LegiScan per-document id).
    version_label is NOT unique per bill — one measure can have two texts of the
    same label (e.g. engrossed in both chambers), each a distinct doc_id, so the
    idempotency key MUST be doc_id, not version_label. COALESCE to version_label
    only as a defensive fallback for any future row that lacks a doc_id.

    A version already on file when a user row started watching is written as a
    baseline row (payload.baseline = true, dispatched_at = now()) and is not
    counted in the return value.
    """
    result = await db.execute(
        text("""
            WITH new_versions AS (
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    v.bill_id,
                    v.id          AS version_uuid,
                    v.doc_id,
                    v.version_label,
                    v.pdf_url,
                    v.filed_date,
                    -- A text already on file when a user row started watching.
                    (tb.user_id IS NOT NULL AND v.created_at < tb.watcher_since) AS is_baseline
                FROM bill_versions v
                JOIN bill_watchers tb ON tb.bill_id = v.bill_id
                -- Tenant no-backfill gate: old text versions aren't news to a
                -- brand-new subscription (user rows get a baseline row instead).
                WHERE (tb.user_id IS NOT NULL
                       OR v.filed_date IS NULL
                       OR v.filed_date >= tb.watcher_since::date)
                  AND NOT EXISTS (
                    SELECT 1 FROM alert_events e
                    WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                      AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                      AND e.bill_id   = v.bill_id
                      AND e.event_type = 'version_added'
                      AND COALESCE(e.payload->>'doc_id', e.payload->>'version_label')
                          = COALESCE(v.doc_id::text, v.version_label)
                )
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload,
                 created_at, dispatched_at)
            SELECT
                gen_random_uuid(),
                user_id,
                tenant_key,
                subscription_item_id,
                bill_id,
                'version_added',
                jsonb_build_object(
                    'doc_id',        doc_id,
                    'version_label', version_label,
                    'pdf_url',       pdf_url,
                    'filed_date',    filed_date
                ) || CASE WHEN is_baseline
                          THEN jsonb_build_object('baseline', true) ELSE '{}'::jsonb END,
                now(),
                CASE WHEN is_baseline THEN now() END
            FROM new_versions
            RETURNING (payload ? 'baseline') AS baseline
        """)
    )
    rowcount = sum(1 for r in result.all() if not r.baseline)
    if rowcount:
        logger.info("alert events emitted: version_added=%d", rowcount)
    return rowcount


async def emit_committee_referred_events(db: AsyncSession) -> int:
    """One alert_event per (user, bill) when bills.current_committee_id
    differs from the most recently emitted committee_referred event.

    NOTE: no-op in production until the arkleg ingester learns to populate
    bills.current_committee_id. The column + emitter ship together so the
    substrate is forward-compatible; until then this function returns 0 every
    run.

    The first observation per (user, bill) is a baseline row
    (payload.baseline = true, dispatched_at = now()), hidden by /me/diff-events
    by default. Subsequent transitions emit non-baseline rows.

    Idempotent: re-running with the same current_committee_id emits nothing.

    Column notes (verified against live schema 2026-05-24):
    - bills.current_committee_id: UUID nullable FK → committees.id
    - committees.name: VARCHAR(256) NOT NULL
    - committees.chamber: VARCHAR(8) nullable
    """
    result = await db.execute(
        text("""
            WITH latest_emitted AS (
                SELECT DISTINCT ON (user_id, subscription_item_id, bill_id)
                    user_id, subscription_item_id, bill_id,
                    payload->>'to_committee_id' AS last_committee_id
                FROM alert_events
                WHERE event_type = 'committee_referred'
                ORDER BY user_id, subscription_item_id, bill_id, seq DESC
            ),
            deltas AS (
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    b.id                        AS bill_id,
                    b.current_committee_id      AS to_committee_id,
                    cto.name                    AS to_committee_name,
                    cto.chamber                 AS chamber,
                    le.last_committee_id        AS from_committee_id,
                    cfrom.name                  AS from_committee_name,
                    CASE WHEN le.last_committee_id IS NULL THEN true ELSE false END
                                                AS is_baseline
                FROM bills b
                JOIN bill_watchers tb ON tb.bill_id = b.id
                LEFT JOIN latest_emitted le
                    ON le.user_id IS NOT DISTINCT FROM tb.user_id
                   AND le.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                   AND le.bill_id = b.id
                LEFT JOIN committees cto
                    ON cto.id = b.current_committee_id
                LEFT JOIN committees cfrom
                    ON cfrom.id::text = le.last_committee_id
                WHERE b.current_committee_id IS NOT NULL
                  AND (
                      le.last_committee_id IS NULL
                      OR b.current_committee_id::text != le.last_committee_id
                  )
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, event_type, payload, created_at, dispatched_at)
            SELECT
                gen_random_uuid(),
                user_id,
                tenant_key,
                subscription_item_id,
                bill_id,
                'committee_referred',
                jsonb_build_object(
                    'from_committee_name', from_committee_name,
                    'from_committee_id',   from_committee_id,
                    'to_committee_name',   to_committee_name,
                    'to_committee_id',     to_committee_id::text,
                    'chamber',             chamber,
                    'baseline',            is_baseline
                ),
                now(),
                CASE WHEN is_baseline THEN now() ELSE NULL END
            FROM deltas
            RETURNING id
        """)
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: committee_referred=%d", rowcount)
    return rowcount


# How far back emit_agenda_changed_events looks for new agenda snapshots. The
# ingester writes a snapshot and runs the emitters in the same poll, so a new
# snapshot is normally diffed within minutes. A day rides out a run of failed
# polls, and keeps a deploy from replaying months of old snapshot pairs. Past
# the window only an upcoming meeting's current agenda is still read (see
# _AGENDA_PAIRS_CTE).
_AGENDA_DIFF_WINDOW = datetime.timedelta(hours=24)

# A meeting's first snapshot from a source counts as a newly posted agenda
# only when the ingester was already snapshotting that source this long
# before. On a fresh database, or when a new source starts writing, the first
# poll snapshots every meeting already on the calendar at once; none of those
# is news, so none alerts.
_AGENDA_WARM_UP = datetime.timedelta(minutes=15)

# One snapshot per source (FTP feed, agenda PDF), latest first. The FTP pass
# and the PDF pass each write their own bill list for a meeting (the PDF list
# leaves out what FTP has), so consecutive snapshots across sources disagree
# without the agenda changing. Diffing within a source keeps that churn out of
# alerts.
#
# A pair is read when its newest snapshot is inside the window (`fresh`), or,
# for an upcoming meeting, when it is the meeting's newest snapshot of all: the
# agenda as it stands. Past the window nothing is announced as added (a first
# snapshot or a later one), and a removal is announced only for a bill this
# watcher was told was added.
_AGENDA_PAIRS_CTE = """
    ranked AS (
        SELECT a.meeting_id, a.source, a.bill_ids, a.captured_at,
               ROW_NUMBER() OVER (
                   PARTITION BY a.meeting_id, a.source
                   ORDER BY a.captured_at DESC, a.id DESC
               ) AS rn,
               max(a.captured_at) OVER (PARTITION BY a.meeting_id) AS meeting_latest
        FROM agenda_snapshots a
        WHERE a.meeting_id IN (
            SELECT meeting_id FROM agenda_snapshots
            WHERE captured_at >= now() - CAST(:window AS interval)
            UNION
            SELECT id FROM scheduled_meetings
            WHERE meeting_date >= now()
        )
    ),
    pairs AS (
        SELECT n.meeting_id, n.source, n.bill_ids AS new_ids,
               n.captured_at AS detected_at, p.bill_ids AS old_ids,
               n.captured_at >= now() - CAST(:window AS interval) AS fresh
        FROM ranked n
        JOIN scheduled_meetings m0 ON m0.id = n.meeting_id
        LEFT JOIN ranked p
          ON p.meeting_id = n.meeting_id AND p.source = n.source AND p.rn = 2
        WHERE n.rn = 1
          AND (n.captured_at >= now() - CAST(:window AS interval)
               OR (n.captured_at = n.meeting_latest AND m0.meeting_date >= now()))
    ),
    on_agenda AS (
        -- What the agenda lists now: every source's latest list, together.
        SELECT r.meeting_id, x.bid
        FROM ranked r
        CROSS JOIN LATERAL jsonb_array_elements_text(r.bill_ids) AS x(bid)
        WHERE r.rn = 1
    )
"""

# The last agenda_changed change ('added' or 'removed') this watcher got for
# this bill on this meeting, or NULL. Every agenda emitter path checks it, so
# a bill is announced once per stay on an agenda, whichever source saw it.
_LAST_AGENDA_CHANGE = """(
    SELECT e.payload->>'change' FROM alert_events e
    WHERE e.event_type = 'agenda_changed'
      AND e.bill_id = b.id
      AND e.user_id IS NOT DISTINCT FROM tb.user_id
      AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
      AND e.payload->>'meeting_id' = sm.id::text
    ORDER BY e.seq DESC
    LIMIT 1
)"""

# Payload fields every agenda_changed event carries: enough for an "on the
# agenda" email and the app's agenda flag without another lookup.
_AGENDA_EVENT_FIELDS = """
    'meeting_id', sm.id::text,
    'arkleg_meeting_id', sm.arkleg_meeting_id,
    'hearing_slug', sm.arkleg_hearing_slug,
    'committee_id', sm.committee_id::text,
    'committee_name', c.name,
    'meeting_date', sm.meeting_date,
    'meeting_local', to_char(sm.meeting_date AT TIME ZONE 'America/Chicago',
                             'YYYY-MM-DD"T"HH24:MI'),
    'location', sm.location,
    'agenda_url', sm.agenda_pdf_url,
    'bill_number', b.bill_id,
    'session_code', s.code,
    'bill_key', s.code || ':' || b.bill_id,
    'bill_title', b.title,
    'source', m.source,
    'detected_at', m.detected_at
"""


# Is this bill's agenda row for meeting `sm` flagged `{flag}`? Agenda rows
# join a meeting by committee and Central calendar date (the hearings API's
# join): the FTP feed's meeting time can differ from the meeting's.
_AGENDA_ITEM_FLAG = """EXISTS (
    SELECT 1 FROM committee_agendas caf
    WHERE caf.committee_id = sm.committee_id
      AND caf.bill_id = b.id
      AND (caf.meeting_date AT TIME ZONE 'America/Chicago')::date
          = (sm.meeting_date AT TIME ZONE 'America/Chicago')::date
      AND caf.{flag}
)"""


async def emit_agenda_changed_events(db: AsyncSession) -> int:
    """Bills added to or removed from a meeting's agenda, one row per watcher.

    Each source's snapshots (see _AGENDA_PAIRS_CTE) are diffed newest against
    the one before. A bill in the newest list and not the one before is
    `added`; the reverse is `removed`, unless another source still lists it.

    A newly posted agenda: the first snapshot of a future meeting has nothing
    to diff against, and until 2026-11-30 it was treated as a silent
    baseline, so a bill on a brand-new agenda never alerted. Now every bill
    on that first snapshot is `added` with `new_agenda: true`, after the
    warm-up check (_AGENDA_WARM_UP) so a fresh ingester does not announce the
    whole calendar.

    Exactly once: a bill is `added` only when this watcher's last change for
    it on this meeting is not already `added`, and `removed` only when it is
    not already `removed`. Re-runs, later identical snapshots and a second
    source seeing the same bill add nothing; a bill pulled and put back
    alerts again. The window (_AGENDA_DIFF_WINDOW) bounds what a deploy or a
    restart can replay.

    Reorders are not detected, only added and removed.

    Deferred bills: snapshots list only the live agenda (the ingester leaves
    deferred rows out), so a bill on the deferred list is never `added`, and
    one pulled back onto the agenda is, with `pulled_from_deferred: true`. A
    bill moved from the agenda to the deferred list is `removed` with
    `is_deferred: true`, but only for a watcher whose last change was
    `added`; anyone never told it was on the agenda hears nothing.
    """
    params = {
        "window": _AGENDA_DIFF_WINDOW,
        "warm_up": _AGENDA_WARM_UP,
        **_meeting_floor_params(),
    }
    added_result = await db.execute(text(f"""
        WITH {_AGENDA_PAIRS_CTE},
        moves AS (
            SELECT p.meeting_id, p.source, p.detected_at, x.bid, x.pos,
                   (p.old_ids IS NULL) AS new_agenda
            FROM pairs p
            CROSS JOIN LATERAL jsonb_array_elements_text(p.new_ids)
                 WITH ORDINALITY AS x(bid, pos)
            -- Only a change detected inside the window is news. An older
            -- pair (read for removals) never announces an addition, so a
            -- deploy or a new watcher does not get days-old agendas mailed.
            WHERE (p.old_ids IS NOT NULL
                   AND p.fresh
                   AND NOT p.old_ids @> jsonb_build_array(x.bid))
               OR (p.old_ids IS NULL
                   AND p.fresh
                   AND EXISTS (
                       SELECT 1 FROM agenda_snapshots w
                       WHERE w.source = p.source
                         AND w.captured_at
                             < p.detected_at - CAST(:warm_up AS interval)
                   ))
        )
        INSERT INTO alert_events (id, user_id, tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at)
        SELECT DISTINCT ON (tb.user_id, tb.subscription_item_id, b.id, sm.id)
            gen_random_uuid(), tb.user_id, tb.tenant_key, tb.subscription_item_id, b.id, sm.committee_id,
            'agenda_changed',
            jsonb_build_object(
                'change', 'added',
                'new_agenda', m.new_agenda,
                'position_on_agenda', coalesce(live_agenda.position, m.pos),
                'pulled_from_deferred', {_AGENDA_ITEM_FLAG.format(flag="pulled_from_deferred")},
                {_AGENDA_EVENT_FIELDS}
            ),
            now()
        FROM moves m
        JOIN scheduled_meetings sm ON sm.id = m.meeting_id
        LEFT JOIN committees c ON c.id = sm.committee_id
        JOIN bills b ON b.id::text = m.bid
        JOIN sessions s ON s.id = b.session_id
        JOIN bill_watchers tb ON tb.bill_id = b.id
        {agenda_rank_join("sm.committee_id", "sm.meeting_date", "b.id")}
        WHERE NOT coalesce(live_agenda.is_deferred, false)
          AND (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
          -- Sentinel guard: ArkLeg parks placeholders >1yr out.
          AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
          -- A first snapshot announces only an upcoming meeting.
          AND (NOT m.new_agenda OR sm.meeting_date >= now())
          AND NOT EXISTS (
              SELECT 1 FROM committee_agendas ca WHERE ca.committee_id=sm.committee_id
                AND ca.meeting_date::date=sm.meeting_date::date AND ca.bill_id=b.id
                AND editorial_reported(tb.user_id,tb.subscription_item_id,b.id,
                    'undeferred:' || sm.id || ':' || ca.id))
          AND coalesce({_LAST_AGENDA_CHANGE}, 'removed') <> 'added'
        ORDER BY tb.user_id, tb.subscription_item_id, b.id, sm.id, m.detected_at, m.pos
        RETURNING id
    """), params)
    added_count = len(added_result.all())

    removed_result = await db.execute(text(f"""
        WITH {_AGENDA_PAIRS_CTE},
        moves AS (
            SELECT p.meeting_id, p.source, p.detected_at, x.bid, p.fresh
            FROM pairs p
            CROSS JOIN LATERAL jsonb_array_elements_text(p.old_ids) AS x(bid)
            WHERE p.old_ids IS NOT NULL
              AND NOT p.new_ids @> jsonb_build_array(x.bid)
              AND NOT EXISTS (
                  SELECT 1 FROM on_agenda o
                  WHERE o.meeting_id = p.meeting_id AND o.bid = x.bid
              )
        )
        INSERT INTO alert_events (id, user_id, tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at)
        SELECT DISTINCT ON (tb.user_id, tb.subscription_item_id, b.id, sm.id)
            gen_random_uuid(), tb.user_id, tb.tenant_key, tb.subscription_item_id, b.id, sm.committee_id,
            'agenda_changed',
            jsonb_build_object(
                'change', 'removed',
                'is_deferred', {_AGENDA_ITEM_FLAG.format(flag="is_deferred")},
                {_AGENDA_EVENT_FIELDS}
            ),
            now()
        FROM moves m
        JOIN scheduled_meetings sm ON sm.id = m.meeting_id
        LEFT JOIN committees c ON c.id = sm.committee_id
        JOIN bills b ON b.id::text = m.bid
        JOIN sessions s ON s.id = b.session_id
        JOIN bill_watchers tb ON tb.bill_id = b.id
        WHERE (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
          -- Sentinel guard: ArkLeg parks placeholders >1yr out.
          AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
          AND NOT EXISTS (
              SELECT 1 FROM committee_agendas ca WHERE ca.committee_id=sm.committee_id
                AND ca.meeting_date::date=sm.meeting_date::date AND ca.bill_id=b.id
                AND editorial_reported(tb.user_id,tb.subscription_item_id,b.id,
                    'deferred:' || sm.id || ':' || ca.id))
          AND coalesce({_LAST_AGENDA_CHANGE}, 'none')
              IN (CASE WHEN m.fresh
                        -- A bill moved to the deferred list is news only
                        -- to a watcher told it was on the agenda.
                        AND NOT {_AGENDA_ITEM_FLAG.format(flag="is_deferred")}
                       THEN 'none' END,
                  'added')
        ORDER BY tb.user_id, tb.subscription_item_id, b.id, sm.id, m.detected_at
        RETURNING id
    """), params)
    removed_count = len(removed_result.all())

    total = added_count + removed_count
    if total:
        logger.info(
            "alert events emitted: agenda_changed added=%d removed=%d",
            added_count,
            removed_count,
        )
    return total


# Window matching "upcoming hearing" — an amendment on a bill heard within
# this many days is the payable signal. Wider than hearing_scheduled's 72h
# because amendments often land days ahead of a meeting; bounded so we don't
# fire on agenda slots months out.
_AGENDA_AMENDMENT_HORIZON_DAYS = 7


async def emit_agenda_amendment_events(db: AsyncSession) -> int:
    """Fire when an amendment exists for a bill on an UPCOMING committee agenda.

    The marquee "amendment to a hearing" signal: an amendment filed against a
    bill scheduled to be heard. Distinct from `amendment_filed` (which fires
    for any amendment on a *tracked bill* with no agenda context) — this joins
    the amendment to a near-future agenda slot and carries the meeting, and it
    also reaches committee-watchers who don't track the bill itself.

    Watchers: both bill-watchers (tracked_bills) AND committee-watchers
    (tracked_committees) — a lobbyist tracking a committee's hearings learns an
    agenda bill was just amended even without tracking the bill. The row is
    bill-keyed AND committee-keyed (both columns set) so it delivers via the
    existing bill-keyed notifier path.

    Idempotent on (user, bill, event_type='agenda_amendment',
    payload->>'chamber', payload->>'amendment_number', payload->>'meeting_date').
    A new amendment — or the same amendment on a rescheduled meeting — fires
    once more.
    """
    result = await db.execute(
        text(
            f"""
            WITH watchers AS (
                -- bill-watchers: per-user tracked bills + tenant bill subscriptions
                SELECT tb.user_id, tb.tenant_key, tb.subscription_item_id,
                       ca.bill_id, ca.committee_id, ca.meeting_date,
                       false AS gated
                FROM bill_watchers tb
                JOIN committee_agendas ca ON ca.bill_id = tb.bill_id
                WHERE ca.bill_id IS NOT NULL
                  AND NOT ca.is_deferred
                  AND ca.meeting_date >= now()
                  AND ca.meeting_date < now() + (:horizon_days || ' days')::interval
                UNION
                -- per-user committee watchers
                SELECT tc.user_id, NULL::text, NULL::uuid,
                       ca.bill_id, ca.committee_id, ca.meeting_date,
                       k.gated
                FROM tracked_committees tc
                CROSS JOIN LATERAL ({_committee_kin("tc.committee_id")}) k
                JOIN committee_agendas ca ON ca.committee_id = k.committee_id
                WHERE ca.bill_id IS NOT NULL
                  AND NOT ca.is_deferred
                  AND ca.meeting_date >= now()
                  AND ca.meeting_date < now() + (:horizon_days || ' days')::interval
                UNION
                -- tenant committee subscriptions (watchlists)
                SELECT NULL::uuid, s.tenant_key, s.id,
                       ca.bill_id, ca.committee_id, ca.meeting_date,
                       k.gated
                FROM tenant_watch_subscriptions s
                CROSS JOIN LATERAL ({_committee_kin("s.committee_id")}) k
                JOIN committee_agendas ca ON ca.committee_id = k.committee_id
                WHERE s.item_type = 'committee'
                  AND ca.bill_id IS NOT NULL
                  AND NOT ca.is_deferred
                  AND ca.meeting_date >= now()
                  AND ca.meeting_date < now() + (:horizon_days || ' days')::interval
            ),
            pairs AS (
                SELECT DISTINCT
                    w.user_id, w.tenant_key, w.subscription_item_id,
                    w.bill_id, w.committee_id, w.meeting_date,
                    a.amendment_number, a.chamber, a.status, a.filed_date
                FROM watchers w
                JOIN amendments a ON a.bill_id = w.bill_id
                -- A committee match fires for amendments first
                -- seen after the cutoff. DISTINCT drops gated, so a user
                -- reached as both bill and committee watcher gets one row.
                WHERE (NOT w.gated OR a.created_at >= CAST(:code_match_since AS timestamptz))
                  AND NOT editorial_reported(w.user_id,w.subscription_item_id,a.bill_id,
                      'amendment_filed:' || a.chamber || a.amendment_number || ':' || a.id)
            )
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at)
            SELECT
                gen_random_uuid(), p.user_id, p.tenant_key, p.subscription_item_id, p.bill_id, p.committee_id,
                'agenda_amendment',
                jsonb_build_object(
                    'amendment_number', p.amendment_number,
                    'chamber',          p.chamber,
                    'amendment_status', p.status,
                    'filed_date',       p.filed_date,
                    'committee_name',   c.name,
                    'meeting_date',     p.meeting_date
                ),
                now()
            FROM pairs p
            LEFT JOIN committees c ON c.id = p.committee_id
            WHERE NOT EXISTS (
                SELECT 1 FROM alert_events e
                WHERE e.user_id IS NOT DISTINCT FROM p.user_id
                  AND e.subscription_item_id IS NOT DISTINCT FROM p.subscription_item_id
                  AND e.bill_id    = p.bill_id
                  AND e.event_type = 'agenda_amendment'
                  AND e.payload->>'amendment_number' = p.amendment_number
                  AND e.payload->>'chamber' IS NOT DISTINCT FROM p.chamber
                  AND (e.payload->>'meeting_date')::timestamptz = p.meeting_date
            )
            RETURNING id
            """
        ),
        {"horizon_days": str(_AGENDA_AMENDMENT_HORIZON_DAYS), **_code_match_params()},
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: agenda_amendment=%d", rowcount)
    return rowcount


async def emit_vote_recorded_events(db: AsyncSession) -> int:
    """Emit `vote_recorded` for tracked bills with newly-ingested votes.

    Called by the vote ingester after persisting roll-call rows, in the
    same transaction. Idempotent on (user_id, bill_id, vote_id).

    `result` ('passed' / 'failed') comes from the bill action that carries the
    same roll-call number, never from the tally: the votes a bill needs depend
    on the chamber and the bill (appropriations need three-fourths), so 12-17
    alone cannot say what happened. With no matching action yet, `result` is
    NULL and the email says only the tally.
    """
    await reconcile_editorial_events(db)
    rowcount = (
        await db.execute(
            text(
                """
                INSERT INTO alert_events
                    (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload)
                SELECT
                    tb.user_id,
                    tb.tenant_key,
                    tb.subscription_item_id,
                    rcv.bill_id,
                    'vote_recorded',
                    jsonb_build_object(
                        'vote_id', rcv.id::text,
                        'chamber', rcv.chamber,
                        'arkleg_rcs', rcv.arkleg_rcs,
                        'vote_date', rcv.vote_date,
                        'yeas', rcv.yeas,
                        'nays', rcv.nays,
                        'present', rcv.present,
                        'non_voting', rcv.non_voting,
                        'excused', rcv.excused,
                        'source_url', rcv.source_url,
                        'result', res.result,
                        'action_id', res.action_id,
                        'action_description', res.action_description,
                        'action_date', res.action_date
                    )
                FROM bill_watchers tb
                JOIN roll_call_votes rcv ON rcv.bill_id = tb.bill_id
                LEFT JOIN LATERAL (
                    SELECT
                        CASE
                            -- "The vote by which SB443 Failed to Pass was
                            -- expunged": the roll call is the expunge motion,
                            -- and its own outcome is not "failed". Say nothing.
                            WHEN ba.action_description ~* 'expunge' THEN NULL
                            WHEN ba.action_description ~* '\\mfail' THEN 'failed'
                            WHEN ba.action_description
                                 ~* '\\m(passed|adopted|concurred in|carried)' THEN 'passed'
                        END AS result,
                        ba.id AS action_id,
                        ba.action_description,
                        ba.action_date
                    FROM bill_actions ba
                    WHERE ba.bill_id = rcv.bill_id
                      AND ba.arkleg_rcs = rcv.arkleg_rcs
                      AND ba.validation_status IN ('clean','approved')
                    ORDER BY (ba.chamber IS NOT DISTINCT FROM rcv.chamber) DESC,
                             ba.action_date DESC
                    LIMIT 1
                ) res ON true
                -- Tenant no-backfill gate: historical roll calls aren't news
                -- to a brand-new subscription (per-user behavior unchanged —
                -- track_bill baselines existing votes at registration).
                WHERE (tb.user_id IS NOT NULL
                       OR rcv.vote_date IS NULL
                       OR rcv.vote_date >= tb.watcher_since)
                  AND NOT EXISTS (SELECT 1 FROM bill_action_import_baselines baseline
                                  WHERE baseline.action_id = res.action_id)
                  -- A roll call whose action row is withheld by BLR validation
                  -- may belong to another bill; never announce it.
                  AND NOT EXISTS (SELECT 1 FROM bill_actions withheld
                                  WHERE withheld.bill_id = rcv.bill_id
                                    AND withheld.arkleg_rcs = rcv.arkleg_rcs
                                    AND withheld.validation_status IN ('quarantined','suppressed'))
                  AND (res.result IS NOT NULL OR
                       (rcv.yeas >= 0 AND rcv.nays >= 0 AND (rcv.yeas > 0 OR rcv.nays > 0)))
                  AND NOT editorial_reported(tb.user_id,tb.subscription_item_id,rcv.bill_id,
                      'roll_call:' || rcv.chamber || ':' || rcv.arkleg_rcs)
                  AND NOT EXISTS (
                    SELECT 1 FROM alert_events e
                    WHERE e.user_id IS NOT DISTINCT FROM tb.user_id
                      AND e.subscription_item_id IS NOT DISTINCT FROM tb.subscription_item_id
                      AND e.bill_id = rcv.bill_id
                      AND e.event_type = 'vote_recorded'
                      AND (e.payload->>'vote_id')::uuid = rcv.id
                )
                """
            )
        )
    ).rowcount
    if rowcount:
        logger.info("alert events emitted: vote_recorded=%d", rowcount)
    return rowcount


# ---------------------------------------------------------------------------
# Tenant watch-subscription emitters (stage-2 watchlists contract)
#
# These fire TENANT-keyed events (tenant_key + subscription_item_id, NULL
# user_id) off tenant_watch_subscriptions — the StateGov app's derived
# subscription set. The notifier's user JOIN naturally excludes them from
# email (fan-out to notify_emails is a later pass); they surface through
# GET /api/tenants/{key}/alerts.
# ---------------------------------------------------------------------------


async def emit_topic_match_events(db: AsyncSession) -> int:
    """New filings matching a topic subscription's watch terms.

    The product promise behind watchlist topic terms: "new filings that match
    get proposed." Matches title+subtitle on WORD boundaries, case-insensitively
    (see _term_matches). NEW FILINGS ONLY — a bill emits only if the substrate
    first saw it (bills.created_at) after the subscription existed, so
    registering a topic never replays the historical backlog (the
    dead-bill-email lesson). Idempotent on (subscription, bill). Payload carries
    matched_terms — the "why it matched" trust requirement.

    `exclude_terms` is the negative half: a bill whose title or subtitle
    contains ANY excluded term emits nothing, even when a positive term also
    matched. Exclusion wins on purpose: "don't tell me about resolutions
    honoring people" is only worth saying if it beats the broad term that
    dragged them in. NULL (every row that predates the column, and every app
    tenant) leaves the pass exactly as it was.

    Reads only bills and follows that changed (see _changed_pairs_cte).
    """
    bill_text = "lower(coalesce(b.title, '') || ' ' || coalesce(b.subtitle, ''))"
    # A bill can alert while it is pending; its title, subtitle and dates decide on what.
    bills = """
            SELECT b.id, sess.jurisdiction, b.created_at AS since,
                   md5(jsonb_build_array(sess.jurisdiction, b.title, b.subtitle,
                       b.introduced_date, extract(epoch FROM b.created_at))::text) AS fp
            FROM bills b
            JOIN sessions sess ON sess.id = b.session_id
            WHERE b.disposition = 'pending'
              AND b.introduced_date IS NOT NULL
              AND b.created_at >= (SELECT min(created_at) FROM follows)
              AND coalesce(b.title, '') !~* '\\mtest bill\\M'"""
    rowcount = await _run_topic_scan(
        db,
        "bill",
        f"""
                WITH {_changed_pairs_cte(bills)},
                alerted AS (
                INSERT INTO alert_events
                    (tenant_key, subscription_item_id, bill_id, event_type, payload)
                SELECT
                    s.tenant_key,
                    s.id,
                    b.id,
                    'topic_match',
                    jsonb_build_object(
                        'matched_terms', (
                            SELECT jsonb_agg(t)
                            FROM jsonb_array_elements_text(s.topic_terms) AS t
                            WHERE {_term_matches(bill_text)}
                        ),
                        'introduced_date', b.introduced_date,
                        'watchlist_id', s.watchlist_id
                    )
                FROM pairs
                JOIN tenant_watch_subscriptions s ON s.id = pairs.follow_id
                JOIN bills b ON b.id = pairs.item_id
                WHERE b.introduced_date >= (s.created_at AT TIME ZONE 'America/Chicago')::date
                  AND EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(s.topic_terms) AS t
                      WHERE {_term_matches(bill_text)}
                  )
                  -- A generic single word ("exemptions") never matches alone:
                  -- another, specific term of the same follow must match too,
                  -- unless every term of the follow is generic (watch_terms.py).
                  AND (
                      EXISTS (
                          SELECT 1
                          FROM jsonb_array_elements_text(s.topic_terms) AS t
                          WHERE {_term_matches(bill_text)} AND NOT {generic_sql('t')}
                      )
                      OR NOT EXISTS (
                          SELECT 1
                          FROM jsonb_array_elements_text(s.topic_terms) AS t
                          WHERE NOT {generic_sql('t')}
                      )
                  )
                  AND NOT EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(coalesce(s.exclude_terms, '[]'::jsonb)) AS x
                      WHERE {_term_matches(bill_text, term='x')}
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.subscription_item_id = s.id
                        AND e.bill_id = b.id
                        AND e.event_type = 'topic_match'
                  )
                RETURNING 1)
                SELECT count(*) FROM alerted
                """,
        {},
    )
    if rowcount:
        logger.info("alert events emitted: topic_match=%d", rowcount)
    return rowcount


async def emit_tenant_committee_events(db: AsyncSession) -> int:
    """agenda_posted for committees on a tenant watchlist.

    Mirror of the per-user _emit_agenda_posted_events: fires once per
    (subscription, scheduled meeting) when an upcoming meeting of the
    subscribed committee has at least one bill on its agenda. Future meetings
    only, so registering a committee never replays past agendas.
    """
    rowcount = (
        await db.execute(
            text(
                f"""
                INSERT INTO alert_events
                    (tenant_key, subscription_item_id, committee_id, event_type, payload)
                SELECT DISTINCT
                    s.tenant_key,
                    s.id,
                    s.committee_id,
                    'agenda_posted',
                    jsonb_build_object(
                        'scheduled_meeting_id', sm.id::text,
                        'meeting_date', sm.meeting_date,
                        'is_cancelled', sm.is_cancelled,
                        'location', sm.location,
                        'watchlist_id', s.watchlist_id,
                        'bill_count', (
                            SELECT count(*) FROM committee_agendas ca2
                            WHERE ca2.committee_id = sm.committee_id
                              AND ca2.meeting_date = sm.meeting_date
                              AND ca2.bill_id IS NOT NULL
                              AND NOT ca2.is_deferred
                        )
                    )
                FROM tenant_watch_subscriptions s
                CROSS JOIN LATERAL ({_committee_kin("s.committee_id")}) k
                JOIN scheduled_meetings sm ON sm.committee_id = k.committee_id
                WHERE s.item_type = 'committee'
                  AND sm.meeting_date >= now()
                  AND (NOT k.gated OR {_AGENDA_FIRST_POSTED_SINCE_CUTOFF})
                  -- ArkLeg sentinel filter (same as the per-user emitter).
                  AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
                  AND EXISTS (
                      SELECT 1 FROM committee_agendas ca
                      WHERE ca.committee_id = sm.committee_id
                        AND ca.meeting_date = sm.meeting_date
                        AND ca.bill_id IS NOT NULL
                        AND NOT ca.is_deferred
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.subscription_item_id = s.id
                        AND e.event_type = 'agenda_posted'
                        AND (e.payload->>'scheduled_meeting_id')::uuid = sm.id
                  )
                """
            ),
            _code_match_params(),
        )
    ).rowcount
    if rowcount:
        logger.info("alert events emitted: tenant agenda_posted=%d", rowcount)
    return rowcount


# ---------------------------------------------------------------------------
# Hearing/committee follower emitters (meeting documents + agenda changes)
#
# "Followers" of a meeting = the union of three watcher classes:
#   - tenant hearing subscriptions (item_type='hearing', ONE meeting)
#   - tenant committee subscriptions (item_type='committee', all the
#     committee's meetings)
#   - per-user tracked_committees
# Every emitter carries a no-backfill gate on the watcher's created_at so
# following something never replays history — only changes detected after
# the follow fire.
# ---------------------------------------------------------------------------

# Committee follows expand to their code kin (see _committee_kin); a
# committee match is gated to changes detected after the cutoff. Every caller
# binds :code_match_since.
_MEETING_FOLLOWERS_CTE = f"""
    followers AS (
        SELECT NULL::uuid AS user_id, s.tenant_key, s.id AS subscription_item_id,
               s.scheduled_meeting_id AS meeting_scope, NULL::uuid AS committee_scope,
               s.created_at AS watcher_since, s.watchlist_id
        FROM tenant_watch_subscriptions s
        WHERE s.item_type = 'hearing'
        UNION ALL
        SELECT NULL::uuid, s.tenant_key, s.id,
               NULL::uuid, k.committee_id,
               CASE WHEN k.gated
                    THEN GREATEST(s.created_at, CAST(:code_match_since AS timestamptz))
                    ELSE s.created_at END,
               s.watchlist_id
        FROM tenant_watch_subscriptions s
        CROSS JOIN LATERAL ({_committee_kin("s.committee_id")}) k
        WHERE s.item_type = 'committee'
        UNION ALL
        SELECT tc.user_id, NULL::text, NULL::uuid,
               NULL::uuid, k.committee_id,
               CASE WHEN k.gated
                    THEN GREATEST(tc.created_at, CAST(:code_match_since AS timestamptz))
                    ELSE tc.created_at END,
               NULL::text
        FROM tracked_committees tc
        CROSS JOIN LATERAL ({_committee_kin("tc.committee_id")}) k
    )
"""


async def emit_document_change_events(db: AsyncSession) -> int:
    """Document added/removed on a followed meeting.

    Diffs the two most recent meeting_document_snapshots per meeting (by
    url — the stable natural key) and emits ONE batched event per follower
    per meeting per change direction (never spamming 5 separate rows when 5
    exhibits are posted together). The snapshot writer skips unchanged
    captures, so a meeting only gains a second snapshot when its document
    list actually changed — the diff IS the change signal.

    Idempotent on (watcher, event_type, meeting_id, detected_at).
    Committee-keyed (bill_id NULL); meetings without a committee are
    skipped (the alert_events scope check needs one of the two keys).
    """
    sql_template = """
        WITH latest_two AS (
            SELECT
                meeting_id,
                array_agg(documents ORDER BY captured_at DESC) AS lists,
                array_agg(captured_at ORDER BY captured_at DESC) AS times
            FROM (
                SELECT meeting_id, documents, captured_at,
                       ROW_NUMBER() OVER (PARTITION BY meeting_id ORDER BY captured_at DESC) AS rn
                FROM meeting_document_snapshots
            ) ranked
            WHERE rn <= 2
            GROUP BY meeting_id
            HAVING count(*) = 2
        ),
        {followers},
        changed_batches AS (
            SELECT
                lt.meeting_id,
                lt.times[1] AS detected_at,
                count(*) AS doc_count,
                jsonb_agg(
                    jsonb_build_object(
                        'label', doc.elem->>'label',
                        'url', doc.elem->>'url',
                        'file_type', doc.elem->>'file_type'
                    )
                    ORDER BY doc.elem->>'label', doc.elem->>'url'
                ) AS docs,
                (array_agg(doc.elem->>'label' ORDER BY doc.elem->>'label', doc.elem->>'url'))[1] AS first_label,
                (array_agg(doc.elem->>'url' ORDER BY doc.elem->>'label', doc.elem->>'url'))[1] AS first_url,
                (array_agg(doc.elem->>'file_type' ORDER BY doc.elem->>'label', doc.elem->>'url'))[1] AS first_file_type
            FROM latest_two lt
            CROSS JOIN LATERAL (
                SELECT value FROM (
                    SELECT elem2->>'url' AS value FROM jsonb_array_elements(lt.lists[{new_idx}]) elem2
                    EXCEPT
                    SELECT elem2->>'url' FROM jsonb_array_elements(lt.lists[{old_idx}]) elem2
                ) diffed
            ) changed(url)
            CROSS JOIN LATERAL (
                SELECT elem FROM jsonb_array_elements(lt.lists[{new_idx}]) elem
                WHERE elem->>'url' = changed.url
                LIMIT 1
            ) doc
            GROUP BY lt.meeting_id, lt.times[1]
        )
        INSERT INTO alert_events
            (id, user_id, tenant_key, subscription_item_id, committee_id, event_type, payload, created_at)
        SELECT
            gen_random_uuid(), f.user_id, f.tenant_key, f.subscription_item_id, sm.committee_id,
            '{event_type}',
            jsonb_build_object(
                'change', '{change}',
                'document_label', CASE
                    WHEN cb.doc_count = 1 THEN cb.first_label
                    ELSE COALESCE(cb.first_label, 'Document') || ' (+' || (cb.doc_count - 1)::text || ' more)'
                END,
                'document_url', cb.first_url,
                'file_type', cb.first_file_type,
                'document_count', cb.doc_count,
                'documents', cb.docs,
                'meeting_id', sm.id::text,
                'arkleg_meeting_id', sm.arkleg_meeting_id,
                'committee_name', c.name,
                'meeting_date', sm.meeting_date,
                'watchlist_id', f.watchlist_id,
                'detected_at', cb.detected_at
            ),
            now()
        FROM changed_batches cb
        JOIN scheduled_meetings sm ON sm.id = cb.meeting_id
        LEFT JOIN committees c ON c.id = sm.committee_id
        JOIN followers f
          ON (f.meeting_scope = sm.id)
          OR (f.committee_scope IS NOT NULL AND f.committee_scope = sm.committee_id)
        WHERE sm.committee_id IS NOT NULL
          AND (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
          -- Sentinel guard: ArkLeg parks placeholders >1yr out.
          AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
          AND (f.watcher_since IS NULL OR cb.detected_at >= f.watcher_since)
          AND NOT EXISTS (
              SELECT 1 FROM alert_events e
              WHERE e.user_id IS NOT DISTINCT FROM f.user_id
                AND e.subscription_item_id IS NOT DISTINCT FROM f.subscription_item_id
                AND e.event_type = '{event_type}'
                AND e.payload->>'meeting_id' = sm.id::text
                AND (e.payload->>'detected_at')::timestamptz = cb.detected_at
          )
        RETURNING id
    """
    added = len((await db.execute(text(sql_template.format(
        followers=_MEETING_FOLLOWERS_CTE,
        event_type="document_added", change="added",
        new_idx=1, old_idx=2,
    )), {**_code_match_params(), **_meeting_floor_params()})).all())
    # Removed docs live only in the OLDER snapshot, so the doc lookup reads
    # lists[2] while the diff direction flips.
    removed = len((await db.execute(text(sql_template.format(
        followers=_MEETING_FOLLOWERS_CTE,
        event_type="document_removed", change="removed",
        new_idx=2, old_idx=1,
    )), {**_code_match_params(), **_meeting_floor_params()})).all())
    if added or removed:
        logger.info(
            "alert events emitted: document_added=%d document_removed=%d",
            added, removed,
        )
    return added + removed


async def emit_hearing_follow_events(db: AsyncSession) -> int:
    """Agenda signals for hearing/committee followers.

    Two signals:
    - agenda_posted for a FOLLOWED HEARING: the meeting's agenda first
      appeared after the follow (first agenda_snapshot postdates the
      subscription — following something that already has an agenda does
      not fire; committee subs get their own agenda_posted from
      emit_tenant_committee_events).
    - agenda_changed for followers: bill added/removed on a followed
      meeting's agenda. The existing emit_agenda_changed_events only
      reaches BILL watchers; this one reaches the meeting's followers.
      Rows are bill-keyed AND committee-keyed so the notifier's bill
      render path applies.
    """
    posted = (
        await db.execute(
            text(
                """
                INSERT INTO alert_events
                    (tenant_key, subscription_item_id, committee_id, event_type, payload)
                SELECT DISTINCT
                    s.tenant_key,
                    s.id,
                    sm.committee_id,
                    'agenda_posted',
                    jsonb_build_object(
                        'scheduled_meeting_id', sm.id::text,
                        'meeting_date', sm.meeting_date,
                        'is_cancelled', sm.is_cancelled,
                        'location', sm.location,
                        'watchlist_id', s.watchlist_id,
                        'bill_count', (
                            SELECT count(*) FROM committee_agendas ca2
                            WHERE ca2.committee_id = sm.committee_id
                              AND ca2.meeting_date = sm.meeting_date
                              AND ca2.bill_id IS NOT NULL
                              AND NOT ca2.is_deferred
                        )
                    )
                FROM tenant_watch_subscriptions s
                JOIN scheduled_meetings sm ON sm.id = s.scheduled_meeting_id
                WHERE s.item_type = 'hearing'
                  AND sm.committee_id IS NOT NULL
                  AND (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
                  -- Sentinel guard: ArkLeg parks placeholders >1yr out.
                  AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
                  -- agenda newly appeared: first snapshot postdates the follow
                  AND EXISTS (
                      SELECT 1 FROM agenda_snapshots a
                      WHERE a.meeting_id = sm.id AND a.captured_at >= s.created_at
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM agenda_snapshots a
                      WHERE a.meeting_id = sm.id AND a.captured_at < s.created_at
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.subscription_item_id = s.id
                        AND e.event_type = 'agenda_posted'
                        AND (e.payload->>'scheduled_meeting_id')::uuid = sm.id
                  )
                """
            ),
            _meeting_floor_params(),
        )
    ).rowcount or 0  # asyncpg reports None (not 0) on a zero-row INSERT..SELECT

    changed_template = """
        WITH latest_two AS (
            SELECT
                meeting_id,
                array_agg(bill_ids ORDER BY captured_at DESC) AS lists,
                array_agg(captured_at ORDER BY captured_at DESC) AS times
            FROM (
                SELECT meeting_id, bill_ids, captured_at,
                       ROW_NUMBER() OVER (PARTITION BY meeting_id ORDER BY captured_at DESC) AS rn
                FROM agenda_snapshots
            ) ranked
            WHERE rn <= 2
            GROUP BY meeting_id
            HAVING count(*) = 2
        ),
        {followers}
        INSERT INTO alert_events
            (id, user_id, tenant_key, subscription_item_id, bill_id, committee_id, event_type, payload, created_at)
        SELECT
            gen_random_uuid(), f.user_id, f.tenant_key, f.subscription_item_id, b.id, sm.committee_id,
            'agenda_changed',
            jsonb_build_object(
                'change', '{change}',
                {position_field}
                'meeting_id', sm.id::text,
                'committee_name', c.name,
                'meeting_date', sm.meeting_date,
                'watchlist_id', f.watchlist_id,
                'detected_at', lt.times[1]
            ),
            now()
        FROM latest_two lt
        JOIN scheduled_meetings sm ON sm.id = lt.meeting_id
        LEFT JOIN committees c ON c.id = sm.committee_id
        CROSS JOIN LATERAL (
            SELECT value FROM jsonb_array_elements_text(lt.lists[{new_idx}])
            EXCEPT
            SELECT value FROM jsonb_array_elements_text(lt.lists[{old_idx}])
        ) diffed(bid_str)
        JOIN bills b ON b.id::text = diffed.bid_str
        JOIN followers f
          ON (f.meeting_scope = sm.id)
          OR (f.committee_scope IS NOT NULL AND f.committee_scope = sm.committee_id)
        {rank_join}
        WHERE sm.committee_id IS NOT NULL
          AND (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
          -- Sentinel guard: ArkLeg parks placeholders >1yr out.
          AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
          AND (f.watcher_since IS NULL OR lt.times[1] >= f.watcher_since)
          AND NOT EXISTS (
              SELECT 1 FROM alert_events e
              WHERE e.user_id IS NOT DISTINCT FROM f.user_id
                AND e.subscription_item_id IS NOT DISTINCT FROM f.subscription_item_id
                AND e.bill_id = b.id
                AND e.event_type = 'agenda_changed'
                AND e.payload->>'meeting_id' = sm.id::text
                AND e.payload->>'change' = '{change}'
                AND (e.payload->>'detected_at')::timestamptz = lt.times[1]
          )
          {extra}
        RETURNING id
    """
    # A bill moved to the deferred list leaves the snapshot (see
    # emit_agenda_changed_events). That removal is news only to a follower
    # who was told the bill was added.
    removed_extra = f"""
          AND (NOT {_AGENDA_ITEM_FLAG.format(flag="is_deferred")}
               OR EXISTS (
                   SELECT 1 FROM alert_events e
                   WHERE e.user_id IS NOT DISTINCT FROM f.user_id
                     AND e.subscription_item_id IS NOT DISTINCT FROM f.subscription_item_id
                     AND e.bill_id = b.id
                     AND e.event_type = 'agenda_changed'
                     AND e.payload->>'meeting_id' = sm.id::text
                     AND e.payload->>'change' = 'added'
               ))
    """
    changed_added = len((await db.execute(text(changed_template.format(
        followers=_MEETING_FOLLOWERS_CTE, change="added", new_idx=1, old_idx=2,
        rank_join=agenda_rank_join("sm.committee_id", "sm.meeting_date", "b.id"),
        position_field="""'position_on_agenda', coalesce(live_agenda.position,
            (SELECT pos FROM jsonb_array_elements_text(lt.lists[1]) WITH ORDINALITY x(bid,pos)
             WHERE bid=b.id::text ORDER BY pos LIMIT 1)),""",
        extra="AND NOT coalesce(live_agenda.is_deferred, false)",
    )), {**_code_match_params(), **_meeting_floor_params()})).all())
    changed_removed = len((await db.execute(text(changed_template.format(
        followers=_MEETING_FOLLOWERS_CTE, change="removed", new_idx=2, old_idx=1,
        rank_join="", position_field="", extra=removed_extra,
    )), {**_code_match_params(), **_meeting_floor_params()})).all())

    total = posted + changed_added + changed_removed
    if total:
        logger.info(
            "alert events emitted: hearing-follow agenda_posted=%d "
            "agenda_changed added=%d removed=%d",
            posted, changed_added, changed_removed,
        )
    return total


async def emit_document_topic_match_events(db: AsyncSession) -> int:
    """topic_match against a meeting document's extracted text.

    The document-text counterpart of emit_topic_match_events (which reads
    bill title+subtitle): a watchlist topic term appearing inside an
    exhibit/letter/report posted for a meeting. Same word-boundary semantics
    (see _term_matches), same matched_terms "why it matched" payload.
    No-backfill: only documents text-extracted after the subscription existed.
    Idempotent on (subscription, document).

    The whole extracted text is the match text, deliberately. A document IS
    content — unlike a scheduled meeting, it carries no separate metadata
    column being folded in. The observed meeting-room false positive came from
    the agenda header (see emit_study_agenda_events), not from here: of the
    meeting documents on file, four repeat their meeting's room string, and in
    those the room is the document's own header, not ours to strip.

    Reads only documents and follows that changed (see _changed_pairs_cte).
    """
    doc_text = "body.txt"
    # A document can alert while its meeting is a real, upcoming committee meeting.
    documents = """
            SELECT md.id, sm.jurisdiction, md.extracted_at AS since,
                   md5(jsonb_build_array(sm.jurisdiction, sm.id, md5(md.text_content),
                       extract(epoch FROM md.extracted_at))::text) AS fp
            FROM meeting_documents md
            JOIN scheduled_meetings sm ON sm.id = md.meeting_id
            WHERE md.extract_status = 'ok'
              AND md.extracted_at >= (SELECT min(created_at) FROM follows)
              AND sm.committee_id IS NOT NULL
              AND (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
              -- Sentinel guard: ArkLeg parks placeholders >1yr out.
              AND sm.meeting_date < now() + interval '1 year'
              AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')"""
    rowcount = await _run_topic_scan(
        db,
        "document",
        f"""
                WITH {_changed_pairs_cte(documents)},
                -- Unpacked once per document, not once per follow.
                body AS MATERIALIZED (
                    SELECT md.id, lower(md.text_content) AS txt
                    FROM meeting_documents md
                    WHERE md.id IN (SELECT item_id FROM pairs)
                ),
                alerted AS (
                INSERT INTO alert_events
                    (tenant_key, subscription_item_id, committee_id, event_type, payload)
                SELECT
                    s.tenant_key,
                    s.id,
                    sm.committee_id,
                    'topic_match',
                    jsonb_build_object(
                        'matched_terms', (
                            SELECT jsonb_agg(t)
                            FROM jsonb_array_elements_text(s.topic_terms) AS t
                            WHERE {_term_matches(doc_text)}
                        ),
                        'source', 'meeting_document',
                        'document_id', md.id::text,
                        'document_label', md.label,
                        'document_url', md.url,
                        'meeting_id', sm.id::text,
                        'arkleg_meeting_id', sm.arkleg_meeting_id,
                        'committee_name', c.name,
                        'meeting_date', sm.meeting_date,
                        'watchlist_id', s.watchlist_id
                    )
                FROM pairs
                JOIN tenant_watch_subscriptions s ON s.id = pairs.follow_id
                JOIN body ON body.id = pairs.item_id
                JOIN meeting_documents md ON md.id = pairs.item_id
                JOIN scheduled_meetings sm ON sm.id = md.meeting_id
                LEFT JOIN committees c ON c.id = sm.committee_id
                WHERE EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(s.topic_terms) AS t
                      WHERE {_term_matches(doc_text)}
                  )
                  AND NOT EXISTS (
                      SELECT 1 FROM alert_events e
                      WHERE e.subscription_item_id = s.id
                        AND e.event_type = 'topic_match'
                        AND e.payload->>'document_id' = md.id::text
                  )
                RETURNING 1)
                SELECT count(*) FROM alerted
                """,
        _meeting_floor_params(),
    )
    if rowcount:
        logger.info(
            "alert events emitted: document topic_match=%d", rowcount
        )
    return rowcount


# ---------------------------------------------------------------------------
# Interim intelligence feed — bill-LESS study agendas + recommended-for-study
#
# The existing agenda emitters (_emit_agenda_posted_events,
# emit_tenant_committee_events, emit_agenda_changed_events) all require a
# committee_agendas row carrying a bill_id, so interim/ALC study agendas and
# rule-review meetings — which post an agenda PDF with no HB/SB numbers to
# regex-pull — never fire anything. These two emitters close that gap for
# tenant watch subscriptions. Tenant-keyed only; per-user watching was retired
# (watchlists are tenant subs now).
# ---------------------------------------------------------------------------


async def emit_study_agenda_events(db: AsyncSession) -> int:
    """Agenda published/revised for a tenant-watched committee or topic.

    Fires off scheduled_meetings.agenda_text + agenda_pdf_content_hash (both
    ingested by _ingest_html_agendas) for upcoming legislative meetings —
    INCLUDING the bill-less interim/study agendas the bill-keyed emitters miss.

    Two subscription branches:
      - committee subs → only meetings with NO bill-ful committee_agendas row
        (bill-ful agendas are already covered by agenda_posted/agenda_changed,
        so firing here too would double-notify).
      - topic subs → any meeting whose agenda_text contains a watch term
        (topics never had agenda coverage, so bill-ful agendas count too);
        the matched terms go in the payload.

    THE TOPIC MATCH TEXT IS agenda_text WITH THE ROOM STRING REMOVED. ArkLeg's
    agenda header repeats scheduled_meetings.location verbatim ("Room A, MAC"),
    and 98 of the 106 agendas on file carry it. A subscriber watching MAC
    (Maximum Allowable Cost, a pharmacy-reimbursement term) was alerted because
    of the room, and word boundaries do not help — "MAC" is a whole word there.
    A room designator is venue metadata, not what the committee is meeting
    about, so it is cut before matching. Everything else in the header
    (committee name, date, the standing "silence your cell phones" notice) is
    left in; see docs/plan.md for the residual risk that carries.

    posted vs revised is content-hash keyed per (subscription, meeting):
      - first pub/rev row for the pair  → `agenda_published` (change='posted')
      - a hash we haven't emitted before → `agenda_revised`  (change='revised')
      - a hash already emitted           → no-op (re-polls are free)

    No-backfill gate: agenda_pdf_fetched_at >= subscription.created_at — an
    agenda already public when the subscription was created never alerts.
    """
    result = await db.execute(
        text(
            f"""
            WITH candidate_meetings AS (
                SELECT
                    sm.id,
                    sm.committee_id,
                    sm.meeting_date,
                    sm.location,
                    sm.agenda_pdf_url,
                    sm.agenda_pdf_content_hash AS content_hash,
                    sm.agenda_pdf_fetched_at,
                    -- Topic match text: the agenda minus its room designator.
                    -- replace() is literal (not a pattern), so the location
                    -- string cannot leak regex metacharacters in here; both
                    -- sides are lowercased so a case-mismatched header is
                    -- still cut (103 of 106 agendas on file, vs 98 for an
                    -- exact-case cut).
                    CASE WHEN sm.location IS NULL OR sm.location = ''
                         THEN lower(sm.agenda_text)
                         ELSE replace(lower(sm.agenda_text), lower(sm.location), ' ')
                    END AS match_text,
                    c.name AS committee_name
                FROM scheduled_meetings sm
                JOIN committees c ON c.id = sm.committee_id
                WHERE sm.agenda_text IS NOT NULL
                  AND sm.agenda_pdf_content_hash IS NOT NULL
                  AND sm.meeting_date >= now()
                  -- Sentinel guard: ArkLeg parks placeholders >1yr out.
                  AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
                  AND sm.is_cancelled = false
                  AND sm.is_legislative = true
                  AND sm.committee_id IS NOT NULL
            ),
            committee_candidates AS (
                SELECT
                    s.tenant_key,
                    s.id AS subscription_item_id,
                    cm.committee_id,
                    cm.id AS scheduled_meeting_id,
                    cm.meeting_date,
                    cm.committee_name,
                    cm.location,
                    cm.agenda_pdf_url,
                    cm.content_hash,
                    NULL::jsonb AS matched_terms
                FROM tenant_watch_subscriptions s
                CROSS JOIN LATERAL ({_committee_kin("s.committee_id")}) k
                JOIN candidate_meetings cm ON cm.committee_id = k.committee_id
                WHERE s.item_type = 'committee'
                  AND cm.agenda_pdf_fetched_at >= s.created_at
                  AND (NOT k.gated
                       OR cm.agenda_pdf_fetched_at
                          >= CAST(:code_match_since AS timestamptz))
                  -- Bill-less only: a bill on this agenda means agenda_posted /
                  -- agenda_changed already owns it — don't double-fire.
                  AND NOT EXISTS (
                      SELECT 1 FROM committee_agendas ca
                      WHERE ca.committee_id = cm.committee_id
                        AND ca.meeting_date = cm.meeting_date
                        AND ca.bill_id IS NOT NULL
                  )
            ),
            topic_candidates AS (
                SELECT
                    s.tenant_key,
                    s.id AS subscription_item_id,
                    cm.committee_id,
                    cm.id AS scheduled_meeting_id,
                    cm.meeting_date,
                    cm.committee_name,
                    cm.location,
                    cm.agenda_pdf_url,
                    cm.content_hash,
                    (
                        SELECT jsonb_agg(t)
                        FROM jsonb_array_elements_text(s.topic_terms) AS t
                        WHERE {_term_matches("cm.match_text")}
                    ) AS matched_terms
                FROM tenant_watch_subscriptions s
                JOIN candidate_meetings cm ON true
                WHERE s.item_type = 'topic'
                  AND cm.agenda_pdf_fetched_at >= s.created_at
                  AND EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(s.topic_terms) AS t
                      WHERE {_term_matches("cm.match_text")}
                  )
            ),
            candidates AS (
                SELECT * FROM committee_candidates
                UNION ALL
                SELECT * FROM topic_candidates
            ),
            scored AS (
                SELECT
                    c.*,
                    NOT EXISTS (
                        SELECT 1 FROM alert_events e
                        WHERE e.subscription_item_id = c.subscription_item_id
                          AND e.event_type IN ('agenda_published', 'agenda_revised')
                          AND (e.payload->>'scheduled_meeting_id')
                              = c.scheduled_meeting_id::text
                    ) AS is_first,
                    NOT EXISTS (
                        SELECT 1 FROM alert_events e
                        WHERE e.subscription_item_id = c.subscription_item_id
                          AND e.event_type IN ('agenda_published', 'agenda_revised')
                          AND (e.payload->>'scheduled_meeting_id')
                              = c.scheduled_meeting_id::text
                          AND (e.payload->>'content_hash') = c.content_hash
                    ) AS hash_is_new
                FROM candidates c
            )
            INSERT INTO alert_events
                (tenant_key, subscription_item_id, committee_id, event_type, payload)
            SELECT
                tenant_key,
                subscription_item_id,
                committee_id,
                CASE WHEN is_first THEN 'agenda_published' ELSE 'agenda_revised' END,
                jsonb_build_object(
                    'scheduled_meeting_id', scheduled_meeting_id::text,
                    'meeting_date', meeting_date,
                    'committee_name', committee_name,
                    'location', location,
                    'agenda_pdf_url', agenda_pdf_url,
                    'content_hash', content_hash,
                    'change', CASE WHEN is_first THEN 'posted' ELSE 'revised' END,
                    'is_legislative', true
                )
                -- Doubled braces: the enclosing Python string is an f-string.
                || CASE WHEN matched_terms IS NOT NULL
                        THEN jsonb_build_object('matched_terms', matched_terms)
                        ELSE '{{}}'::jsonb END
            FROM scored
            WHERE hash_is_new
            RETURNING id
            """
        ),
        _code_match_params(),
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: study_agenda=%d", rowcount)
    return rowcount


async def emit_recommended_for_study_events(db: AsyncSession) -> int:
    """Fires when a watched bill is recommended for study in the interim.

    The phrase survives only in bills.status free text — _refresh_bill_disposition
    flattens it into disposition='died_at_sine_die', so no coarse-disposition
    watcher can distinguish "recommended for study" (a live refile/interim signal)
    from an ordinary sine-die death. This surfaces it as its own event.

    Watchers:
      - bill_watchers (per-user tracked bills + tenant bill subs)
      - tenant topic subscriptions whose terms match title+subtitle

    Date gate on BOTH identities (deliberate deviation from the per-user-bypass
    pattern used elsewhere): no baseline exists for this brand-new type, so an
    unqualified per-user row would replay every long-dead bill's status as
    "news". bill_watchers gate on last_action_date >= watcher_since; topic subs
    on last_action_date >= subscription.created_at.

    Idempotent: one event per (watcher identity, bill). Bill-keyed.
    """
    study_text = "lower(coalesce(sb.title, '') || ' ' || coalesce(sb.subtitle, ''))"
    result = await db.execute(
        text(
            f"""
            WITH study_bills AS (
                SELECT
                    b.id AS bill_id,
                    b.status,
                    b.last_action_date,
                    b.title,
                    b.subtitle,
                    sess.code AS session_code,
                    sess.jurisdiction
                FROM bills b
                JOIN sessions sess ON sess.id = b.session_id
                WHERE b.status ILIKE '%recommended for study in the interim%'
            ),
            watchers AS (
                -- per-user tracked bills + tenant bill subscriptions
                SELECT
                    bw.user_id,
                    bw.tenant_key,
                    bw.subscription_item_id,
                    sb.bill_id,
                    sb.status,
                    sb.last_action_date,
                    sb.title,
                    sb.session_code,
                    NULL::jsonb AS matched_terms
                FROM bill_watchers bw
                JOIN study_bills sb ON sb.bill_id = bw.bill_id
                WHERE sb.last_action_date IS NOT NULL
                  AND sb.last_action_date >= bw.watcher_since::date
                UNION ALL
                -- tenant topic subscriptions matching title+subtitle
                SELECT
                    NULL::uuid,
                    s.tenant_key,
                    s.id,
                    sb.bill_id,
                    sb.status,
                    sb.last_action_date,
                    sb.title,
                    sb.session_code,
                    (
                        SELECT jsonb_agg(t)
                        FROM jsonb_array_elements_text(s.topic_terms) AS t
                        WHERE {_term_matches(study_text)}
                    ) AS matched_terms
                FROM tenant_watch_subscriptions s
                JOIN study_bills sb ON sb.jurisdiction = s.jurisdiction
                WHERE s.item_type = 'topic'
                  AND sb.last_action_date IS NOT NULL
                  AND sb.last_action_date >= s.created_at::date
                  AND EXISTS (
                      SELECT 1
                      FROM jsonb_array_elements_text(s.topic_terms) AS t
                      WHERE {_term_matches(study_text)}
                  )
            )
            INSERT INTO alert_events
                (user_id, tenant_key, subscription_item_id, bill_id, event_type, payload)
            SELECT
                w.user_id,
                w.tenant_key,
                w.subscription_item_id,
                w.bill_id,
                'recommended_for_study',
                jsonb_build_object(
                    'status', w.status,
                    'last_action_date', w.last_action_date,
                    'session_code', w.session_code,
                    'title', w.title
                )
                -- Doubled braces: the enclosing Python string is an f-string.
                || CASE WHEN w.matched_terms IS NOT NULL
                        THEN jsonb_build_object('matched_terms', w.matched_terms)
                        ELSE '{{}}'::jsonb END
            FROM watchers w
            WHERE NOT EXISTS (
                SELECT 1 FROM alert_events e
                WHERE e.user_id IS NOT DISTINCT FROM w.user_id
                  AND e.subscription_item_id IS NOT DISTINCT FROM w.subscription_item_id
                  AND e.bill_id = w.bill_id
                  AND e.event_type = 'recommended_for_study'
            )
            RETURNING id
            """
        )
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: recommended_for_study=%d", rowcount)
    return rowcount


async def emit_document_revised_events(
    db: AsyncSession, document_id: Any, new_sha: str
) -> int:
    """One document was re-posted under the SAME url (sha256 changed).

    Called by the ingester's text pass at the moment it detects the new
    bytes — unlike the snapshot-diff emitters, a revision leaves no trace in
    meeting_document_snapshots (the url set is unchanged), so the detection
    point IS the emit point. Fans to the meeting's followers; idempotent on
    (watcher, document, new sha). The prior version's bytes stay in the
    bucket (content-addressed keys) — this event is the "show the diff"
    breadcrumb the reconciliation policy requires.
    """
    result = await db.execute(
        text(
            f"""
            WITH {_MEETING_FOLLOWERS_CTE.strip()}
            INSERT INTO alert_events
                (id, user_id, tenant_key, subscription_item_id, committee_id, event_type, payload, created_at)
            SELECT
                gen_random_uuid(), f.user_id, f.tenant_key, f.subscription_item_id, sm.committee_id,
                'document_revised',
                jsonb_build_object(
                    'change', 'revised',
                    'document_id', md.id::text,
                    'document_label', md.label,
                    'document_url', md.url,
                    'file_type', md.file_type,
                    'new_sha', CAST(:sha AS text),
                    'meeting_id', sm.id::text,
                    'arkleg_meeting_id', sm.arkleg_meeting_id,
                    'committee_name', c.name,
                    'meeting_date', sm.meeting_date
                ),
                now()
            FROM meeting_documents md
            JOIN scheduled_meetings sm ON sm.id = md.meeting_id
            LEFT JOIN committees c ON c.id = sm.committee_id
            JOIN followers f
              ON (f.meeting_scope = sm.id)
              OR (f.committee_scope IS NOT NULL AND f.committee_scope = sm.committee_id)
            WHERE md.id = CAST(:doc_id AS uuid)
              AND sm.committee_id IS NOT NULL
              AND (sm.meeting_date AT TIME ZONE 'America/Chicago')::date >= CAST(:meeting_floor AS date)
              -- Sentinel guard: ArkLeg parks placeholders >1yr out.
              AND sm.meeting_date < now() + interval '1 year'
                  AND (COALESCE(sm.location, '') !~* '\\m(it\\s+training|training\\s+room)\\M' AND COALESCE(btrim(sm.description), '') !~* '(^|[[:space:]-])(kirti[[:space:]]+)?testing$')
              AND NOT EXISTS (
                  SELECT 1 FROM alert_events e
                  WHERE e.user_id IS NOT DISTINCT FROM f.user_id
                    AND e.subscription_item_id IS NOT DISTINCT FROM f.subscription_item_id
                    AND e.event_type = 'document_revised'
                    AND e.payload->>'document_id' = md.id::text
                    AND e.payload->>'new_sha' = CAST(:sha AS text)
              )
            RETURNING id
            """
        ),
        {
            "doc_id": str(document_id),
            "sha": new_sha,
            **_code_match_params(),
            **_meeting_floor_params(),
        },
    )
    rowcount = len(result.all())
    if rowcount:
        logger.info("alert events emitted: document_revised=%d", rowcount)
    return rowcount
