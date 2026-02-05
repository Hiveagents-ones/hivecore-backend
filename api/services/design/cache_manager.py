# -*- coding: utf-8 -*-
"""Design file cache manager for multi-tenant isolation.

This module provides a file cache manager for .pen design files,
supporting multi-tenant directory isolation and atomic write operations.

Directory structure:
    {cache_root}/{tenant_id}/{project_id}/{session_id}.pen

Concurrency safety:
    - Uses session_id as unique identifier
    - Atomic writes via temporary file + rename
"""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    pass

logger = logging.getLogger(__name__)

# Default cache root directory
DEFAULT_CACHE_ROOT = "/var/cache/hivecore/designs"


class DesignCacheManager:
    """Design file cache manager.

    Handles multi-tenant isolation and concurrent-safe file caching.

    Attributes:
        cache_root: Root directory for design file cache.

    Example:
        >>> cache_manager = DesignCacheManager()
        >>> path = cache_manager.save_pen_file(
        ...     tenant_id="tenant-123",
        ...     project_id="project-456",
        ...     session_id="session-789",
        ...     content=b"pen file content",
        ... )
        >>> print(path)
        /var/cache/hivecore/designs/tenant-123/project-456/session-789.pen
    """

    def __init__(self, cache_root: str | None = None):
        """Initialize the cache manager.

        Args:
            cache_root: Root directory for cache. If not specified,
                uses DESIGN_CACHE_ROOT from settings or default.
        """
        if cache_root:
            self.cache_root = Path(cache_root)
        else:
            from django.conf import settings
            self.cache_root = Path(
                getattr(settings, 'DESIGN_CACHE_ROOT', DEFAULT_CACHE_ROOT)
            )

    def get_cache_path(
        self,
        tenant_id: str,
        project_id: str,
        session_id: str,
    ) -> Path:
        """Get the cache path for a design file.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.
            session_id: Design session UUID.

        Returns:
            Path: Full path to the .pen file.
        """
        return self.cache_root / tenant_id / project_id / f"{session_id}.pen"

    def ensure_cache_dir(self, tenant_id: str, project_id: str) -> Path:
        """Ensure the cache directory exists.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.

        Returns:
            Path: The cache directory path.
        """
        cache_dir = self.cache_root / tenant_id / project_id
        cache_dir.mkdir(parents=True, exist_ok=True)
        return cache_dir

    def save_pen_file(
        self,
        tenant_id: str,
        project_id: str,
        session_id: str,
        content: bytes,
    ) -> Path:
        """Save a .pen file to cache using atomic write.

        Uses atomic write operation: write to temp file first, then rename.
        This prevents partial writes and ensures file integrity.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.
            session_id: Design session UUID.
            content: File content as bytes.

        Returns:
            Path: The saved file path.

        Raises:
            OSError: If file write fails.
        """
        self.ensure_cache_dir(tenant_id, project_id)
        cache_path = self.get_cache_path(tenant_id, project_id, session_id)

        # Atomic write: write to temp file, then rename
        tmp_path = cache_path.with_suffix('.pen.tmp')
        try:
            tmp_path.write_bytes(content)
            tmp_path.rename(cache_path)
            logger.info(f"Saved pen file to cache: {cache_path}")
        except Exception as e:
            logger.error(f"Failed to save pen file: {e}")
            if tmp_path.exists():
                tmp_path.unlink()
            raise

        return cache_path

    def get_pen_file(
        self,
        tenant_id: str,
        project_id: str,
        session_id: str,
    ) -> bytes | None:
        """Read a .pen file from cache.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.
            session_id: Design session UUID.

        Returns:
            bytes | None: File content, or None if not found.
        """
        cache_path = self.get_cache_path(tenant_id, project_id, session_id)
        if cache_path.exists():
            return cache_path.read_bytes()
        return None

    def pen_file_exists(
        self,
        tenant_id: str,
        project_id: str,
        session_id: str,
    ) -> bool:
        """Check if a .pen file exists in cache.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.
            session_id: Design session UUID.

        Returns:
            bool: True if file exists.
        """
        cache_path = self.get_cache_path(tenant_id, project_id, session_id)
        return cache_path.exists()

    def delete_pen_file(
        self,
        tenant_id: str,
        project_id: str,
        session_id: str,
    ) -> bool:
        """Delete a cached .pen file.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.
            session_id: Design session UUID.

        Returns:
            bool: True if file was deleted, False if not found.
        """
        cache_path = self.get_cache_path(tenant_id, project_id, session_id)
        if cache_path.exists():
            cache_path.unlink()
            logger.info(f"Deleted pen file from cache: {cache_path}")
            return True
        return False

    def cleanup_project(self, tenant_id: str, project_id: str) -> int:
        """Clean up all cached files for a project.

        Args:
            tenant_id: Tenant UUID.
            project_id: Project ID.

        Returns:
            int: Number of files deleted.
        """
        cache_dir = self.cache_root / tenant_id / project_id
        if not cache_dir.exists():
            return 0

        count = 0
        for pen_file in cache_dir.glob("*.pen"):
            pen_file.unlink()
            count += 1

        # Remove directory if empty
        if not any(cache_dir.iterdir()):
            cache_dir.rmdir()
            logger.info(f"Removed empty cache directory: {cache_dir}")

        return count

    def cleanup_tenant(self, tenant_id: str) -> int:
        """Clean up all cached files for a tenant.

        Args:
            tenant_id: Tenant UUID.

        Returns:
            int: Number of files deleted.
        """
        tenant_dir = self.cache_root / tenant_id
        if not tenant_dir.exists():
            return 0

        count = 0
        for project_dir in tenant_dir.iterdir():
            if project_dir.is_dir():
                for pen_file in project_dir.glob("*.pen"):
                    pen_file.unlink()
                    count += 1
                # Remove empty project directory
                if not any(project_dir.iterdir()):
                    project_dir.rmdir()

        # Remove empty tenant directory
        if not any(tenant_dir.iterdir()):
            tenant_dir.rmdir()
            logger.info(f"Removed empty tenant cache directory: {tenant_dir}")

        return count

    def get_cache_stats(self) -> dict:
        """Get cache statistics.

        Returns:
            dict: Statistics including file count and total size.
        """
        if not self.cache_root.exists():
            return {"file_count": 0, "total_size_bytes": 0, "tenants": 0}

        file_count = 0
        total_size = 0
        tenants = set()

        for pen_file in self.cache_root.rglob("*.pen"):
            file_count += 1
            total_size += pen_file.stat().st_size
            # Extract tenant from path
            relative = pen_file.relative_to(self.cache_root)
            if len(relative.parts) >= 1:
                tenants.add(relative.parts[0])

        return {
            "file_count": file_count,
            "total_size_bytes": total_size,
            "tenants": len(tenants),
        }
