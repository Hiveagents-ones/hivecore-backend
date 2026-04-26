# -*- coding: utf-8 -*-
"""Cloud upload service for user file uploads.

Provides presigned URL generation for direct browser-to-cloud uploads.
Supports S3 (AWS) and OSS (Aliyun) via the cloud_storage abstraction layer.
"""
import logging
import uuid
from typing import Optional

from backend.cloud_storage import (
    is_cloud_storage_enabled,
    upload_object,
    download_object,
    delete_object,
    check_object_exists,
    get_cdn_url,
    generate_presigned_upload_url as _generate_presigned_upload,
    generate_presigned_download_url as _generate_presigned_download,
    create_multipart_upload as _create_multipart,
    generate_presigned_part_urls as _generate_part_urls,
    complete_multipart_upload as _complete_multipart,
    abort_multipart_upload as _abort_multipart,
)

logger = logging.getLogger(__name__)

# Key prefixes
UPLOAD_PREFIX = "uploads"
AVATAR_PREFIX = "avatars"
TICKET_PREFIX = "tickets"

# Presigned URL expiration (1 hour)
PRESIGNED_URL_EXPIRES = 3600

# Default max file size (2GB) — overridden per-tenant by get_max_file_size()
MAX_FILE_SIZE = 2 * 1024 * 1024 * 1024


def get_max_file_size(tenant=None) -> int:
    """Get maximum file upload size for a tenant.

    Args:
        tenant: Tenant instance, or None for default.

    Returns:
        `int`:
            Maximum file size in bytes.
    """
    if tenant:
        from tenants.tier_config import get_effective_limits

        return get_effective_limits(tenant).max_file_size_bytes
    return 10 * 1024 * 1024  # 10MB default for unauthenticated

# Multipart upload threshold (100MB, use multipart above this)
MULTIPART_THRESHOLD = 100 * 1024 * 1024

# Multipart part size (10MB per part)
MULTIPART_PART_SIZE = 10 * 1024 * 1024


def generate_upload_key(
    filename: str,
    *,
    conversation_id: int | None = None,
    user_id: int | None = None,
) -> str:
    """Generate unique storage key for uploaded file.

    When *conversation_id* is given the key lives under the conversation
    path (legacy behaviour).  Otherwise it is placed under the user path.

    Args:
        filename (`str`):
            Original filename.
        conversation_id (`int | None`, optional):
            ID of the conversation.
        user_id (`int | None`, optional):
            ID of the uploading user.

    Returns:
        `str`:
            Storage key path.
    """
    unique_id = uuid.uuid4().hex[:8]
    safe_filename = filename.replace('/', '_').replace('\\', '_')
    if conversation_id:
        return f"{UPLOAD_PREFIX}/conversations/{conversation_id}/{unique_id}_{safe_filename}"
    if user_id:
        return f"{UPLOAD_PREFIX}/users/{user_id}/{unique_id}_{safe_filename}"
    return f"{UPLOAD_PREFIX}/anonymous/{unique_id}_{safe_filename}"


def generate_avatar_key(
    user_id: int,
    filename: str,
) -> str:
    """Generate unique storage key for user avatar.

    Format: avatars/{user_id}/{uuid}_{filename}

    Args:
        user_id (`int`):
            ID of the user
        filename (`str`):
            Original filename

    Returns:
        `str`:
            Storage key path
    """
    unique_id = uuid.uuid4().hex[:8]
    safe_filename = filename.replace('/', '_').replace('\\', '_')
    return f"{AVATAR_PREFIX}/{user_id}/{unique_id}_{safe_filename}"


def generate_ticket_key(
    user_id: int,
    ticket_id: str,
    filename: str,
) -> str:
    """Generate storage key for ticket attachment.

    Format: tickets/{user_id}/{ticket_id}/{filename}

    Args:
        user_id (`int`):
            ID of the user
        ticket_id (`str`):
            UUID of the ticket
        filename (`str`):
            Original filename

    Returns:
        `str`:
            Storage key path
    """
    safe_filename = filename.replace('/', '_').replace('\\', '_')
    return f"{TICKET_PREFIX}/{user_id}/{ticket_id}/{safe_filename}"


