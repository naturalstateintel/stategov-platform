from datetime import datetime
from functools import lru_cache

from pydantic import AliasChoices, Field, field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    model_config = SettingsConfigDict(env_file=".env", extra="ignore")

    database_url: str = Field(
        default="postgresql+asyncpg://postgres:postgres@localhost:5432/legtrack",
        description="Async Postgres URL",
    )

    @field_validator("database_url")
    @classmethod
    def _ensure_async_driver(cls, v: str) -> str:
        # Railway injects DATABASE_URL as `postgresql://...` — coerce to asyncpg.
        if v.startswith("postgresql://"):
            return "postgresql+asyncpg://" + v[len("postgresql://") :]
        if v.startswith("postgres://"):
            return "postgresql+asyncpg://" + v[len("postgres://") :]
        return v

    # PUBLIC_TRACKER_TENANTS is a JSON array of exact workspace keys ("org:<Clerk ID>").
    # An explicit public_tracker org_modules row takes precedence, including revocation.
    public_tracker_tenants: set[str] = Field(default_factory=set)
    # Omit for a self-hosted local desk. Managed deployments bind each Clerk
    # organization to its licensed jurisdiction; an empty map denies all desks.
    editorial_operator_states: dict[str, str] | None = None
    editorial_operator_name: str = "Local desk"

    # BLR deterministic action validation (workers/blr_validator.py). Off is
    # shadow mode: suspect actions are recorded as anomalies but still
    # published. On withholds them from rollups, timelines and alerts.
    blr_quarantine_enabled: bool = False

    arkleg_ftp_host: str = "secureftp.arkleg.state.ar.us"
    arkleg_ftp_port: int = 990
    arkleg_ftp_user: str = "arklegview"
    arkleg_ftp_password: str = ""
    # SHA256(SubjectPublicKeyInfo) base64. Server's CA chain is incomplete
    # so we pin the public key instead of trusting the chain.
    arkleg_ftp_tls_spki_pin: str = ""

    # LegiScan key from this deployment's project-scoped environment secrets config.
    # Empty disables the version ingester (it logs + skips).
    legiscan_api_key: str = ""
    # Monitoring assumption, not verified account entitlement or a hard cap.
    # The public API tier lists 10,000/month; override from the actual account
    # contract. All workers using the same key must share this configuration.
    legiscan_monthly_quota: int = Field(default=10_000, gt=0)
    legiscan_budget_alarm_percent: int = Field(default=80, ge=1, le=100)

    # Which states' bill versions get full-text extraction (PDF download +
    # pypdf + S3 archive). MS is deliberately excluded this milestone:
    # ~10-12k LegiScan state_link docs (mostly HTML pypdf can't parse)
    # would storm S3 for near-zero text yield — MS links out via
    # bill_versions.pdf_url instead. pydantic-settings list env form is
    # JSON: VERSION_TEXT_JURISDICTIONS='["AR","MS"]'.
    version_text_jurisdictions: list[str] = Field(default_factory=lambda: ["AR"])

    # ArkLeg PDF fallback for bill text (workers/arkleg_bill_pdf). LegiScan
    # opens an Arkansas session weeks after prefiling starts, so a prefiled
    # bill has no bill_versions row and the reader shows "No text for this
    # bill yet". With this on, the ArkLeg ingester probes the official
    # /Bills/<session>/Public/<bill>.pdf for bills in the listed sessions that
    # have no version at all, stores a verified PDF as one "Filed" version,
    # and drops that row once LegiScan supplies the bill's own versions.
    # Off by default. Env: ARKLEG_PDF_FALLBACK_ENABLED=1 and, as JSON,
    # ARKLEG_PDF_FALLBACK_SESSIONS='["2027R"]'.
    arkleg_pdf_fallback_enabled: bool = False
    arkleg_pdf_fallback_sessions: list[str] = Field(default_factory=lambda: ["2027R"])

    # The full poll checks fiscal statements for the current Arkansas session.
    # Additional session codes allow a historical backfill with the same worker.
    arkleg_fiscal_impacts_enabled: bool = True
    arkleg_fiscal_impacts_sessions: list[str] = Field(default_factory=list)

    # Daily check of the official Acts register against stored bills
    # (workers/sos_acts_reconciler.py): a bill the register lists as an Act is
    # marked enacted even when the action feed never said so. Off by default:
    # SOS_ACTS_ENABLED=1. It checks the current Arkansas session plus, as JSON,
    # SOS_ACTS_SESSIONS='["2025R"]'. One request a second at most.
    sos_acts_enabled: bool = False
    sos_acts_sessions: list[str] = Field(default_factory=list)
    sos_acts_interval_hours: float = 24.0
    sos_acts_request_interval_seconds: float = 1.0

    # A hidden or dismissed bill comes back when a new amendment is filed on
    # it (hidden_bill_resurface.py). Kill switch: HIDDEN_BILL_RESURFACE_ENABLED=0.
    hidden_bill_resurface_enabled: bool = True

    # ArkLeg bill versions straight from the FTPS archive
    # (workers/arkleg_versions_ingester), replacing LegiScan for AR text.
    # Kill switch, off by default: ARKLEG_VERSIONS_ENABLED=1.
    arkleg_versions_enabled: bool = False
    # Shadow mode writes bill_versions_shadow only; the API keeps serving
    # LegiScan's rows. This build has no cutover, so it always stays in shadow.
    arkleg_versions_shadow: bool = True
    # Sessions to read, as JSON (ARKLEG_VERSIONS_SESSIONS='["2025R","2027R"]').
    # Empty = every AR session in `sessions`.
    arkleg_versions_sessions: list[str] = Field(default_factory=list)
    # Cadence. The "changed" pass lists each open session's bill folders once
    # and opens only folders that moved, plus bills with recent activity. It
    # runs hourly while bills are moving and daily otherwise; the full pass
    # opens every folder of every target session once a week.
    arkleg_versions_session_interval_s: int = Field(default=3600, ge=300)
    arkleg_versions_interim_interval_s: int = Field(default=86_400, ge=300)
    arkleg_versions_full_interval_s: int = Field(default=604_800, ge=3600)
    # A bill with an action this recent is "hot": its folder is opened on
    # every changed pass, and any hot bill puts the worker in session cadence.
    arkleg_versions_hot_hours: int = Field(default=72, ge=1)
    # A session is open if its year is this year or later, or it saw an
    # action this many days ago or sooner.
    arkleg_versions_open_days: int = Field(default=30, ge=1)
    # Politeness: seconds between FTP listings, and a cap on folders per pass
    # (the rest wait for the next pass).
    arkleg_versions_ftp_pause_s: float = Field(default=0.5, ge=0.0)
    arkleg_versions_max_folders: int = Field(default=5000, ge=1)
    # PreviousVersions cross-check of amended bills: pages per pass (0 = off),
    # seconds between pages, pages per day.
    arkleg_versions_crosscheck_max: int = Field(default=25, ge=0)
    arkleg_versions_web_interval_s: float = Field(default=5.0, ge=1.0)
    arkleg_versions_web_daily_cap: int = Field(default=600, ge=1)

    # Whether this process may run version-text extraction and the AI
    # bill-summary loop (workers/version_followups.py). Both the LegiScan
    # ingester and the version_followups process run them by default; a shared
    # lease per pass (workers/followup_lock.py) lets only one
    # work at a time, so any rollout order is safe. Set 0 to stop them in one
    # process.
    version_followups_enabled: bool = True
    version_text_interval_s: int = Field(default=6 * 60 * 60, ge=60)

    # Recipient for operational alarms (LegiScan shared-key budget at 80%).
    # A log line alone on a shared prod key isn't an alarm anyone sees.
    # Address is already public in this codebase (worker User-Agent strings).
    ops_alert_email: str = "admin@example.org"

    # KILL-SWITCH for the Mississippi ingester (default OFF). The Procfile
    # process line and the documented manual-run command both route through
    # this guard, so neither a premature Railway service creation nor a
    # copy-pasted snippet can fire the ~7.7k-bill MS backfill before the
    # jurisdiction-scoping deploys are verified live in prod. Flip with
    # MS_INGEST_ENABLED=1 at the explicit go-live step, never by default.
    ms_ingest_enabled: bool = False

    # 'dataset' (default): weekly LegiScan getDatasetList/getDataset bulk
    # refresh — the right mode for the MS interim (~2 queries/week steady
    # state). 'masterlist': the original getMasterListRaw+getBill per-bill
    # path, for in-session freshness (2027R) where weekly ZIPs are too slow.
    ms_ingest_mode: str = "dataset"

    # Oldest LegiScan session year_start the MS dataset ingester will pull.
    # 2025 captures Tal's locked backfill scope (2025R + 2025 1st Special +
    # 2026R) and rolls forward to 2027R automatically when it appears.
    ms_dataset_year_floor: int = 2025

    # Kill-switch for the AR LegiScan *vote* backfill (feedback#23). Bills and
    # bill versions for AR already arrive from the ArkLeg FTP feed + the AR
    # versions ingester; this path ADDS roll-call votes for AR sessions the
    # ArkLeg HTML vote pages never populated (verified gap: 2026F / 2026S1 have
    # enacted Acts but zero recorded votes). Default OFF so the first
    # getDataset pull is a deliberate go-live, not an accident. Flip with
    # AR_LEGISCAN_VOTES_ENABLED=1.
    ar_legiscan_votes_enabled: bool = False

    # The Docket (local bodies). Plain-language item summaries go through
    # OpenRouter (environment secrets stateleg-v2: OPENROUTER_API_KEY). Empty key = items
    # keep their posted titles; nothing else changes.
    openrouter_api_key: str = ""
    # Docket-only OpenRouter key with its own budget (environment secrets stategov-ops:
    # OPENROUTER_DOCKET_API_KEY). Empty = fall back to openrouter_api_key.
    # This is the production lane: items of recent and upcoming meetings.
    openrouter_docket_api_key: str = ""
    # Backfill lane: items of meetings older than DOCKET_SUMMARY_BACKFILL_DAYS
    # and every --rewrite-titles run (OPENROUTER_DOCKET_BACKFILL_API_KEY).
    # No fallback: empty = those items keep their posted titles.
    openrouter_docket_backfill_api_key: str = ""
    # Extraction lane: reading agenda items out of documents with a model
    # (OPENROUTER_DOCKET_EXTRACT_API_KEY). No fallback: empty = no model
    # extraction runs.
    openrouter_docket_extract_api_key: str = ""

    @property
    def docket_api_key(self) -> str:
        return self.openrouter_docket_api_key or self.openrouter_api_key

    def docket_key(self, lane: str) -> str:
        """The OpenRouter key for one Docket lane: "production", "backfill" or
        "extract". Only production falls back to the shared key, so a backfill
        or an extraction run can never spend the production budget."""
        if lane == "production":
            return self.docket_api_key
        if lane == "backfill":
            return self.openrouter_docket_backfill_api_key
        if lane == "extract":
            return self.openrouter_docket_extract_api_key
        raise ValueError(f"unknown docket key lane {lane!r}")

    docket_summary_model: str = "anthropic/claude-haiku-5.5"
    # Second model that checks each rewrite against its source. Empty = skip
    # the check (the deterministic number/name/vote check still runs).
    docket_verify_model: str = "anthropic/claude-haiku-5.5"
    # Meeting video into the media module's hearing pipeline (docket/video.py).
    # Off unless DOCKET_VIDEO_PIPELINE=1. Transcription runs locally with
    # whisper.cpp (DOCKET_WHISPER_MODEL = path to a ggml model), so nothing here
    # pays per minute. MEDIA_API_URL + MEDIA_API_INTERNAL_TOKEN (below) are used
    # to register each meeting as a hearing and import its transcript.
    docket_video_pipeline: bool = False
    docket_video_max_per_run: int = 1
    # Recaps are checked against a whole meeting transcript, which the small
    # verify model misreads; a stronger one must also quote the transcript for
    # every claim (docket/video.py check_claims).
    docket_recap_verify_model: str = "anthropic/claude-sonnet-5.5"
    docket_whisper_bin: str = "whisper-cli"
    docket_whisper_model: str = ""

    # Oldest LegiScan session year_start the AR vote ingester will pull. 2026
    # on purpose: the ArkLeg HTML path OWNS 2025R (its roll calls are keyed by
    # ArkLeg RCS, not LegiScan roll_call_id), so pulling 2025R from LegiScan
    # too would double-record the same physical vote under a different natural
    # key. Floor 2026 fills the confirmed gap (2026F/2026S1) and rolls forward
    # cleanly. A per-(bill,chamber) ArkLeg-source guard makes lowering this
    # floor later safe if we ever want to fill 2025R holes.
    ar_legiscan_vote_year_floor: int = 2026

    # Media module base URL + internal token — lets the MS ingester derive
    # `scheduled_meetings` from the media module's MS hearing catalog (MS has
    # no official calendar source during the interim; the recordings ARE the
    # schedule) and call back to link media rows to the created meetings.
    # Either empty ⇒ the meetings sync no-ops with a log line. Token: vault
    # [stateleg-v2] MEDIA_API_INTERNAL_TOKEN. Also used by global search
    # (/api/search/global) for transcripts and clips. STATEGOV_MEDIA_API_URL is
    # the family-standard name; MEDIA_API_URL still works.
    media_api_url: str = Field(
        default="",
        validation_alias=AliasChoices(
            "STATEGOV_MEDIA_API_URL", "MEDIA_API_URL", "media_api_url"
        ),
    )
    media_api_internal_token: str = ""

    # Legislator social (specs/legacy-feature-port.md section 3). The daily job
    # (workers/social_verify.py) runs only with SOCIAL_ENABLED=1 and only on its
    # own key, OPENROUTER_SOCIAL_API_KEY (environment secrets stategov-ops). There is no
    # fallback to another key: empty key = the job records `no_key` and stops.
    social_enabled: bool = False
    openrouter_social_api_key: str = ""
    # Weekly budget, interim and session alike ($2/$2). The week resets Monday
    # 00:00 UTC. The job stops before a call that could cross it.
    social_weekly_budget_usd: float = 2.0
    social_verify_model: str = "anthropic/claude-sonnet-5.5"
    social_search_model: str = "anthropic/claude-haiku-5.5"
    # JSON lists: SOCIAL_PLATFORMS='["x"]'. X only for now (spec section 3).
    social_platforms: list[str] = Field(default_factory=lambda: ["x"])
    social_jurisdictions: list[str] = Field(default_factory=lambda: ["AR"])
    social_max_searches_per_run: int = 10
    social_max_judged_per_run: int = 20
    # A legislator the AI search found nothing for is searched again after this.
    social_research_days: int = 60

    # Operator admin gate (admin_auth.py), same contract as the media module:
    # ADMIN_API_TOKENS_JSON {token: email} for the review tooling, Clerk JWT as
    # the second path, both limited to ADMIN_EMAILS_CSV.
    admin_emails_csv: str = ""
    admin_api_tokens_json: str = ""

    clerk_secret_key: str = ""
    entitlements_url: str = ""
    entitlements_service_token: str = ""
    mcp_revocation_token: str = ""
    # Clerk issuer URL — e.g. "https://<instance>.clerk.accounts.dev" for
    # dev or "https://clerk.<your-domain>.com" for prod. Empty disables
    # auth-required endpoints (they return 401). JWKS is fetched from
    # `${clerk_issuer}/.well-known/jwks.json`.
    clerk_issuer: str = ""
    # More Clerk issuers whose session tokens the API accepts, comma-separated
    # (D20: each family app signs in through production Clerk, and an app on a
    # different Clerk instance is added here rather than given its own auth
    # path). A token's unverified `iss` must be `clerk_issuer` or one of these
    # before its JWKS is fetched, so an arbitrary issuer is never trusted.
    clerk_extra_issuers: str = ""
    clerk_api_url: str = "https://api.clerk.com"
    # Signing secret of the Clerk webhook endpoint that reports deleted
    # accounts (POST /api/clerk/webhooks, svix format, "whsec_..."). Secrets
    # manager: project `stateleg-v2`, CLERK_WEBHOOK_SECRET. Empty turns the
    # endpoint off (503); the daily deleted-account sweep in the ingester
    # still purges follows.
    clerk_webhook_secret: str = ""

    # Arkansas Watch API (sos-ethics-disclosure-data), the system of record for
    # campaign-finance disclosures. Public and GET-only, so no key. The core
    # caches it in money_watch_cache (money/watch.py) and every app reads money
    # data from the core, never from Arkansas Watch directly.
    arkansas_watch_api_base: str = "http://localhost:8003"
    # In-process refresher for that cache (money/refresh.py). One replica wins
    # a Postgres advisory lock per tick, so extra replicas are harmless.
    money_refresh_enabled: bool = True
    money_refresh_interval_seconds: int = 3600
    # Optional operational age policy for the oldest observed Watch snapshot
    # date in the returned top-filer sample. None reports age without a
    # freshness SLA. This is not
    # the cache TTL and does not verify complete source/filing coverage.
    money_source_stale_after_days: int | None = Field(default=None, ge=0)

    # Resend — email delivery for bill alerts. Empty disables outbound.
    # The from address must be on a verified Resend domain in prod;
    # `onboarding@resend.dev` works for testing but bypasses delivery
    # rules and gets aggressively rate-limited.
    resend_api_key: str = ""
    # RESEND_FROM_EMAIL overrides it. The default is on the StateGov sending
    # domain, the brand every email names. It is a real mailbox name, not a
    # "noreply" one: enterprise filters (ASU's "Untrusted / External Sender"
    # banner) flag noreply senders. The domain must be verified in Resend.
    resend_from_email: str = "updates@notifications.stategov.io"
    resend_from_name: str = "StateGov"

    # Client onboarding (scripts/provision_org.py, onboarding/). These emails
    # come from Tal, not "StateGov", through the same Resend account. Empty
    # ONBOARDING_FROM_EMAIL uses resend_from_email, so moving the sender to
    # ops@example.org is a variable change. A live provisioning run refuses to
    # start without ONBOARDING_REPLY_TO, and sends the welcome only with
    # ONBOARDING_WELCOME_ENABLED=1, set once Tal approves the copy.
    onboarding_from_name: str = "Records Reviewer"
    onboarding_from_email: str = ""
    onboarding_reply_to: str = ""
    onboarding_welcome_enabled: bool = False
    # Comma-separated approved template keys. Empty until copy is approved.
    onboarding_enabled_emails: str = ""
    # Tal's 20-minute setup call (self-hosted Cal.com).
    onboarding_booking_url: str = "https://cal.example.org/onboarding"
    # Where the Clerk invitation lands once accepted.
    onboarding_invite_redirect_url: str = "https://app.stategov.io/signin.html"
    # Self-serve onboarding emails (onboarding/self_serve.py): Free, Pro and
    # Enterprise sequences sent from the self_serve_onboarding_sends outbox.
    # Enrollments are always recorded; nothing is sent until
    # SELF_SERVE_ONBOARDING_EMAILS_ENABLED=1 (the kill switch). Sends that
    # have been due longer than self_serve_onboarding_stale_days are skipped,
    # so turning it on never mails a backlog of stale welcomes.
    self_serve_onboarding_emails_enabled: bool = False
    # Bearer token for POST /api/internal/onboarding/events. Empty falls back
    # to ENTITLEMENTS_SERVICE_TOKEN (the same precedence stategov-entitlements
    # uses when it calls); both empty means the endpoint answers 503.
    onboarding_internal_token: str = ""
    self_serve_onboarding_from_name: str = "Records Reviewer"
    self_serve_onboarding_from_email: str = "onboarding@example.org"
    self_serve_onboarding_reply_to: str = "admin@example.org"
    signup_join_alert_enabled: bool = True
    signup_join_alert_to: str = "admin@example.org"
    self_serve_onboarding_app_url: str = "https://app.stategov.io"
    self_serve_onboarding_stale_days: int = 3
    self_serve_onboarding_interval_seconds: int = 60
    # The CAN-SPAM postal address in the commercial (free_2) email.
    resend_postal_address: str = "Natural State Intelligence LLC, 215 South Arkansas Ave, Russellville, AR 72802"
    # Flip once the 2027 regular session adjourns; switches the calendar copy.
    regular_session_2027_ended: bool = False
    # The app's sign-in page. A one-time sign-in link an organization admin
    # makes for a teammate (api/org_members.py) opens it with Clerk's
    # `__clerk_ticket` parameter.
    org_member_signin_url: str = "https://app.stategov.io/signin.html"

    # Bill reviews (api/reviews.py): a signed-in reader sends a bill to anyone,
    # who comments on it from a link with no account. OFF by default: with it
    # off, POST /api/reviews still creates each recipient's link and returns it
    # so the sender sends it themselves, and NO email is sent to anyone, neither
    # the invitation nor the "new comment" notice to the sender. On, both go
    # through organization mail (org_mail/send.py, so ORG_MAIL_MODE=live is
    # needed too) and ALERT_EMAIL_ONLY_TO (the sender notice also needs
    # users.email_enabled). Env: REVIEW_EMAIL_ENABLED.
    review_email_enabled: bool = False
    # Where a review link opens: review.html?t=<token> in StateGov. The
    # token rides the query string, never a fragment: enterprise link rewriters
    # (Proofpoint, SafeLinks) mangle "#", which broke review links.
    review_page_url: str = "https://app.stategov.io/review.html"
    # Where the sender reads the comments that came back.
    review_app_url: str = "https://app.stategov.io/?go=/reviews"
    # How long a review link stays open.
    review_link_days: int = 30
    # Where a public report snapshot opens: report.html?t=<token> in StateGov
    # One. The token rides the query string, never a fragment: enterprise link
    # rewriters (Proofpoint, SafeLinks) mangle "#", which broke report links.
    report_page_url: str = "https://app.stategov.io/report.html"
    # How long a public report snapshot link stays open.
    report_link_days: int = 90

    # Organization mail (legtrack_platform/org_mail): amendment alerts and the
    # daily digest by watch-list routing, expert-feedback requests and nudges,
    # and scheduled weekly reports. Every message is written to org_mail_sends.
    #
    # ORG_MAIL_MODE: "dry_run" (default) renders and logs every message with
    # status dry_run and sends nothing; "live" sends through Resend.
    # ORG_MAIL_KILL: the global kill switch. On, nothing is sent in any mode and
    # each attempt is logged as killed. Wins over everything.
    # ORG_MAIL_ONLY_TO: optional comma-separated allowlist. When set, a live
    # send to any other address is logged as held. For a first delivery proof.
    org_mail_mode: str = "dry_run"
    org_mail_kill: bool = False
    org_mail_only_to: str = ""
    # ORG_MAIL_NEW_KINDS_ONLY_TO: the pilot gate for the newer kinds
    # (agenda_now, evening_digest), on top of every rule above. Unset or empty
    # holds them (logged as held, nothing sent), so a deploy that forgets it
    # sends nothing new. "*" opens them to the normal rules. A comma-separated
    # list sends them only to those addresses. Other kinds ignore it.
    org_mail_new_kinds_only_to: str = ""
    # ORG_MAIL_MEMBER_INVITES: on, an admin's invitation to the organization is
    # StateGov's own email (with the one-line note on email-code sign-in)
    # instead of Clerk's. Used only while ORG_MAIL_MODE is live; any invitation
    # StateGov could not send goes out as Clerk's email instead. Off (default),
    # Clerk sends every invitation as before.
    org_mail_member_invites: bool = False
    # The sender everyone sees: "StateGov on behalf of <organization>".
    org_mail_from_name: str = "StateGov"
    # Empty uses resend_from_email.
    org_mail_from_email: str = ""
    # Where links in organization mail open (the StateGov app).
    org_mail_app_url: str = "https://app.stategov.io/"
    # The hourly college build the amendment job reads (found stamps and diff).
    org_mail_college_url: str = "https://app.stategov.io/data/present/college.js"
    # Postal line for the footer (CAN-SPAM). Empty leaves it out.
    org_mail_postal_address: str = ""
    # How often the worker loop runs, in seconds.
    org_mail_interval_seconds: int = 600

    # Feedback digest (workers/feedback_digest.py): a twice-daily email, at
    # 08:00 and 16:30 in FEEDBACK_DIGEST_TZ, listing the in-app feedback filed
    # as GitHub issues labeled from-app since the previous slot. Sent by the
    # org mail worker; off until FEEDBACK_DIGEST_ENABLED=1. FEEDBACK_DIGEST_TO
    # is one address or a comma-separated list; empty sends nothing.
    # GITHUB_FEEDBACK_TOKEN reads issues on FEEDBACK_DIGEST_REPO. An empty slot
    # is recorded and not mailed unless FEEDBACK_DIGEST_SEND_EMPTY=1.
    feedback_digest_enabled: bool = False
    feedback_digest_to: str = ""
    feedback_digest_repo: str = "tswic-highdesert/stategov-one"
    feedback_digest_tz: str = "America/Chicago"
    feedback_digest_send_empty: bool = False
    github_feedback_token: str = ""
    # Reviewer reminders (workers/review_reminders.py), sent by the org mail
    # worker: one note to each expert who has not answered in the 24 hours
    # before their feedback request is due, and a summary of reviewers more
    # than a day past due to the workspace's admins and the request's sender,
    # at most once every 48 hours. Off until REVIEW_REMINDERS_ENABLED=1. Every
    # message goes through org_mail/send.py, so ORG_MAIL_MODE, ORG_MAIL_KILL and
    # ORG_MAIL_ONLY_TO apply, and a workspace can turn reminders off
    # (org_review_reminder_prefs).
    review_reminders_enabled: bool = False
    # BLR quarantine nag (workers/blr_quarantine_nag.py), sent by the org mail
    # worker: as soon as a bill action is held in bill_action_quarantine, the
    # operator gets an email listing every held action, and it repeats every
    # BLR_QUARANTINE_NAG_INTERVAL_MINUTES until none is held (approved,
    # suppressed or reconciled). Off until BLR_QUARANTINE_NAG_ENABLED=1.
    # BLR_QUARANTINE_NAG_TO is one address or a comma-separated list; empty
    # uses FEEDBACK_DIGEST_TO. ORG_MAIL_KILL stops it. The desk URL is where
    # the email sends the operator to approve or suppress.
    blr_quarantine_nag_enabled: bool = False
    blr_quarantine_nag_to: str = ""
    blr_quarantine_nag_interval_minutes: int = 20
    # The bills page, where Cmd+Shift+K or the footer Desk pill opens the
    # Operator Drawer.
    blr_quarantine_nag_desk_url: str = "https://app.stategov.io/?go=/bills"
    # A watch-list "new bill" email (POST /api/org/lists/{id}/notify-added)
    # waits this long and goes out only if the bill is still on the list, so
    # an add undone right away emails nobody. 0 sends at once (no wait).
    list_add_notice_delay_seconds: int = 300
    # Video SLA watch (workers/video_sla_watch.py), run by the org mail worker:
    # a hearing that ended with a transcript but still has no video after
    # VIDEO_SLA_HOURS emails the operator once, then again every
    # VIDEO_SLA_REPEAT_HOURS while it stays stuck. On by default; it sends only
    # when RESEND_API_KEY and a recipient are set. VIDEO_SLA_ALERT_TO is one
    # address or a comma-separated list; empty uses FEEDBACK_DIGEST_TO, then
    # OPS_ALERT_EMAIL. ORG_MAIL_KILL stops it.
    video_sla_alert_enabled: bool = True
    video_sla_alert_to: str = ""
    # Data-loss guardrails (docs/specs/data-loss-guardrails.md).
    delete_guard_enabled: bool = True
    require_delete_reason_header: bool = False
    data_watchdog_enabled: bool = True
    data_watchdog_alert_to: str = ""
    video_sla_hours: float = 2.0
    video_sla_repeat_hours: float = 24.0
    # Hearings older than this are never alerted on (a backlog is not news).
    video_sla_lookback_days: int = 14

    # Email dispatch policy (see workers/notifier.py). Only events newer than
    # this window are ever emailed — this is the floor that stops the notifier
    # from draining a stale historical backlog (the 2026-06-09 flood: ~297k
    # action_added events queued since May had email turned on and started
    # sending weeks-old bookkeeping). Going-forward alerts emit within minutes,
    # so a generous window is safe; lower it if a backlog ever re-accumulates.
    alert_dispatch_floor_hours: int = 48
    # Unified notification router (workers/notification_router.py): writes the
    # notification_deliveries ledger and drains it through the in-app and email
    # adapters after the legacy notifier each poll. Off until cut over.
    #
    # Set it on the ArkLeg ingester only. Each poll turns it into a row of
    # `alert_router_windows` (workers/alert_router_cutover.py): on opens a
    # window, off closes it. Events created inside a window are the router's
    # and the legacy notifier never selects them; everything else stays the
    # legacy notifier's. Every service that runs the legacy notifier reads the
    # rows, not this flag, so no other service needs it.
    alert_router_enabled: bool = False
    # Optional. An ISO 8601 instant with a UTC offset ("2026-12-17T15:00:00Z").
    # When the flag is turned on, the window starts at this instant if it is
    # still in the future, so the flag can be set ahead of an announced time.
    # An instant in the past is ignored (the window starts at the database
    # clock): the router never takes events from before it was turned on. A
    # value that cannot be read opens no window, and the legacy notifier keeps
    # delivering.
    alert_router_cutover_after: str = ""

    # Text alerts and phone verification (api/alert_channels.py, the router's
    # SmsAdapter). Any of the first three empty: nothing is texted, asking for a
    # code answers 503 sms_unavailable, and the SMS adapter does not run.
    # TWILIO_AUTH_TOKEN also signs the inbound
    # STOP/START webhook (X-Twilio-Signature), which is refused unsigned once it
    # is set. TWILIO_WEBHOOK_URL is the exact public URL Twilio posts to, when
    # the proxy in front of the API rewrites the scheme or host.
    twilio_account_sid: str = ""
    twilio_auth_token: str = ""
    twilio_from_number: str = ""
    twilio_webhook_url: str = ""
    # Who StateGov may text, codes and alerts alike. Fails closed:
    #   ""                          nobody (the off switch)
    #   "+15015550123,+1501..."     only these US numbers (the pilot)
    #   "*"                         every member who verified a number and opted in
    # A list with an entry that is not a US number texts nobody. Inbound STOP,
    # START and HELP work whatever this says.
    sms_send_to: str = ""
    # Which organizations' people may be texted (sms_org_hold.py). Every
    # organization is held until its notice period is over. Fails closed:
    #   ""                    every organization is held
    #   "org_abc,org_def"     only these Clerk organization ids are lifted
    #   "*"                   no organization is held
    # A person in any held organization gets no code and no alert, even with
    # their own Pro plan. SMS_SEND_TO still has to allow the number.
    sms_org_hold_lifted: str = ""
    # Safety cap on texts to one account per Central day, verification codes
    # included. Deliveries over it are suppressed, never queued.
    sms_daily_cap: int = Field(default=20, ge=1, le=500)
    # The same per Central month, on every plan.
    sms_monthly_cap: int = Field(default=200, ge=1, le=10_000)
    # All of StateGov, per Central month: email ops_alert_email at the notice,
    # stop alert texts at the cap. Codes count but are not stopped.
    sms_total_monthly_notice: int = Field(default=3_000, ge=1)
    sms_total_monthly_cap: int = Field(default=5_000, ge=1)
    # Push alerts through Expo (the router's PushAdapter). Off: push
    # deliveries stay pending. APNs, FCM and Web Push tokens need their own
    # transports; until one is plugged in their sends fail and retry.
    alert_push_enabled: bool = False

    # Optional comma-separated allowlist for alert emails (workers/notifier.py).
    # Mirrors ORG_MAIL_ONLY_TO: when non-empty, only listed addresses receive
    # alert emails; all other recipients' events are retired without contacting
    # Resend. Empty string (default) allows all normal recipients.
    alert_email_only_to: str = ""

    # Email followers about individual important bill actions (a failed or
    # expunged vote, a re-referral, rules suspended, an amendment adopted, ...;
    # see action_signals.classify_important_action). Off by default: with it
    # off no `important_action` event is ever emitted, so nothing changes.
    # Env: IMPORTANT_ACTION_ALERTS_ENABLED.
    important_action_alerts_enabled: bool = False
    # Only actions this recent are emitted, so turning the flag on (or
    # tracking an old bill) never replays a bill's history as fresh alerts.
    important_action_max_age_hours: int = 72

    # Public web URL — used to build deep links in alert emails so a
    # staffer can verify a claim by clicking through. StateGov is one app at
    # app.stategov.io (stategov-one); its vercel.json maps /bills/<number>
    # and /lists into the app. The Floor (floor.stategov.io) and The Gavel
    # (gavel.stategov.io) are retired hosts, so either maps to app.
    web_base_url: str = "https://app.stategov.io"

    @field_validator("web_base_url")
    @classmethod
    def _canonical_app_url(cls, value: str) -> str:
        if value.rstrip("/") in {"https://gavel.stategov.io", "https://floor.stategov.io"}:
            return "https://app.stategov.io"
        return value


    # Key for the HMAC that signs the unsubscribe / preferences links in every
    # email footer (see email_links.py). Secrets manager: project `stateleg-v2`,
    # EMAIL_LINK_SECRET.
    #
    # EMPTY MEANS NO EMAIL MAY BE SENT. The notifier refuses the whole poll,
    # logs once, stamps nothing and retries next poll. That is deliberate: an
    # email whose unsubscribe link cannot be verified is a CAN-SPAM violation,
    # and a delayed alert is strictly better than a non-compliant one. A
    # misconfigured deploy therefore surfaces on the first poll rather than
    # silently mailing strangers with a dead link.
    #
    # It must NOT be generated at runtime and must not be rotated casually:
    # unsubscribe links carry no expiry and have to keep working long after
    # the email that carried them. Rotating invalidates every link in the wild.
    email_link_secret: str = ""
    # Rotation grace (SG-36). After EMAIL_LINK_SECRET is rotated, set the old
    # value here and a cutoff date (YYYY-MM-DD, UTC) about 60 days out. Until
    # the end of that date the old secret is accepted in exactly two places:
    # verifying an UNSUBSCRIBE link, so "stop emailing me" keeps working from
    # older emails, and unsealing a review link sealed before the rotation.
    # Preferences and confirm links and every new token use the current secret
    # only. With no cutoff, or after it, the old secret is ignored
    # even if it is still set. Delete both after the cutoff.
    email_link_secret_previous: str = ""
    email_link_secret_previous_until: str = ""

    # Origin the email footer links resolve to. This is the PLATFORM API, not
    # `web_base_url`. The unsubscribe and preferences pages are served by this
    # service (api/email_prefs.py), and the StateGov app has no such route.
    api_public_base_url: str = "https://api.stategov.io"

    # One-click calendar connect (api/calendar_oauth.py). Each provider is
    # available only when its client ID and secret are set and
    # CALENDAR_TOKEN_KEY (a Fernet key) is set to encrypt what we store.
    # environment secrets: stateleg-v2. Env: MS_CALENDAR_CLIENT_ID,
    # MS_CALENDAR_CLIENT_SECRET, GOOGLE_CALENDAR_CLIENT_ID,
    # GOOGLE_CALENDAR_CLIENT_SECRET, CALENDAR_TOKEN_KEY.
    ms_calendar_client_id: str = ""
    ms_calendar_client_secret: str = ""
    google_calendar_client_id: str = ""
    google_calendar_client_secret: str = ""
    calendar_token_key: str = ""
    # The StateGov app's origin. The provider redirects to
    # <base>/oauth/calendar/<provider>/callback, which the app's host proxies
    # to this API (Google requires a redirect URI on a domain we own), and the
    # callback sends the reader back to <base>/#/calendar. Not web_base_url,
    # which the validator above pins to the Floor host. Env: OAUTH_REDIRECT_BASE.
    oauth_redirect_base: str = "https://app.stategov.io"
    # Live calendar push sync worker (workers/calendar_push.py). Reconciles
    # dedicated "StateGov" calendars in connected Outlook & Google accounts.
    calendar_push_enabled: bool = True
    calendar_push_interval_s: int = Field(default=120, ge=30)

    # Shared secret for the StateGov app's server-to-server calls
    # (PUT /api/tenants/{key}/watch-subscriptions, GET .../alerts).
    # Empty = those endpoints are disabled (503). Vault: [stateleg-api]
    # APP_SYNC_TOKEN; the app holds the same value as STATELEG_SYNC_TOKEN.
    app_sync_token: str = ""

    # Read-only secret for GET /api/tenants/{key}/changes, the firm change
    # feed the StateGov MCP reads (x-stateleg-feed-token). Deliberately NOT
    # app_sync_token, so the MCP never holds watch-list write access. Empty =
    # the feed is off (503). environment secrets: stateleg-v2 TENANT_FEED_TOKEN; the MCP
    # holds the same value as STATELEG_FEED_TOKEN (environment secrets stategov).
    tenant_feed_token: str = ""

    # Shared secret for the StateGov MCP acting for one signed-in person on
    # their OWN follows and alert settings (x-stategov-service-token +
    # x-stategov-acting-user, api/follows_service.py: /api/service/follows*,
    # /api/service/alert-policy). Shorter than 32 characters or empty = that
    # path is off (401). environment secrets: stateleg-v2 FOLLOWS_SERVICE_TOKEN; the MCP
    # holds the same value as STATELEG_FOLLOWS_SERVICE_TOKEN (environment secrets stategov).
    follows_service_token: str = ""

    # Dedicated secret for reading an org's AI controls
    # (GET /api/service/org-ai-policy/{tenant_key}, api/org_ai_policy.py), so a
    # caller that only needs the policy holds no follows or billing token.
    # Accepted there alongside follows_service_token and
    # entitlements_service_token, and nowhere else. Shorter than 32 characters
    # or empty = not accepted. The entitlements service holds the same value
    # under the same name, ORG_AI_POLICY_SERVICE_TOKEN.
    org_ai_policy_service_token: str = ""

    # Shared secret for server-to-server platform identity reads such as
    # the-clip-api reading admin-verified legislator links
    # (`GET /api/service/legislator-link/{clerk_user_id}`, header
    # `x-stategov-service-token`). Shorter than 32 characters or empty fails
    # closed (503). environment secrets: stateleg-v2 PLATFORM_SERVICE_TOKEN.
    platform_service_token: str = ""

    # --- Live committee coverage (workers/live_bill_pings.py) ---------------
    # The live transcript service's base URL (modules/live, its /api/state and
    # /api/transcript reads). Empty = no polling; the live service can still
    # push mentions to POST /api/internal/live/bill-mention.
    live_state_url: str = ""
    # Public observations only. A configured live service takes precedence.
    live_activity_base_url: str = "http://localhost:8002"
    # LIVE_PING_POLL_ENABLED=1 runs the poll loop inside the web process. Off
    # by default; safe on several processes (a ping is claimed once per bill).
    live_ping_poll_enabled: bool = False
    live_ping_poll_seconds: float = 5.0
    # Watch-list topic pings (workers/live_topic_pings.py). A stretch of live
    # transcript is first compared with each watch list's goals (embedding
    # cosine at or above the threshold, or shared words when the embedder is
    # down), then a small model confirms the match. LIVE_TOPIC_ENABLED=0 turns
    # the whole matcher off.
    live_topic_enabled: bool = True
    live_topic_sim_threshold: float = 0.42
    live_topic_min_confidence: float = 0.72
    live_topic_verify_model: str = "anthropic/claude-haiku-5.5"
    # The matcher's own OpenRouter key. Empty = fall back to openrouter_api_key;
    # both empty = no model check runs and no topic ping is made.
    openrouter_live_topic_api_key: str = ""

    @property
    def live_topic_api_key(self) -> str:
        return self.openrouter_live_topic_api_key or self.openrouter_api_key

    # --- Semantic search (specs/omni-semantic-search.md) -------------------
    # Query-time embedding endpoint — the auth-gated proxy in front of
    # Samson's local GPU model (Tailscale Funnel). Empty = semantic search
    # off: GET /api/search/semantic returns 503 and the app degrades to
    # keyword. Corpus embedding does NOT use this — the Samson indexer
    # embeds locally and pushes vectors in via /api/internal/embeddings.
    embed_endpoint_url: str = ""
    embed_endpoint_token: str = ""
    # MUST match the model the indexer used for the corpus (the `model`
    # column keys every bill_embeddings row). See semsearch/spec.py.
    embed_model: str = "snowflake-arctic-embed2"
    # Hard budget for the query-embed round trip; past it the endpoint 503s
    # and search degrades to keyword rather than hanging the typeahead.
    embed_query_timeout_s: float = 2.5
    # Whole-request budget for GET /api/search/global. The Floor gives the
    # call 1.5 s end to end; a stage still running at this point is dropped
    # and reported (unavailable / degraded) instead of blowing that deadline.
    global_search_budget_s: float = 1.1
    # Dedicated secret for the Samson indexer's pull/push endpoints
    # (x-stateleg-indexer-token) — deliberately NOT app_sync_token, so the
    # indexer box never holds tenant-write credentials. Empty = sync off.
    embed_indexer_token: str = ""
    # Re-embed switch: when set (ISO timestamp with zone, e.g.
    # 2026-10-20T00:00:00Z), the pending endpoint also hands out existing
    # vectors embedded before this time, after all new or changed content.
    # A push rewrites the row with created_at=now(), so the backlog drains
    # once and stops. Unset = off. Used to replace the July Samson vectors,
    # which drift from the current query embedder on long texts.
    embed_requeue_before: datetime | None = None

    # Object storage (Railway bucket "stateleg-documents", S3-compatible via
    # t3.storageapi.dev) — archives raw bill-version PDFs so we can re-extract
    # when the parser improves and preserve the source for provenance. The
    # extracted text itself lives in Postgres (`bill_version_texts`), so the
    # read path never touches the bucket. Empty `s3_endpoint_url` disables
    # archival (a no-op): text extraction still runs, just without the raw copy.
    s3_endpoint_url: str = ""
    s3_bucket: str = ""
    s3_access_key_id: str = ""
    s3_secret_access_key: str = ""
    s3_region: str = "auto"

    # Core AI content (specs/core-ai-content.md). One OpenRouter key and one
    # weekly budget per feature (environment secrets stategov-ops, prod). There is NO
    # fallback to openrouter_api_key: an empty key means the feature is off and
    # the apps show nothing. Budgets switch on the session calendar
    # (ai/budget.py): the session figure while a session is meeting.
    openrouter_bill_summaries_api_key: str = ""
    openrouter_search_summary_api_key: str = ""
    bill_summary_model: str = "anthropic/claude-haiku-5.5"
    # Second pass that drops any sentence its cited text does not support.
    bill_summary_verify_model: str = "anthropic/claude-haiku-5.5"
    bill_summary_budget_interim_usd: float = 2.0
    bill_summary_budget_session_usd: float = 10.0
    # Minutes between generator passes (worker loop in the legiscan ingester).
    bill_summary_interval_s: int = 900
    search_summary_model: str = "anthropic/claude-haiku-5.5"
    search_summary_budget_interim_usd: float = 3.0
    search_summary_budget_session_usd: float = 5.0
    # The same search asked again inside this window is served from the cache.
    search_summary_ttl_s: int = 6 * 3600
    # Process-wide ceiling on NEW search summaries per minute, under the weekly
    # cap, so a burst cannot drain the week in an hour.
    search_summary_max_per_minute: int = 20

    # Constant Contact draft campaigns from approved client reports
    # (constant_contact.py, api/constant_contact.py). Off unless every one of
    # these is set: CONSTANT_CONTACT_CLIENT_ID, CONSTANT_CONTACT_CLIENT_SECRET,
    # CONSTANT_CONTACT_REDIRECT_URI (https://<this api>/api/constant-contact/callback,
    # registered with Constant Contact), CONSTANT_CONTACT_STATE_SECRET (32+
    # random characters) and CONSTANT_CONTACT_TOKEN_KEY (base64 of 32 random
    # bytes; encrypts stored tokens, so changing it means every organization
    # connects again). Never sends: drafts only. Values live in environment secrets.
    constant_contact_client_id: str = ""
    constant_contact_client_secret: str = ""
    constant_contact_redirect_uri: str = ""
    constant_contact_state_secret: str = ""
    constant_contact_token_key: str = ""
    # Comma-separated Clerk org ids that may connect (as earlier app's
    # CONSTANT_CONTACT_ORGS). Required: with none listed the feature stays off.
    constant_contact_orgs: str = ""
    # Where the browser lands after connecting; ?constantContact=<result> is added.
    constant_contact_return_url: str = "https://app.stategov.io/#/report-branding"

    # Disable public /docs, /redoc, /openapi.json by default in production.
    enable_openapi_docs: bool = False

    cors_origins: list[str] = Field(
        default_factory=lambda: [
            "http://localhost:3000",
            "https://app.stategov.io",
        ]
    )
    # Regex applied in addition to cors_origins — covers any local dev
    # origin on port 3000 (LAN IP, Tailscale magic-DNS, etc.) so
    # phone-via-tailnet testing of a dev server works without tripping
    # CORS on client-side fetches to the Railway API.
    cors_origin_regex: str = (
        r"http://[^/]+:3000"
        # Expo web dev server (the mobile app's web build) on any localhost
        # port, e.g. localhost:8081. Scoped to localhost/127.0.0.1 only.
        r"|http://(localhost|127\.0\.0\.1)(:\d+)?"
        r"|https://[a-z0-9-]+\.stategov\.io"
        r"|https://stategov-app-production\.up\.railway\.app"
    )


@lru_cache
def get_settings() -> Settings:
    return Settings()
