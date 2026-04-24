# -*- coding: utf-8 -*-
"""Process Launcher — manage A2A Agent subprocesses inside a single container.

Replaces ECSAgentLauncher for in-container use: instead of launching N ECS
Fargate tasks, we spawn N uvicorn processes on different ports within the
same container. Each process runs the same ``agent_server.main:app`` but
with different environment variables (role, system_prompt, workspace dir).

The orchestrator communicates with them via A2A protocol over localhost.

Usage::

    launcher = ProcessLauncher()
    instances = await launcher.start_agents(agent_configs, workspace_manager=wm)
    ready = await launcher.wait_for_agents(instances)
    # ... use A2A protocol via localhost:800x ...
    await launcher.stop_all(instances)
"""
from __future__ import annotations

import asyncio
import logging
import os
import time
from dataclasses import dataclass, field
from typing import Any

logger = logging.getLogger(__name__)

# Base port; agents get sequential ports starting from this
_BASE_PORT = 48001
_HEALTH_TIMEOUT = 30  # seconds — much faster than ECS (no container startup)


@dataclass
class AgentInstance:
    """Tracks a running A2A Agent subprocess.

    Compatible with ``ecs_launcher.AgentInstance`` so the orchestrator
    can use either launcher transparently.

    Attributes:
        agent_id: Unique identifier.
        role: Agent role (e.g. "backend").
        task_arn: Empty string (not applicable for processes).
        url: HTTP URL for A2A communication (e.g. http://127.0.0.1:8001).
        private_ip: Always 127.0.0.1.
        status: pending, running, stopped, failed.
        port: Port number for this agent's A2A server.
        process: The asyncio subprocess handle.
        workspace_dir: Agent's working directory (worktree path).
    """

    agent_id: str
    role: str
    task_arn: str = ""
    url: str = ""
    private_ip: str = "127.0.0.1"
    status: str = "pending"
    launched_at: float = field(default_factory=time.time)
    port: int = 0
    process: asyncio.subprocess.Process | None = field(
        default=None, repr=False
    )
    workspace_dir: str = ""


