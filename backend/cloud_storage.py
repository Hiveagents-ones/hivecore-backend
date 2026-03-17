# -*- coding: utf-8 -*-
"""Unified cloud storage abstraction layer.

Provides a single interface for S3 (AWS) and OSS (Aliyun) operations.
All storage-related code should use this module instead of calling
boto3 or oss2 directly.

The active backend is determined by ``CLOUD_PROVIDER`` in Django settings.
"""
from __future__ import annotations

import logging
from functools import lru_cache
from typing import Optional

from django.conf import settings

logger = logging.getLogger(__name__)


def _get_cloud_provider() -> str:
    """Get active cloud provider.

    Returns:
        `str`:
            One of "aws", "aliyun", or "local".
    """
    return getattr(settings, "CLOUD_PROVIDER", "local")


def is_cloud_storage_enabled() -> bool:
    """Check if cloud storage (S3 or OSS) is enabled.

    Returns:
        `bool`:
            True if a cloud provider is configured.
    """
    return _get_cloud_provider() in ("aws", "aliyun")


# ---------------------------------------------------------------------------
# S3 / OSS client singletons
# ---------------------------------------------------------------------------

@lru_cache(maxsize=1)
def _get_s3_client():
    """Get boto3 S3 client (lazy singleton).

    Returns:
        `boto3.client`:
            S3 client.
    """
    import boto3

    region = getattr(settings, "AWS_S3_REGION_NAME", "ap-northeast-1")
    return boto3.client("s3", region_name=region)


@lru_cache(maxsize=1)
def _get_oss_bucket():
    """Get oss2 Bucket object (lazy singleton).

    Returns:
        `oss2.Bucket`:
            OSS bucket object.
    """
    import oss2

    auth = oss2.Auth(
        getattr(settings, "OSS_ACCESS_KEY_ID", ""),
        getattr(settings, "OSS_ACCESS_KEY_SECRET", ""),
    )
    endpoint = getattr(settings, "OSS_ENDPOINT", "https://oss-cn-shanghai.aliyuncs.com")
    bucket_name = getattr(settings, "OSS_BUCKET_NAME", "hivecore-media-prod")
    return oss2.Bucket(auth, endpoint, bucket_name)


def _get_bucket_name() -> str:
    """Get cloud storage bucket name.

    Returns:
        `str`:
            Bucket name.
    """
    provider = _get_cloud_provider()
    if provider == "aliyun":
        return getattr(settings, "OSS_BUCKET_NAME", "hivecore-media-prod")
    return getattr(settings, "AWS_STORAGE_BUCKET_NAME", "hivecore-media")


def _get_cdn_domain() -> Optional[str]:
    """Get CDN domain from settings.

    Returns:
        `str | None`:
            CDN domain or None.
    """
    return getattr(settings, "CLOUD_CDN_DOMAIN", None)


# ---------------------------------------------------------------------------
# Public API — upload / download / URL generation
# ---------------------------------------------------------------------------

def upload_object(
    key: str,
    body: bytes | str,
    content_type: str = "application/octet-stream",
) -> bool:
    """Upload content to cloud storage.

    Args:
        key (`str`):
            Object key / path.
        body (`bytes | str`):
            Content to upload.
        content_type (`str`, optional):
            MIME type.

    Returns:
        `bool`:
            True on success.
    """
    if isinstance(body, str):
        body = body.encode("utf-8")

    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            client.put_object(
                Bucket=_get_bucket_name(),
                Key=key,
                Body=body,
                ContentType=content_type,
            )
            logger.info("Uploaded %d bytes to s3://%s/%s", len(body), _get_bucket_name(), key)
            return True
        except Exception as e:
            logger.error("S3 upload failed: %s", e)
            return False

    elif provider == "aliyun":
        try:
            import oss2

            bucket = _get_oss_bucket()
            headers = {"Content-Type": content_type}
            bucket.put_object(key, body, headers=headers)
            logger.info("Uploaded %d bytes to oss://%s/%s", len(body), _get_bucket_name(), key)
            return True
        except Exception as e:
            logger.error("OSS upload failed: %s", e)
            return False

    logger.warning("Cloud storage not enabled, skipping upload")
    return False


def download_object(key: str) -> Optional[bytes]:
    """Download content from cloud storage.

    Args:
        key (`str`):
            Object key / path.

    Returns:
        `bytes | None`:
            Content bytes or None.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            response = client.get_object(Bucket=_get_bucket_name(), Key=key)
            content = response["Body"].read()
            logger.info("Downloaded %d bytes from s3://%s/%s", len(content), _get_bucket_name(), key)
            return content
        except Exception as e:
            logger.error("S3 download failed: %s", e)
            return None

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            result = bucket.get_object(key)
            content = result.read()
            logger.info("Downloaded %d bytes from oss://%s/%s", len(content), _get_bucket_name(), key)
            return content
        except Exception as e:
            logger.error("OSS download failed: %s", e)
            return None

    logger.warning("Cloud storage not enabled, cannot download")
    return None


def delete_object(key: str) -> bool:
    """Delete an object from cloud storage.

    Args:
        key (`str`):
            Object key / path.

    Returns:
        `bool`:
            True on success.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            client.delete_object(Bucket=_get_bucket_name(), Key=key)
            logger.info("Deleted s3://%s/%s", _get_bucket_name(), key)
            return True
        except Exception as e:
            logger.error("S3 delete failed: %s", e)
            return False

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            bucket.delete_object(key)
            logger.info("Deleted oss://%s/%s", _get_bucket_name(), key)
            return True
        except Exception as e:
            logger.error("OSS delete failed: %s", e)
            return False

    return False


