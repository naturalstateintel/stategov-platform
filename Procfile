web: alembic upgrade head && uvicorn legtrack_platform.main:app --host 0.0.0.0 --port ${PORT:-8000}
ingester: python -m legtrack_platform.workers.arkleg_ingester
vote_ingester: python -m legtrack_platform.workers.arkleg_vote_ingester
legiscan_ingester: python -m legtrack_platform.workers.legiscan_versions_ingester
text_ingester: python -m legtrack_platform.workers.version_text_ingester
# Version text + bill summaries on their own (workers/version_followups.py).
# Safe beside platform-api-legiscan-ingester, which runs them too: each pass
# takes a shared lease (workers/followup_lock.py).
version_followups: python -m legtrack_platform.workers.version_followups
# ArkLeg bill versions from the FTPS archive, shadow mode (writes
# bill_versions_shadow only). Off unless ARKLEG_VERSIONS_ENABLED=1.
arkleg_versions: python -m legtrack_platform.workers.arkleg_versions_ingester
# Mississippi beachhead. Runs as Railway service platform-api-ms-ingester
# (gated by MS_INGEST_ENABLED). See docs/mississippi-phase2.md.
ms_legiscan_ingester: python -m legtrack_platform.workers.ms_legiscan_ingester
# SCAFFOLD — AR roll-call vote backfill via LegiScan (feedback#23). No-op until
# AR_LEGISCAN_VOTES_ENABLED=1; wire to a Railway service at go-live.
ar_legiscan_vote_ingester: python -m legtrack_platform.workers.arkleg_legiscan_vote_ingester
# The Docket (local bodies for zip 72801). Railway service docket-ingester;
# needs OPENROUTER_API_KEY and the tesseract-ocr + poppler-utils apt packages.
docket_ingester: python -m legtrack_platform.docket.ingest --loop
# Docket push alerts (Expo, no key) and the 180/90-day retention step.
docket_alerts: python -m legtrack_platform.docket.alerts --loop
# Legislator social (X): find and check handles. Railway cron service
# platform-api-social, daily; SOCIAL_ENABLED=1 + OPENROUTER_SOCIAL_API_KEY,
# $2 a week (SOCIAL_WEEKLY_BUDGET_USD). specs/legacy-feature-port.md section 3.
social_verify: python -m legtrack_platform.workers.social_verify
# Organization mail: amendment alerts, the daily digest, weekly reports
# (src/legtrack_platform/org_mail). Railway service platform-api-org-mail.
# ORG_MAIL_MODE=dry_run until Tal turns it live; ORG_MAIL_KILL=1 stops everything.
org_mail: python -m legtrack_platform.workers.org_mail --loop
onboarding: python -m legtrack_platform.workers.onboarding --loop
calendar_push: python -m legtrack_platform.workers.calendar_push --loop
