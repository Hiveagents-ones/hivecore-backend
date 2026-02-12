# -*- coding: utf-8 -*-
"""S3 upload service for user file uploads.

Provides presigned URL generation for direct browser-to-S3 uploads.
"""
import logging
import uuid
from typing import Optional
from functools import lru_cache

from django.conf import settings

logger = logging.getLogger(__name__)

# S3 key prefix for user uploads
UPLOAD_PREFIX = "uploads"

# S3 key prefix for user avatars
AVATAR_PREFIX = "avatars"

# S3 key prefix for ticket attachments
TICKET_PREFIX = "tickets"

# Presigned URL expiration (1 hour)
PRESIGNED_URL_EXPIRES = 3600

# Max file size (100MB)
MAX_FILE_SIZE = 100 * 1024 * 1024


@lru_cache(maxsize=1)
def _get_s3_client():
    """Get boto3 S3 client with lazy initialization.

    Returns:
        `boto3.client`:
            S3 client configured for the default region
    """
    import boto3

    region = getattr(settings, 'AWS_S3_REGION_NAME', 'ap-northeast-1')
    return boto3.client('s3', region_name=region)


def _get_bucket_name() -> str:
    """Get S3 bucket name from settings.

    Returns:
        `str`:
            S3 bucket name
    """
    return getattr(settings, 'AWS_STORAGE_BUCKET_NAME', 'hivecore-media')


def _get_cloudfront_domain() -> Optional[str]:
    """Get CloudFront domain from settings.

    Returns:
        `str | None`:
            CloudFront domain or None if not configured
    """
    return getattr(settings, 'AWS_CLOUDFRONT_DOMAIN', None)


def _is_s3_enabled() -> bool:
    """Check if S3 storage is enabled.

    Returns:
        `bool`:
            True if USE_AWS is enabled
    """
    return getattr(settings, 'USE_AWS', False)


def generate_upload_key(
    conversation_id: int,
    filename: str,
) -> str:
    """Generate unique S3 key for uploaded file.

    Format: uploads/conversations/{conversation_id}/{uuid}_{filename}

    Args:
        conversation_id (`int`):
            ID of the conversation
        filename (`str`):
            Original filename

    Returns:
        `str`:
            S3 key path
    """
    # Generate unique prefix to avoid collisions
    unique_id = uuid.uuid4().hex[:8]

    # Sanitize filename
    safe_filename = filename.replace('/', '_').replace('\\', '_')

    return f"{UPLOAD_PREFIX}/conversations/{conversation_id}/{unique_id}_{safe_filename}"


def generate_avatar_key(
    user_id: int,
    filename: str,
) -> str:
    """Generate unique S3 key for user avatar.

    Format: avatars/{user_id}/{uuid}_{filename}

    Args:
        user_id (`int`):
            ID of the user
        filename (`str`):
            Original filename

    Returns:
        `str`:
            S3 key path
    """
    # Generate unique prefix to avoid collisions
    unique_id = uuid.uuid4().hex[:8]

    # Sanitize filename and extract extension
    safe_filename = filename.replace('/', '_').replace('\\', '_')

    return f"{AVATAR_PREFIX}/{user_id}/{unique_id}_{safe_filename}"


def generate_ticket_key(
    user_id: int,
    ticket_id: str,
    filename: str,
) -> str:
    """Generate S3 key for ticket attachment.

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
            S3 key path
    """
    safe_filename = filename.replace('/', '_').replace('\\', '_')
    return f"{TICKET_PREFIX}/{user_id}/{ticket_id}/{safe_filename}"


