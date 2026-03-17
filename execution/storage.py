# -*- coding: utf-8 -*-
"""Cloud storage service for execution artifacts.

Provides:
- Upload/download functions for large artifacts
- Threshold-based storage decision (DB for small, cloud for large)
- Presigned URL generation for secure downloads
- CDN integration (CloudFront or Aliyun CDN)
"""
import hashlib
import logging
from typing import Optional, Tuple

from backend.cloud_storage import (
    is_cloud_storage_enabled,
    upload_object,
    download_object,
    delete_object,
    delete_objects,
    list_objects,
    get_cdn_url,
    generate_presigned_download_url,
)

logger = logging.getLogger(__name__)

# Threshold for storing content in cloud vs database
# Set to 0 to always use cloud storage (recommended for production)
S3_THRESHOLD_BYTES = 0

# Max content size for direct download (10MB)
MAX_DIRECT_DOWNLOAD_BYTES = 10 * 1024 * 1024


def get_content_type_for_file(file_path: str) -> str:
    """Get appropriate Content-Type based on file extension.

    Args:
        file_path (`str`):
            File path to determine content type from

    Returns:
        `str`:
            MIME content type
    """
    import os
    ext = os.path.splitext(file_path)[1].lower()

    content_type_map = {
        # HTML
        '.html': 'text/html; charset=utf-8',
        '.htm': 'text/html; charset=utf-8',
        # CSS
        '.css': 'text/css; charset=utf-8',
        # JavaScript
        '.js': 'text/javascript; charset=utf-8',
        '.mjs': 'text/javascript; charset=utf-8',
        # JSON
        '.json': 'application/json; charset=utf-8',
        # Images
        '.png': 'image/png',
        '.jpg': 'image/jpeg',
        '.jpeg': 'image/jpeg',
        '.gif': 'image/gif',
        '.svg': 'image/svg+xml',
        '.ico': 'image/x-icon',
        '.webp': 'image/webp',
        # Fonts
        '.woff': 'font/woff',
        '.woff2': 'font/woff2',
        '.ttf': 'font/ttf',
        '.eot': 'application/vnd.ms-fontobject',
        # Text
        '.txt': 'text/plain; charset=utf-8',
        '.md': 'text/markdown; charset=utf-8',
        '.xml': 'text/xml; charset=utf-8',
        '.yaml': 'text/yaml; charset=utf-8',
        '.yml': 'text/yaml; charset=utf-8',
        # Code (text)
        '.py': 'text/x-python; charset=utf-8',
        '.ts': 'text/typescript; charset=utf-8',
        '.tsx': 'text/typescript; charset=utf-8',
        '.jsx': 'text/javascript; charset=utf-8',
        '.vue': 'text/plain; charset=utf-8',
        '.sql': 'text/plain; charset=utf-8',
        '.sh': 'text/x-shellscript; charset=utf-8',
        # Other
        '.pdf': 'application/pdf',
        '.zip': 'application/zip',
        '.wasm': 'application/wasm',
    }

    return content_type_map.get(ext, 'application/octet-stream')


def compute_content_hash(content: bytes | str) -> str:
    """Compute SHA256 hash of content.

    Args:
        content (`bytes | str`):
            Content to hash

    Returns:
        `str`:
            SHA256 hex digest
    """
    if isinstance(content, str):
        content = content.encode('utf-8')
    return hashlib.sha256(content).hexdigest()


def should_use_s3(size_bytes: int) -> bool:
    """Determine if content should be stored in cloud storage.

    Args:
        size_bytes (`int`):
            Content size in bytes

    Returns:
        `bool`:
            True if content should be stored in cloud storage
    """
    if not is_cloud_storage_enabled():
        return False
    return size_bytes > S3_THRESHOLD_BYTES


def generate_s3_key(
    execution_round_id: str,
    file_path: str,
    content_hash: str,
    tenant_id: str = None,
    project_id: int = None,
) -> str:
    """Generate storage key for an artifact with multi-tenant hierarchy.

    Format: tenants/{tenant_id}/projects/{project_id}/executions/{execution_round_id}/{file_path}

    Args:
        execution_round_id (`str`):
            UUID of the execution round
        file_path (`str`):
            Relative file path
        content_hash (`str`):
            SHA256 hash of content (used for deduplication, not in path)
        tenant_id (`str`, optional):
            Tenant UUID for multi-tenant isolation
        project_id (`int`, optional):
            Project ID for project-level organization

    Returns:
        `str`:
            Storage key path
    """
    clean_path = file_path.lstrip('/')

    if tenant_id and project_id:
        return f"tenants/{tenant_id}/projects/{project_id}/executions/{execution_round_id}/{clean_path}"
    elif tenant_id:
        return f"tenants/{tenant_id}/executions/{execution_round_id}/{clean_path}"
    else:
        return f"artifacts/{execution_round_id}/{content_hash[:8]}/{clean_path}"


