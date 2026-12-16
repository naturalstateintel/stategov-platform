"""A welcome link identifies a sent message. Only Clerk can authenticate the reader.

Sign the random outbox ID, never an address. A stable signature also keeps
the mail body identical when the worker retries with its idempotency key.
"""

import hashlib
import hmac
import re
from uuid import UUID


def sign(send_id: UUID, secret: str) -> str:
    if not secret:
        raise ValueError("No welcome signing key configured")
    payload = b"stategov:welcome:v1:" + send_id.bytes
    signature = hmac.new(secret.encode(), payload, hashlib.sha256).hexdigest()
    return f"{send_id.hex}.{signature}"


def verify(value: str, secret: str) -> UUID | None:
    if not secret or not re.fullmatch(r"[0-9a-f]{32}\.[0-9a-f]{64}", value):
        return None
    send_id = UUID(hex=value[:32])
    return send_id if hmac.compare_digest(value, sign(send_id, secret)) else None