class ProcessLauncher:
    """Launch and manage A2A Agent processes inside a container.

    Drop-in replacement for ECSAgentLauncher when running all agents
    in a single container. Agents communicate over localhost.

    Args:
        agent_server_dir: Path to the agent_server package directory.
        base_port: Starting port for agent processes.
        health_timeout: Seconds to wait for agent health check.
    """

    def __init__(
        self,
        agent_server_dir: str = "/opt/agent",
        base_port: int = _BASE_PORT,
        health_timeout: int = _HEALTH_TIMEOUT,
    ) -> None:
        self.agent_server_dir = agent_server_dir
        self.base_port = base_port
        self.health_timeout = health_timeout
        self._next_port = base_port

    # ------------------------------------------------------------------
    # Launch
    # ------------------------------------------------------------------

    async def start_agent(
        self,
        agent_id: str,
        role: str,
        system_prompt: str,
        workspace_dir: str,
        *,
        model: str = "",
        max_turns: int = 0,
        anthropic_api_key: str = "",
        anthropic_base_url: str = "",
        anthropic_auth_token: str = "",
        team_peers: str = "",
        mcp_config: str = "",
        **_extra: Any,
    ) -> AgentInstance:
        """Start a single A2A Agent as a subprocess.

        Args:
            agent_id: Unique identifier.
            role: Agent role name.
            system_prompt: System prompt for Claude Code.
            workspace_dir: Working directory for this agent.
            model: Optional model override.
            max_turns: Max ReAct turns.
            anthropic_api_key: API key for Claude Code CLI.
            anthropic_base_url: Optional LLM base URL override.
            anthropic_auth_token: Optional auth token.
            mcp_config: Per-agent MCP config JSON for ``--mcp-config``.

        Returns:
            AgentInstance with process handle and URL.
        """
        port = self._next_port
        self._next_port += 1

        instance = AgentInstance(
            agent_id=agent_id,
            role=role,
            port=port,
            url=f"http://127.0.0.1:{port}",
            workspace_dir=workspace_dir,
        )

        # Build environment for the agent process
        env = {
            **os.environ,
            "AGENT_ROLE": role,
            "AGENT_SYSTEM_PROMPT": system_prompt,
            "A2A_PORT": str(port),
            "WORKSPACE_DIR": workspace_dir,
            # 0 = no artificial turn limit; rely on idle_timeout
            # for loop prevention.
            "CLAUDE_CODE_MAX_TURNS": "0",
            "CLAUDE_CODE_TASK_TIMEOUT": os.environ.get("CLAUDE_CODE_TASK_TIMEOUT", "1200"),
            "CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC": "1",
        }

        if anthropic_api_key:
            env["ANTHROPIC_API_KEY"] = anthropic_api_key
        if anthropic_base_url:
            env["ANTHROPIC_BASE_URL"] = anthropic_base_url
        if anthropic_auth_token:
            env["ANTHROPIC_AUTH_TOKEN"] = anthropic_auth_token
        env["HIVECORE_PEER_PUSH"] = os.environ.get("HIVECORE_PEER_PUSH", "1")
        if model:
            env["CLAUDE_CODE_MODEL"] = model
        if team_peers:
            env["TEAM_PEERS"] = team_peers
        if mcp_config:
            env["AGENT_MCP_CONFIG"] = mcp_config

        cmd = [
            "python3", "-m", "uvicorn",
            "agent_server.main:app",
            "--host", "127.0.0.1",
            "--port", str(port),
            "--log-level", "info",
            "--app-dir", self.agent_server_dir,
        ]

        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                env=env,
            )
            instance.process = process
            instance.status = "pending"
            logger.info(
                "[%s] Agent process started: pid=%d, port=%d, workspace=%s",
                agent_id, process.pid, port, workspace_dir,
            )

            # Drain stdout/stderr to parent logger so agent logs appear in
            # CloudWatch alongside orchestrator logs.
            asyncio.create_task(
                self._drain_stream(agent_id, process.stderr, "stderr")
            )
            asyncio.create_task(
                self._drain_stream(agent_id, process.stdout, "stdout")
            )
        except Exception:
            logger.exception("[%s] Failed to start agent process", agent_id)
            instance.status = "failed"

        return instance

    @staticmethod
    async def _drain_stream(
        agent_id: str, stream: asyncio.StreamReader, label: str
    ) -> None:
        """Read lines from a subprocess stream and log them."""
        try:
            async for line in stream:
                text = line.decode("utf-8", errors="replace").rstrip()
                if text:
                    logger.info("[%s:%s] %s", agent_id, label, text)
        except Exception:
            pass

    async def start_agents(
        self,
        configs: list[dict[str, Any]],
        **common_kwargs: Any,
    ) -> list[AgentInstance]:
        """Start multiple agent processes concurrently.

        Args:
            configs: List of agent config dicts with at least
                {agent_id, role, system_prompt, workspace_dir}.
            **common_kwargs: Shared kwargs (anthropic_api_key, etc.).

        Returns:
            List of AgentInstance objects.
        """
        coros = []
        for cfg in configs:
            merged = {**common_kwargs, **cfg}
            coros.append(
                self.start_agent(
                    agent_id=merged.pop("agent_id"),
                    role=merged.pop("role"),
                    system_prompt=merged.pop("system_prompt", ""),
                    workspace_dir=merged.pop("workspace_dir", "/workspace"),
                    **merged,
                )
            )
        return await asyncio.gather(*coros)

    # ------------------------------------------------------------------
    # Health check
    # ------------------------------------------------------------------

    async def wait_for_agent(
        self,
        instance: AgentInstance,
        timeout: int | None = None,
    ) -> bool:
        """Wait until an agent's A2A server is healthy.

        Args:
            instance: AgentInstance to check.
            timeout: Max seconds to wait (defaults to self.health_timeout).

        Returns:
            True if agent is ready, False on timeout/failure.
        """
        if instance.status == "failed":
            return False

        timeout = timeout or self.health_timeout
        start = time.time()

        import httpx

        async with httpx.AsyncClient(timeout=5) as client:
            while time.time() - start < timeout:
                # Check if process died
                if instance.process and instance.process.returncode is not None:
                    logger.error(
                        "[%s] Agent process exited with code %d",
                        instance.agent_id, instance.process.returncode,
                    )
                    instance.status = "failed"
                    return False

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

                await asyncio.sleep(0.5)

        logger.error(
            "[%s] Agent health check timed out at %s",
            instance.agent_id, instance.url,
        )
        instance.status = "failed"
        return False

    async def wait_for_agents(
        self,
        instances: list[AgentInstance],
        timeout: int | None = None,
    ) -> list[AgentInstance]:
        """Wait for multiple agents to become ready.

        Returns only agents that are ready.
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
                logger.warning("[%s] Agent not ready: %s", inst.agent_id, ok)
        return ready

    # ------------------------------------------------------------------
    # Stop
    # ------------------------------------------------------------------

    async def stop_agent(self, instance: AgentInstance) -> None:
        """Stop an agent subprocess."""
        if not instance.process:
            return
        if instance.process.returncode is not None:
            instance.status = "stopped"
            return

        try:
            instance.process.terminate()
            try:
                await asyncio.wait_for(instance.process.wait(), timeout=5)
            except asyncio.TimeoutError:
                instance.process.kill()
                await instance.process.wait()
            instance.status = "stopped"
            logger.info("[%s] Agent process stopped", instance.agent_id)
        except Exception:
            logger.exception(
                "[%s] Failed to stop agent process", instance.agent_id
            )

    async def stop_all(self, instances: list[AgentInstance]) -> None:
        """Stop all agent subprocesses."""
        await asyncio.gather(
            *(self.stop_agent(inst) for inst in instances),
            return_exceptions=True,
        )
