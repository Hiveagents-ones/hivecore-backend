# -*- coding: utf-8 -*-
"""AWS ECS-based RuntimeWorkspace for multi-tenant code execution.

This module provides isolated code execution environment using AWS ECS Fargate tasks.
Each execution gets its own container with isolated filesystem and network.

Architecture:
- Worker triggers ECS task for code execution
- ECS task runs the runtime-sandbox container
- Files are transferred via S3 or EFS
- Results are returned via S3

Usage::

    from agentscope.scripts._aws_runtime import AWSRuntimeWorkspace

    # Initialize workspace
    workspace = AWSRuntimeWorkspace(
        execution_id="exec-123",
        tenant_id="tenant-abc",
    )

    # Start the execution container
    await workspace.start()

    # Write files
    workspace.write_file("src/main.py", "print('hello')")

    # Execute commands
    result = workspace.execute_command("python src/main.py")

    # Read files back
    content = workspace.read_file("output.txt")

    # Stop and cleanup
    await workspace.stop()
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import pty
import select
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any, Optional

from ._git_worktree import GitWorktreeMixin

logger = logging.getLogger(__name__)


def _filter_ecs_exec_output(output: str) -> str:
    """Filter out ECS Exec session manager messages from command output.

    Args:
        output: Raw output from ecs execute-command

    Returns:
        Filtered output with only the actual command result
    """
    # First, check if the output contains a fatal session error
    # If so, the content is likely corrupted/truncated
    if "Cannot perform start session" in output:
        # Try to extract content before the error
        error_markers = [
            "Cannot perform start session",
            "The Session Manager plugin was installed",
        ]
        for marker in error_markers:
            if marker in output:
                # Get content before the error marker
                idx = output.find(marker)
                output = output[:idx]
                break

    lines = []
    for line in output.split("\n"):
        stripped = line.strip()
        if not stripped:
            continue
        # Skip session manager messages - check if line starts with or contains these patterns
        if (stripped.startswith("The Session Manager plugin") or
            stripped.startswith("Starting session with") or
            stripped.startswith("Exiting session with") or
            stripped.startswith("Cannot perform start session") or
            "Cannot perform start session" in stripped or
            "SessionId:" in stripped or
            "session with SessionId:" in stripped.lower()):
            continue
        lines.append(line)
    return "\n".join(lines).strip()


class AWSRuntimeWorkspace(GitWorktreeMixin):
    """AWS ECS-based workspace for isolated code execution.

    Provides multi-tenant isolation using:
    - Separate ECS Fargate task per execution
    - S3 bucket for file transfer (isolated by execution_id)
    - VPC security groups for network isolation

    Inherits GitWorktreeMixin for multi-agent collaboration support:
    - Git worktree isolation per agent
    - Cherry-pick merging strategy
    - Conflict detection and resolution

    Args:
        execution_id (`str`):
            Unique identifier for this execution.
        tenant_id (`str`):
            Tenant identifier for isolation.
        cluster_name (`str`):
            ECS cluster name. Defaults to 'hivecore-cluster'.
        task_definition (`str`):
            ECS task definition for sandbox. Defaults to 'hivecore-sandbox'.
        s3_bucket (`str | None`):
            S3 bucket for file transfer. Defaults to env var HIVECORE_S3_BUCKET.
        region (`str`):
            AWS region. Defaults to 'ap-northeast-1'.
        timeout (`int`):
            Task timeout in seconds. Defaults to 600.
    """

    def __init__(
        self,
        execution_id: str,
        tenant_id: str,
        project_id: str | None = None,
        cluster_name: str = "hivecore-cluster",
        task_definition: str = "hivecore-sandbox",
        s3_bucket: str | None = None,
        region: str = "ap-northeast-1",
        timeout: int = 600,
    ) -> None:
        """Initialize the AWS runtime workspace.

        S3 path structure for multi-tenant multi-project isolation:
            s3://bucket/tenants/{tenant_id}/projects/{project_id}/executions/{execution_id}/files/
        """
        self.execution_id = execution_id
        self.tenant_id = tenant_id
        self.project_id = project_id
        self.cluster_name = cluster_name
        self.task_definition = task_definition
        self.s3_bucket = s3_bucket or os.getenv("HIVECORE_S3_BUCKET", "hivecore-workspaces")
        self.region = region
        self.timeout = timeout

        self.workspace_dir = "/workspace"
        self.task_arn: str | None = None
        self.container_ip: str | None = None
        self._started = False
        self._local_cache: dict[str, str] = {}  # Cache files locally

        # S3 prefix for this execution (hierarchical: tenant -> project -> execution)
        if project_id:
            self.s3_prefix = f"tenants/{tenant_id}/projects/{project_id}/executions/{execution_id}"
        else:
            self.s3_prefix = f"tenants/{tenant_id}/executions/{execution_id}"

        # Lazy-loaded AWS clients
        self._ecs_client: Any = None
        self._s3_client: Any = None

        # GitWorktreeMixin support: delivery/working directories for PR mode
        self.delivery_dir = f"{self.workspace_dir}/delivery"
        self.working_dir = f"{self.workspace_dir}/working"

        # Agent worktree tracking (for GitWorktreeMixin)
        self._agent_worktrees: set[str] = set()
        self._fallback_agents: set[str] = set()

        # GitWorktreeMixin requires container_id attribute
        # This will be set when task_arn is assigned
        self.container_id: str | None = None

    @property
    def base_workspace_dir(self) -> str:
        """Base workspace directory for compatibility with AcceptanceAgent.

        AcceptanceAgent expects this attribute name.
        """
        return self.workspace_dir

    @property
    def ecs_client(self) -> Any:
        """Lazy-initialized ECS client."""
        if self._ecs_client is None:
            import boto3
            self._ecs_client = boto3.client("ecs", region_name=self.region)
        return self._ecs_client

    @property
    def s3_client(self) -> Any:
        """Lazy-initialized S3 client."""
        if self._s3_client is None:
            import boto3
            self._s3_client = boto3.client("s3", region_name=self.region)
        return self._s3_client

    @property
    def is_initialized(self) -> bool:
        """Check if the workspace is initialized."""
        return self._started and self.task_arn is not None

    def _get_container_environment(self) -> list[dict[str, str]]:
        """Get environment variables for the container.

        Returns:
            List of environment variable dicts for ECS container overrides.
        """
        env_vars = [
            # Basic execution info
            {"name": "EXECUTION_ID", "value": self.execution_id},
            {"name": "TENANT_ID", "value": self.tenant_id},
            {"name": "S3_BUCKET", "value": self.s3_bucket},
            {"name": "S3_PREFIX", "value": self.s3_prefix},
        ]

        # Add project ID if available
        if self.project_id:
            env_vars.append({"name": "PROJECT_ID", "value": self.project_id})

        # Task Agent environment variables (for async execution mode)
        redis_url = os.getenv("CELERY_BROKER_URL") or os.getenv("REDIS_URL")
        if redis_url:
            env_vars.append({"name": "REDIS_URL", "value": redis_url})

        backend_url = os.getenv("BACKEND_URL") or os.getenv("BACKEND_PUBLIC_URL", "https://mainapi.yisuitec.com")
        env_vars.append({"name": "BACKEND_URL", "value": backend_url})

        # LLM credentials for Claude Code CLI in container.
        # All values come from AWS Secret "hivecore/sandbox-llm" which
        # stores the exact ANTHROPIC_* env vars.  Switching provider
        # (OpenRouter / Anthropic / ZhiPu / …) = update the Secret only.
        try:
            from ._llm_config import get_sandbox_llm_config
            llm_cfg = get_sandbox_llm_config()
        except Exception:
            llm_cfg = {}

        for key in ("ANTHROPIC_BASE_URL", "ANTHROPIC_API_KEY", "ANTHROPIC_AUTH_TOKEN"):
            value = llm_cfg.get(key, "")
            # Always set (even empty) so Claude Code doesn't fall back
            # to default Anthropic auth when a proxy is intended.
            if value or key == "ANTHROPIC_API_KEY":
                env_vars.append({"name": key, "value": value})

        # Model override for Claude Code CLI (e.g. minimax/minimax-m2.5)
        # Claude Code natively reads ANTHROPIC_MODEL env var, so inject it
        # directly — no --model flag or task_agent.py changes needed.
        claude_model = llm_cfg.get("CLAUDE_CODE_MODEL", "")
        if claude_model:
            env_vars.append({"name": "ANTHROPIC_MODEL", "value": claude_model})

        # 并发执行配置
        max_concurrent = os.getenv("MAX_CONCURRENT_TASKS", "3")
        env_vars.append({"name": "MAX_CONCURRENT_TASKS", "value": max_concurrent})

        parallel_execution = os.getenv("PARALLEL_EXECUTION", "true")
        env_vars.append({"name": "PARALLEL_EXECUTION", "value": parallel_execution})

        return env_vars

    async def attach(self, task_arn: str) -> bool:
        """Attach to an existing ECS task.

        Use this to reuse a container across multiple requirements within
        the same project/execution round.

        Args:
            task_arn: ARN of the running ECS task.

        Returns:
            `bool`: True if successfully attached.
        """
        try:
            # Verify task is running
            response = self.ecs_client.describe_tasks(
                cluster=self.cluster_name,
                tasks=[task_arn],
            )

            if not response.get("tasks"):
                logger.error(f"[AWSRuntime] Task not found: {task_arn}")
                return False

            task = response["tasks"][0]
            status = task.get("lastStatus")

            if status != "RUNNING":
                logger.error(f"[AWSRuntime] Task not running: {status}")
                return False

            self.task_arn = task_arn
            self.container_id = task_arn  # Sync for GitWorktreeMixin
            self._started = True

            # Get container IP
            attachments = task.get("attachments", [])
            for att in attachments:
                if att.get("type") == "ElasticNetworkInterface":
                    for detail in att.get("details", []):
                        if detail.get("name") == "privateIPv4Address":
                            self.container_ip = detail.get("value")
                            break

            logger.info(f"[AWSRuntime] Attached to task: {task_arn}, IP: {self.container_ip}")
            return True

        except Exception as e:
            logger.error(f"[AWSRuntime] Error attaching to task: {e}")
            return False

    async def launch(self) -> str | None:
        """Launch the ECS task without waiting for it to be ready.

        Only calls ``run_task()`` and returns the task ARN immediately.
        Use :meth:`wait_and_setup` afterwards to wait for the container
        to reach RUNNING state and initialize directories.

        Returns:
            `str | None`:
                Task ARN if launched successfully, ``None`` otherwise.
        """
        try:
            response = self.ecs_client.run_task(
                cluster=self.cluster_name,
                taskDefinition=self.task_definition,
                launchType="FARGATE",
                enableExecuteCommand=True,
                networkConfiguration={
                    "awsvpcConfiguration": {
                        "subnets": self._get_subnets(),
                        "securityGroups": self._get_security_groups(),
                        "assignPublicIp": "ENABLED",
                    }
                },
                overrides={
                    "containerOverrides": [
                        {
                            "name": "sandbox",
                            "environment": self._get_container_environment(),
                        }
                    ]
                },
                tags=[
                    {"key": "execution_id", "value": self.execution_id},
                    {"key": "tenant_id", "value": self.tenant_id},
                ],
            )

            if not response.get("tasks"):
                failures = response.get("failures", [])
                logger.error(f"[AWSRuntime] Failed to launch task: {failures}")
                return None

            self.task_arn = response["tasks"][0]["taskArn"]
            self.container_id = self.task_arn
            logger.info(f"[AWSRuntime] Launched task (not yet ready): {self.task_arn}")
            return self.task_arn

        except Exception as e:
            logger.error(f"[AWSRuntime] Error launching task: {e}")
            return None

    async def check_ready(self) -> str:
        """Check if the launched ECS task is ready for commands.

        Returns:
            `str`:
                One of ``'running'``, ``'pending'``, ``'stopped'``, or
                ``'error'``.  ``'running'`` means the container is up
                **and** the SSM Execute Command agent is responsive.
        """
        if not self.task_arn:
            return "error"

        try:
            response = self.ecs_client.describe_tasks(
                cluster=self.cluster_name,
                tasks=[self.task_arn],
            )

            if not response.get("tasks"):
                return "error"

            task = response["tasks"][0]
            status = task.get("lastStatus")

            if status in ("STOPPED", "DEPROVISIONING"):
                return "stopped"

            if status != "RUNNING":
                return "pending"

            # Task is RUNNING — cache container IP
            attachments = task.get("attachments", [])
            for att in attachments:
                if att.get("type") == "ElasticNetworkInterface":
                    for detail in att.get("details", []):
                        if detail.get("name") == "privateIPv4Address":
                            self.container_ip = detail.get("value")
                            break

            # Probe SSM Agent with a lightweight command
            result = self.execute_command("echo ready", timeout=10)
            if result.get("success") and "ready" in result.get("output", ""):
                self._started = True
                return "running"

            # RUNNING but SSM not yet responsive
            return "pending"

        except Exception as e:
            logger.warning(f"[AWSRuntime] Error checking readiness: {e}")
            return "error"

    async def setup_directories(self) -> bool:
        """Create workspace directories and initialize git repo.

        Must be called after the task is confirmed RUNNING and the
        Execute Command agent is responsive (i.e. after
        :meth:`check_ready` returns ``'running'``).

        Returns:
            `bool`:
                True if all directories and git repo were set up
                successfully.
        """
        logger.info("[AWSRuntime] Creating PR mode directories (strict mode)...")

        # Step 1: Create directories
        mkdir_result = await self.exec(
            f"mkdir -p {self.delivery_dir} {self.working_dir}"
        )
        if not mkdir_result.get("success"):
            logger.error(
                f"[AWSRuntime] Failed to create directories: {mkdir_result.get('error')}"
            )
            return False

        # Step 2: Set ownership
        chown_result = await self.exec(
            f"chown -R node:node {self.delivery_dir} {self.working_dir}"
        )
        if not chown_result.get("success"):
            logger.error(
                f"[AWSRuntime] Failed to set directory ownership: {chown_result.get('error')}"
            )
            return False

        # Step 2.5: Pre-create directories needed by init phase
        await self.exec(
            f"mkdir -p {self.workspace_dir}/assets {self.workspace_dir}/.claude"
        )
        await self.exec(
            f"chown -R node:node {self.workspace_dir}/assets {self.workspace_dir}/.claude"
        )

        # Step 2.6: Lock down workspace root
        await self.exec(
            f"chown root:root {self.workspace_dir} && chmod 755 {self.workspace_dir}"
        )
        logger.info("[AWSRuntime] Workspace root locked down (root:root 755)")

        # Step 3: Verify directories
        verify_result = await self.exec(
            f"test -d {self.delivery_dir} && test -d {self.working_dir} && echo 'dirs_exist'"
        )
        if not verify_result.get("success") or "dirs_exist" not in verify_result.get("output", ""):
            logger.error(
                f"[AWSRuntime] Directory verification failed: "
                f"delivery_dir={self.delivery_dir}, working_dir={self.working_dir}"
            )
            return False

        logger.info(
            f"[AWSRuntime] Created and verified PR mode directories: "
            f"{self.delivery_dir}, {self.working_dir}"
        )

        # Step 4: Initialize git repo
        git_init_success = await self.init_git_repo()
        if not git_init_success:
            logger.error(
                "[AWSRuntime] Git repo initialization failed - "
                "multi-agent worktree isolation will not work"
            )
            return False

        logger.info("[AWSRuntime] Git repo initialized for multi-agent collaboration")
        return True

    async def start(self) -> bool:
        """Start the ECS task for code execution.

        This is the original all-in-one method that launches the task,
        waits for it to be ready, and sets up directories.  Prefer
        :meth:`launch` + :meth:`check_ready` + :meth:`setup_directories`
        for non-blocking usage.

        Returns:
            `bool`: True if started successfully.
        """
        try:
            task_arn = await self.launch()
            if not task_arn:
                return False

            # Wait for task to be running
            if not await self._wait_for_task_running():
                logger.error("[AWSRuntime] Task failed to reach RUNNING state within timeout")
                return False

            self._started = True

            # Setup directories and git
            return await self.setup_directories()

        except Exception as e:
            logger.error(f"[AWSRuntime] Error starting task: {e}")
            return False

    async def _wait_for_task_running(self, max_wait: int = 300) -> bool:
        """Wait for task to reach RUNNING state.

        Args:
            max_wait: Maximum wait time in seconds.

        Returns:
            `bool`: True if task is running.
        """
        import asyncio

        start_time = time.time()
        while time.time() - start_time < max_wait:
            response = self.ecs_client.describe_tasks(
                cluster=self.cluster_name,
                tasks=[self.task_arn],
            )

            if response.get("tasks"):
                task = response["tasks"][0]
                status = task.get("lastStatus")

                if status == "RUNNING":
                    # Get container IP for direct communication
                    attachments = task.get("attachments", [])
                    for att in attachments:
                        if att.get("type") == "ElasticNetworkInterface":
                            for detail in att.get("details", []):
                                if detail.get("name") == "privateIPv4Address":
                                    self.container_ip = detail.get("value")
                                    break
                    logger.info(f"[AWSRuntime] Task running, IP: {self.container_ip}")

                    # Wait for Execute Command Agent to be ready
                    # SSM Agent needs time to start and register after container is RUNNING
                    logger.info("[AWSRuntime] Waiting for Execute Command Agent to be ready...")
                    if await self._wait_for_execute_command_ready():
                        return True
                    else:
                        logger.error("[AWSRuntime] Execute Command Agent not ready")
                        return False

                elif status in ("STOPPED", "DEPROVISIONING"):
                    logger.error(f"[AWSRuntime] Task stopped unexpectedly")
                    return False

            await asyncio.sleep(2)

        logger.error(f"[AWSRuntime] Timeout waiting for task to start")
        return False

    async def _wait_for_execute_command_ready(
        self, max_wait: int = 120, retry_interval: int = 5
    ) -> bool:
        """Wait for Execute Command Agent (SSM Agent) to be ready.

        The SSM Agent inside the container needs time to start and register
        with Systems Manager after the ECS task enters RUNNING state.
        This method probes the agent by executing a simple command.

        Args:
            max_wait: Maximum wait time in seconds.
            retry_interval: Interval between retry attempts in seconds.

        Returns:
            `bool`: True if Execute Command is ready.
        """
        import asyncio

        start_time = time.time()
        attempt = 0

        while time.time() - start_time < max_wait:
            attempt += 1
            logger.info(
                f"[AWSRuntime] Probing Execute Command readiness (attempt {attempt})..."
            )

            # Try a simple command to verify Execute Command is working
            result = self.execute_command("echo ready", timeout=10)

            if result.get("success") and "ready" in result.get("output", ""):
                logger.info(
                    f"[AWSRuntime] Execute Command ready after {attempt} attempts "
                    f"({time.time() - start_time:.1f}s)"
                )
                return True

            # Log the failure reason for debugging
            error = result.get("error", "unknown")
            output = result.get("output", "")
            logger.info(f"[AWSRuntime] Probe failed: error={error}, output={output!r}")

            await asyncio.sleep(retry_interval)

        logger.error(
            f"[AWSRuntime] Execute Command not ready after {max_wait}s "
            f"({attempt} attempts)"
        )
        return False

    async def stop(self) -> None:
        """Stop the ECS task and cleanup resources."""
        if self.task_arn:
            try:
                self.ecs_client.stop_task(
                    cluster=self.cluster_name,
                    task=self.task_arn,
                    reason="Execution completed",
                )
                logger.info(f"[AWSRuntime] Stopped task: {self.task_arn}")
            except Exception as e:
                logger.warning(f"[AWSRuntime] Error stopping task: {e}")
            finally:
                self.task_arn = None
                self.container_id = None  # Sync for GitWorktreeMixin
                self._started = False

        # Cleanup S3 files (optional, could keep for debugging)
        # self._cleanup_s3_files()

    def write_file(self, path: str, content: str) -> bool:
        """Write a file to the workspace via S3.

        Args:
            path: Relative path within workspace.
            content: File content.

        Returns:
            `bool`: True if successful.
        """
        if path.startswith(".git/"):
            return True

        try:
            s3_key = f"{self.s3_prefix}/files/{path}"
            self.s3_client.put_object(
                Bucket=self.s3_bucket,
                Key=s3_key,
                Body=content.encode("utf-8"),
            )

            # Cache locally
            self._local_cache[path] = content

            logger.debug(f"[AWSRuntime] Wrote file: {path}")
            return True

        except Exception as e:
            logger.error(f"[AWSRuntime] Error writing file {path}: {e}")
            return False

    def write_files(self, files: list[dict[str, str]]) -> list[dict[str, Any]]:
        """Write multiple files to the workspace.

        Args:
            files: List of dicts with 'path' and 'content' keys.

        Returns:
            `list`: Results for each file.
        """
        results = []
        for f in files:
            path = f.get("path", "")
            content = f.get("content", "")
            success = self.write_file(path, content)
            results.append({
                "path": path,
                "success": success,
                "error": "" if success else "Write failed",
            })
        return results

    def read_file(self, path: str) -> str:
        """Read a file from the workspace.

        Args:
            path: Relative path within workspace.

        Returns:
            `str`: File content.
        """
        # Check local cache first
        if path in self._local_cache:
            return self._local_cache[path]

        try:
            s3_key = f"{self.s3_prefix}/files/{path}"
            response = self.s3_client.get_object(
                Bucket=self.s3_bucket,
                Key=s3_key,
            )
            content = response["Body"].read().decode("utf-8")
            self._local_cache[path] = content
            return content

        except self.s3_client.exceptions.NoSuchKey:
            return ""
        except Exception as e:
            logger.error(f"[AWSRuntime] Error reading file {path}: {e}")
            return ""

    async def read_files_async(
        self,
        files: list[str],
        max_files: int = 20,
    ) -> dict[str, str]:
        """Async version: Read multiple files from the workspace.

        Uses ECS exec to read files directly from the container.

        Args:
            files: List of relative file paths to read.
            max_files: Maximum number of files to read.

        Returns:
            `dict[str, str]`: Mapping of file path to content.
        """
        if not self.task_arn:
            logger.warning("[AWSRuntime] Cannot read files: task not running")
            return {}

        result = {}
        files_to_read = files[:max_files]

        for file_path in files_to_read:
            try:
                import subprocess

                # Read file using cat
                full_path = f"{self.workspace_dir}/{file_path}"
                cat_command = f"cat '{full_path}' 2>/dev/null"
                escaped_command = cat_command.replace("'", "'\\''")
                exec_cmd = [
                    "aws", "ecs", "execute-command",
                    "--cluster", self.cluster_name,
                    "--task", self.task_arn,
                    "--container", "sandbox",
                    "--command", f"/bin/bash -c '{escaped_command}'",
                    "--interactive",
                    "--region", self.region,
                ]

                process = subprocess.Popen(
                    exec_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )

                try:
                    stdout, stderr = process.communicate(timeout=30)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    logger.warning(f"[AWSRuntime] Timeout reading file: {file_path}")
                    continue

                if process.returncode == 0:
                    # Check for session errors in raw output
                    if "Cannot perform start session" in stdout:
                        logger.warning(
                            f"[AWSRuntime] ECS session error while reading {file_path}, "
                            f"content may be truncated"
                        )
                    # Filter out ECS session messages
                    content = _filter_ecs_exec_output(stdout)
                    result[file_path] = content
                    logger.debug(f"[AWSRuntime] Read file: {file_path} ({len(content)} bytes)")
                else:
                    logger.warning(f"[AWSRuntime] Failed to read file: {file_path}")

            except Exception as e:
                logger.warning(f"[AWSRuntime] Error reading file {file_path}: {e}")

        logger.info(f"[AWSRuntime] read_files_async: read {len(result)}/{len(files_to_read)} files")
        return result

    def _generate_presigned_put_url(
        self,
        s3_key: str,
        s3_bucket: str | None = None,
        content_type: str = "application/octet-stream",
        expires_in: int = 3600,
    ) -> str:
        """Generate a presigned URL for PUT operation.

        Args:
            s3_key: S3 object key.
            s3_bucket: Target S3 bucket. Defaults to self.s3_bucket.
            content_type: Content-Type for the upload.
            expires_in: URL expiration time in seconds.

        Returns:
            `str`: Presigned PUT URL.
        """
        bucket = s3_bucket or self.s3_bucket
        return self.s3_client.generate_presigned_url(
            "put_object",
            Params={
                "Bucket": bucket,
                "Key": s3_key,
                "ContentType": content_type,
            },
            ExpiresIn=expires_in,
        )

    async def sync_files_to_s3_async(
        self,
        files: list[str],
        s3_bucket: str,
        s3_prefix: str,
        max_files: int = 50,
    ) -> dict[str, str]:
        """Upload files directly from ECS container to S3 using presigned URLs.

        This method is more reliable than read_files_async because:
        - Files are uploaded directly from the container, avoiding ECS exec issues
        - S3 upload has built-in retry and resumption
        - No need to transfer file content through ECS exec session

        Args:
            files: List of relative file paths to upload.
            s3_bucket: Target S3 bucket name.
            s3_prefix: S3 key prefix (e.g., 'tenants/{id}/projects/{id}/executions/{id}').
            max_files: Maximum number of files to upload.

        Returns:
            `dict[str, str]`: Mapping of file path to S3 key for successful uploads.
        """
        if not self.task_arn:
            logger.warning("[AWSRuntime] Cannot sync files: task not running")
            return {}

        result = {}
        files_to_upload = files[:max_files]

        # Content type mapping
        content_type_map = {
            ".html": "text/html; charset=utf-8",
            ".htm": "text/html; charset=utf-8",
            ".css": "text/css; charset=utf-8",
            ".js": "text/javascript; charset=utf-8",
            ".mjs": "text/javascript; charset=utf-8",
            ".json": "application/json; charset=utf-8",
            ".png": "image/png",
            ".jpg": "image/jpeg",
            ".jpeg": "image/jpeg",
            ".gif": "image/gif",
            ".svg": "image/svg+xml",
            ".ico": "image/x-icon",
            ".webp": "image/webp",
            ".woff": "font/woff",
            ".woff2": "font/woff2",
            ".ttf": "font/ttf",
            ".txt": "text/plain; charset=utf-8",
            ".md": "text/markdown; charset=utf-8",
            ".xml": "text/xml; charset=utf-8",
            ".yaml": "text/yaml; charset=utf-8",
            ".yml": "text/yaml; charset=utf-8",
            ".py": "text/x-python; charset=utf-8",
            ".ts": "text/typescript; charset=utf-8",
            ".tsx": "text/typescript; charset=utf-8",
            ".jsx": "text/javascript; charset=utf-8",
            ".vue": "text/plain; charset=utf-8",
            ".sql": "text/plain; charset=utf-8",
            ".sh": "text/x-shellscript; charset=utf-8",
            ".pdf": "application/pdf",
            ".zip": "application/zip",
            ".wasm": "application/wasm",
        }

        for file_path in files_to_upload:
            try:
                import subprocess
                import os

                # Determine content type from file extension
                ext = os.path.splitext(file_path)[1].lower()
                content_type = content_type_map.get(ext, "application/octet-stream")

                # Generate S3 key: prefix/file_path (remove leading delivery/ or working/agent/)
                clean_path = file_path
                if file_path.startswith("delivery/"):
                    clean_path = file_path[len("delivery/"):]
                elif file_path.startswith("working/"):
                    parts = file_path.split("/", 2)
                    if len(parts) >= 3:
                        clean_path = parts[2]
                    else:
                        clean_path = file_path[len("working/"):]

                s3_key = f"{s3_prefix}/{file_path}"

                # Generate presigned PUT URL (use passed s3_bucket, not self.s3_bucket)
                presigned_url = self._generate_presigned_put_url(
                    s3_key, s3_bucket=s3_bucket, content_type=content_type, expires_in=300
                )

                # Upload file using curl from inside the container
                full_path = f"{self.workspace_dir}/{file_path}"

                # Use curl to upload the file with presigned URL
                # -s: silent, -f: fail silently on HTTP errors, -T: upload file
                curl_cmd = (
                    f"curl -s -f -X PUT "
                    f"-H 'Content-Type: {content_type}' "
                    f"-T '{full_path}' "
                    f"'{presigned_url}'"
                )

                exec_cmd = [
                    "aws", "ecs", "execute-command",
                    "--cluster", self.cluster_name,
                    "--task", self.task_arn,
                    "--container", "sandbox",
                    "--command", f"/bin/bash -c \"{curl_cmd}\"",
                    "--interactive",
                    "--region", self.region,
                ]

                process = subprocess.Popen(
                    exec_cmd,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    text=True,
                )

                try:
                    stdout, stderr = process.communicate(timeout=60)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
                    logger.warning(f"[AWSRuntime] Timeout uploading file: {file_path}")
                    continue

                if process.returncode == 0:
                    result[file_path] = s3_key
                    logger.debug(f"[AWSRuntime] Uploaded to S3: {file_path} -> {s3_key}")
                else:
                    # Check if it's a curl error or ECS session error
                    if "Cannot perform start session" in stdout or "Cannot perform start session" in stderr:
                        logger.warning(
                            f"[AWSRuntime] ECS session error uploading {file_path}, "
                            f"will retry with read_files_async fallback"
                        )
                    else:
                        logger.warning(f"[AWSRuntime] Failed to upload file: {file_path}")

            except Exception as e:
                logger.warning(f"[AWSRuntime] Error uploading file {file_path}: {e}")

        logger.info(
            f"[AWSRuntime] sync_files_to_s3_async: uploaded {len(result)}/{len(files_to_upload)} files"
        )
        return result

    def list_files(self) -> list[str]:
        """List all files in the workspace.

        Returns:
            `list[str]`: List of file paths.
        """
        return self.list_directory("")

    async def list_files_async(
        self, max_files: int = 50, scan_dir: str | None = None,
    ) -> list[str]:
        """Async version: List files in the workspace recursively.

        By default scans only the delivery directory to avoid including
        agent working files, assets, and configuration in the file tree.
        Paths are returned relative to workspace_dir (e.g. ``delivery/foo.html``)
        so that callers can construct full container paths.

        Args:
            max_files (`int`):
                Maximum number of files to return.
            scan_dir (`str | None`, optional):
                Directory to scan. Defaults to ``self.delivery_dir``.

        Returns:
            `list[str]`: List of relative file paths (relative to workspace_dir).
        """
        if not self.task_arn:
            logger.warning("[AWSRuntime] Cannot list files: task not running")
            return []

        try:
            import subprocess

            # Default: scan delivery directory only (not entire workspace)
            target_dir = scan_dir or self.delivery_dir
            find_command = (
                f"find {target_dir} -type f"
                f" ! -path '*/.git/*'"
                f" ! -path '*/node_modules/*'"
                f" ! -path '*/__pycache__/*'"
                f" ! -path '*/.next/*'"
                f" ! -path '*/.nuxt/*'"
                f" ! -path '*/.pytest_cache/*'"
                f" ! -path '*/.mypy_cache/*'"
                f" ! -path '*/working/*'"
                f" ! -name '*.pyc'"
                f" 2>/dev/null | head -n {max_files}"
            )
            escaped_command = find_command.replace("'", "'\\''")
            exec_cmd = [
                "aws", "ecs", "execute-command",
                "--cluster", self.cluster_name,
                "--task", self.task_arn,
                "--container", "sandbox",
                "--command", f"/bin/bash -c '{escaped_command}'",
                "--interactive",
                "--region", self.region,
            ]

            logger.debug(f"[AWSRuntime] Running: {' '.join(exec_cmd)}")

            process = subprocess.Popen(
                exec_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            try:
                stdout, stderr = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                logger.error("[AWSRuntime] Timeout listing files")
                return []

            if process.returncode != 0:
                logger.warning(f"[AWSRuntime] find command failed: {stderr[:500]}")
                return []

            # Filter and convert to paths relative to workspace_dir
            filtered_output = _filter_ecs_exec_output(stdout)
            files = []
            workspace_prefix = f"{self.workspace_dir}/"
            for line in filtered_output.split("\n"):
                path = line.strip()
                if not path or not path.startswith(workspace_prefix):
                    continue
                # Convert to relative path (keeps delivery/ prefix)
                rel_path = path[len(workspace_prefix):]
                if rel_path:
                    files.append(rel_path)

            logger.info(f"[AWSRuntime] list_files_async: found {len(files)} files in {target_dir}")
            return files[:max_files]

        except Exception as e:
            logger.error(f"[AWSRuntime] Error listing files: {e}")
            return []

    def list_directory(self, path: str = "") -> list[str]:
        """List files in a directory within the workspace.

        This method matches the RuntimeWorkspace interface expected by
        AcceptanceAgent. It lists files directly from the ECS container
        (not S3) since claude_code_edit creates files in the container.

        Args:
            path: Relative path within workspace (empty string for root).

        Returns:
            `list[str]`: List of file/directory names in the specified path.
        """
        logger.info(
            f"[AWSRuntime] list_directory called: path={path}, "
            f"task_arn={self.task_arn[:40] if self.task_arn else None}..., "
            f"is_initialized={self.is_initialized}"
        )

        if not self.task_arn:
            logger.warning("[AWSRuntime] Cannot list directory: task not running")
            return []

        try:
            import subprocess

            # Build the full path in the container
            container_path = f"{self.workspace_dir}/{path.rstrip('/')}" if path else self.workspace_dir

            # Use ECS execute-command to run ls in the container
            # Note: Wrap command in bash -c for proper execution
            ls_command = f"ls -1 {container_path}"
            # Escape single quotes in command for bash -c
            escaped_command = ls_command.replace("'", "'\\''")
            exec_cmd = [
                "aws", "ecs", "execute-command",
                "--cluster", self.cluster_name,
                "--task", self.task_arn,
                "--container", "sandbox",
                "--command", f"/bin/bash -c '{escaped_command}'",
                "--interactive",
                "--region", self.region,
            ]

            logger.debug(f"[AWSRuntime] Running command: {' '.join(exec_cmd)}")

            # Use Popen with stdout=PIPE (same approach as claude_code_edit)
            process = subprocess.Popen(
                exec_cmd,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
            )

            # Wait for process to complete with timeout
            try:
                stdout, stderr = process.communicate(timeout=30)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()
                logger.error("[AWSRuntime] Timeout listing directory")
                return []

            if process.returncode != 0:
                # Log full error for debugging
                logger.warning(
                    f"[AWSRuntime] ls command failed (rc={process.returncode}): "
                    f"stderr={stderr[:1000]}, stdout={stdout[:200]}"
                )
                return []

            # Filter out ECS Exec session messages
            filtered_output = _filter_ecs_exec_output(stdout)

            # Parse ls output - each line is a file/directory name
            entries = []
            for line in filtered_output.split("\n"):
                name = line.strip()
                # Skip empty names, ., .., and any Session Manager related messages
                if not name or name in (".", ".."):
                    continue
                # Extra filtering for any remaining Session Manager messages
                if name.startswith("The Session Manager plugin") or name.startswith("Starting session"):
                    continue
                # Filter out ls error messages that might appear in output
                if name.startswith("ls: cannot access") or "Not a directory" in name or "No such file" in name:
                    continue
                # Filter out lines that look like error messages
                if "/" in name and ("cannot access" in name or "Not a directory" in name):
                    continue
                entries.append(name)

            logger.info(f"[AWSRuntime] list_directory({path}): found {len(entries)} entries")
            return entries

        except Exception as e:
            logger.error(f"[AWSRuntime] Error listing directory {path}: {e}")
            return []

    def execute_command(
        self,
        command: str,
        timeout: int | None = None,
        working_dir: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command in the sandbox container.

        Uses ECS Exec with PTY to run commands in the running task.
        AWS ECS Exec only supports interactive mode which requires a TTY.

        Args:
            command: Command to execute.
            timeout: Command timeout in seconds.
            working_dir: Working directory (relative to workspace or absolute).

        Returns:
            `dict`: Result with success, output, error keys.
        """
        if not self.task_arn:
            return {
                "success": False,
                "output": "",
                "error": "Task not running",
            }

        try:
            import subprocess

            # Build command with working directory if specified
            if working_dir:
                # Handle relative or absolute paths
                if working_dir.startswith("/"):
                    work_path = working_dir
                else:
                    work_path = f"{self.workspace_dir}/{working_dir}"
                full_command = f"cd {work_path} && {command}"
            else:
                full_command = f"cd {self.workspace_dir} && {command}"

            # Append exit code capture - ECS Exec doesn't pass container command's exit code,
            # so we capture it manually and parse from output
            exit_code_marker = "__ECS_EXIT_CODE__"
            full_command = f"{full_command}; echo {exit_code_marker}=$?"

            # Use AWS CLI for ECS Exec (boto3 doesn't support interactive exec well)
            # Note: Wrap command in bash -c for proper execution
            # Escape single quotes in command for bash -c
            escaped_command = full_command.replace("'", "'\\''")
            exec_cmd = [
                "aws", "ecs", "execute-command",
                "--cluster", self.cluster_name,
                "--task", self.task_arn,
                "--container", "sandbox",
                "--command", f"/bin/bash -c '{escaped_command}'",
                "--interactive",
                "--region", self.region,
            ]

            # Use PTY to simulate terminal (required for ECS Exec interactive mode)
            # AWS ECS Exec only works with TTY, subprocess.run() without PTY causes
            # "Cannot perform start session: EOF" error
            master, slave = pty.openpty()

            proc = subprocess.Popen(
                exec_cmd,
                stdin=slave,
                stdout=slave,
                stderr=slave,
                preexec_fn=os.setsid,
            )

            os.close(slave)

            output_chunks = []
            cmd_timeout = timeout or self.timeout
            start_time = time.time()

            while proc.poll() is None and (time.time() - start_time) < cmd_timeout:
                r, _, _ = select.select([master], [], [], 0.5)
                if r:
                    try:
                        data = os.read(master, 4096)
                        if data:
                            output_chunks.append(data.decode("utf-8", errors="replace"))
                    except OSError:
                        break

            # Check if process is still running after timeout
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()

            os.close(master)

            raw_output = "".join(output_chunks)
            filtered_output = _filter_ecs_exec_output(raw_output)

            # Parse the actual exit code from output (ECS Exec doesn't pass it)
            import re
            exit_code_match = re.search(rf"{exit_code_marker}=(\d+)", filtered_output)
            if exit_code_match:
                actual_exit_code = int(exit_code_match.group(1))
                # Remove the exit code marker line from output
                filtered_output = re.sub(
                    rf"\n?{exit_code_marker}=\d+\s*$", "", filtered_output
                ).strip()
            else:
                # Fallback to process return code if marker not found
                actual_exit_code = proc.returncode or 0

            return {
                "success": actual_exit_code == 0,
                "output": filtered_output,
                "error": "" if actual_exit_code == 0 else f"Exit code: {actual_exit_code}",
            }

        except Exception as e:
            logger.error(f"[AWSRuntime] execute_command error: {e}")
            return {
                "success": False,
                "output": "",
                "error": str(e),
            }

    async def exec(self, cmd: str) -> dict[str, Any]:
        """Execute command in container (async version for GitWorktreeMixin).

        This wraps execute_command() to provide the async interface required
        by GitWorktreeMixin for git operations.

        Args:
            cmd: Command to execute in the container.

        Returns:
            `dict`: Result with 'success', 'output', 'error' keys.
        """
        # Run synchronous execute_command in thread pool to avoid blocking
        loop = asyncio.get_event_loop()
        result = await loop.run_in_executor(None, self.execute_command, cmd)
        return result

    def execute_setup_commands(self, commands: list[str]) -> list[dict[str, Any]]:
        """Execute multiple setup commands.

        Args:
            commands: List of commands to execute.

        Returns:
            `list[dict]`: Results for each command.
        """
        results = []
        for cmd in commands:
            result = self.execute_command(cmd)
            results.append(result)
            if result["returncode"] != 0:
                logger.warning(f"[AWSRuntime] Setup command failed: {cmd}")
                break
        return results

    def _get_subnets(self) -> list[str]:
        """Get VPC subnets for the task.

        Returns:
            `list[str]`: List of subnet IDs.
        """
        # Read from environment or use hardcoded defaults for HiveCore VPC
        subnets = os.getenv("ECS_SUBNETS", "").split(",")
        if not subnets or subnets == [""]:
            # Default: HiveCore VPC subnets in ap-northeast-1
            subnets = [
                "subnet-02500862d92432bb2",  # ap-northeast-1a
                "subnet-0078bf20f1aa30f5d",  # ap-northeast-1c
            ]
        return subnets

    def _get_security_groups(self) -> list[str]:
        """Get security groups for the task.

        Returns:
            `list[str]`: List of security group IDs.
        """
        sgs = os.getenv("ECS_SECURITY_GROUPS", "").split(",")
        if not sgs or sgs == [""]:
            # Default: HiveCore ECS security group
            sgs = ["<REDACTED_SG_ID>"]  # hivecore-ecs-sg
        return sgs

    def _cleanup_s3_files(self) -> None:
        """Cleanup S3 files for this execution."""
        try:
            # List and delete all objects with this prefix
            prefix = f"{self.s3_prefix}/"
            response = self.s3_client.list_objects_v2(
                Bucket=self.s3_bucket,
                Prefix=prefix,
            )

            if response.get("Contents"):
                objects = [{"Key": obj["Key"]} for obj in response["Contents"]]
                self.s3_client.delete_objects(
                    Bucket=self.s3_bucket,
                    Delete={"Objects": objects},
                )
                logger.info(f"[AWSRuntime] Cleaned up {len(objects)} S3 objects")

        except Exception as e:
            logger.warning(f"[AWSRuntime] Error cleaning up S3: {e}")

    def __enter__(self) -> "AWSRuntimeWorkspace":
        """Context manager entry."""
        return self

    def __exit__(self, exc_type, exc_val, exc_tb) -> None:
        """Context manager exit."""
        import asyncio
        asyncio.get_event_loop().run_until_complete(self.stop())


__all__ = ["AWSRuntimeWorkspace"]
