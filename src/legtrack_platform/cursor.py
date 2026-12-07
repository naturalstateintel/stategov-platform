"""Opaque cursor encode/decode for /me/diff-events pagination.

Encodes {"seq": <bigint>} as urlsafe base64 JSON. Agents treat the string
as opaque; only the server parses it.
"""
from __future__ import annotations

import base64
import json


def encode_diff_cursor(seq: int) -> str:
    raw = json.dumps({"seq": seq}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_diff_cursor(cursor: str | None) -> int | None:
    if not cursor:
        return None
    try:
        padded = cursor + "=" * (-len(cursor) % 4)
        raw = base64.urlsafe_b64decode(padded.encode())
        obj = json.loads(raw)
    except Exception as e:
        raise ValueError(f"invalid cursor: {e}") from e
    if not isinstance(obj, dict) or "seq" not in obj or not isinstance(obj["seq"], int):
        raise ValueError("cursor missing 'seq' int field")
    return obj["seq"]
