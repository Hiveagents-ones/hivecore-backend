# -*- coding: utf-8 -*-
"""Docker-based runtime workspace for isolated agent execution.

This module provides a Docker-based implementation of RuntimeWorkspace,
supporting:
- Containerized execution environment
- PR mode (delivery/working directory isolation)
- Git worktree support for multi-agent collaboration
- HTTP file server for cross-container access

The implementation is adapted from RuntimeWorkspaceWithPR in
agentscope.scripts._runtime_workspace.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .base_runtime import BaseRuntimeWorkspace, RuntimeConfig

# Import git worktree support from scripts module
# Note: This will be migrated to the runtime module in a future phase
from ...scripts._git_worktree import (
    MergeResult,
    AgentPRStats,
    CherryPickResult,
    GitWorktreeMixin,
)

from ...scripts._sandbox import (
    ensure_sandbox_network,
    ensure_rsync_installed_async,
    SANDBOX_NETWORK_NAME,
)
from .._logging import logger
from .base_runtime import (
    BaseRuntimeWorkspace as BaseRuntimeWorkspaceAbs,
    RuntimeConfig,
    RuntimeMode,
    WorkspaceStats,
)


@dataclass
class DockerRuntimeConfig(RuntimeConfig):
    """Configuration for Docker runtime workspace.

    Attributes:
        image (`str`):
            Docker image name to use for the workspace container.
        network_name (`str`):
            Docker network name for container communication.
        http_port (`int`):
            Port for HTTP file server (for cross-container access).
        auto_start_http (`bool`):
            Whether to automatically start HTTP server on workspace start.
    """

    image: str = "agentscope/runtime-sandbox-filesystem:latest"
    network_name: str = SANDBOX_NETWORK_NAME
    http_port: int = 8080
    auto_start_http: bool = False

    def __post_init__(self) -> None:
        """Ensure runtime_mode is set to Docker."""
        self.runtime_mode = RuntimeMode.DOCKER


class DockerRuntimeWorkspace(GitWorktreeMixin, BaseRuntimeWorkspaceAbs):
    """Docker-based runtime workspace with PR mode and git worktree support.

    This workspace provides an isolated Docker container for agent execution,
    with support for:
    - Dual-directory (delivery/working) isolation
    - Git worktree per-agent isolation
    - Cherry-pick based validation flow
    - HTTP file server for cross-container access

    The workspace is initialized by calling start() and cleaned up with stop().

    Example:
        workspace = DockerRuntimeWorkspace(
            base_workspace_dir="/workspace",
            enable_pr_mode=True,
        )
        await workspace.start()

        # Use workspace for agent execution
        await workspace.init_for_requirement("REQ-001")
        agent_dir = await workspace.get_agent_working_dir("frontend-agent")

        # ... agent works in agent_dir ...

        await workspace.stop()
    """

    # Required by GitWorktreeMixin
    container_id: str | None
    delivery_dir: str
    working_dir: str

    def __init__(
        self,
        base_workspace_dir: str = "/workspace",
        image: str = "agentscope/runtime-sandbox-filesystem:latest",
        timeout: int = 600,
        enable_pr_mode: bool = True,
        enable_git: bool = True,
        http_port: int = 8080,
        auto_start_http: bool = False,
    ) -> None:
        """Initialize the Docker runtime workspace.

        Args:
            base_workspace_dir (`str`):
                Base directory path inside container.
            image (`str`):
                Docker image name.
            timeout (`int`):
                Default command timeout in seconds.
            enable_pr_mode (`bool`):
                Whether to enable dual-directory PR mode.
            enable_git (`bool`):
                Whether to initialize git repository.
            http_port (`int`):
                Port for HTTP file server.
            auto_start_http (`bool`):
                Whether to auto-start HTTP server.
        """
        config = DockerRuntimeConfig(
            base_workspace_dir=base_workspace_dir,
            timeout=timeout,
            enable_pr_mode=enable_pr_mode,
            enable_git=enable_git,
            image=image,
            http_port=http_port,
            auto_start_http=auto_start_http,
        )
        super().__init__(config)

        # Docker-specific state
        self.image = image
        self.http_port = http_port
        self.auto_start_http = auto_start_http
        self._http_server_started = False

        # Container state
        self.container_name: str | None = None
        self._current_req_id: str | None = None

        # Git worktree tracking sets
        self._agent_worktrees: set[str] = set()
        self._fallback_agents: set[str] = set()

    @property
    def http_url(self) -> str | None:
        """Get the HTTP URL for accessing files from other containers.

        Returns:
            `str | None`: URL like http://runtime-xxxx:8080 or None if not available.
        """
        if self._http_server_started and self.container_name:
            return f"http://{self.container_name}:{self.http_port}"
        return None

    # -------------------------------------------------------------------------
    # BaseRuntimeWorkspace implementation
    # -------------------------------------------------------------------------

    async def start(self) -> bool:
        """Start the Docker runtime workspace container.

        The container runs with isolated directories.
        In PR mode, creates both delivery/ and working/ directories.

        Returns:
            `bool`: True if started successfully.
        """
        # Check if Docker image exists
        try:
            proc = await asyncio.create_subprocess_exec(
                "docker", "images", "-q", self.image,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, _ = await proc.communicate()
            if not stdout.decode().strip():
                logger.warning(f"Docker image not found: {self.image}")
                return False
        except Exception as exc:
            logger.warning(f"Docker check failed: {exc}")
            return False

        # Ensure shared network exists
        ensure_sandbox_network()

        try:
            import uuid
            self.container_name = f"runtime-{uuid.uuid4().hex[:8]}"

            # Start container
            proc = await asyncio.create_subprocess_exec(
                "docker", "run", "-d", "--rm",
                "--name", self.container_name,
                "--network", self._config.network_name,
                "-w", self._config.base_workspace_dir,
                self.image,
                "tail", "-f", "/dev/null",
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )
            stdout, stderr = await proc.communicate()

            if proc.returncode != 0:
                logger.warning(f"Failed to start container: {stderr.decode()}")
                return False

            self.container_id = stdout.decode().strip()
            self.sandbox_id = self.container_id[:12]
            self._started = True

            # Install rsync for directory synchronization (REQUIRED)
            if not await ensure_rsync_installed_async(self.container_id):
                error_msg = (
                    "FATAL: rsync installation failed. "
                    "rsync is required for PR mode sync operations. "
                    "Aborting."
                )
                logger.error(error_msg)
                await self._stop_async()
                raise RuntimeError(error_msg)

            # Create directories
            if self._config.enable_pr_mode:
                # IMPORTANT: Remove any existing .git in base_workspace_dir
                git_check = await self.exec(
                    f"test -d {self._config.base_workspace_dir}/.git && echo 'exists'"
                )
                if git_check.get("success") and "exists" in git_check.get("output", ""):
                    logger.warning(
                        f"Removing existing .git from {self._config.base_workspace_dir} "
                        f"(git repo should be in {self.delivery_dir} for PR mode)"
                    )
                    await self.exec(f"rm -rf {self._config.base_workspace_dir}/.git")

                # Create delivery, working, and assets directories
                await self.exec(f"mkdir -p {self.delivery_dir} {self.working_dir} {self.assets_dir}")
                # Fix ownership for node user (Claude Code runs as node)
                await self.exec(f"chown -R node:node {self.delivery_dir} {self.working_dir} {self.assets_dir}")

                # Initialize git repo if enabled
                if self._config.enable_git:
                    await self.init_git_repo()

                logger.info(
                    f"Started PR mode: {self.sandbox_id} "
                    f"(delivery={self.delivery_dir}, working={self.working_dir})"
                )
            else:
                # Create single workspace directory
                await self.exec(f"mkdir -p {self._config.base_workspace_dir}")

                # Initialize git repo if enabled
                if self._config.enable_git:
                    # For non-PR mode, initialize git in base directory
                    await self.exec(f"cd {self._config.base_workspace_dir} && git init")
                    await self.exec(
                        f"cd {self._config.base_workspace_dir} && "
                        f"git config user.name 'Agent'"
                    )
                    await self.exec(
                        f"cd {self._config.base_workspace_dir} && "
                        f"git config user.email 'agent@local'"
                    )

                logger.info(f"Started: {self.sandbox_id}")

            # Auto-start HTTP server if requested
            if self.auto_start_http:
                self.start_http_server()

            return True

        except Exception as exc:
            logger.warning(f"Error starting workspace: {exc}")
            return False

    async def stop(self) -> None:
        """Stop the Docker runtime workspace container."""
        if self.container_id:
            try:
                proc = await asyncio.create_subprocess_exec(
                    "docker", "stop", self.container_id,
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                await asyncio.wait_for(proc.communicate(), timeout=30)
                logger.info(f"Stopped: {self.sandbox_id}")
            except Exception as exc:
                logger.warning(f"Error stopping: {exc}")
            finally:
                self.container_id = None
                self.sandbox_id = None
                self.container_name = None
                self._started = False
                self._current_req_id = None
                self._http_server_started = False

    async def _stop_async(self) -> None:
        """Internal async stop method."""
        await self.stop()

    async def exec(
        self,
        command: str,
        timeout: int | None = None,
        working_dir: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command in the container asynchronously.

        Args:
            command (`str`):
                Shell command to execute.
            timeout (`int | None`):
                Command timeout in seconds (uses default if None).
            working_dir (`str | None`):
                Working directory for command execution.

        Returns:
            `dict[str, Any]`:
                Result with 'success', 'output', 'error', 'returncode' keys.
        """
        if not self.container_id:
            return {
                "success": False,
                "output": "",
                "error": "Container not started",
                "returncode": -1,
            }

        timeout = timeout or self._config.timeout

        # Prepend cd if working_dir is specified
        if working_dir:
            command = f"cd {working_dir} && {command}"

        full_cmd = f"docker exec {self.container_id} sh -c {self._shell_quote(command)}"

        try:
            proc = await asyncio.create_subprocess_shell(
                full_cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
            )

            try:
                stdout, stderr = await asyncio.wait_for(
                    proc.communicate(),
                    timeout=timeout,
                )

                # Update stats
                self._stats.commands_executed += 1

                return {
                    "success": proc.returncode == 0,
                    "output": stdout.decode("utf-8"),
                    "error": stderr.decode("utf-8"),
                    "returncode": proc.returncode,
                }
            except asyncio.TimeoutError:
                proc.terminate()
                return {
                    "success": False,
                    "output": "",
                    "error": f"Timeout ({timeout}s)",
                    "returncode": -1,
                }

        except Exception as exc:
            return {
                "success": False,
                "output": "",
                "error": str(exc),
                "returncode": -1,
            }

    def _shell_quote(self, s: str) -> str:
        """Quote a string for safe shell execution.

        Args:
            s (`str`):
                String to quote.

        Returns:
            `str`: Quoted string safe for shell execution.
        """
        return "'" + s.replace("'", "'\"'\"'") + "'"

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
        if not self.container_id:
            return False

        # Skip .git directory files
        if path.startswith(".git/") or path.startswith(".git\\"):
            return True

        import tempfile
        import os

        full_path = f"{self.workspace_dir}/{path}"

        try:
            # Create parent directory
            parent_dir = os.path.dirname(full_path)
            await self.exec(f"mkdir -p {parent_dir}")

            # Write content to temp file on host
            with tempfile.NamedTemporaryFile(
                mode="w",
                encoding="utf-8",
                suffix=os.path.basename(path),
                delete=False,
            ) as tmp_file:
                tmp_file.write(content)
                tmp_path = tmp_file.name

            try:
                # Copy to container
                proc = await asyncio.create_subprocess_exec(
                    "docker", "cp", tmp_path, f"{self.container_id}:{full_path}",
                    stdout=asyncio.subprocess.PIPE,
                    stderr=asyncio.subprocess.PIPE,
                )
                _, stderr = await proc.communicate()

                if proc.returncode != 0:
                    logger.warning(f"docker cp failed {path}: {stderr.decode()}")
                    return False

                # Fix ownership (optional, don't fail if it doesn't work)
                await self.exec(f"chown node:node {full_path} 2>/dev/null || true")

                # Update stats
                self._stats.files_created += 1

                return True
            finally:
                try:
                    os.unlink(tmp_path)
                except Exception:
                    pass

        except Exception as exc:
            logger.warning(f"Write failed {path}: {exc}")
            return False

    async def read_file(self, path: str) -> str:
        """Read a file from the workspace.

        Args:
            path (`str`):
                Relative path within workspace.

        Returns:
            `str`: File content or empty string if not found.
        """
        if not self.container_id:
            return ""

        full_path = f"{self.workspace_dir}/{path}"
        result = await self.exec(f"cat {full_path}")

        if result["success"]:
            return result["output"]
        return ""

    async def list_files(self, pattern: str = "**/*") -> list[str]:
        """List files in the workspace.

        Args:
            pattern (`str`):
                Glob pattern (simplified, for compatibility).

        Returns:
            `list[str]`: List of relative file paths.
        """
        if not self.container_id:
            return []

        result = await self.exec(
            f"find {self.workspace_dir} -type f "
            f"-not -path '*/.git/*' "
            f"-not -path '*/node_modules/*' "
            f"-not -path '*/__pycache__/*' "
            f"-not -path '*/.venv/*' "
            f"-not -path '*/venv/*' "
            f"-not -path '*/.mypy_cache/*' "
            f"-not -path '*/.pytest_cache/*'"
        )

        if not result["success"]:
            return []

        files = []
        prefix = self.workspace_dir + "/"
        for line in result["output"].strip().split("\n"):
            if line and line.startswith(prefix):
                files.append(line[len(prefix):])

        return files

    # -------------------------------------------------------------------------
    # HTTP file server
    # -------------------------------------------------------------------------

    def start_http_server(self) -> bool:
        """Start HTTP server inside container to serve workspace files.

        The server runs on port 8080 and serves files from workspace.
        Other containers on the same network can access via http://{container_name}:8080

        Returns:
            `bool`: True if server started successfully.
        """
        if not self.container_id:
            return False

        import subprocess

        try:
            # Start Python HTTP server in background
            cmd = f"cd {self.workspace_dir} && python3 -m http.server {self.http_port} > /dev/null 2>&1 &"
            result = subprocess.run(
                ["docker", "exec", "-d", self.container_id, "sh", "-c", cmd],
                capture_output=True,
                timeout=10,
            )
            if result.returncode == 0:
                self._http_server_started = True
                logger.info(f"HTTP server started at {self.http_url}")
                return True
            return False
        except Exception as exc:
            logger.warning(f"Failed to start HTTP server: {exc}")
            return False

    # -------------------------------------------------------------------------
    # Host synchronization
    # -------------------------------------------------------------------------

    def list_directory(self, path: str = "") -> list[str]:
        """List entries in a directory inside container (synchronous).

        Args:
            path (`str`):
                Relative path within workspace (empty for root).

        Returns:
            `list[str]`: List of entry names (files and directories).
        """
        if not self.container_id:
            return []

        import subprocess

        try:
            target_dir = f"{self.workspace_dir}/{path}" if path else self.workspace_dir
            result = subprocess.run(
                ["docker", "exec", self.container_id, "ls", "-1", target_dir],
                capture_output=True,
                text=True,
                timeout=30,
            )
            if result.returncode != 0:
                return []
            return [name for name in result.stdout.strip().split("\n") if name]
        except Exception:
            return []

    def sync_to_host(self, host_dir: str) -> int:
        """Sync files from container workspace to host directory.

        This is needed for Git operations which run on the host filesystem.
        Only syncs source files, excluding node_modules, __pycache__, .git, etc.

        Args:
            host_dir (`str`):
                Host directory path to sync to.

        Returns:
            `int`: Number of files synced, or -1 on error.
        """
        if not self.container_id:
            return -1

        import subprocess
        import os

        try:
            # Create host directory if needed
            os.makedirs(host_dir, exist_ok=True)

            # Use docker cp to copy files
            tar_cmd = (
                f"cd {self.workspace_dir} && "
                "tar cf - . "
                "--exclude=node_modules "
                "--exclude=__pycache__ "
                "--exclude=.git "
                "--exclude=.venv "
                "--exclude=venv "
                "--exclude=.mypy_cache "
                "--exclude=.pytest_cache "
                "--exclude='*.pyc' "
                "2>/dev/null"
            )

            # Stream tar from container and extract on host
            proc = subprocess.Popen(
                ["docker", "exec", self.container_id, "sh", "-c", tar_cmd],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            extract = subprocess.Popen(
                ["tar", "xf", "-", "-C", host_dir],
                stdin=proc.stdout,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
            )

            if proc.stdout:
                proc.stdout.close()

            _, _ = extract.communicate(timeout=120)

            # Count synced files
            file_count = 0
            for root, _, files in os.walk(host_dir):
                file_count += len(files)

            logger.info(f"Synced {file_count} files to {host_dir}")
            return file_count

        except Exception as exc:
            logger.warning(f"Sync failed: {exc}")
            return -1

    # -------------------------------------------------------------------------
    # Synchronous start/stop for CLI compatibility
    # -------------------------------------------------------------------------

    def start_sync(self) -> bool:
        """Start the workspace synchronously (for CLI compatibility).

        Returns:
            `bool`: True if started successfully.
        """
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    future = pool.submit(asyncio.run, self.start())
                    return future.result()
            else:
                return loop.run_until_complete(self.start())
        except RuntimeError:
            return asyncio.run(self.start())

    def stop_sync(self) -> None:
        """Stop the workspace synchronously (for CLI compatibility)."""
        try:
            loop = asyncio.get_event_loop()
            if loop.is_running():
                import concurrent.futures
                with concurrent.futures.ThreadPoolExecutor() as pool:
                    pool.submit(asyncio.run, self.stop()).result()
            else:
                loop.run_until_complete(self.stop())
        except RuntimeError:
            asyncio.run(self.stop())


__all__ = [
    "DockerRuntimeConfig",
    "DockerRuntimeWorkspace",
    # Re-export git worktree types for convenience
    "MergeResult",
    "AgentPRStats",
    "CherryPickResult",
]
