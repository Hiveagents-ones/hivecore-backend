# -*- coding: utf-8 -*-
"""ECS Agent Launcher — start/stop A2A Agent containers in Fargate.

Each Agent runs as an independent ECS Task with an A2A Server on port 8000.
The Orchestrator communicates with agents via A2A protocol over HTTP.
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# ---------------------------------------------------------------------------
# Configuration defaults (from environment or Django settings)
# ---------------------------------------------------------------------------
ECS_CLUSTER = os.environ.get("ECS_CLUSTER", "hivecore-cluster")
ECS_AGENT_TASK_DEF = os.environ.get("ECS_AGENT_TASK_DEF", "hivecore-agent")
ECS_REGION = os.environ.get("AWS_DEFAULT_REGION", "ap-northeast-1")

_DEFAULT_SUBNETS = ["subnet-02500862d92432bb2", "subnet-0078bf20f1aa30f5d"]
_DEFAULT_SECURITY_GROUPS = ["<REDACTED_SG_ID>"]

ECS_SUBNETS = [s for s in os.environ.get("ECS_SUBNETS", "").split(",") if s] or _DEFAULT_SUBNETS
ECS_SECURITY_GROUPS = [s for s in os.environ.get("ECS_SECURITY_GROUPS", "").split(",") if s] or _DEFAULT_SECURITY_GROUPS
AGENT_HEALTH_TIMEOUT = int(os.environ.get("AGENT_HEALTH_TIMEOUT", "120"))


@dataclass
class AgentInstance:
    """Tracks a running A2A Agent ECS Task."""

    agent_id: str
    role: str
    task_arn: str = ""
    url: str = ""
    private_ip: str = ""
    status: str = "pending"  # pending, running, stopped, failed
    launched_at: float = field(default_factory=time.time)


class ECSAgentLauncher:
    """Launch and manage A2A Agent containers in ECS Fargate.

    Args:
        cluster: ECS cluster name.
        task_definition: ECS task definition family name.
        region: AWS region.
        subnets: VPC subnet IDs for awsvpc networking.
        security_groups: Security group IDs.
    """

    def __init__(
        self,
        cluster: str = ECS_CLUSTER,
        task_definition: str = ECS_AGENT_TASK_DEF,
        region: str = ECS_REGION,
        subnets: list[str] | None = None,
        security_groups: list[str] | None = None,
    ) -> None:
        self.cluster = cluster
        self.task_definition = task_definition
        self.region = region
        self.subnets = [s for s in (subnets or ECS_SUBNETS) if s]
        self.security_groups = [s for s in (security_groups or ECS_SECURITY_GROUPS) if s]
        self._ecs_client = None

    @property
    def ecs(self):
        """Lazy boto3 ECS client."""
        if self._ecs_client is None:
            import boto3
            self._ecs_client = boto3.client("ecs", region_name=self.region)
        return self._ecs_client

    # ------------------------------------------------------------------
    # Launch
    # ------------------------------------------------------------------

    async def launch_agent(
        self,
        agent_id: str,
        role: str,
        system_prompt: str,
        *,
        skills_json: str = "[]",
        anthropic_api_key: str = "",
        anthropic_base_url: str = "",
        anthropic_auth_token: str = "",
        model: str = "",
        max_turns: int = 30,
        mcp_config: dict | None = None,
        execution_id: str = "",
        tenant_id: str = "",
    ) -> AgentInstance:
        """Start a single A2A Agent as an ECS Fargate task.

        Args:
            agent_id: Unique identifier for this agent instance.
            role: Agent role (e.g. "backend", "frontend").
            system_prompt: System prompt for Claude Code.
            skills_json: JSON string of agent skills.
            anthropic_api_key: API key for Claude Code CLI.
            anthropic_base_url: Optional LLM base URL override.
            anthropic_auth_token: Optional auth token (OpenRouter).
            model: Optional model override.
            max_turns: Max ReAct turns.
            mcp_config: Optional MCP server configuration dict.
            execution_id: Execution round ID for tagging.
            tenant_id: Tenant ID for tagging.

        Returns:
            AgentInstance with task_arn and url populated.
        """
        instance = AgentInstance(agent_id=agent_id, role=role)

        env_overrides = [
            {"name": "AGENT_ROLE", "value": role},
            {"name": "AGENT_SYSTEM_PROMPT", "value": system_prompt},
            {"name": "AGENT_SKILLS_JSON", "value": skills_json},
            {"name": "CLAUDE_CODE_MAX_TURNS", "value": str(max_turns)},
        ]

        if anthropic_api_key:
            env_overrides.append(
                {"name": "ANTHROPIC_API_KEY", "value": anthropic_api_key}
            )
        if anthropic_base_url:
            env_overrides.append(
                {"name": "ANTHROPIC_BASE_URL", "value": anthropic_base_url}
            )
        if anthropic_auth_token:
            env_overrides.append(
                {"name": "ANTHROPIC_AUTH_TOKEN", "value": anthropic_auth_token}
            )
        env_overrides.append({"name": "HIVECORE_PEER_PUSH", "value": os.environ.get("HIVECORE_PEER_PUSH", "1")})
        if model:
            env_overrides.append({"name": "CLAUDE_CODE_MODEL", "value": model})
        if mcp_config:
            env_overrides.append(
                {"name": "MCP_CONFIG", "value": json.dumps(mcp_config)}
            )

        try:
            response = await asyncio.to_thread(
                self.ecs.run_task,
                cluster=self.cluster,
                taskDefinition=self.task_definition,
                launchType="FARGATE",
                count=1,
                networkConfiguration={
                    "awsvpcConfiguration": {
                        "subnets": self.subnets,
                        "securityGroups": self.security_groups,
                        "assignPublicIp": "ENABLED",
                    }
                },
                overrides={
                    "containerOverrides": [
                        {
                            "name": "agent",
                            "environment": env_overrides,
                        }
                    ],
                },
                tags=[
                    {"key": "agent_id", "value": agent_id},
                    {"key": "agent_role", "value": role},
                    {"key": "execution_id", "value": execution_id},
                    {"key": "tenant_id", "value": tenant_id},
                ],
            )

            tasks = response.get("tasks", [])
            if not tasks:
                failures = response.get("failures", [])
                reason = failures[0]["reason"] if failures else "Unknown"
                logger.error(
                    "[%s] ECS run_task failed: %s", agent_id, reason
                )
                instance.status = "failed"
                return instance

            instance.task_arn = tasks[0]["taskArn"]
            instance.status = "pending"
            logger.info(
                "[%s] ECS task launched: %s", agent_id, instance.task_arn
            )

        except Exception:
            logger.exception("[%s] Failed to launch ECS task", agent_id)
            instance.status = "failed"

        return instance

    async def launch_agents(
        self,
        configs: list[dict[str, Any]],
        **common_kwargs,
    ) -> list[AgentInstance]:
        """Launch multiple agents concurrently.

        Args:
            configs: List of dicts, each containing at least
                     {agent_id, role, system_prompt, ...}.
            **common_kwargs: Common kwargs applied to all agents
                            (e.g. anthropic_api_key, execution_id).

        Returns:
            List of AgentInstance objects.
        """
        coros = []
        for cfg in configs:
            merged = {**common_kwargs, **cfg}
            coros.append(
                self.launch_agent(
                    agent_id=merged.pop("agent_id"),
                    role=merged.pop("role"),
                    system_prompt=merged.pop("system_prompt", ""),
                    **merged,
                )
            )
        return await asyncio.gather(*coros)

    # ------------------------------------------------------------------
    # Wait for agent readiness
    # ------------------------------------------------------------------

    async def wait_for_agent(
        self,
        instance: AgentInstance,
        timeout: int = AGENT_HEALTH_TIMEOUT,
    ) -> bool:
        """Wait until agent's A2A server is healthy.

        Polls ECS for task IP, then checks /health endpoint.

        Args:
            instance: AgentInstance to wait for.
            timeout: Max seconds to wait.

        Returns:
            True if agent is ready, False on timeout/failure.
        """
        start = time.time()

        # Phase 1: Wait for ECS task to be RUNNING and get IP
        while time.time() - start < timeout:
            try:
                desc = await asyncio.to_thread(
                    self.ecs.describe_tasks,
                    cluster=self.cluster,
                    tasks=[instance.task_arn],
                )
                tasks = desc.get("tasks", [])
                if not tasks:
                    await asyncio.sleep(2)
                    continue

                task = tasks[0]
                status = task.get("lastStatus", "")

                if status == "STOPPED":
                    logger.error(
                        "[%s] ECS task stopped: %s",
                        instance.agent_id,
                        task.get("stoppedReason", "unknown"),
                    )
                    instance.status = "failed"
                    return False

                if status == "RUNNING" and not instance.private_ip:
                    # Extract private IP from ENI attachment
                    for attachment in task.get("attachments", []):
                        if attachment.get("type") == "ElasticNetworkInterface":
                            for detail in attachment.get("details", []):
                                if detail.get("name") == "privateIPv4Address":
                                    instance.private_ip = detail["value"]
                                    instance.url = (
                                        f"http://{instance.private_ip}:8000"
                                    )
                                    break

                if instance.url:
                    break

            except Exception:
                logger.debug(
                    "[%s] describe_tasks error, retrying...",
                    instance.agent_id,
                )

            await asyncio.sleep(3)

        if not instance.url:
            logger.error(
                "[%s] Timed out waiting for ECS task IP", instance.agent_id
            )
            instance.status = "failed"
            return False

        # Phase 2: Wait for A2A health endpoint
        import httpx

        async with httpx.AsyncClient(timeout=5) as client:
            while time.time() - start < timeout:
                try:
                    resp = await client.get(f"{instance.url}/health")
                    if resp.status_code == 200:
                        instance.status = "running"
                        logger.info(
                            "[%s] Agent ready at %s (%.1fs)",
                            instance.agent_id,
                            instance.url,
                            time.time() - start,
                        )
                        return True
                except (httpx.ConnectError, httpx.ReadTimeout):
                    pass
                await asyncio.sleep(2)

        logger.error(
            "[%s] Agent health check timed out at %s",
            instance.agent_id,
            instance.url,
        )
        instance.status = "failed"
        return False

    async def wait_for_agents(
        self,
        instances: list[AgentInstance],
        timeout: int = AGENT_HEALTH_TIMEOUT,
    ) -> list[AgentInstance]:
        """Wait for multiple agents to become ready.

        Returns only the agents that are ready.
        """
        results = await asyncio.gather(
            *(self.wait_for_agent(inst, timeout) for inst in instances),
            return_exceptions=True,
        )
        ready = []
        for inst, ok in zip(instances, results):
            if ok is True:
                ready.append(inst)
            else:
                logger.warning(
                    "[%s] Agent not ready: %s", inst.agent_id, ok
                )
        return ready

    # ------------------------------------------------------------------
    # Stop
    # ------------------------------------------------------------------

    async def stop_agent(self, instance: AgentInstance) -> None:
        """Stop an ECS Agent task."""
        if not instance.task_arn:
            return
        try:
            await asyncio.to_thread(
                self.ecs.stop_task,
                cluster=self.cluster,
                task=instance.task_arn,
                reason=f"Orchestrator: agent {instance.agent_id} task complete",
            )
            instance.status = "stopped"
            logger.info("[%s] ECS task stopped", instance.agent_id)
        except Exception:
            logger.exception(
                "[%s] Failed to stop ECS task", instance.agent_id
            )

    async def stop_all(self, instances: list[AgentInstance]) -> None:
        """Stop all agent ECS tasks."""
        await asyncio.gather(
            *(self.stop_agent(inst) for inst in instances),
            return_exceptions=True,
        )
