"""S3-compatible object storage (Railway bucket "stateleg-documents").

A thin wrapper over boto3 used by the version-text ingester to archive raw
bill-version PDFs. boto3 is synchronous, so calls run in a worker thread to
avoid blocking the async event loop.

Disabled (every call a no-op returning None) when S3 is unconfigured — text
extraction still works without it; the raw PDF archive is a provenance/
re-extraction convenience, not on the read path.
"""

from __future__ import annotations

import asyncio
import logging
from functools import lru_cache
from typing import Any

from .config import get_settings

logger = logging.getLogger(__name__)


@lru_cache
def _client() -> Any | None:
    s = get_settings()
    if not (
        s.s3_endpoint_url
        and s.s3_bucket
        and s.s3_access_key_id
        and s.s3_secret_access_key
    ):
        return None
    import boto3
    from botocore.config import Config

    return boto3.client(
        "s3",
        endpoint_url=s.s3_endpoint_url,
        aws_access_key_id=s.s3_access_key_id,
        aws_secret_access_key=s.s3_secret_access_key,
        region_name=s.s3_region or "auto",
        # Railway buckets use virtual-host addressing + SigV4.
        config=Config(
            signature_version="s3v4",
            s3={"addressing_style": "virtual"},
        ),
    )


def is_enabled() -> bool:
    """True when object storage is configured."""
    return _client() is not None


async def put_bytes(
    key: str, data: bytes, *, content_type: str = "application/pdf"
) -> str | None:
    """Upload bytes under `key`. Returns the key on success, None if storage is
    disabled or the upload fails (best-effort — never raises into the caller).
    """
    client = _client()
    if client is None:
        return None
    bucket = get_settings().s3_bucket

    def _put() -> str:
        client.put_object(
            Bucket=bucket, Key=key, Body=data, ContentType=content_type
        )
        return key

    try:
        return await asyncio.to_thread(_put)
    except Exception:
        logger.exception("s3 put_object failed for key=%s", key)
        return None


async def get_bytes(key: str) -> bytes | None:
    """Fetch bytes for `key`, or None if disabled / missing / on error."""
    client = _client()
    if client is None:
        return None
    bucket = get_settings().s3_bucket

    def _get() -> bytes:
        resp = client.get_object(Bucket=bucket, Key=key)
        return resp["Body"].read()

    try:
        return await asyncio.to_thread(_get)
    except Exception:
        logger.exception("s3 get_object failed for key=%s", key)
        return None