def generate_presigned_upload_url(
    s3_key: str,
    content_type: str,
    expires_in: int = PRESIGNED_URL_EXPIRES,
) -> Optional[str]:
    """Generate presigned URL for uploading to S3.

    Args:
        s3_key (`str`):
            S3 key path
        content_type (`str`):
            MIME type of the file
        expires_in (`int`, optional):
            URL expiration time in seconds. Defaults to 3600

    Returns:
        `str | None`:
            Presigned URL for PUT request, or None if failed
    """
    if not _is_s3_enabled():
        logger.warning("S3 storage not enabled, cannot generate upload URL")
        return None

    try:
        client = _get_s3_client()
        bucket = _get_bucket_name()

        url = client.generate_presigned_url(
            'put_object',
            Params={
                'Bucket': bucket,
                'Key': s3_key,
                'ContentType': content_type,
            },
            ExpiresIn=expires_in,
        )

        logger.info(f"Generated presigned upload URL for s3://{bucket}/{s3_key}")
        return url

    except Exception as e:
        logger.error(f"Failed to generate presigned upload URL: {e}")
        return None


def generate_presigned_download_url(
    s3_key: str,
    expires_in: int = PRESIGNED_URL_EXPIRES,
) -> Optional[str]:
    """Generate presigned URL for downloading from S3.

    Args:
        s3_key (`str`):
            S3 key path
        expires_in (`int`, optional):
            URL expiration time in seconds. Defaults to 3600

    Returns:
        `str | None`:
            Presigned URL for GET request, or None if failed
    """
    if not _is_s3_enabled():
        return None

    try:
        client = _get_s3_client()
        bucket = _get_bucket_name()

        url = client.generate_presigned_url(
            'get_object',
            Params={'Bucket': bucket, 'Key': s3_key},
            ExpiresIn=expires_in,
        )

        return url

    except Exception as e:
        logger.error(f"Failed to generate presigned download URL: {e}")
        return None


def get_file_url(s3_key: str) -> Optional[str]:
    """Get public URL for file.

    Uses CloudFront if configured, otherwise presigned URL.

    Args:
        s3_key (`str`):
            S3 key path

    Returns:
        `str | None`:
            Public URL or None
    """
    cloudfront_domain = _get_cloudfront_domain()

    if cloudfront_domain:
        return f"https://{cloudfront_domain}/{s3_key}"

    return generate_presigned_download_url(s3_key)


def check_file_exists(s3_key: str) -> bool:
    """Check if file exists in S3.

    Args:
        s3_key (`str`):
            S3 key path

    Returns:
        `bool`:
            True if file exists
    """
    if not _is_s3_enabled():
        return False

    try:
        client = _get_s3_client()
        bucket = _get_bucket_name()

        client.head_object(Bucket=bucket, Key=s3_key)
        return True

    except Exception:
        return False


def delete_file(s3_key: str) -> bool:
    """Delete file from S3.

    Args:
        s3_key (`str`):
            S3 key path

    Returns:
        `bool`:
            True if deletion succeeded
    """
    if not _is_s3_enabled():
        return False

    try:
        client = _get_s3_client()
        bucket = _get_bucket_name()

        client.delete_object(Bucket=bucket, Key=s3_key)
        logger.info(f"Deleted s3://{bucket}/{s3_key}")
        return True

    except Exception as e:
        logger.error(f"Failed to delete from S3: {e}")
        return False


def upload_bytes_to_s3(
    data: bytes,
    s3_key: str,
    content_type: str = "application/octet-stream",
) -> Optional[str]:
    """Upload bytes directly to S3.

    Args:
        data (`bytes`):
            Bytes to upload
        s3_key (`str`):
            S3 key path
        content_type (`str`, optional):
            MIME type of the file. Defaults to "application/octet-stream"

    Returns:
        `str | None`:
            Public URL of the uploaded file, or None if failed
    """
    if not _is_s3_enabled():
        logger.warning("S3 storage not enabled, cannot upload bytes")
        return None

    try:
        client = _get_s3_client()
        bucket = _get_bucket_name()

        client.put_object(
            Bucket=bucket,
            Key=s3_key,
            Body=data,
            ContentType=content_type,
        )

        logger.info(f"Uploaded {len(data)} bytes to s3://{bucket}/{s3_key}")
        return get_file_url(s3_key)

    except Exception as e:
        logger.error(f"Failed to upload bytes to S3: {e}")
        return None
