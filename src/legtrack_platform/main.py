import asyncio
import contextlib
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from . import __version__
from .alert_policy import LockedError, PolicyError
from .api import (
    ai_connections,
    ai_content,
    alert_channels,
    alert_policy,
    anomalies,
    bill_alert_mutes,
    bills,
    calendar,
    changes,
    clerk_webhooks,
    committees,
    constant_contact,
    diff_events,
    docket,
    docket_devices,
    docket_health,
    docket_photos,
    editorial_overlays,
    email_prefs,
    embeddings_sync,
    follows,
    follows_service,
    global_search,
    health,
    hearing_coverage,
    hearings,
    hot_bills,
    internal_onboarding,
    legislator_links,
    legislators,
    live,
    me,
    member_access,
    money,
    org_ai_policy,
    org_audit,
    org_members,
    org_reports,
    org_review,
    org_shares,
    org_workspace,
    people,
    public_trackers,
    review_reminder_prefs,
    reviews,
    semantic_search,
    sessions,
    social,
    study,
    telemetry,
    tenant_changes,
    tenant_watch,
    watch_list_radar,
    watch_list_scope,
    welcome,
)
from .body_limit import (
    DEFAULT_BODY_LIMIT_BYTES,
    EMAIL_BODY_LIMIT_BYTES,
    ORG_REPORT_BODY_LIMIT_BYTES,
    REPORT_SEND_BODY_LIMIT_BYTES,
    STAKEHOLDER_MATCH_BODY_LIMIT_BYTES,
    BodySizeLimitMiddleware,
    DefaultBodyLimitMiddleware,
    raised_body_limit,
)
from .config import get_settings
from .log_redaction import install_access_log_redaction
from .org_audit import AuditContextMiddleware
from .org_mail import api as org_mail_api
from .org_mail import report_send as org_mail_reports
from .security_headers import CSP_REPORT_MAX_BYTES, CSP_REPORT_PATH, SecurityHeadersMiddleware
from .security_headers import router as security_router


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Keeps the core's Arkansas Watch cache current (money/refresh.py).
    refresher = None
    if get_settings().money_refresh_enabled:
        from .money.refresh import run_forever

        refresher = asyncio.create_task(run_forever())
    # Live bill pings by polling the live transcript service (off by default).
    live_pings = None
    if get_settings().live_ping_poll_enabled and get_settings().live_state_url:
        from .workers.live_bill_pings import run_forever as run_live_pings

        live_pings = asyncio.create_task(run_live_pings())
    yield
    for task in (refresher, live_pings):
        if task is not None:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task


