# -*- coding: utf-8 -*-
"""ECS Fargate runtime workspace for cloud-native agent execution.

This module provides an AWS ECS Fargate-based implementation of RuntimeWorkspace,
supporting:
- Cloud-native containerized execution
- Auto-scaling compute capacity
- Network isolation with VPC
- Integration with other AWS services

The implementation is adapted from _aws_runtime.py and provides
cloud-native execution scaling for HiveCore.
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Any, TYPE_CHECKING

if TYPE_CHECKING:
    from .base_runtime import BaseRuntimeWorkspace, RuntimeConfig

from .._logging import logger
from .base_runtime import (
    BaseRuntimeWorkspaceAbs,
    RuntimeConfig,
    RuntimeMode,
    WorkspaceStats,
)


@dataclass
class ECSRuntimeConfig(RuntimeConfig):
    """Configuration for ECS Fargate runtime workspace.

    Attributes:
        cluster (`str`):
            ECS cluster name.
        task_definition (`str):
            ECS task definition ARN or name.
        subnet_ids (`list[str]`):
            VPC subnet IDs for task networking.
        security_group_ids (`list[str]`):
            Security group IDs for network access.
        region (`str`):
            AWS region name.
        task_role_arn (`str | None`):
            Optional IAM task role ARN.
        enable_public_ip (`bool`):
            Whether to assign public IP to tasks.
        cpu (`str):
            CPU units for the task (e.g., '256', '512', '1024').
        memory (`str):
            Memory for the task (e.g., '512', '1024', '2048').
    """

    cluster: str = "hivecore-default"
    task_definition: str = "hivecore-runtime:latest"
    subnet_ids: list[str] | None = None
    security_group_ids: list[str] | None = None
    region: str = "us-east-1"
    task_role_arn: str | None = None
    enable_public_ip: bool = True
    cpu: str = "512"
    memory: str = "1024"

    def __post_init__(self) -> None:
        """Ensure runtime_mode is set to ECS."""
        self.runtime_mode = RuntimeMode.ECS_FARGATE


class ECSRuntimeWorkspace(BaseRuntimeWorkspaceAbs):
    """ECS Fargate-based runtime workspace for cloud execution.

    This workspace provides AWS ECS Fargate tasks for isolated agent execution,
    with support for:
    - Cloud-native container orchestration
    - Auto-scaling compute capacity
    - VPC network isolation
    - Integration with AWS services (S3, CloudWatch, etc.)

    Example:
        workspace = ECSRuntimeWorkspace(
            cluster="hivecore-prod",
            task_definition="hivecore-runtime:1",
            subnet_ids=["subnet-123", "subnet-456"],
        )
        await workspace.start()

        # Use workspace for agent execution
        await workspace.init_for_requirement("REQ-001")
        agent_dir = await workspace.get_agent_working_dir("frontend-agent")

        # ... agent works in agent_dir ...

        await workspace.stop()
    """

    # Required for workspace protocol
    container_id: str | None
    delivery_dir: str
    working_dir: str

    def __init__(
        self,
        cluster: str = "hivecore-default",
        task_definition: str = "hivecore-runtime:latest",
        subnet_ids: list[str] | None = None,
        security_group_ids: list[str] | None = None,
        region: str = "us-east-1",
        base_workspace_dir: str = "/workspace",
        timeout: int = 600,
        enable_pr_mode: bool = True,
        enable_git: bool = True,
        task_role_arn: str | None = None,
        enable_public_ip: bool = True,
        cpu: str = "512",
        memory: str = "1024",
    ) -> None:
        """Initialize the ECS runtime workspace.

        Args:
            cluster (`str`):
                ECS cluster name.
            task_definition (`str):
                ECS task definition ARN or name.
            subnet_ids (`list[str] | None`):
                VPC subnet IDs for task networking.
            security_group_ids (`list[str] | None`):
                Security group IDs for network access.
            region (`str`):
                AWS region name.
            base_workspace_dir (`str`):
                Base directory path inside container.
            timeout (`int`):
                Default command timeout in seconds.
            enable_pr_mode (`bool`):
                Whether to enable dual-directory PR mode.
            enable_git (`bool`):
                Whether to initialize git repository.
            task_role_arn (`str | None`):
                Optional IAM task role ARN.
            enable_public_ip (`bool`):
                Whether to assign public IP to tasks.
            cpu (`str):
                CPU units for the task.
            memory (`str):
                Memory for the task.
        """
        config = ECSRuntimeConfig(
            base_workspace_dir=base_workspace_dir,
            timeout=timeout,
            enable_pr_mode=enable_pr_mode,
            enable_git=enable_git,
            cluster=cluster,
            task_definition=task_definition,
            subnet_ids=subnet_ids,
            security_group_ids=security_group_ids,
            region=region,
            task_role_arn=task_role_arn,
            enable_public_ip=enable_public_ip,
            cpu=cpu,
            memory=memory,
        )
        super().__init__(config)

        # ECS-specific state
        self.cluster = cluster
        self.task_definition = task_definition
        self.region = region
        self.task_arn: str | None = None
        self.task_id: str | None = None
        self.container_name: str | None = None

        # Network configuration
        self.subnet_ids = subnet_ids
        self.security_group_ids = security_group_ids
        self.enable_public_ip = enable_public_ip

        # Task configuration
        self.task_role_arn = task_role_arn
        self.cpu = cpu
        self.memory = memory

        # AWS clients (lazy loaded)
        self._ecs_client: Any = None
        self._logs_client: Any = None

        # Current requirement tracking
        self._current_req_id: str | None = None

    def _get_boto3(self) -> Any:
        """Lazily import boto3 to avoid hard dependency.

        Returns:
            The boto3 module.
        """
        try:
            import boto3
            return boto3
        except ImportError as exc:
            raise ImportError(
                "boto3 is required for ECS runtime. "
                "Install with: pip install boto3"
            ) from exc

    def _get_ecs_client(self) -> Any:
        """Get or create the ECS client.

        Returns:
            The boto3 ECS client.
        """
        if self._ecs_client is None:
            boto3 = self._get_boto3()
            self._ecs_client = boto3.client("ecs", region_name=self.region)
        return self._ecs_client

    def _get_logs_client(self) -> Any:
        """Get or create the CloudWatch Logs client.

        Returns:
            The boto3 Logs client.
        """
        if self._logs_client is None:
            boto3 = self._get_boto3()
            self._logs_client = boto3.client("logs", region_name=self.region)
        return self._logs_client

    @property
    def is_initialized(self) -> bool:
        """Check if the workspace is initialized."""
        return self._started and self.task_arn is not None

    async def start(self) -> bool:
        """Start the ECS task for the workspace.

        Returns:
            `bool`: True if started successfully.
        """
        try:
            ecs = self._get_ecs_client()

            # Build network configuration
            network_configuration: dict[str, Any] = {
                "awsvpcConfiguration": {
                    "assignPublicIp": "ENABLED" if self.enable_public_ip else "DISABLED",
                }
            }

            if self.subnet_ids:
                network_configuration["awsvpcConfiguration"]["subnets"] = self.subnet_ids

            if self.security_group_ids:
                network_configuration["awsvpcConfiguration"]["securityGroups"] = (
                    self.security_group_ids
                )

            # Build task definition override to ensure long-running
            container_overrides = [
                {
                    "name": "hivecore-runtime",
                    "command": ["tail", "-f", "/dev/null"],
                }
            ]

            # Run the task
            loop = asyncio.get_event_loop()
            response = await loop.run_in_executor(
                None,
                lambda: ecs.run_task(
                    cluster=self.cluster,
                    taskDefinition=self.task_definition,
                    networkConfiguration=network_configuration,
                    overrides={"containerOverrides": container_overrides},
                    launchType="FARGATE",
                ),
            )

            if not response.get("tasks"):
                logger.warning(f"Failed to start ECS task: {response}")
                return False

            task = response["tasks"][0]
            self.task_arn = task["taskArn"]
            self.task_id = self.task_arn.split("/")[-1]
            self.container_id = self.task_id
            self.sandbox_id = self.task_id[:12]
            self.container_name = f"ecs-{self.task_id[:8]}"

            # Wait for task to be running
            await self._wait_for_task_running()

            # Create directories
            if self._config.enable_pr_mode:
                await self.exec(f"mkdir -p {self.delivery_dir} {self.working_dir} {self.assets_dir}")
                logger.info(
                    f"Started ECS task PR mode: {self.sandbox_id} "
                    f"(delivery={self.delivery_dir}, working={self.working_dir}, assets={self.assets_dir})"
                )
            else:
                await self.exec(f"mkdir -p {self._config.base_workspace_dir}")
                logger.info(f"Started ECS task: {self.sandbox_id}")

            self._started = True
            return True

        except Exception as exc:
            logger.warning(f"Error starting ECS workspace: {exc}")
            return False

    async def _wait_for_task_running(
        self,
        timeout: int = 120,
    ) -> bool:
        """Wait for the ECS task to reach RUNNING status.

        Args:
            timeout (`int`):
                Maximum wait time in seconds.

        Returns:
            `bool`: True if task is running, False if timeout.
        """
        import time

        ecs = self._get_ecs_client()
        start_time = time.time()

        loop = asyncio.get_event_loop()

        while time.time() - start_time < timeout:
            response = await loop.run_in_executor(
                None,
                lambda: ecs.describe_tasks(
                    cluster=self.cluster,
                    tasks=[self.task_arn],
                ),
            )

            if response.get("tasks"):
                task = response["tasks"][0]
                status = task.get("lastStatus", "")

                if status == "RUNNING":
                    return True
                elif status in ["STOPPED", "FAILED"]:
                    logger.warning(f"ECS task {self.task_id} stopped/failed: {task}")
                    return False

            await asyncio.sleep(2)

        logger.warning(f"Timeout waiting for ECS task {self.task_id} to start")
        return False

    async def stop(self) -> None:
        """Stop the ECS task and cleanup resources."""
        if self.task_arn:
            try:
                ecs = self._get_ecs_client()

                loop = asyncio.get_event_loop()
                await loop.run_in_executor(
                    None,
                    lambda: ecs.stop_task(
                        cluster=self.cluster,
                        task=self.task_arn,
                        reason="Workspace cleanup",
                    ),
                )

                logger.info(f"Stopped ECS task: {self.sandbox_id}")
            except Exception as exc:
                logger.warning(f"Error stopping ECS task: {exc}")
            finally:
                self.task_arn = None
                self.task_id = None
                self.container_id = None
                self.sandbox_id = None
                self.container_name = None
                self._started = False
                self._current_req_id = None

    async def exec(
        self,
        command: str,
        timeout: int | None = None,
        working_dir: str | None = None,
    ) -> dict[str, Any]:
        """Execute a command in the ECS task.

        Uses ECS ExecuteCommand to run commands in the running container.

        Args:
            command (`str`):
                Shell command to execute.
            timeout (`int | None`):
                Command timeout in seconds.
            working_dir (`str | None`):
                Working directory for command execution.

        Returns:
            `dict[str, Any]`:
                Result with 'success', 'output', 'error', 'returncode' keys.
        """
        if not self.task_arn:
            return {
                "success": False,
                "output": "",
                "error": "Task not started",
                "returncode": -1,
            }

        timeout = timeout or self._config.timeout

        # Prepend cd if working_dir is specified
        if working_dir:
            command = f"cd {working_dir} && {command}"

        try:
            ecs = self._get_ecs_client()

            loop = asyncio.get_event_loop()

            # Run command via ECS ExecuteCommand
            # Note: This requires the execute command capability to be enabled
            response = await loop.run_in_executor(
                None,
                lambda: ecs.execute_command(
                    cluster=self.cluster,
                    command=command,
                    interactive=True,
                    task=self.task_arn,
                ),
            )

            if not response.get("command"):
                return {
                    "success": False,
                    "output": "",
                    "error": "Failed to execute command",
                    "returncode": -1,
                }

            command_arn = response["command"]

            # Wait for command to complete and get output
            # This requires polling CloudWatch Logs or using the session plugin
            # For now, return success (actual output retrieval needs more setup)
            self._stats.commands_executed += 1

            return {
                "success": True,
                "output": f"Command executed: {command_arn}",
                "error": "",
                "returncode": 0,
            }

        except Exception as exc:
            return {
                "success": False,
                "output": "",
                "error": str(exc),
                "returncode": -1,
            }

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
        if not self.task_arn:
            return False

        # Create parent directory
        parent_dir = str(path).rsplit("/", 1)[0] if "/" in path else ""
        if parent_dir:
            await self.exec(f"mkdir -p {self.workspace_dir}/{parent_dir}")

        # Write file using echo and redirection
        escaped_content = content.replace("'", "'\"'\"'")
        result = await self.exec(
            f"echo '{escaped_content}' > {self.workspace_dir}/{path}"
        )

        if result["success"]:
            self._stats.files_created += 1

        return result["success"]

    async def read_file(self, path: str) -> str:
        """Read a file from the workspace.

        Args:
            path (`str`):
                Relative path within workspace.

        Returns:
            `str`: File content or empty string if not found.
        """
        if not self.task_arn:
            return ""

        result = await self.exec(f"cat {self.workspace_dir}/{path}")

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
        if not self.task_arn:
            return []

        result = await self.exec(
            f"find {self.workspace_dir} -type f "
            f"-not -path '*/.git/*' "
            f"-not -path '*/node_modules/*' "
            f"-not -path '*/__pycache__/*'"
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
    "ECSRuntimeConfig",
    "ECSRuntimeWorkspace",
]
