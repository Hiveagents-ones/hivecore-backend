# -*- coding: utf-8 -*-
"""A2A Orchestrator — replace ExecutionLoop + Per-Tool-Call Celery chain.

The orchestrator:
1. Receives a TaskGraph with nodes and dependencies
2. Launches ECS agents for each assigned role
3. Sends tasks to agents via A2A protocol in topological order
4. Streams progress to frontend via SSE bridge
5. Collects artifacts from completed agents
6. Stops ECS tasks when done
"""
from __future__ import annotations

import asyncio
import logging
import uuid
from dataclasses import dataclass, field
from typing import Any, Callable

from a2a.client import A2AClient, A2ACardResolver
from a2a.types import (
    Message,
    MessageSendParams,
    Part,
    Role,
    SendMessageRequest,
    SendStreamingMessageRequest,
    Task,
    TaskArtifactUpdateEvent,
    TaskStatusUpdateEvent,
    TextPart,
)

from .ecs_launcher import AgentInstance, ECSAgentLauncher
from .sse_bridge import SSEBridge

logger = logging.getLogger(__name__)


@dataclass
class AgentOutput:
    """Result from a single agent's task execution."""

    node_id: str
    agent_id: str
    role: str
    success: bool = False
    artifacts: list[dict[str, Any]] = field(default_factory=list)
    output_text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    error: str = ""