def create_app() -> FastAPI:
    settings = get_settings()
    # The calendar feed's token rides in its path; keep it out of access logs.
    install_access_log_redaction()
    docs_kwargs = (
        {}
        if settings.enable_openapi_docs
        else {"docs_url": None, "redoc_url": None, "openapi_url": None}
    )
    app = FastAPI(
        title="StateLeg Platform API",
        version=__version__,
        lifespan=lifespan,
        **docs_kwargs,
    )
    # Cap bodies on the account-less email routes before anything parses them.
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix="/api/email/",
        max_bytes=EMAIL_BODY_LIMIT_BYTES,
    )
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix="/api/onboarding/welcome",
        max_bytes=EMAIL_BODY_LIMIT_BYTES,
    )
    # Same cap on the bill review routes; two of them take posts with no account.
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix="/api/reviews",
        max_bytes=EMAIL_BODY_LIMIT_BYTES,
    )
    # Shared reports take a Word template upload (4 MB, sent as base64) and report text.
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix="/api/org/report",
        max_bytes=ORG_REPORT_BODY_LIMIT_BYTES,
    )
    # A report sent now carries its bills; a share or a list notice is a few lines.
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix="/api/me/org-mail/reports",
        max_bytes=REPORT_SEND_BODY_LIMIT_BYTES,
    )
    for prefix in ("/api/org/shares", "/api/org/lists"):
        app.add_middleware(
            BodySizeLimitMiddleware, path_prefix=prefix, max_bytes=EMAIL_BODY_LIMIT_BYTES
        )
    # Product usage batches are a few dozen small events (api/telemetry.py).
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix=telemetry.TELEMETRY_PATH,
        max_bytes=telemetry.TELEMETRY_BODY_LIMIT_BYTES,
    )
    # The app's CSP violation reports come from any browser, signed in or not.
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix=CSP_REPORT_PATH,
        max_bytes=CSP_REPORT_MAX_BYTES,
    )
    # Public draft-text stakeholder matching accepts pasted bill drafts, bounded here.
    app.add_middleware(
        BodySizeLimitMiddleware,
        path_prefix="/api/stakeholders/match",
        max_bytes=STAKEHOLDER_MATCH_BODY_LIMIT_BYTES,
    )
    # The Docket app has no accounts; its largest post is 500 followed ids, about 20 KB.
    # Twilio's texts are checked by signature, after the read.
    for prefix in ("/api/docket", "/api/webhooks/twilio"):
        app.add_middleware(
            BodySizeLimitMiddleware, path_prefix=prefix, max_bytes=EMAIL_BODY_LIMIT_BYTES
        )
    # Everything else: small for a stranger, more for a verified session or service.
    app.add_middleware(
        DefaultBodyLimitMiddleware,
        max_bytes=DEFAULT_BODY_LIMIT_BYTES,
        raised_limit=raised_body_limit,
    )
    # The audit log's IP address and user agent for each request (org_audit.py).
    app.add_middleware(AuditContextMiddleware)
    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_origins,
        allow_origin_regex=settings.cors_origin_regex or None,
        allow_credentials=True,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    # Outermost, so every response gets the headers, a 413 or a CORS preflight included.
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(health.router)
    # Unified alert control: lock and validation refusals carry a top-level code.
    app.add_exception_handler(LockedError, alert_policy.locked_error_handler)
    app.add_exception_handler(PolicyError, alert_policy.policy_error_handler)
    app.include_router(alert_policy.router, prefix="/api")
    app.include_router(alert_channels.router, prefix="/api")
    app.include_router(ai_connections.router, prefix="/api")
    app.include_router(ai_content.router, prefix="/api")
    app.include_router(anomalies.router, prefix="/api")
    app.include_router(bills.router, prefix="/api")
    for path in ("/admin/editorial-overlays", "/api/admin/editorial-overlays", "/api/operator/overlays"):
        app.include_router(editorial_overlays.router, prefix=path)
    # /me/calendar/* (Clerk) plus the public, token-authenticated
    # /calendar/<token>.ics subscribe feed.
    app.include_router(calendar.router, prefix="/api")
    app.include_router(changes.router, prefix="/api")
    app.include_router(clerk_webhooks.router, prefix="/api")
    app.include_router(committees.router, prefix="/api")
    app.include_router(constant_contact.router, prefix="/api")
    app.include_router(diff_events.router, prefix="/api")
    app.include_router(docket.router, prefix="/api")
    app.include_router(docket_devices.router, prefix="/api")
    app.include_router(docket_health.router, prefix="/api")
    app.include_router(docket_photos.router, prefix="/api")
    # Public, token-authenticated, no CurrentUser. These are the unsubscribe and
    # preferences pages a recipient with no app account has to be able to open.
    app.include_router(email_prefs.router, prefix="/api")
    app.include_router(embeddings_sync.router, prefix="/api")
    app.include_router(follows.router, prefix="/api")
    app.include_router(follows_service.router, prefix="/api")
    app.include_router(global_search.router, prefix="/api")
    # Live committee coverage: cover a hearing, live bill pings, recap delivery.
    app.include_router(hearing_coverage.router, prefix="/api")
    app.include_router(hearings.router, prefix="/api")
    app.include_router(hot_bills.router, prefix="/api")
    app.include_router(internal_onboarding.router, prefix="/api")
    app.include_router(welcome.router, prefix="/api")
    app.include_router(legislator_links.router, prefix="/api")
    app.include_router(legislators.router, prefix="/api")
    app.include_router(live.router, prefix="/api")
    app.include_router(people.router, prefix="/api")
    app.include_router(me.router, prefix="/api")
    app.include_router(money.router, prefix="/api")
    # Before org_workspace, whose GET /org/{collection} would otherwise take /org/audit.
    app.include_router(org_ai_policy.router, prefix="/api")
    app.include_router(member_access.router, prefix="/api")
    app.include_router(org_audit.router, prefix="/api")
    # Also before org_workspace: /org/invitations, /org/access-roster and
    # DELETE /org/members/{id} would otherwise match its /org/{collection} routes.
    app.include_router(org_members.router, prefix="/api")
    # /org/members/{id}/watch-lists and /org/lists/{id}/radar, also ahead of
    # org_workspace's /org/{collection} routes.
    app.include_router(watch_list_scope.router, prefix="/api")
    app.include_router(watch_list_radar.router, prefix="/api")
    # Before org_workspace: its GET /org/{collection} would take /org/alert-mutes.
    app.include_router(bill_alert_mutes.router, prefix="/api")
    app.include_router(org_shares.router, prefix="/api")
    app.include_router(org_reports.router, prefix="/api")
    # The org review desk: lanes by bill number, reviews, referrals to sections.
    app.include_router(org_review.router, prefix="/api")
    app.include_router(public_trackers.router, prefix="/api")
    app.include_router(org_workspace.router, prefix="/api")
    # Send a bill for comment. The /reviews/public/* routes need no account:
    # the token in the link is the whole credential.
    app.include_router(reviews.router, prefix="/api")
    app.include_router(review_reminder_prefs.router, prefix="/api")
    app.include_router(security_router, prefix="/api")
    app.include_router(org_mail_api.router, prefix="/api")
    # A report snapshot opens with no account (/reports/public/*): the token is the credential.
    app.include_router(org_mail_reports.router, prefix="/api")
    app.include_router(semantic_search.router, prefix="/api")
    app.include_router(sessions.router, prefix="/api")
    app.include_router(social.router, prefix="/api")
    app.include_router(social.admin_router, prefix="/api")
    app.include_router(study.router, prefix="/api")
    # Product usage events in; the operator's analytics and heatmaps out.
    app.include_router(telemetry.router, prefix="/api")
    app.include_router(telemetry.admin_router, prefix="/api")
    app.include_router(tenant_changes.router, prefix="/api")
    app.include_router(tenant_watch.router, prefix="/api")
    return app


app = create_app()
