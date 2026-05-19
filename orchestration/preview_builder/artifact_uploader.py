"""OSS upload + signed URL helpers for preview artifacts.

Bucket: env var ``PREVIEW_CACHE_BUCKET`` (staging: ``test-hives-preview-cache``,
prod: ``hive-preview-cache``). Key layout:

    {tenant_id}/{skill_name}/{artifact_kind}-{sha1[:12]}.{ext}

Content-addressed (sha1 of file bytes) — re-uploading the same content
becomes a no-op. Returned URL is signed for 24h by default.
"""
import datetime
import hashlib
import logging
import os
from typing import Any

logger = logging.getLogger(__name__)

DEFAULT_SIGN_TTL_SECONDS = 24 * 3600


_EXTENSION_BY_KIND = {
    'review': '.html',
    'benchmark': '.json',
    'bundle': '.tar.gz',
}


def _sha1_of_file(path: str) -> str:
    h = hashlib.sha1()
    with open(path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            h.update(chunk)
    return h.hexdigest()


def _bucket_name() -> str:
    name = os.environ.get('PREVIEW_CACHE_BUCKET', '')
    if not name:
        raise RuntimeError('PREVIEW_CACHE_BUCKET env not set')
    return name


def _oss_key_id() -> str:
    """Return OSS access key ID, accepting either naming convention."""
    val = os.environ.get('OSS_ACCESS_KEY_ID') or os.environ.get(
        'ALIBABA_CLOUD_ACCESS_KEY_ID',
    )
    if not val:
        raise KeyError(
            'OSS_ACCESS_KEY_ID (or ALIBABA_CLOUD_ACCESS_KEY_ID) not set',
        )
    return val


def _oss_key_secret() -> str:
    """Return OSS access key secret, accepting either naming convention."""
    val = os.environ.get('OSS_ACCESS_KEY_SECRET') or os.environ.get(
        'ALIBABA_CLOUD_ACCESS_KEY_SECRET',
    )
    if not val:
        raise KeyError(
            'OSS_ACCESS_KEY_SECRET (or ALIBABA_CLOUD_ACCESS_KEY_SECRET) not set',
        )
    return val


def _oss_put(key: str, local_path: str) -> None:
    """Upload local_path to bucket/key. Raises on failure."""
    import oss2
    auth = oss2.Auth(_oss_key_id(), _oss_key_secret())
    bucket = oss2.Bucket(
        auth,
        os.environ.get('OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com'),
        _bucket_name(),
    )
    bucket.put_object_from_file(key, local_path)


def _oss_exists(key: str) -> bool:
    """Return True if key already exists in bucket."""
    import oss2
    auth = oss2.Auth(_oss_key_id(), _oss_key_secret())
    bucket = oss2.Bucket(
        auth,
        os.environ.get('OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com'),
        _bucket_name(),
    )
    return bucket.object_exists(key)


def _oss_sign(
    key: str, *, expires_seconds: int,
) -> tuple[str, datetime.datetime]:
    """Sign a GET URL for the key. Returns (url, expires_at_utc)."""
    import oss2
    auth = oss2.Auth(_oss_key_id(), _oss_key_secret())
    bucket = oss2.Bucket(
        auth,
        os.environ.get('OSS_ENDPOINT', 'oss-cn-hangzhou.aliyuncs.com'),
        _bucket_name(),
    )
    url = bucket.sign_url('GET', key, expires_seconds)
    expires_at = datetime.datetime.utcnow() + datetime.timedelta(
        seconds=expires_seconds,
    )
    return url, expires_at


def upload_file(
    *,
    local_path: str,
    tenant_id: str,
    skill_name: str,
    artifact_kind: str,
    sign_ttl_seconds: int = DEFAULT_SIGN_TTL_SECONDS,
) -> dict[str, Any]:
    """Upload local_path to OSS preview-cache; return signed URL + key.

    Args:
        local_path (`str`):
            Path on disk.
        tenant_id (`str`):
            Caller tenant.
        skill_name (`str`):
            Skill name slug.
        artifact_kind (`str`):
            One of "review", "benchmark", "bundle".
        sign_ttl_seconds (`int`, optional):
            GET URL TTL (default 24h).

    Returns:
        `dict`:
            { "oss_key": "...", "url": "...", "url_expires_at": datetime }
    """
    sha = _sha1_of_file(local_path)[:12]
    ext = _EXTENSION_BY_KIND.get(artifact_kind, '.bin')
    # Strip empty tenant_id prefix to avoid leading-slash in OSS key
    prefix = f"{tenant_id}/" if tenant_id else ""
    key = f"{prefix}{skill_name}/{artifact_kind}-{sha}{ext}"

    # Content-addressed: same content same key → skip put if exists
    if not _oss_exists(key):
        _oss_put(key, local_path)
        logger.info('uploaded %s (%d bytes)', key, os.path.getsize(local_path))
    else:
        logger.info('skip put (content exists): %s', key)

    url, expires_at = _oss_sign(key, expires_seconds=sign_ttl_seconds)
    return {'oss_key': key, 'url': url, 'url_expires_at': expires_at}


def sign_existing_key(
    oss_key: str, *, expires_seconds: int = DEFAULT_SIGN_TTL_SECONDS,
) -> dict[str, Any]:
    """Re-sign an existing OSS key without re-uploading.

    Used by the catalog serializer when a stored signature has expired.

    Args:
        oss_key (`str`):
            Existing OSS object key.
        expires_seconds (`int`, optional):
            GET URL TTL (default 24h).

    Returns:
        `dict`:
            { "oss_key": "...", "url": "...", "url_expires_at": datetime }
    """
    url, expires_at = _oss_sign(oss_key, expires_seconds=expires_seconds)
    return {'oss_key': oss_key, 'url': url, 'url_expires_at': expires_at}