def delete_objects(keys: list[str]) -> int:
    """Batch delete objects from cloud storage.

    Args:
        keys (`list[str]`):
            List of object keys to delete.

    Returns:
        `int`:
            Number of objects deleted.
    """
    if not keys:
        return 0

    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            delete_list = [{"Key": k} for k in keys]
            client.delete_objects(
                Bucket=_get_bucket_name(),
                Delete={"Objects": delete_list},
            )
            logger.info("Deleted %d objects from S3", len(keys))
            return len(keys)
        except Exception as e:
            logger.error("S3 batch delete failed: %s", e)
            return 0

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            bucket.batch_delete_objects(keys)
            logger.info("Deleted %d objects from OSS", len(keys))
            return len(keys)
        except Exception as e:
            logger.error("OSS batch delete failed: %s", e)
            return 0

    return 0


def check_object_exists(key: str) -> bool:
    """Check if an object exists in cloud storage.

    Args:
        key (`str`):
            Object key / path.

    Returns:
        `bool`:
            True if object exists.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            client.head_object(Bucket=_get_bucket_name(), Key=key)
            return True
        except Exception:
            return False

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            return bucket.object_exists(key)
        except Exception:
            return False

    return False


def list_objects(prefix: str) -> list[dict]:
    """List objects by prefix.

    Args:
        prefix (`str`):
            Key prefix to filter.

    Returns:
        `list[dict]`:
            List of object metadata dicts with keys: key, size, last_modified.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            response = client.list_objects_v2(Bucket=_get_bucket_name(), Prefix=prefix)
            return [
                {
                    "key": obj["Key"],
                    "size": obj["Size"],
                    "last_modified": obj["LastModified"].isoformat(),
                }
                for obj in response.get("Contents", [])
            ]
        except Exception as e:
            logger.error("S3 list failed: %s", e)
            return []

    elif provider == "aliyun":
        try:
            import oss2

            bucket = _get_oss_bucket()
            result = []
            for obj in oss2.ObjectIterator(bucket, prefix=prefix):
                result.append({
                    "key": obj.key,
                    "size": obj.size,
                    "last_modified": obj.last_modified,
                })
            return result
        except Exception as e:
            logger.error("OSS list failed: %s", e)
            return []

    return []


# ---------------------------------------------------------------------------
# CDN / Presigned URL generation
# ---------------------------------------------------------------------------

def get_cdn_url(key: str) -> Optional[str]:
    """Get CDN URL for an object.

    Uses CloudFront (AWS) or Aliyun CDN based on provider.
    Falls back to presigned URL if CDN not configured.

    Args:
        key (`str`):
            Object key / path.

    Returns:
        `str | None`:
            Public URL or None.
    """
    cdn_domain = _get_cdn_domain()
    if cdn_domain:
        return f"https://{cdn_domain}/{key}"
    return generate_presigned_download_url(key)


def generate_presigned_upload_url(
    key: str,
    content_type: str,
    expires: int = 3600,
) -> Optional[str]:
    """Generate presigned URL for uploading.

    Args:
        key (`str`):
            Object key.
        content_type (`str`):
            MIME type.
        expires (`int`, optional):
            Expiration in seconds. Defaults to 3600.

    Returns:
        `str | None`:
            Presigned URL or None.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            return client.generate_presigned_url(
                "put_object",
                Params={
                    "Bucket": _get_bucket_name(),
                    "Key": key,
                    "ContentType": content_type,
                },
                ExpiresIn=expires,
            )
        except Exception as e:
            logger.error("S3 presigned upload URL failed: %s", e)
            return None

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            url = bucket.sign_url("PUT", key, expires, headers={"Content-Type": content_type})
            return url
        except Exception as e:
            logger.error("OSS presigned upload URL failed: %s", e)
            return None

    return None


def generate_presigned_download_url(
    key: str,
    expires: int = 3600,
) -> Optional[str]:
    """Generate presigned URL for downloading.

    Args:
        key (`str`):
            Object key.
        expires (`int`, optional):
            Expiration in seconds. Defaults to 3600.

    Returns:
        `str | None`:
            Presigned URL or None.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            return client.generate_presigned_url(
                "get_object",
                Params={"Bucket": _get_bucket_name(), "Key": key},
                ExpiresIn=expires,
            )
        except Exception as e:
            logger.error("S3 presigned download URL failed: %s", e)
            return None

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            return bucket.sign_url("GET", key, expires)
        except Exception as e:
            logger.error("OSS presigned download URL failed: %s", e)
            return None

    return None


