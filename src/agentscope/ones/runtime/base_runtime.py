# -*- coding: utf-8 -*-
"""Base runtime workspace abstraction for isolated agent execution.

This module defines the core interfaces and protocols for runtime workspaces
used in HiveCore. Runtime workspaces provide isolated execution environments
for agents, supporting various backends (Docker, ECS, local).

Key concepts:
- RuntimeWorkspace: Container/isolated directory for agent code execution
- PR Mode: Dual-directory (delivery/working) isolation to prevent regression
- Git Worktree: Per-agent branch isolation for collaborative work
"""
from __future__ import annotations

import asyncio
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from enum import Enum
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    pass


class RuntimeMode(Enum):
    """Runtime execution mode.

    Attributes:
        LOCAL: Execute on local machine without containerization.
        DOCKER: Execute in Docker container (default for most use cases).
        ECS_FARGATE: Execute in AWS ECS Fargate for cloud scaling.
    """

    LOCAL = "local"
    DOCKER = "docker"
    ECS_FARGATE = "ecs_fargate"


@dataclass
class RuntimeConfig:
    """Base configuration for runtime workspaces.

    Attributes:
        base_workspace_dir (`str`):
            Base directory path for workspace (inside container or on host).
        timeout (`int`):
            Default command timeout in seconds.
        enable_pr_mode (`bool`):
            Whether to enable dual-directory PR mode (delivery/working).
        enable_git (`bool`):
            Whether to initialize git repository for worktree support.
        runtime_mode (`RuntimeMode`):
            The runtime execution mode to use.
    """

    base_workspace_dir: str = "/workspace"
    timeout: int = 600
    enable_pr_mode: bool = True
    enable_git: bool = True
    runtime_mode: RuntimeMode = RuntimeMode.DOCKER


@dataclass
class WorkspaceStats:
    """Statistics about workspace usage.

    Attributes:
        files_created (`int`):
            Number of files created in the workspace.
        files_modified (`int`):
            Number of files modified.
        commands_executed (`int`):
            Number of commands executed.
        total_execution_time (`float`):
            Total time spent executing commands in seconds.
    """

    files_created: int = 0
    files_modified: int = 0
    commands_executed: int = 0
    total_execution_time: float = 0.0


