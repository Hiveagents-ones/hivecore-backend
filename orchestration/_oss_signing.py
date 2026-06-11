"""OSS pre-signed GET URL helper.

Extracted from ``orchestration.tasks`` so multiple env-injection paths
(``CODE_BUNDLE_URL``, ``SKILL_BUNDLES_JSON``) can share one signing
implementation.
"""
from __future__ import annotations

import os


def _get_oss_bucket():
    """Return a configured ``oss2.Bucket`` instance.

    Imported lazily so module import doesn't pay the cost when OSS
    isn't reachable (e.g. unit tests that don't touch the network).
    Uses the internal ECI → OSS endpoint for low-latency intra-VPC
    traffic (``oss-cn-hangzhou-internal.aliyuncs.com``).
    """
    import oss2  # type: ignore

    access_id = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_ID", "")
    access_secret = os.environ.get("ALIBABA_CLOUD_ACCESS_KEY_SECRET", "")
    endpoint = os.environ.get(
        "OSS_INTERNAL_ENDPOINT",
        "https://oss-cn-hangzhou-internal.aliyuncs.com",
    )
    # ``OSS_BUCKET_NAME`` is the historical name used in tasks.py; staging
    # .env uses the shorter ``OSS_BUCKET``.  Accept either, falling back to
    # the production default only when both are unset.
    bucket_name = (
        os.environ.get("OSS_BUCKET_NAME")
        or os.environ.get("OSS_BUCKET")
        or "pro-hive"
    )
    auth = oss2.Auth(access_id, access_secret)
    return oss2.Bucket(auth, endpoint, bucket_name)


def sign_get_url(oss_key: str, *, expires_seconds: int = 3600) -> str:
    """Sign an OSS GET URL for ``oss_key`` valid for ``expires_seconds``.

    Args:
        oss_key (`str`):
            The OSS object key (e.g. ``code-bundles/orchestrator-v42.23.tar.gz``).
            Must be a bare key (not a full URL); callers that receive a full
            ``https://bucket.oss-cn-*.com/key`` URL should strip the host
            portion before calling this function.
        expires_seconds (`int`):
            Validity window in seconds.  Default 3600.

    Returns:
        `str`:
            An ``https://...`` URL with ``Expires`` + ``Signature``
            query parameters appended.

    Raises:
        `ValueError`:
            If ``oss_key`` is empty or whitespace-only.
    """
    if not oss_key or not oss_key.strip():
        raise ValueError("oss_key must be a non-empty string")
    bucket = _get_oss_bucket()
    return bucket.sign_url("GET", oss_key, expires_seconds)
