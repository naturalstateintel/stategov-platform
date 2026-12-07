"""Who the records desk asks as, from environment variables (prefix DOCKET_RECORDS_).

These are names and signature lines, not secrets. Defaults follow the master
plan's decision 1 (requester: "Records Reviewer, Russellville, Arkansas, with
StateGov", recorded as yes in "Tal's answers" on 2026-10-26). The signature
phone and the reply-to address are decisions 2 and 4 and stay empty until Tal
picks them, so every rendered request reports them missing and its batch cannot
be approved. ``DOCKET_RECORDS_ENABLED_TEMPLATES`` lists the templates the desk
may draft (default T1 to T6; T7 is off at launch, decision 9).
"""

from __future__ import annotations

from functools import lru_cache

from pydantic_settings import BaseSettings, SettingsConfigDict

DEFAULT_REQUESTER = "Records Requester, StateGov Self-Hosted"
DEFAULT_ENABLED_TEMPLATES = "T1,T2,T3,T4,T5,T6"


class RecordsSettings(BaseSettings):
    model_config = SettingsConfigDict(env_prefix="DOCKET_RECORDS_", extra="ignore")

    # The FOIA requester, an Arkansas citizen named in full (L06 section 2).
    requester: str = DEFAULT_REQUESTER
    # Not final until Tal confirms the wording on a reviewed batch sheet.
    requester_confirmed: bool = False
    # Name on the sign-off.
    signer_name: str = "Records Reviewer"
    # Signature phone (optional: empty leaves the line out, but T4 needs it)
    # and reply-to address (decisions 2 and 4; empty = missing).
    signer_phone: str = ""
    reply_to: str = ""
    # The mailbox the drafts are made in (decision 2). Empty = missing.
    sending_mailbox: str = ""
    # Templates the desk may draft, comma separated. T7 (recordings) is off at
    # launch (decision 9); turning it on is Tal's call, by adding it here.
    enabled_templates: str = DEFAULT_ENABLED_TEMPLATES

    @property
    def enabled(self) -> frozenset[str]:
        return frozenset(t.strip().upper() for t in self.enabled_templates.split(",") if t.strip())


@lru_cache
def get_records_settings() -> RecordsSettings:
    return RecordsSettings()