# ---------------------------------------------------------------------------
# Multipart Upload
# ---------------------------------------------------------------------------

def create_multipart_upload(
    key: str,
    content_type: str,
) -> Optional[str]:
    """Create a multipart upload and return the upload ID.

    Args:
        key (`str`):
            Object key.
        content_type (`str`):
            MIME type.

    Returns:
        `str | None`:
            Upload ID or None.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            response = client.create_multipart_upload(
                Bucket=_get_bucket_name(),
                Key=key,
                ContentType=content_type,
            )
            upload_id = response["UploadId"]
            logger.info("Created multipart upload for s3://%s/%s", _get_bucket_name(), key)
            return upload_id
        except Exception as e:
            logger.error("S3 create multipart failed: %s", e)
            return None

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            headers = {"Content-Type": content_type}
            result = bucket.init_multipart_upload(key, headers=headers)
            logger.info("Created multipart upload for oss://%s/%s", _get_bucket_name(), key)
            return result.upload_id
        except Exception as e:
            logger.error("OSS create multipart failed: %s", e)
            return None

    return None


def generate_presigned_part_urls(
    key: str,
    upload_id: str,
    part_count: int,
    expires: int = 3600,
) -> Optional[list[str]]:
    """Generate presigned URLs for each part of a multipart upload.

    Args:
        key (`str`):
            Object key.
        upload_id (`str`):
            Multipart upload ID.
        part_count (`int`):
            Number of parts.
        expires (`int`, optional):
            Expiration in seconds.

    Returns:
        `list[str] | None`:
            List of presigned URLs (index 0 = part 1), or None.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            urls = []
            for part_number in range(1, part_count + 1):
                url = client.generate_presigned_url(
                    "upload_part",
                    Params={
                        "Bucket": _get_bucket_name(),
                        "Key": key,
                        "UploadId": upload_id,
                        "PartNumber": part_number,
                    },
                    ExpiresIn=expires,
                )
                urls.append(url)
            return urls
        except Exception as e:
            logger.error("S3 presigned part URLs failed: %s", e)
            return None

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            urls = []
            for part_number in range(1, part_count + 1):
                params = {
                    "uploadId": upload_id,
                    "partNumber": str(part_number),
                }
                url = bucket.sign_url("PUT", key, expires, params=params)
                urls.append(url)
            return urls
        except Exception as e:
            logger.error("OSS presigned part URLs failed: %s", e)
            return None

    return None


def complete_multipart_upload(
    key: str,
    upload_id: str,
    parts: list[dict],
) -> bool:
    """Complete a multipart upload.

    Args:
        key (`str`):
            Object key.
        upload_id (`str`):
            Multipart upload ID.
        parts (`list[dict]`):
            List of part descriptors. For AWS: {PartNumber, ETag}.
            For OSS: {PartNumber, ETag}.

    Returns:
        `bool`:
            True on success.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            client.complete_multipart_upload(
                Bucket=_get_bucket_name(),
                Key=key,
                UploadId=upload_id,
                MultipartUpload={"Parts": parts},
            )
            logger.info("Completed multipart upload for s3://%s/%s", _get_bucket_name(), key)
            return True
        except Exception as e:
            logger.error("S3 complete multipart failed: %s", e)
            return False

    elif provider == "aliyun":
        try:
            import oss2

            bucket = _get_oss_bucket()
            oss_parts = []
            for p in parts:
                oss_parts.append(
                    oss2.models.PartInfo(
                        p.get("PartNumber", p.get("part_number")),
                        p.get("ETag", p.get("etag", "")),
                    )
                )
            bucket.complete_multipart_upload(key, upload_id, oss_parts)
            logger.info("Completed multipart upload for oss://%s/%s", _get_bucket_name(), key)
            return True
        except Exception as e:
            logger.error("OSS complete multipart failed: %s", e)
            return False

    return False


def abort_multipart_upload(key: str, upload_id: str) -> bool:
    """Abort a multipart upload.

    Args:
        key (`str`):
            Object key.
        upload_id (`str`):
            Multipart upload ID.

    Returns:
        `bool`:
            True on success.
    """
    provider = _get_cloud_provider()

    if provider == "aws":
        try:
            client = _get_s3_client()
            client.abort_multipart_upload(
                Bucket=_get_bucket_name(),
                Key=key,
                UploadId=upload_id,
            )
            return True
        except Exception as e:
            logger.error("S3 abort multipart failed: %s", e)
            return False

    elif provider == "aliyun":
        try:
            bucket = _get_oss_bucket()
            bucket.abort_multipart_upload(key, upload_id)
            return True
        except Exception as e:
            logger.error("OSS abort multipart failed: %s", e)
            return False

    return False