def generate_presigned_upload_url(
    s3_key: str,
    content_type: str,
    expires_in: int = PRESIGNED_URL_EXPIRES,
) -> Optional[str]:
    """Generate presigned URL for uploading.

    Args:
        s3_key (`str`):
            Storage key path
        content_type (`str`):
            MIME type of the file
        expires_in (`int`, optional):
            URL expiration time in seconds. Defaults to 3600

    Returns:
        `str | None`:
            Presigned URL for PUT request, or None if failed
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, cannot generate upload URL")
        return None

    url = _generate_presigned_upload(s3_key, content_type, expires_in)
    if url:
        logger.info("Generated presigned upload URL for %s", s3_key)
    return url


def generate_presigned_download_url(
    s3_key: str,
    expires_in: int = PRESIGNED_URL_EXPIRES,
) -> Optional[str]:
    """Generate presigned URL for downloading.

    Args:
        s3_key (`str`):
            Storage key path
        expires_in (`int`, optional):
            URL expiration time in seconds. Defaults to 3600

    Returns:
        `str | None`:
            Presigned URL for GET request, or None if failed
    """
    if not is_cloud_storage_enabled():
        return None

    return _generate_presigned_download(s3_key, expires_in)


def get_file_url(s3_key: str) -> Optional[str]:
    """Get public URL for file.

    Uses CDN if configured, otherwise presigned URL.

    Args:
        s3_key (`str`):
            Storage key path

    Returns:
        `str | None`:
            Public URL or None
    """
    return get_cdn_url(s3_key)


def check_file_exists(s3_key: str) -> bool:
    """Check if file exists in cloud storage.

    Args:
        s3_key (`str`):
            Storage key path

    Returns:
        `bool`:
            True if file exists
    """
    if not is_cloud_storage_enabled():
        return False

    return check_object_exists(s3_key)


def delete_file(s3_key: str) -> bool:
    """Delete file from cloud storage.

    Args:
        s3_key (`str`):
            Storage key path

    Returns:
        `bool`:
            True if deletion succeeded
    """
    if not is_cloud_storage_enabled():
        return False

    return delete_object(s3_key)


def upload_bytes_to_s3(
    data: bytes,
    s3_key: str,
    content_type: str = "application/octet-stream",
) -> Optional[str]:
    """Upload bytes directly to cloud storage.

    Args:
        data (`bytes`):
            Bytes to upload
        s3_key (`str`):
            Storage key path
        content_type (`str`, optional):
            MIME type of the file. Defaults to "application/octet-stream"

    Returns:
        `str | None`:
            Public URL of the uploaded file, or None if failed
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, cannot upload bytes")
        return None

    if upload_object(s3_key, data, content_type):
        return get_file_url(s3_key)
    return None


def create_multipart_upload(s3_key: str, content_type: str) -> Optional[str]:
    """Create a multipart upload and return the upload ID.

    Args:
        s3_key (`str`):
            Storage key path
        content_type (`str`):
            MIME type of the file

    Returns:
        `str | None`:
            Upload ID string, or None on failure
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, cannot create multipart upload")
        return None

    return _create_multipart(s3_key, content_type)


def generate_presigned_part_urls(
    s3_key: str,
    upload_id: str,
    part_count: int,
    expires_in: int = PRESIGNED_URL_EXPIRES,
) -> Optional[list[str]]:
    """Generate presigned URLs for each part of a multipart upload.

    Args:
        s3_key (`str`):
            Storage key path
        upload_id (`str`):
            Multipart upload ID
        part_count (`int`):
            Number of parts
        expires_in (`int`, optional):
            URL expiration time in seconds. Defaults to 3600

    Returns:
        `list[str] | None`:
            List of presigned URLs (index 0 = part 1), or None on failure
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, cannot generate part URLs")
        return None

    return _generate_part_urls(s3_key, upload_id, part_count, expires_in)


def complete_multipart_upload(
    s3_key: str,
    upload_id: str,
    parts: list[dict],
) -> bool:
    """Complete a multipart upload.

    Args:
        s3_key (`str`):
            Storage key path
        upload_id (`str`):
            Multipart upload ID
        parts (`list[dict]`):
            List of part descriptors with PartNumber and ETag

    Returns:
        `bool`:
            True on success
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, cannot complete multipart upload")
        return False

    return _complete_multipart(s3_key, upload_id, parts)


def abort_multipart_upload(s3_key: str, upload_id: str) -> bool:
    """Abort a multipart upload and clean up uploaded parts.

    Args:
        s3_key (`str`):
            Storage key path
        upload_id (`str`):
            Multipart upload ID

    Returns:
        `bool`:
            True on success
    """
    if not is_cloud_storage_enabled():
        return False

    return _abort_multipart(s3_key, upload_id)