def upload_to_s3(
    content: bytes | str,
    s3_key: str,
    content_type: str = 'application/octet-stream',
) -> bool:
    """Upload content to cloud storage.

    Args:
        content (`bytes | str`):
            Content to upload
        s3_key (`str`):
            Storage key path
        content_type (`str`, optional):
            MIME content type. Defaults to 'application/octet-stream'

    Returns:
        `bool`:
            True if upload succeeded
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, skipping upload")
        return False

    return upload_object(s3_key, content, content_type)


def download_from_s3(s3_key: str) -> Optional[bytes]:
    """Download content from cloud storage.

    Args:
        s3_key (`str`):
            Storage key path

    Returns:
        `bytes | None`:
            Content bytes or None if download failed
    """
    if not is_cloud_storage_enabled():
        logger.warning("Cloud storage not enabled, cannot download")
        return None

    return download_object(s3_key)


def get_presigned_url(s3_key: str, expires_in: int = 3600) -> Optional[str]:
    """Generate presigned URL for cloud storage object.

    Args:
        s3_key (`str`):
            Storage key path
        expires_in (`int`, optional):
            URL expiration time in seconds. Defaults to 3600

    Returns:
        `str | None`:
            Presigned URL or None
    """
    if not is_cloud_storage_enabled():
        return None

    return generate_presigned_download_url(s3_key, expires_in)


def get_cloudfront_url(s3_key: str) -> Optional[str]:
    """Get CDN URL for storage object.

    Uses CloudFront (AWS) or Aliyun CDN based on provider.
    Falls back to presigned URL if CDN not configured.

    Args:
        s3_key (`str`):
            Storage key path

    Returns:
        `str | None`:
            CDN URL or presigned URL
    """
    return get_cdn_url(s3_key)


def delete_from_s3(s3_key: str) -> bool:
    """Delete object from cloud storage.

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


def get_artifact_url(artifact) -> Optional[str]:
    """Get download URL for an artifact.

    Returns CDN URL for cloud-stored artifacts,
    or None for DB-stored artifacts.

    Args:
        artifact (`ExecutionArtifact`):
            Artifact instance

    Returns:
        `str | None`:
            Download URL or None
    """
    if artifact.s3_key:
        return get_cloudfront_url(artifact.s3_key)
    return None


def store_artifact_content(
    execution_round_id: str,
    file_path: str,
    content: bytes | str,
    content_type: str = 'application/octet-stream',
    tenant_id: str = None,
    project_id: int = None,
) -> Tuple[str, str, int, str]:
    """Store artifact content in cloud storage with multi-tenant hierarchy.

    Args:
        execution_round_id (`str`):
            UUID of the execution round
        file_path (`str`):
            Relative file path
        content (`bytes | str`):
            File content
        content_type (`str`, optional):
            MIME content type
        tenant_id (`str`, optional):
            Tenant UUID for multi-tenant isolation
        project_id (`int`, optional):
            Project ID for project-level organization

    Returns:
        `tuple[str, str, int, str]`:
            Tuple of (content_for_db, content_hash, size_bytes, s3_key)
    """
    if isinstance(content, str):
        content_bytes = content.encode('utf-8')
        content_str = content
    else:
        content_bytes = content
        try:
            content_str = content.decode('utf-8')
        except UnicodeDecodeError:
            content_str = ''

    size_bytes = len(content_bytes)
    content_hash = compute_content_hash(content_bytes)

    if should_use_s3(size_bytes):
        s3_key = generate_s3_key(
            execution_round_id,
            file_path,
            content_hash,
            tenant_id=tenant_id,
            project_id=project_id,
        )

        if upload_to_s3(content_bytes, s3_key, content_type):
            return '', content_hash, size_bytes, s3_key
        else:
            logger.warning("Cloud upload failed, storing in DB: %s", file_path)
            return content_str, content_hash, size_bytes, ''
    else:
        return content_str, content_hash, size_bytes, ''


def get_artifact_content(artifact) -> Optional[str | bytes]:
    """Get artifact content from DB or cloud storage.

    Args:
        artifact (`ExecutionArtifact`):
            Artifact instance

    Returns:
        `str | bytes | None`:
            Content or None if not available
    """
    if artifact.content:
        return artifact.content

    if artifact.s3_key:
        content = download_from_s3(artifact.s3_key)
        if content:
            try:
                return content.decode('utf-8')
            except UnicodeDecodeError:
                return content

    return None


def migrate_artifact_to_s3(artifact) -> bool:
    """Migrate an artifact from DB to cloud storage.

    Args:
        artifact (`ExecutionArtifact`):
            Artifact with content in DB

    Returns:
        `bool`:
            True if migration succeeded
    """
    if not artifact.content:
        return False

    if artifact.s3_key:
        return True

    content_bytes = artifact.content.encode('utf-8')

    execution_round = artifact.execution_round
    tenant_id = str(execution_round.tenant_id) if execution_round.tenant_id else None
    project_id = execution_round.project_id

    s3_key = generate_s3_key(
        str(artifact.execution_round_id),
        artifact.file_path,
        artifact.content_hash or compute_content_hash(content_bytes),
        tenant_id=tenant_id,
        project_id=project_id,
    )

    content_type = get_content_type_for_file(artifact.file_path)

    if upload_to_s3(content_bytes, s3_key, content_type=content_type):
        artifact.s3_key = s3_key
        artifact.content = ''
        artifact.save(update_fields=['s3_key', 'content', 'updated_at'])
        logger.info("Migrated artifact %s to cloud: %s", artifact.id, s3_key)
        return True

    return False


def list_s3_artifacts(execution_round_id: str) -> list[dict]:
    """List all cloud artifacts for an execution round.

    Args:
        execution_round_id (`str`):
            UUID of the execution round

    Returns:
        `list[dict]`:
            List of object metadata
    """
    if not is_cloud_storage_enabled():
        return []

    prefix = f"artifacts/{execution_round_id}/"
    return list_objects(prefix)


def cleanup_execution_artifacts(execution_round_id: str) -> int:
    """Delete all cloud artifacts for an execution round.

    Args:
        execution_round_id (`str`):
            UUID of the execution round

    Returns:
        `int`:
            Number of objects deleted
    """
    if not is_cloud_storage_enabled():
        return 0

    try:
        prefix = f"artifacts/{execution_round_id}/"
        objects = list_objects(prefix)

        if not objects:
            return 0

        keys = [obj["key"] for obj in objects]
        return delete_objects(keys)

    except Exception as e:
        logger.error("Failed to cleanup cloud artifacts: %s", e)
        return 0