class BaseRuntimeWorkspace(ABC):
    """Abstract base class for runtime workspaces.

    A runtime workspace provides an isolated execution environment for agents.
    The workspace supports:
    - Command execution in the isolated environment
    - File read/write operations
    - Git operations for collaboration (optional)
    - PR mode for delivery/working isolation

    Implementations:
    - DockerRuntimeWorkspace: Uses Docker containers
    - ECSRuntimeWorkspace: Uses AWS ECS Fargate
    - LocalRuntimeWorkspace: Uses local directories
    """

    def __init__(self, config: RuntimeConfig) -> None:
        """Initialize the runtime workspace.

        Args:
            config: Runtime configuration.
        """
        self._config = config
        self._started = False
        self._stats = WorkspaceStats()

        # Directory paths (set by subclasses)
        self.container_id: str | None = None
        self.sandbox_id: str | None = None
        self.delivery_dir: str = f"{config.base_workspace_dir}/delivery"
        self.working_dir: str = f"{config.base_workspace_dir}/working"
        self.assets_dir: str = f"{config.base_workspace_dir}/assets"

        # For backward compatibility
        self.workspace_dir: str = (
            self.working_dir if config.enable_pr_mode else config.base_workspace_dir
        )

    @property
    def config(self) -> RuntimeConfig:
        """Get the runtime configuration."""
        return self._config

    @property
    def is_initialized(self) -> bool:
        """Check if the workspace is initialized."""
        return self._started and self.container_id is not None

    @property
    def stats(self) -> WorkspaceStats:
        """Get workspace statistics."""
        return self._stats

    @abstractmethod
    async def start(self) -> bool:
        """Start the runtime workspace.

        Initializes the execution environment (container, compute, etc.).

        Returns:
            `bool`: True if started successfully.
        """

    @abstractmethod
    async def stop(self) -> None:
        """Stop the runtime workspace and cleanup resources."""

    @abstractmethod
    async def exec(
        self,
        command: str,
        timeout: int | None = None,
        working_dir: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command in the workspace.

        Args:
            command (`str`):
                Shell command to execute.
            timeout (`int | None`):
                Command timeout in seconds (uses config default if None).
            working_dir (`str | None`):
                Working directory for command execution.

        Returns:
            `dict[str, Any]`:
                Result with 'success', 'output', 'error', 'returncode' keys.
        """

    @abstractmethod
    async def write_file(self, path: str, content: str) -> bool:
        """Write a file to the workspace.

        Args:
            path (`str`):
                Relative path within workspace.
            content (`str`):
                File content.

        Returns:
            `bool`: True if successful.
        """

    @abstractmethod
    async def read_file(self, path: str) -> str:
        """Read a file from the workspace.

        Args:
            path (`str`):
                Relative path within workspace.

        Returns:
            `str`: File content or empty string if not found.
        """

    @abstractmethod
    async def list_files(self, pattern: str = "**/*") -> list[str]:
        """List files in the workspace.

        Args:
            pattern (`str`):
                Glob pattern for filtering files.

        Returns:
            `list[str]`: List of relative file paths.
        """

    # -------------------------------------------------------------------------
    # PR Mode methods (delivery/working isolation)
    # -------------------------------------------------------------------------

    async def init_for_requirement(self, req_id: str) -> None:
        """Initialize working directory for a new requirement.

        This method prepares the working directory by:
        1. Cleaning the working directory
        2. Syncing from delivery to working
        3. Recording the current requirement ID

        Args:
            req_id (`str`):
                Requirement ID (e.g., "REQ-001").

        Raises:
            RuntimeError: If workspace not started or PR mode disabled.
        """
        if not self.is_initialized:
            raise RuntimeError("Workspace not started. Call start() first.")

        if not self._config.enable_pr_mode:
            raise RuntimeError("PR mode is not enabled.")

        # Clean working directory
        await self.exec(
            f"rm -rf {self.working_dir}/* {self.working_dir}/.[!.]* 2>/dev/null || true"
        )

        # Sync from delivery to working using rsync
        sync_result = await self.exec(
            f"rsync -a --delete {self.delivery_dir}/ {self.working_dir}/ 2>/dev/null || "
            f"cp -a {self.delivery_dir}/. {self.working_dir}/ 2>/dev/null || true"
        )

        if not sync_result["success"] and sync_result["error"]:
            from .._logging import logger
            logger.warning(f"Workspace sync warning: {sync_result['error']}")

        # Record current requirement
        self._current_req_id = req_id

    async def get_pr_diff(self) -> str:
        """Get the diff between working and delivery directories.

        Returns a git-diff-like output showing all changes in the working
        directory relative to the delivery directory.

        Returns:
            `str`: Git diff format string showing all changes.
        """
        if not self._config.enable_pr_mode:
            return ""

        # Use diff command to compare directories
        diff_result = await self.exec(
            f"diff -ruN {self.delivery_dir} {self.working_dir} 2>/dev/null || true"
        )

        diff_output = diff_result["output"]

        # Transform diff output to make it more git-like
        if diff_output:
            diff_output = diff_output.replace(
                f"--- {self.delivery_dir}/",
                "--- a/",
            )
            diff_output = diff_output.replace(
                f"+++ {self.working_dir}/",
                "+++ b/",
            )

        return diff_output

    async def merge_to_delivery(self, req_id: str) -> dict[str, Any]:
        """Merge changes from working directory to delivery directory.

        Args:
            req_id (`str`):
                Requirement ID for logging purposes.

        Returns:
            `dict[str, Any]`: Result with 'success', 'message' keys.
        """
        if not self._config.enable_pr_mode:
            return {"success": False, "message": "PR mode is not enabled."}

        # Perform merge (rsync working -> delivery)
        merge_result = await self.exec(
            f"rsync -a --delete {self.working_dir}/ {self.delivery_dir}/"
        )

        if not merge_result["success"]:
            return {
                "success": False,
                "message": f"Merge failed: {merge_result.get('error', 'Unknown error')}",
            }

        return {
            "success": True,
            "message": f"Successfully merged {req_id}",
        }

    # -------------------------------------------------------------------------
    # Assets management
    # -------------------------------------------------------------------------

    async def download_asset(self, url: str, filename: str) -> dict[str, Any]:
        """Download a file from URL to the assets directory.

        Args:
            url (`str`):
                URL to download from (S3 presigned URL or CloudFront URL)
            filename (`str`):
                Target filename in assets directory

        Returns:
            `dict[str, Any]`:
                Result with success status and file path
        """
        target_path = f"{self.assets_dir}/{filename}"

        # Use curl to download (available in most containers)
        result = await self.exec(
            f'curl -fsSL -o "{target_path}" "{url}"'
        )

        if result["success"]:
            return {
                "success": True,
                "path": target_path,
                "message": f"Downloaded {filename} to assets",
            }
        else:
            return {
                "success": False,
                "message": f"Failed to download {filename}: {result.get('error', 'Unknown error')}",
            }

    async def download_assets_from_s3(
        self, files: list[dict[str, str]]
    ) -> dict[str, Any]:
        """Download multiple files from S3 to assets directory.

        Args:
            files (`list[dict[str, str]]`):
                List of files with 'url' and 'filename' keys

        Returns:
            `dict[str, Any]`:
                Result with success count and any errors
        """
        results = []
        errors = []

        for file_info in files:
            url = file_info.get("url")
            filename = file_info.get("filename")

            if not url or not filename:
                errors.append(f"Invalid file info: {file_info}")
                continue

            result = await self.download_asset(url, filename)
            if result["success"]:
                results.append(result["path"])
            else:
                errors.append(result["message"])

        return {
            "success": len(errors) == 0,
            "downloaded": results,
            "errors": errors,
            "message": f"Downloaded {len(results)}/{len(files)} files",
        }

    async def list_assets(self) -> list[str]:
        """List files in the assets directory.

        Returns:
            `list[str]`:
                List of filenames in assets directory
        """
        result = await self.exec(f"ls -1 {self.assets_dir} 2>/dev/null || true")

        if result["success"] and result.get("output"):
            return [f.strip() for f in result["output"].split("\n") if f.strip()]
        return []

    # -------------------------------------------------------------------------
    # Context manager support
    # -------------------------------------------------------------------------

    async def __aenter__(self) -> "BaseRuntimeWorkspace":
        """Enter workspace context."""
        await self.start()
        return self

    async def __aexit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> None:
        """Exit workspace context."""
        await self.stop()


__all__ = [
    "RuntimeMode",
    "RuntimeConfig",
    "WorkspaceStats",
    "BaseRuntimeWorkspace",
]
