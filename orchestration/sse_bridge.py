# -*- coding: utf-8 -*-
"""SSE Bridge — forward A2A streaming events to the frontend SSE system.

Converts A2A protocol events (TaskStatusUpdateEvent, TaskArtifactUpdateEvent)
into the existing frontend SSE event format via observability.pubsub.
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class SSEBridge:
    """Bridge A2A streaming events to the frontend via Redis PubSub.

    Uses the existing observability.pubsub module to publish events
    in the format the frontend already understands.

    Args:
        execution_round_id: UUID string of the current execution round.
        tenant_id: UUID string of the tenant.
        project_id: Optional project ID string.
    """

    def __init__(
        self,
        execution_round_id: str,
        tenant_id: str,
        project_id: str | None = None,
    ) -> None:
        self.execution_round_id = execution_round_id
        self.tenant_id = tenant_id
        self.project_id = project_id
        self._started_agents: set[str] = set()
        self._role_name_map: dict[str, str] = {}

    def set_agent_names(self, mapping: dict[str, str]) -> None:
        """Register a role → display-name mapping.

        Args:
            mapping: Dict of role to display name.
        """
        self._role_name_map.update(mapping)

    def _resolve_name(self, agent_role: str) -> str:
        """Translate agent role to display name if mapping exists."""
        return self._role_name_map.get(agent_role, agent_role)

    def on_execution_started(self) -> None:
        """Emit execution_started event at the beginning of orchestration."""
        from observability.pubsub import publish_event

        publish_event(
            tenant_id=self.tenant_id,
            event_type="execution_started",
            data={
                "execution_round_id": self.execution_round_id,
                "status": "running",
            },
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )

    def _publish(self, event_type: str, data: dict[str, Any]) -> None:
        """Internal helper: publish a single SSE event via observability.pubsub.

        Centralises the call so tests can mock this method to inspect payloads
        without touching Redis / Centrifugo.

        Args:
            event_type: The SSE event type string (e.g. "agent_thinking_delta").
            data: The event payload dict.
        """
        from observability.pubsub import publish_event

        publish_event(
            tenant_id=self.tenant_id,
            event_type=event_type,
            data=data,
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )

    def on_agent_status(
        self,
        node_id: str,
        agent_role: str,
        state: str,
        message: str = "",
        phase: str = "",
        inner_round: int = 0,
    ) -> None:
        """Forward a TaskStatusUpdateEvent as an SSE event.

        Maps A2A TaskState values to frontend-compatible event types.

        Args:
            node_id: TaskGraph node ID (e.g. "REQ-001").
            agent_role: Agent role name (e.g. "backend").
            state: A2A TaskState value (working, completed, failed, etc.).
            message: Optional status message text.
            phase: Current execution phase (e.g. "acceptance_prep"). Forwarded
                to every published event so the frontend can correlate events
                to pipeline phases.
            inner_round: Inner iteration counter within the current phase.
                Forwarded as ``inner_round_number`` in event payloads.
        """
        resolved = self._resolve_name(agent_role)

        if state == "working":
            # Emit agent_started on first working state for this agent
            if agent_role not in self._started_agents:
                self._started_agents.add(agent_role)
                self._publish(
                    "agent_started",
                    {
                        "execution_round_id": self.execution_round_id,
                        "agent_name": resolved,
                        "node_id": node_id,
                        "task": message[:500] if message else "",
                        "phase": phase,
                        "inner_round_number": inner_round,
                    },
                )

            # Route typed message prefixes from executor
            if message:
                body = message
                prefix_end = body.find("] ")
                if body.startswith("[") and prefix_end != -1:
                    body = body[prefix_end + 2:]

                if body.startswith("[thinking]"):
                    delta = body[len("[thinking]"):]
                    self._publish(
                        "agent_thinking_delta",
                        {
                            "execution_round_id": self.execution_round_id,
                            "agent_name": resolved,
                            "delta": delta[:2000],
                            "node_id": node_id,
                            "phase": phase,
                            "inner_round_number": inner_round,
                        },
                    )
                elif body.startswith("[tool_call]"):
                    payload = body[len("[tool_call]"):]
                    tool_name, _, tool_desc = payload.partition("|")
                    self._publish(
                        "tool_called",
                        {
                            "execution_round_id": self.execution_round_id,
                            "tool_name": tool_name,
                            "agent_name": resolved,
                            "description": tool_desc[:500],
                            "subtype": "tool_call",
                            "success": True,
                            "node_id": node_id,
                            "phase": phase,
                            "inner_round_number": inner_round,
                        },
                    )
                elif body.startswith("[tool_result]"):
                    marker = body[len("[tool_result]"):]
                    self._publish(
                        "tool_called",
                        {
                            "execution_round_id": self.execution_round_id,
                            "tool_name": "",
                            "agent_name": resolved,
                            "description": f"Result: {marker}",
                            "subtype": "tool_result",
                            "success": marker != "x",
                            "node_id": node_id,
                            "phase": phase,
                            "inner_round_number": inner_round,
                        },
                    )
                else:
                    self._publish(
                        "agent_thinking",
                        {
                            "execution_round_id": self.execution_round_id,
                            "agent_name": resolved,
                            "thinking_content": message[:2000],
                            "thinking_type": "reasoning",
                            "node_id": node_id,
                            "phase": phase,
                            "inner_round_number": inner_round,
                        },
                    )

        elif state == "completed":
            self._publish(
                "agent_completed",
                {
                    "execution_round_id": self.execution_round_id,
                    "agent_name": resolved,
                    "node_id": node_id,
                    "output": message[:500],
                    "phase": phase,
                    "inner_round_number": inner_round,
                },
            )

        elif state == "failed":
            # Suppress messageless failed states (stream reconnects / poll
            # races) — they spam the UI with blank agent_error cards. Same
            # guard as ContainerOrchestrator's A2A state handler.
            if not (message or "").strip():
                logger.debug(
                    "[agent_error] suppressed empty failed-state event "
                    "(agent=%s node=%s)", resolved, node_id,
                )
                return
            self._publish(
                "agent_error",
                {
                    "execution_round_id": self.execution_round_id,
                    "agent_name": resolved,
                    "node_id": node_id,
                    "error": message[:500],
                    "phase": phase,
                    "inner_round_number": inner_round,
                },
            )

    def on_agent_artifact(
        self,
        node_id: str,
        agent_role: str,
        artifact_data: dict[str, Any],
    ) -> None:
        """Forward a TaskArtifactUpdateEvent as an SSE event.

        Args:
            node_id: TaskGraph node ID.
            agent_role: Agent role name.
            artifact_data: Artifact metadata (files, success, elapsed, etc.).
        """
        from observability.pubsub import publish_event

        resolved = self._resolve_name(agent_role)
        files = artifact_data.get("files", [])
        file_paths = [f.get("path", "") if isinstance(f, dict) else str(f)
                      for f in files[:50]]

        # Emit new A2A-style agent_artifact event
        publish_event(
            tenant_id=self.tenant_id,
            event_type="agent_artifact",
            data={
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "files": file_paths,
                "file_count": len(files),
                "success": artifact_data.get("success", False),
                "elapsed_seconds": artifact_data.get("elapsed_seconds", 0),
            },
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )

        # Also emit artifact_created for backward compatibility
        for fpath in file_paths[:20]:
            publish_event(
                tenant_id=self.tenant_id,
                event_type="artifact_created",
                data={
                    "execution_round_id": self.execution_round_id,
                    "fileName": fpath.split("/")[-1] if fpath else "",
                    "filePath": fpath,
                    "language": _guess_language(fpath),
                    "sizeBytes": 0,
                    "agent_name": resolved,
                    "node_id": node_id,
                },
                execution_round_id=self.execution_round_id,
                project_id=self.project_id,
            )

    def on_tool_event(
        self,
        node_id: str,
        agent_role: str,
        tool_name: str,
        desc: str,
        *,
        subtype: str = "tool_call",
        success: bool = True,
        phase: str = "",
        inner_round: int = 0,
    ) -> None:
        """Forward a tool call/result event as an SSE event.

        Args:
            node_id: TaskGraph node ID.
            agent_role: Agent role name.
            tool_name: Name of the tool being called.
            desc: Human-readable description of the tool action.
            subtype: "tool_call" or "tool_result".
            success: Whether the tool call succeeded.
            phase: Current execution phase forwarded into the event payload.
            inner_round: Inner iteration counter forwarded as
                ``inner_round_number`` in the event payload.
        """
        self._publish(
            "tool_called",
            {
                "execution_round_id": self.execution_round_id,
                "tool_name": tool_name,
                "agent_name": self._resolve_name(agent_role),
                "description": desc,
                "subtype": subtype,
                "success": success,
                "node_id": node_id,
                "phase": phase,
                "inner_round_number": inner_round,
            },
        )

    def _query_usage_stats(self) -> tuple[int, float, int]:
        """Query aggregated token stats from UsageRecord table.

        Returns:
            Tuple of (total_tokens, total_cost_usd, total_llm_calls).
        """
        if not self.project_id:
            return 0, 0.0, 0
        try:
            from django.db.models import Count, Sum

            from observability.models import UsageRecord

            stats = UsageRecord.objects.filter(
                project_id=self.project_id,
            ).aggregate(
                total_tokens=Sum("total_tokens"),
                total_cost=Sum("cost_usd"),
                total_calls=Count("id"),
            )
            return (
                stats["total_tokens"] or 0,
                float(stats["total_cost"] or 0),
                stats["total_calls"] or 0,
            )
        except Exception as e:
            logger.debug("Failed to query UsageRecord stats: %s", e)
            return 0, 0.0, 0

    def on_progress(
        self,
        phase: str,
        *,
        current_agent: str = "",
        progress_percent: int = 0,
        completed_tasks: int = 0,
        total_tasks: int = 0,
        message: str = "",
    ) -> None:
        """Publish an execution progress event.

        Args:
            phase: Current phase (planning, executing, merging, etc.).
            current_agent: Currently active agent role.
            progress_percent: 0-100 progress.
            completed_tasks: Number of completed graph nodes.
            total_tasks: Total number of graph nodes.
            message: Human-readable status message.
        """
        from observability.pubsub import publish_execution_progress

        total_tokens, total_cost_usd, total_llm_calls = self._query_usage_stats()

        publish_execution_progress(
            execution_round_id=self.execution_round_id,
            tenant_id=self.tenant_id,
            status="running",
            phase=phase,
            current_agent=current_agent,
            progress_percent=progress_percent,
            completed_tasks=completed_tasks,
            total_tasks=total_tasks,
            message=message,
            total_tokens=total_tokens,
            total_cost_usd=total_cost_usd,
            total_llm_calls=total_llm_calls,
        )

    def on_delivery_ready(
        self,
        execution_round_id: str,
        project_id: str,
    ) -> None:
        """Emit delivery_ready event after artifacts are persisted in DB.

        The frontend should navigate to the delivery page only after
        receiving this event, not on execution_completed (which is
        emitted by the container before Celery saves artifacts to DB).

        Args:
            execution_round_id: The execution round UUID.
            project_id: The project ID.
        """
        from observability.pubsub import publish_event

        publish_event(
            tenant_id=self.tenant_id,
            event_type="delivery_ready",
            data={
                "execution_round_id": execution_round_id,
                "project_id": project_id,
            },
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )

    def on_topology_init(
        self,
        graph_data: dict[str, Any],
        agent_map: dict[str, str],
    ) -> None:
        """Emit topology_init event for the A2A task graph.

        Builds a simplified pipeline: just the task nodes grouped by agent.

        Args:
            graph_data: TaskGraph dict with 'nodes' and 'node_dependencies'.
            agent_map: Mapping of agent_id -> agent role.
        """
        from observability.pubsub import publish_event

        nodes = graph_data.get("nodes", [])
        dep_map = graph_data.get("node_dependencies", {})

        # Build execution stage nodes
        exec_nodes = []
        for node in nodes:
            nid = node.get("node_id", "")
            req = node.get("requirement", "")
            if isinstance(req, dict):
                label = req.get("notes", "") or req.get("content", str(req))
            else:
                label = str(req) if req else nid
            if len(label) > 80:
                label = label[:77] + "..."

            agent_ids = node.get("assigned_agent_ids", [])
            agent_id = agent_ids[0] if agent_ids else ""
            meta = node.get("metadata") or {}
            agent_name = (
                node.get("agent_name")
                or meta.get("agent_name")
                or agent_map.get(agent_id, "")
                or agent_id
                or meta.get("role")
                or meta.get("agent_role")
                or nid
            )

            exec_nodes.append({
                "id": nid,
                "label": label,
                "status": "waiting",
                "type": "task",
                "agent_name": agent_name,
            })

        # Build edges from dependencies (use from/to to match frontend TopologyEdge)
        edges = []
        for nid, deps in dep_map.items():
            for dep in deps:
                edges.append({"from": dep, "to": nid})

        total = len(exec_nodes)
        topology = {
            "execution_round_id": self.execution_round_id,
            "round_number": 1,
            "max_rounds": 1,
            "status": "running",
            "pipeline": [
                {
                    "id": "exec",
                    "label": "执行",
                    "nodes": exec_nodes,
                },
            ],
            "edges": edges,
            "progress": {
                "completed_nodes": 0,
                "total_nodes": total,
                "percent": 0,
            },
        }

        publish_event(
            tenant_id=self.tenant_id,
            event_type="topology_init",
            data=topology,
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )

    def on_topology_update(
        self,
        node_id: str,
        status: str,
        *,
        started_at: str = "",
        completed_at: str = "",
        completed_nodes: int = 0,
        total_nodes: int = 0,
    ) -> None:
        """Emit topology_update event for a single node state change.

        Args:
            node_id: TaskGraph node ID.
            status: New status (waiting, running, completed, failed).
            started_at: ISO timestamp of when the node started.
            completed_at: ISO timestamp of when the node completed.
            completed_nodes: Count of completed nodes.
            total_nodes: Total node count.
        """
        from observability.pubsub import publish_event

        update: dict[str, Any] = {
            "node_id": node_id,
            "status": status,
        }
        if started_at:
            update["started_at"] = started_at
        if completed_at:
            update["completed_at"] = completed_at

        percent = int(completed_nodes / total_nodes * 100) if total_nodes else 0

        publish_event(
            tenant_id=self.tenant_id,
            event_type="topology_update",
            data={
                "execution_round_id": self.execution_round_id,
                "updates": [update],
                "progress": {
                    "completed_nodes": completed_nodes,
                    "total_nodes": total_nodes,
                    "percent": percent,
                },
            },
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )


    def on_collaboration(
        self,
        sender_agent_id: str,
        sender_role: str,
        msg_type: str,
        content: str,
        *,
        target_role: str = "",
        target_agent_id: str = "",
    ) -> None:
        """Emit collaboration_message event for inter-agent communication.

        Args:
            sender_agent_id: ID of the sending agent.
            sender_role: Role of the sending agent.
            msg_type: Message type (e.g. 'plan_draft', 'plan_revision').
            content: Message content.
            target_role: Target role (empty = broadcast).
            target_agent_id: Specific target agent ID.
        """
        from observability.pubsub import publish_event

        publish_event(
            tenant_id=self.tenant_id,
            event_type="collaboration_message",
            data={
                "execution_round_id": self.execution_round_id,
                "sender_agent_id": sender_agent_id,
                "sender_role": self._resolve_name(sender_role),
                "msg_type": msg_type,
                "content": content[:500],
                "target_role": target_role,
                "target_agent_id": target_agent_id,
            },
            execution_round_id=self.execution_round_id,
            project_id=self.project_id,
        )

    def on_user_gate_request(
        self,
        question: str,
        agent_id: str,
        task_id: str,
        request_id: str,
    ) -> None:
        """Emit agent_user_gate_request — an agent is waiting on the user.

        Args:
            question: The yes/no question surfaced to the user.
            agent_id: Agent that raised the confirmation.
            task_id: The blocked task's board id.
            request_id: Unique id of this confirmation request.
        """
        self._publish(
            "agent_user_gate_request",
            {
                "execution_round_id": self.execution_round_id,
                "question": question[:2000],
                "agent_id": agent_id,
                "agent_name": self._resolve_name(agent_id),
                "task_id": task_id,
                "request_id": request_id,
            },
        )

    def on_user_gate_resolved(
        self,
        request_id: str,
        answer: str,
    ) -> None:
        """Emit user_gate_resolved — the user's reply reached the agent.

        Args:
            request_id: Unique id of the resolved confirmation request.
            answer: The user's decision text forwarded to the agent.
        """
        self._publish(
            "user_gate_resolved",
            {
                "execution_round_id": self.execution_round_id,
                "request_id": request_id,
                "answer": answer,
            },
        )


def _guess_language(file_path: str) -> str:
    """Guess programming language from file extension."""
    ext_map = {
        ".py": "python", ".js": "javascript", ".ts": "typescript",
        ".tsx": "typescriptreact", ".jsx": "javascriptreact",
        ".css": "css", ".html": "html", ".json": "json",
        ".yml": "yaml", ".yaml": "yaml", ".md": "markdown",
        ".sql": "sql", ".sh": "shell", ".go": "go",
        ".rs": "rust", ".java": "java", ".rb": "ruby",
    }
    import os
    _, ext = os.path.splitext(file_path)
    return ext_map.get(ext.lower(), "")
