"""The hash lock: the text that goes out must be the text Tal reviewed.

A request's hash covers its recipient, subject and body, exactly as rendered:

    sha256("To: <address>\\nSubject: <subject>\\n\\n<body>")

A batch's hash covers its members, in request-id order:

    sha256("<request id> <request text sha256>\\n" for each member)

Tal approves a batch by its hash, as shown on the batch sheet. Editing any
member's text, or adding or dropping a member, changes the batch hash, which
voids the approval: the batch goes back to ``open`` and must be approved again.
Before a draft is made in the sending mailbox, ``assert_sendable`` recomputes
both hashes and refuses on any difference. This module never sends anything,
and no code in this package does (critic finding 7).
"""

from __future__ import annotations

import hashlib
import uuid
from collections.abc import Iterable
from dataclasses import dataclass


class HashLockError(RuntimeError):
    """The text or batch no longer matches what was approved."""


def message_text(to_address: str | None, subject: str | None, body: str | None) -> str:
    return f"To: {to_address or ''}\nSubject: {subject or ''}\n\n{body or ''}"


def text_sha256(to_address: str | None, subject: str | None, body: str | None) -> str:
    return hashlib.sha256(message_text(to_address, subject, body).encode("utf-8")).hexdigest()


def batch_sha256(members: Iterable[tuple[uuid.UUID | str, str]]) -> str:
    """Hash over (request id, text sha256) pairs. Order of input does not matter."""
    lines = sorted(f"{rid} {sha}" for rid, sha in members)
    return hashlib.sha256("".join(line + "\n" for line in lines).encode("utf-8")).hexdigest()


def short(sha: str | None) -> str:
    """The first 12 hex characters, which the sheet shows in large type."""
    return (sha or "")[:12]


@dataclass(frozen=True)
class LockedMessage:
    request_id: str
    to_address: str | None
    subject: str | None
    body: str | None
    stored_sha256: str | None

    @property
    def current_sha256(self) -> str:
        return text_sha256(self.to_address, self.subject, self.body)


def check_message(msg: LockedMessage) -> None:
    if not msg.stored_sha256:
        raise HashLockError(f"request {msg.request_id} has no reviewed hash")
    if msg.current_sha256 != msg.stored_sha256:
        raise HashLockError(f"request {msg.request_id} text changed after review")


def check_batch(
    approved_sha256: str | None, members: Iterable[LockedMessage], request_id: str
) -> None:
    """Raise unless the batch is approved, still hashes to the approved value,
    and holds ``request_id``."""
    members = list(members)
    if not approved_sha256:
        raise HashLockError("batch is not approved")
    if request_id not in {m.request_id for m in members}:
        raise HashLockError(f"request {request_id} is not in the approved batch")
    for m in members:
        check_message(m)
    current = batch_sha256((m.request_id, m.current_sha256) for m in members)
    if current != approved_sha256:
        raise HashLockError("batch changed after approval")
