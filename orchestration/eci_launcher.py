# -*- coding: utf-8 -*-
"""ECI Agent Launcher — start/stop A2A Agent containers in Aliyun ECI.

Each Agent runs as an independent ECI ContainerGroup with an A2A Server
on port 8000.  The Orchestrator communicates with agents via A2A protocol
over HTTP.

This module mirrors the interface of :mod:`ecs_launcher` but targets
Alibaba Cloud Elastic Container Instances instead of AWS ECS Fargate.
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
# Configuration defaults (from environment)
# ---------------------------------------------------------------------------
ECI_REGION = os.environ.get("ECI_REGION", "cn-hangzhou")
ECI_CONTAINER_REGISTRY = os.environ.get(
    "ECI_CONTAINER_REGISTRY",
    "hivecore-registry.cn-hangzhou.cr.aliyuncs.com/hivecore",
)
ECI_AGENT_IMAGE = os.environ.get("ECI_AGENT_IMAGE", "agent:latest")

_DEFAULT_VSWITCH_IDS: list[str] = []
_DEFAULT_SECURITY_GROUP_ID = ""

ECI_VSWITCH_IDS = (
    [s for s in os.environ.get("ECI_VSWITCH_IDS", "").split(",") if s]
    or _DEFAULT_VSWITCH_IDS
)
ECI_SECURITY_GROUP_ID = os.environ.get(
    "ECI_SECURITY_GROUP_ID", _DEFAULT_SECURITY_GROUP_ID
)
AGENT_HEALTH_TIMEOUT = int(os.environ.get("AGENT_HEALTH_TIMEOUT", "120"))


@dataclass
class AgentInstance:
    """Tracks a running A2A Agent ECI ContainerGroup."""

    agent_id: str
    role: str
    container_group_id: str = ""
    url: str = ""
    eip_address: str = ""
    status: str = "pending"  # pending, running, stopped, failed
    launched_at: float = field(default_factory=time.time)
    # v147 — architecture string written into ExecutionRound.ecs_context.
    # ``"a2a-multi-container-eci"`` when the ContainerGroup runs the
    # orchestrator + N agent sidecars (default for any project with
    # team_members), ``"a2a-single-container-eci"`` when the launcher
    # falls back to a single orchestrator-only container.
    architecture: str = "a2a-single-container-eci"
    # Total resources allocated to the ContainerGroup. Persisted into
    # ExecutionRound.ecs_context so _deduct_ecs_cost can price the
    # actual deployed shape (orchestrator + N agents) rather than a
    # hard-coded profile.
    total_vcpu: float = 0.0
    total_memory_gb: float = 0.0

    # Alias so callers that reference ``task_arn`` (ECS convention) still work.
    @property
    def task_arn(self) -> str:
        """Backward-compatible alias for container_group_id."""
        return self.container_group_id


class ECIAgentLauncher:
    """Launch and manage A2A Agent containers in Aliyun ECI.

    Args:
        region: Aliyun region ID.
        vswitch_ids: VSwitch IDs for VPC networking.
        security_group_id: Security group ID.
        container_registry: Container image registry prefix.
    """

    def __init__(
        self,
        region: str = ECI_REGION,
        vswitch_ids: list[str] | None = None,
        security_group_id: str = ECI_SECURITY_GROUP_ID,
        container_registry: str = ECI_CONTAINER_REGISTRY,
    ) -> None:
        self.region = region
        self.vswitch_ids = [s for s in (vswitch_ids or ECI_VSWITCH_IDS) if s]
        self.security_group_id = security_group_id
        self.container_registry = container_registry
        self._eci_client = None

    @property
    def eci(self):
        """Lazy Aliyun ECI client."""
        if self._eci_client is None:
            from alibabacloud_eci20180808.client import Client
            from alibabacloud_tea_openapi.models import Config

            config = Config(
                access_key_id=os.getenv("ALIBABA_CLOUD_ACCESS_KEY_ID", ""),
                access_key_secret=os.getenv(
                    "ALIBABA_CLOUD_ACCESS_KEY_SECRET", ""
                ),
                region_id=self.region,
            )
            self._eci_client = Client(config)
        return self._eci_client

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _build_image_url(self) -> str:
        """Build full container image URL from registry + image tag."""
        return f"{self.container_registry}/{ECI_AGENT_IMAGE}"

    @staticmethod
    def _env_list(pairs: list[tuple[str, str]]):
        """Build ECI EnvironmentVar list from key/value tuples.

        Returns:
            List of EnvironmentVar model instances.
        """
        from alibabacloud_eci20180808.models import (
            CreateContainerGroupRequestContainerEnvironmentVar as EnvVar,
        )

        return [EnvVar(key=k, value=v) for k, v in pairs if v]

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
        """Start a single A2A Agent as an ECI ContainerGroup.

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
            AgentInstance with container_group_id and url populated.
        """
        from alibabacloud_eci20180808.models import (
            CreateContainerGroupRequest,
            CreateContainerGroupRequestContainer,
            CreateContainerGroupRequestContainerPort as ContainerPort,
        )

        instance = AgentInstance(agent_id=agent_id, role=role)

        env_pairs: list[tuple[str, str]] = [
            ("AGENT_ROLE", role),
            # P3 user-gate: claude_runner._build_mcp_config registers the
            # user-gate MCP server (request_confirmation) only when
            # AGENT_ID is present. Without it the sidecar agent has no
            # confirmation tool at all — project 800 r1-r4 could never
            # call it and the plan critic was factually right when it
            # said the tool did not exist.
            ("AGENT_ID", agent_id),
            ("AGENT_SYSTEM_PROMPT", system_prompt),
            ("AGENT_SKILLS_JSON", skills_json),
            ("CLAUDE_CODE_MAX_TURNS", str(max_turns)),
        ]

        if anthropic_api_key:
            env_pairs.append(("ANTHROPIC_API_KEY", anthropic_api_key))
        if anthropic_base_url:
            env_pairs.append(("ANTHROPIC_BASE_URL", anthropic_base_url))
        if anthropic_auth_token:
            env_pairs.append(("ANTHROPIC_AUTH_TOKEN", anthropic_auth_token))
        env_pairs.append(("HIVECORE_PEER_PUSH", os.environ.get("HIVECORE_PEER_PUSH", "1")))
        if model:
            env_pairs.append(("CLAUDE_CODE_MODEL", model))
        if mcp_config:
            env_pairs.append(("MCP_CONFIG", json.dumps(mcp_config)))

        container_name = f"agent-{agent_id}"
        container = CreateContainerGroupRequestContainer(
            name=container_name,
            image=self._build_image_url(),
            image_pull_policy="Always",
            port=[ContainerPort(port=8000, protocol="TCP")],
            environment_var=self._env_list(env_pairs),
            cpu=2.0,
            memory=4.0,
        )

        # Pick a VSwitch round-robin style (simple hash).
        vswitch_id = (
            self.vswitch_ids[hash(agent_id) % len(self.vswitch_ids)]
            if self.vswitch_ids
            else ""
        )

        tags = [
            {"Key": "agent_id", "Value": agent_id},
            {"Key": "agent_role", "Value": role},
            {"Key": "execution_id", "Value": execution_id},
            {"Key": "tenant_id", "Value": tenant_id},
            {"Key": "hivecore_env", "Value": "production"},
        ]

        request = CreateContainerGroupRequest(
            region_id=self.region,
            container_group_name=f"hivecore-agent-{agent_id[:12]}",
            container=[container],
            security_group_id=self.security_group_id,
            v_switch_id=vswitch_id,
            auto_create_eip=False,  # Use VPC NAT Gateway for outbound
            tag=tags,
            restart_policy="Never",
        )

        try:
            response = await asyncio.to_thread(
                self.eci.create_container_group, request
            )
            container_group_id = response.body.container_group_id
            if not container_group_id:
                logger.error(
                    "[%s] ECI CreateContainerGroup returned no ID", agent_id
                )
                instance.status = "failed"
                return instance

            instance.container_group_id = container_group_id
            instance.status = "pending"
            logger.info(
                "[%s] ECI ContainerGroup created: %s",
                agent_id,
                container_group_id,
            )

        except Exception:
            logger.exception(
                "[%s] Failed to create ECI ContainerGroup", agent_id
            )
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

        Polls ECI DescribeContainerGroups for status and EIP, then checks
        the /health endpoint.

        Args:
            instance: AgentInstance to wait for.
            timeout: Max seconds to wait.

        Returns:
            True if agent is ready, False on timeout/failure.
        """
        from alibabacloud_eci20180808.models import (
            DescribeContainerGroupsRequest,
        )

        start = time.time()

        # Phase 1: Wait for ContainerGroup to be Running and get EIP
        while time.time() - start < timeout:
            try:
                request = DescribeContainerGroupsRequest(
                    region_id=self.region,
                    container_group_ids=json.dumps(
                        [instance.container_group_id]
                    ),
                )
                desc = await asyncio.to_thread(
                    self.eci.describe_container_groups, request
                )
                groups = desc.body.container_groups or []
                if not groups:
                    await asyncio.sleep(2)
                    continue

                group = groups[0]
                status = group.status

                if status == "Failed":
                    events = getattr(group, "events", []) or []
                    reason = events[-1].message if events else "unknown"
                    logger.error(
                        "[%s] ECI ContainerGroup failed: %s",
                        instance.agent_id,
                        reason,
                    )
                    instance.status = "failed"
                    return False

                if status in ("Succeeded", "Expired"):
                    logger.error(
                        "[%s] ECI ContainerGroup ended with status: %s",
                        instance.agent_id,
                        status,
                    )
                    instance.status = "failed"
                    return False

                if status == "Running" and not instance.url:
                    # Prefer intranet IP (VPC) — no EIP needed
                    # when NAT Gateway handles outbound traffic.
                    intranet_ip = getattr(group, "intranet_ip", "")
                    internet_ip = getattr(group, "internet_ip", "")
                    chosen_ip = intranet_ip or internet_ip
                    if chosen_ip:
                        instance.eip_address = chosen_ip
                        instance.url = f"http://{chosen_ip}:8000"

                if instance.url:
                    break

            except Exception:
                logger.debug(
                    "[%s] DescribeContainerGroups error, retrying...",
                    instance.agent_id,
                )

            await asyncio.sleep(3)

        if not instance.url:
            logger.error(
                "[%s] Timed out waiting for ECI ContainerGroup IP",
                instance.agent_id,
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
        """Stop (delete) an ECI ContainerGroup."""
        if not instance.container_group_id:
            return
        try:
            from alibabacloud_eci20180808.models import (
                DeleteContainerGroupRequest,
            )

            request = DeleteContainerGroupRequest(
                region_id=self.region,
                container_group_id=instance.container_group_id,
            )
            await asyncio.to_thread(
                self.eci.delete_container_group, request
            )
            instance.status = "stopped"
            logger.info("[%s] ECI ContainerGroup deleted", instance.agent_id)
        except Exception:
            logger.exception(
                "[%s] Failed to delete ECI ContainerGroup",
                instance.agent_id,
            )

    async def stop_all(self, instances: list[AgentInstance]) -> None:
        """Stop all agent ECI ContainerGroups."""
        await asyncio.gather(
            *(self.stop_agent(inst) for inst in instances),
            return_exceptions=True,
        )


# ---------------------------------------------------------------------------
# Factory
# ---------------------------------------------------------------------------


def get_container_launcher():
    """Get container launcher based on CLOUD_PROVIDER setting.

    Returns:
        An ``ECIAgentLauncher`` (Aliyun) or ``ECSAgentLauncher`` (AWS)
        depending on the ``CLOUD_PROVIDER`` environment variable.
    """
    provider = os.environ.get("CLOUD_PROVIDER", "local")
    if provider == "aliyun":
        return ECIAgentLauncher()
    else:
        from .ecs_launcher import ECSAgentLauncher

        return ECSAgentLauncher()