class A2AOrchestrator:
    """Orchestrate multi-agent execution via A2A protocol.

    Replaces the Per-Tool-Call architecture:
    - No more 30+ Celery tasks
    - No more global state variables
    - No more 3-layer LLM calls
    - Each agent runs independently in its own ECS container

    Args:
        launcher: ECSAgentLauncher for starting agent containers.
        sse_bridge: SSEBridge for forwarding events to frontend.
    """

    def __init__(
        self,
        launcher: ECSAgentLauncher,
        sse_bridge: SSEBridge,
    ) -> None:
        self.launcher = launcher
        self.sse_bridge = sse_bridge
        self.agents: dict[str, AgentInstance] = {}  # agent_id -> instance
        self._httpx_clients: dict[str, Any] = {}

    # ------------------------------------------------------------------
    # Agent lifecycle
    # ------------------------------------------------------------------

    async def setup_agents(
        self,
        agent_configs: list[dict[str, Any]],
        *,
        common_kwargs: dict[str, Any] | None = None,
    ) -> list[AgentInstance]:
        """Launch ECS agents and wait for them to be ready.

        Args:
            agent_configs: List of agent configuration dicts, each with:
                - agent_id, role, system_prompt
                - Optional: skills_json, model, max_turns
            common_kwargs: Shared kwargs (anthropic_api_key, execution_id, etc.)

        Returns:
            List of ready AgentInstance objects.

        Raises:
            RuntimeError: If no agents become ready.
        """
        common = common_kwargs or {}

        self.sse_bridge.on_progress(
            phase="launching_agents",
            message=f"Starting {len(agent_configs)} agent(s)...",
        )

        # Launch all agents concurrently
        instances = await self.launcher.launch_agents(
            agent_configs, **common
        )

        # Wait for all to become healthy
        ready = await self.launcher.wait_for_agents(instances)

        if not ready:
            raise RuntimeError(
                "No agents became ready. Check ECS logs for details."
            )

        # Register ready agents
        for inst in ready:
            self.agents[inst.agent_id] = inst

        self.sse_bridge.on_progress(
            phase="agents_ready",
            message=f"{len(ready)}/{len(instances)} agent(s) ready",
            total_tasks=len(agent_configs),
        )

        logger.info(
            "Agents ready: %s",
            [(a.agent_id, a.role, a.url) for a in ready],
        )
        return ready

    async def collect_artifacts(
        self,
        outputs: list[AgentOutput],
        *,
        merge_strategy: str = "last_wins",
    ) -> "CollectionResult":
        """Download and merge code from all agent containers.

        Must be called after execute_task_graph() and before teardown(),
        while containers are still running.

        Args:
            outputs: AgentOutput list from execute_task_graph().
            merge_strategy: "last_wins" or "no_overlap".

        Returns:
            CollectionResult with merged directory and file list.
        """
        from .artifact_collector import ArtifactCollector

        # Build URL map for agents that succeeded
        agent_urls: dict[str, str] = {}
        for out in outputs:
            if out.success and out.agent_id in self.agents:
                agent_urls[out.agent_id] = self.agents[out.agent_id].url

        if not agent_urls:
            from .artifact_collector import CollectionResult
            return CollectionResult(error="No successful agents to collect from")

        self.sse_bridge.on_progress(
            phase="collecting",
            message=f"Collecting artifacts from {len(agent_urls)} agent(s)...",
        )

        collector = ArtifactCollector()
        result = await collector.collect_and_merge(
            agent_urls, merge_strategy=merge_strategy
        )

        if result.success:
            self.sse_bridge.on_progress(
                phase="collected",
                message=f"Merged {len(result.files)} files, "
                        f"{len(result.conflicts)} conflict(s)",
            )
        else:
            self.sse_bridge.on_progress(
                phase="collection_failed",
                message=f"Collection failed: {result.error}",
            )

        return result

    async def teardown(self) -> None:
        """Stop all ECS agent tasks and close HTTP clients."""
        # Close httpx clients
        for client in self._httpx_clients.values():
            await client.aclose()
        self._httpx_clients.clear()

        # Stop ECS tasks
        await self.launcher.stop_all(list(self.agents.values()))
        self.agents.clear()

    # ------------------------------------------------------------------
    # Task execution
    # ------------------------------------------------------------------

    async def execute_task_graph(
        self,
        graph_data: dict[str, Any],
        intent: str,
    ) -> list[AgentOutput]:
        """Execute a TaskGraph by sending tasks to A2A agents in topo order.

        Processes nodes level by level: nodes at the same level (no mutual
        dependencies) run concurrently; the next level starts only after
        the current level completes.

        Args:
            graph_data: Serialized TaskGraph dict with keys:
                - nodes: list of TaskNode dicts
                - node_dependencies: dict of node_id -> [dep_ids]
            intent: The user's original requirement text.

        Returns:
            List of AgentOutput for each completed node.
        """
        from datetime import datetime, timezone as tz

        nodes = graph_data.get("nodes", [])
        node_ids = {n.get("node_id", "") for n in nodes}
        dep_map: dict[str, set[str]] = {}
        for node in nodes:
            nid = node.get("node_id", "")
            raw_deps = set(graph_data.get("node_dependencies", {}).get(nid, []))
            # Drop deps pointing to non-existent nodes
            dep_map[nid] = raw_deps & node_ids

        all_outputs: list[AgentOutput] = []
        completed: set[str] = set()
        total = len(nodes)

        self.sse_bridge.on_progress(
            phase="executing",
            total_tasks=total,
            message=f"Executing {total} task(s)...",
        )

        # Emit topology_init for frontend visualization
        agent_map = {
            aid: inst.role for aid, inst in self.agents.items()
        }
        self.sse_bridge.on_topology_init(graph_data, agent_map)

        # Process levels until all nodes are done
        remaining = {n["node_id"]: n for n in nodes}

        while remaining:
            # Find ready nodes (all deps completed)
            ready = [
                node
                for nid, node in remaining.items()
                if dep_map.get(nid, set()).issubset(completed)
            ]

            if not ready:
                failed_ids = list(remaining.keys())
                logger.error(
                    "Deadlock: nodes %s have unmet dependencies", failed_ids
                )
                for nid in failed_ids:
                    all_outputs.append(
                        AgentOutput(
                            node_id=nid,
                            agent_id="",
                            role="",
                            error="Deadlock: unmet dependencies",
                        )
                    )
                break

            # Execute all ready nodes concurrently
            level_coros = []
            for node in ready:
                nid = node["node_id"]
                # Find the assigned agent (handle both key names)
                agent_ids = (
                    node.get("assigned_agent_ids")
                    or node.get("agent_ids")
                    or []
                )
                agent_id = agent_ids[0] if agent_ids else ""

                # Mark node as running in topology
                self.sse_bridge.on_topology_update(
                    nid, "running",
                    started_at=datetime.now(tz.utc).isoformat(),
                    completed_nodes=len(completed),
                    total_nodes=total,
                )

                # Build context with previous outputs
                context = self._build_task_context(
                    node, intent, all_outputs
                )

                level_coros.append(
                    self._execute_single_node(nid, agent_id, context)
                )

            results = await asyncio.gather(
                *level_coros, return_exceptions=True
            )

            for node, result in zip(ready, results):
                nid = node["node_id"]
                remaining.pop(nid, None)

                now_iso = datetime.now(tz.utc).isoformat()

                if isinstance(result, AgentOutput):
                    all_outputs.append(result)
                    if result.success:
                        completed.add(nid)
                        self.sse_bridge.on_topology_update(
                            nid, "completed",
                            completed_at=now_iso,
                            completed_nodes=len(completed),
                            total_nodes=total,
                        )
                    else:
                        self.sse_bridge.on_topology_update(
                            nid, "failed",
                            completed_at=now_iso,
                            completed_nodes=len(completed),
                            total_nodes=total,
                        )
                elif isinstance(result, Exception):
                    logger.exception("Node %s failed with exception", nid)
                    all_outputs.append(
                        AgentOutput(
                            node_id=nid,
                            agent_id="",
                            role="",
                            error=str(result),
                        )
                    )
                    self.sse_bridge.on_topology_update(
                        nid, "failed",
                        completed_at=now_iso,
                        completed_nodes=len(completed),
                        total_nodes=total,
                    )

                self.sse_bridge.on_progress(
                    phase="executing",
                    completed_tasks=len(completed),
                    total_tasks=total,
                    progress_percent=int(len(completed) / total * 100),
                )

        return all_outputs

    async def _execute_single_node(
        self,
        node_id: str,
        agent_id: str,
        context: str,
    ) -> AgentOutput:
        """Send a task to a single A2A agent and collect the result.

        Uses streaming to forward real-time progress to the SSE bridge.

        Args:
            node_id: TaskGraph node ID.
            agent_id: Agent instance ID.
            context: Full task context string.

        Returns:
            AgentOutput with artifacts and status.
        """
        instance = self.agents.get(agent_id)
        if not instance:
            return AgentOutput(
                node_id=node_id,
                agent_id=agent_id,
                role="unknown",
                error=f"Agent {agent_id} not found in running agents",
            )

        output = AgentOutput(
            node_id=node_id,
            agent_id=agent_id,
            role=instance.role,
        )

        self.sse_bridge.on_agent_status(
            node_id, instance.role, "working", "Starting task..."
        )

        try:
            client = await self._get_a2a_client(instance)

            # Build A2A message
            request = SendStreamingMessageRequest(
                id=str(uuid.uuid4()),
                params=MessageSendParams(
                    message=Message(
                        role=Role.user,
                        parts=[Part(root=TextPart(text=context))],
                        messageId=str(uuid.uuid4()),
                    ),
                ),
            )

            # Stream response
            async for event in client.send_message_streaming(request):
                result = event.root
                if hasattr(result, "error"):
                    output.error = str(result.error)
                    break

                # SendStreamingMessageSuccessResponse
                inner = result.result

                if isinstance(inner, TaskStatusUpdateEvent):
                    state = inner.status.state.value
                    msg_text = ""
                    if inner.status.message and inner.status.message.parts:
                        for part in inner.status.message.parts:
                            root = part.root if hasattr(part, "root") else part
                            if hasattr(root, "text"):
                                msg_text += root.text

                    self.sse_bridge.on_agent_status(
                        node_id, instance.role, state, msg_text
                    )

                elif isinstance(inner, TaskArtifactUpdateEvent):
                    artifact = inner.artifact
                    artifact_data = self._parse_artifact(artifact)
                    output.artifacts.append(artifact_data)
                    if artifact_data.get("data"):
                        output.usage = artifact_data["data"].get("usage", {})

                    self.sse_bridge.on_agent_artifact(
                        node_id,
                        instance.role,
                        artifact_data.get("data", {}),
                    )

                elif isinstance(inner, Task):
                    # Final task state
                    state = inner.status.state.value
                    output.success = state == "completed"
                    if not output.success:
                        output.error = f"Task ended with state: {state}"

                elif isinstance(inner, Message):
                    # Agent message
                    for part in inner.parts:
                        root = part.root if hasattr(part, "root") else part
                        if hasattr(root, "text"):
                            output.output_text += root.text

            # If we haven't determined success yet from Task event,
            # check if we got artifacts
            if not output.error and output.artifacts:
                output.success = True

        except Exception as exc:
            logger.exception(
                "[%s] A2A request failed for node %s",
                instance.role,
                node_id,
            )
            output.error = str(exc)

        # Final SSE event
        if output.success:
            self.sse_bridge.on_agent_status(
                node_id, instance.role, "completed", output.output_text[:200]
            )
        else:
            self.sse_bridge.on_agent_status(
                node_id, instance.role, "failed", output.error[:200]
            )

        return output

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    async def _get_a2a_client(self, instance: AgentInstance) -> A2AClient:
        """Get or create an A2AClient for the given agent instance."""
        if instance.agent_id not in self._httpx_clients:
            import httpx

            http_client = httpx.AsyncClient(timeout=600)
            self._httpx_clients[instance.agent_id] = http_client

        http_client = self._httpx_clients[instance.agent_id]

        # Resolve agent card
        resolver = A2ACardResolver(
            httpx_client=http_client, base_url=instance.url
        )
        card = await resolver.get_agent_card()

        return A2AClient(
            httpx_client=http_client, agent_card=card, url=instance.url
        )

    def _build_task_context(
        self,
        node: dict[str, Any],
        intent: str,
        previous_outputs: list[AgentOutput],
    ) -> str:
        """Build task context for an agent, including prior agent outputs.

        Scaffold outputs are treated specially: their full text is
        included as an "Architecture Specification" section since it
        contains the project structure and file assignments that all
        downstream agents must follow.

        Args:
            node: TaskNode dict with requirement, metadata, etc.
            intent: Original user intent/requirement.
            previous_outputs: Outputs from previously completed nodes.

        Returns:
            Formatted context string.
        """
        parts: list[str] = []

        # User requirement
        requirement = node.get("requirement", "")
        if isinstance(requirement, dict):
            requirement = (
                requirement.get("description")
                or requirement.get("notes")
                or str(requirement)
            )

        parts.append(f"## User Requirement\n\n{intent}")

        if requirement and requirement != intent:
            parts.append(f"## Your Specific Task\n\n{requirement}")

        # Context from previous agents
        if previous_outputs:
            arch_spec = None
            context_lines = []

            for out in previous_outputs:
                if not out.success:
                    continue

                # Scaffold output → full architecture specification
                if out.role == "scaffold" and out.output_text:
                    arch_spec = out.output_text
                    continue

                # Regular agent output → summary
                if out.output_text:
                    summary = out.output_text[:2000]
                    context_lines.append(
                        f"- **{out.role}** (node {out.node_id}): {summary}"
                    )
                    for art in out.artifacts:
                        files = art.get("data", {}).get("files", [])
                        if files:
                            file_list = ", ".join(
                                f["path"] for f in files[:20]
                            )
                            context_lines.append(f"  Files: {file_list}")

            if arch_spec:
                parts.append(
                    "## Project Specification\n\n"
                    "The following specification was produced by the "
                    "project planner. You MUST follow it exactly — "
                    "produce only the parts assigned to your role, "
                    "and follow the collaboration conventions.\n\n"
                    + arch_spec
                )

            if context_lines:
                parts.append(
                    "## Previous Agent Outputs\n\n"
                    + "\n".join(context_lines)
                )

        return "\n\n".join(parts)

    @staticmethod
    def _parse_artifact(artifact: Any) -> dict[str, Any]:
        """Extract data from an A2A Artifact object."""
        result: dict[str, Any] = {
            "artifact_id": getattr(artifact, "artifact_id", ""),
            "name": getattr(artifact, "name", ""),
            "text": "",
            "data": {},
        }

        for part in getattr(artifact, "parts", []):
            root = part.root if hasattr(part, "root") else part
            if hasattr(root, "text"):
                result["text"] += root.text
            elif hasattr(root, "data"):
                result["data"].update(root.data)

        return result
