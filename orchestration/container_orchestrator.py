# -*- coding: utf-8 -*-
"""Container Orchestrator — main entry point for single-container execution.

Runs inside a single ECS Fargate container and orchestrates the full
multi-agent execution lifecycle via TaskBoard-driven architecture:

    Phase A: Init git repo + create ProjectTaskBoard
    Phase B: Start agent processes (scaffold on main, others on worktrees)
    Phase B.5: Planning Phase — agents propose plans, AA reviews coverage
    Phase C: Execute TaskGraph via A2A over localhost (agents see global context)
    Phase D: Merge all agent branches
    Phase E: Per-requirement acceptance validation
    Phase F: Upload artifacts to S3
    Phase G: Report result

Configuration is passed via environment variables:
    ORCHESTRATOR_CONFIG_B64: Base64-encoded JSON config
    CONFIG_FILE: Path to JSON config file (alternative)
    REDIS_URL: Redis URL for SSE event publishing
    EXECUTION_ROUND_ID: UUID of the execution round
    TENANT_ID: UUID of the tenant
    PROJECT_ID: Project ID string

Usage::

    python -m orchestration.container_orchestrator
"""
from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sys
import time
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logging.basicConfig(
    level=logging.INFO,
    format="[Orchestrator] %(asctime)s %(levelname)s %(message)s",
)
logger = logging.getLogger(__name__)


# -----------------------------------------------------------------------
# Lightweight SSE publisher (no Django dependency)
# -----------------------------------------------------------------------

class ContainerSSEBridge:
    """Publish SSE events directly to Redis from inside the container.

    Fully compatible with the frontend event format used by
    ``observability.pubsub.publish_event`` and the EC2-side ``SSEBridge``.

    Features:
    - Publishes to Redis pub/sub channels (``sse:{tenant}`` + ``execution:{round}``)
    - Appends to Redis history LIST (``stream_events:{round}``) for reconnection replay
    - Optionally dual-writes to Centrifugo (if ``CENTRIFUGO_URL`` is set)
    - Same method signatures as ``orchestration.sse_bridge.SSEBridge``

    Args:
        execution_round_id: UUID string of the execution round.
        tenant_id: UUID string of the tenant.
        project_id: Optional project ID string.
        redis_url: Redis connection URL.
    """

    # Max events kept in history list (prevent unbounded memory use)
    _HISTORY_MAX = 500
    # TTL for history list (2 hours)
    _HISTORY_TTL = 7200

    def __init__(
        self,
        execution_round_id: str,
        tenant_id: str,
        project_id: str = "",
        redis_url: str = "",
    ) -> None:
        self.execution_round_id = execution_round_id
        self.tenant_id = tenant_id
        self.project_id = project_id
        self._redis_url = redis_url
        self._redis = None
        self._centrifugo = None
        self._centrifugo_checked = False
        self._started_agents: set[str] = set()
        self._completed_nodes = 0
        self._total_nodes = 0
        self._role_name_map: dict[str, str] = {}

    def set_agent_names(self, mapping: dict[str, str]) -> None:
        """Register a role → display-name mapping.

        Once set, all SSE events will use the display name instead of
        the raw role string for ``agent_name``.

        Args:
            mapping: Dict of role (e.g. "backend") to display name
                (e.g. "Astra").
        """
        self._role_name_map.update(mapping)

    def _resolve_name(self, agent_role: str) -> str:
        """Translate agent role to display name if mapping exists."""
        return self._role_name_map.get(agent_role, agent_role)

    def _get_redis(self):
        """Lazy Redis client."""
        if self._redis is None and self._redis_url:
            try:
                import redis
                self._redis = redis.from_url(self._redis_url)
            except Exception as exc:
                logger.warning("Redis unavailable: %s", exc)
        return self._redis

    def _get_centrifugo(self):
        """Lazy Centrifugo HTTP client (optional)."""
        if self._centrifugo_checked:
            return self._centrifugo
        self._centrifugo_checked = True

        url = os.environ.get("CENTRIFUGO_URL", "")
        api_key = os.environ.get("CENTRIFUGO_API_KEY", "")
        if not url or not api_key:
            return None
        try:
            import httpx
            self._centrifugo = {
                "url": url.rstrip("/") + "/api/publish",
                "key": api_key,
                "client": httpx.Client(timeout=5),
            }
        except Exception as exc:
            logger.debug("Centrifugo client init failed: %s", exc)
        return self._centrifugo

    # Event types that are too noisy for the replay history list.
    # They are still published via pub/sub for real-time display.
    _HISTORY_SKIP_TYPES = frozenset({"agent_thinking", "agent_thinking_delta"})

    def _publish(self, event_type: str, data: dict) -> None:
        """Publish an event to Redis channels + history list + Centrifugo."""
        client = self._get_redis()
        if not client:
            return
        try:
            message = {
                "type": event_type,
                "data": data,
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "execution_round_id": self.execution_round_id,
            }
            if self.project_id:
                message["project_id"] = self.project_id

            payload = json.dumps(message)

            # 1. Pub/sub channels (real-time)
            client.publish(f"sse:{self.tenant_id}", payload)
            client.publish(
                f"execution:{self.execution_round_id}", payload
            )

            # 2. History list (reconnection replay)
            # Skip high-frequency events that would push out structural
            # events (topology_init, topology_update, execution_*).
            if event_type not in self._HISTORY_SKIP_TYPES:
                history_key = f"stream_events:{self.execution_round_id}"
                pipe = client.pipeline(transaction=False)
                pipe.rpush(history_key, payload)
                pipe.ltrim(history_key, -self._HISTORY_MAX, -1)
                pipe.expire(history_key, self._HISTORY_TTL)
                pipe.execute()
        except Exception as exc:
            logger.debug("SSE publish failed: %s", exc)

        # 3. Centrifugo dual-write (best-effort)
        try:
            cfg = self._get_centrifugo()
            if cfg:
                centrifugo_data = {"type": event_type, **data}
                cfg["client"].post(
                    cfg["url"],
                    json={
                        "channel": f"execution:{self.execution_round_id}",
                        "data": centrifugo_data,
                    },
                    headers={"Authorization": f"apikey {cfg['key']}"},
                )
        except Exception:
            pass  # fire-and-forget

    # -- High-level event methods (same interface as SSEBridge) --

    def on_progress(
        self,
        phase: str = "",
        *,
        current_agent: str = "",
        progress_percent: int = 0,
        completed_tasks: int = 0,
        total_tasks: int = 0,
        message: str = "",
        **kwargs: Any,
    ) -> None:
        """Emit a progress event.

        Signature matches ``SSEBridge.on_progress()``.
        """
        self._publish("execution_progress", {
            "execution_round_id": self.execution_round_id,
            "status": "running",
            "phase": phase,
            "current_agent": current_agent,
            "progress_percent": progress_percent,
            "completed_tasks": completed_tasks,
            "total_tasks": total_tasks,
            "message": message,
            **kwargs,
        })

    def on_agent_status(
        self,
        node_id: str,
        agent_role: str,
        state: str,
        message: str = "",
    ) -> None:
        """Emit agent status event.

        Maps A2A TaskState values to frontend-compatible event types.
        """
        resolved = self._resolve_name(agent_role)

        if state == "working" and agent_role not in self._started_agents:
            self._started_agents.add(agent_role)
            self._publish("agent_started", {
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "task": message[:500] if message else "",
            })

        if state == "working" and message:
            # Parse typed message prefixes from executor:
            #   [role] [thinking]text  → thinking delta (stream append)
            #   [role] [tool_call]name|desc → tool call event
            #   [role] [tool_result]ok/x → tool result event
            # Strip the "[role] " prefix first — it's already in agent_role.
            body = message
            prefix_end = body.find("] ")
            if body.startswith("[") and prefix_end != -1:
                body = body[prefix_end + 2:]

            if body.startswith("[thinking]"):
                delta = body[len("[thinking]"):]
                self._publish("agent_thinking_delta", {
                    "execution_round_id": self.execution_round_id,
                    "agent_name": resolved,
                    "delta": delta[:2000],
                    "node_id": node_id,
                })
            elif body.startswith("[tool_call]"):
                payload = body[len("[tool_call]"):]
                tool_name, _, tool_desc = payload.partition("|")
                self._publish("tool_called", {
                    "execution_round_id": self.execution_round_id,
                    "tool_name": tool_name,
                    "agent_name": resolved,
                    "description": tool_desc[:500],
                    "subtype": "tool_call",
                    "success": True,
                    "node_id": node_id,
                })
            elif body.startswith("[tool_result]"):
                marker = body[len("[tool_result]"):]
                self._publish("tool_called", {
                    "execution_round_id": self.execution_round_id,
                    "tool_name": "",
                    "agent_name": resolved,
                    "description": f"Result: {marker}",
                    "subtype": "tool_result",
                    "success": marker != "x",
                    "node_id": node_id,
                })
            else:
                # Untyped working message (e.g. "Starting...", board status)
                self._publish("agent_thinking", {
                    "execution_round_id": self.execution_round_id,
                    "agent_name": resolved,
                    "thinking_content": message[:2000],
                    "thinking_type": "reasoning",
                    "node_id": node_id,
                })
        elif state == "completed":
            self._publish("agent_completed", {
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "output": message[:500],
            })
        elif state == "failed":
            # Use "agent_error" to match frontend expectation (not "agent_failed")
            self._publish("agent_error", {
                "execution_round_id": self.execution_round_id,
                "agent_name": resolved,
                "node_id": node_id,
                "error": message[:500],
            })

    def on_agent_artifact(
        self,
        node_id: str,
        agent_role: str,
        data: dict,
    ) -> None:
        """Emit agent artifact event with backward-compatible artifact_created."""
        resolved = self._resolve_name(agent_role)
        files = data.get("files", [])
        file_paths = [
            f.get("path", "") if isinstance(f, dict) else str(f)
            for f in files[:50]
        ]

        # New A2A-style event
        self._publish("agent_artifact", {
            "execution_round_id": self.execution_round_id,
            "agent_name": resolved,
            "node_id": node_id,
            "files": file_paths,
            "file_count": len(files),
            "success": data.get("success", False),
            "elapsed_seconds": data.get("elapsed_seconds", 0),
        })

        # Backward-compatible artifact_created per file
        for fpath in file_paths[:20]:
            self._publish("artifact_created", {
                "execution_round_id": self.execution_round_id,
                "fileName": fpath.split("/")[-1] if fpath else "",
                "filePath": fpath,
                "language": _guess_language(fpath),
                "sizeBytes": 0,
                "agent_name": resolved,
                "node_id": node_id,
            })

        # Notify frontend of filetree changes
        if file_paths:
            self.on_filetree_updated(
                new_files=file_paths,
                agent_name=resolved,
            )

    def on_tool_event(
        self,
        node_id: str,
        agent_role: str,
        tool_name: str,
        tool_desc: str,
        *,
        subtype: str = "tool_call",
        success: bool = True,
    ) -> None:
        """Emit a tool_called event.

        Matches ``SSEBridge.on_tool_event()`` signature.
        """
        self._publish("tool_called", {
            "execution_round_id": self.execution_round_id,
            "tool_name": tool_name,
            "agent_name": self._resolve_name(agent_role),
            "description": tool_desc,
            "subtype": subtype,
            "success": success,
            "node_id": node_id,
        })

    def on_topology_init(
        self, graph_data: dict, agent_map: dict,
        completed_nodes: set[str] | None = None,
        round_number: int = 1,
        max_rounds: int = 3,
        stage_status: dict[str, str] | None = None,
        requirements_data: list[dict] | None = None,
    ) -> None:
        """Emit topology_init with full 5-stage pipeline.

        Builds env → plan → exec → accept → deliver pipeline.
        The ``exec`` stage is populated from ``graph_data``; the other
        four stages use fixed placeholder nodes whose status is set
        via ``stage_status``.

        Args:
            graph_data: Task graph with nodes and node_dependencies.
            agent_map: Mapping of agent_id to role name.
            completed_nodes: Set of node IDs already completed (preserved
                on re-init after graph expansion).
            round_number: Current execution round (1-based).
            max_rounds: Maximum number of retry rounds.
            stage_status: Maps fixed node IDs (env-init, plan-main,
                accept-main, deliver-main) to status strings.
            requirements_data: Original project requirements from API.
                Each dict has id, content, type, delivery_standards.
        """
        done = completed_nodes or set()
        ss = stage_status or {}
        nodes = graph_data.get("nodes", [])
        dep_map = graph_data.get("node_dependencies", {})

        # --- Build exec stage nodes ---
        exec_nodes: list[dict[str, Any]] = []
        exec_node_ids: set[str] = set()
        for node in nodes:
            nid = node.get("node_id", "")
            exec_node_ids.add(nid)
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
            parent_reqs_raw = meta.get("parent_reqs", "")
            parent_reqs = (
                [r.strip() for r in parent_reqs_raw.split(",") if r.strip()]
                if parent_reqs_raw else []
            )

            entry: dict[str, Any] = {
                "id": nid,
                "label": label,
                "status": "completed" if nid in done else "waiting",
                "type": "task",
                "agent_name": agent_name,
            }
            if parent_reqs:
                entry["parent_reqs"] = parent_reqs
            exec_nodes.append(entry)

        # --- Exec-internal edges ---
        edges: list[dict[str, str]] = []
        for nid, deps in dep_map.items():
            for dep in (deps if isinstance(deps, (list, set)) else []):
                edges.append({"from": dep, "to": nid})

        # --- Root / leaf exec nodes for inter-stage wiring ---
        depended_on: set[str] = set()
        root_exec: list[str] = []
        for nid in exec_node_ids:
            raw_deps = dep_map.get(nid, [])
            has_exec_dep = False
            for d in (raw_deps if isinstance(raw_deps, (list, set)) else []):
                if d in exec_node_ids:
                    depended_on.add(d)
                    has_exec_dep = True
            if not has_exec_dep:
                root_exec.append(nid)
        leaf_exec = [n for n in exec_node_ids if n not in depended_on]

        # --- Inter-stage edges ---
        edges.append({"from": "env-init", "to": "plan-main"})
        for r in root_exec:
            edges.append({"from": "plan-main", "to": r})
        for lf in leaf_exec:
            edges.append({"from": lf, "to": "accept-main"})
        edges.append({"from": "accept-main", "to": "deliver-main"})

        # --- Full 5-stage pipeline ---
        pipeline = [
            {
                "id": "env", "label": "环境初始化",
                "nodes": [{"id": "env-init", "label": "工作空间初始化",
                           "status": ss.get("env-init", "waiting")}],
            },
            {
                "id": "plan", "label": "需求规划",
                "nodes": [{"id": "plan-main", "label": "任务图构建",
                           "status": ss.get("plan-main", "waiting")}],
            },
            {"id": "exec", "label": "任务执行", "nodes": exec_nodes},
            {
                "id": "accept", "label": "验收",
                "nodes": [{"id": "accept-main", "label": "合并与验收",
                           "status": ss.get("accept-main", "waiting")}],
            },
            {
                "id": "deliver", "label": "交付",
                "nodes": [{"id": "deliver-main", "label": "打包与上传",
                           "status": ss.get("deliver-main", "waiting")}],
            },
        ]

        # --- Requirement (project-level) nodes for bipartite graph ---
        req_nodes: list[dict[str, Any]] = []
        if requirements_data:
            for req in requirements_data:
                if req.get("type") != "requirement":
                    continue
                rid = f"req-{req['id']}"
                label = req.get("content", "")
                if len(label) > 60:
                    label = label[:57] + "..."
                req_nodes.append({
                    "id": rid,
                    "label": label,
                    "status": "waiting",
                })

        # Req → subtask edges (many-to-many from parent_reqs)
        for en in exec_nodes:
            for rid in en.get("parent_reqs", []):
                edges.append({"from": rid, "to": en["id"]})

        # --- Progress (exec nodes + 4 fixed nodes) ---
        fixed_done = sum(1 for v in ss.values() if v == "completed")
        self._total_nodes = len(exec_nodes) + 4
        self._completed_nodes = len(done) + fixed_done

        self._publish("topology_init", {
            "execution_round_id": self.execution_round_id,
            "round_number": round_number,
            "max_rounds": max_rounds,
            "status": "running",
            "pipeline": pipeline,
            "requirements": req_nodes,
            "edges": edges,
            "retry_edge": {
                "from": "accept-main",
                "to": root_exec[0] if root_exec else "scaffold",
                "label": "重试",
            },
            "progress": {
                "completed_nodes": self._completed_nodes,
                "total_nodes": self._total_nodes,
                "percent": (
                    int(self._completed_nodes / self._total_nodes * 100)
                    if self._total_nodes else 0
                ),
            },
        })

    def on_topology_update(
        self, node_id: str, status: str, **kwargs: Any,
    ) -> None:
        """Emit topology_update with updates array + progress.

        Matches ``SSEBridge.on_topology_update()`` format expected by frontend.
        """
        if status in ("completed", "failed"):
            self._completed_nodes += 1

        update: dict[str, Any] = {"node_id": node_id, "status": status}
        started_at = kwargs.get("started_at", "")
        completed_at = kwargs.get("completed_at", "")
        if started_at:
            update["started_at"] = started_at
        if completed_at:
            update["completed_at"] = completed_at

        total = self._total_nodes or 1
        percent = int(self._completed_nodes / total * 100)

        self._publish("topology_update", {
            "execution_round_id": self.execution_round_id,
            "updates": [update],
            "progress": {
                "completed_nodes": self._completed_nodes,
                "total_nodes": self._total_nodes,
                "percent": percent,
            },
        })

    def on_execution_started(self) -> None:
        """Emit execution_started event at the beginning of orchestration."""
        self._publish("execution_started", {
            "execution_round_id": self.execution_round_id,
            "status": "running",
        })

    def on_execution_completed(self) -> None:
        """Emit execution_completed terminal event."""
        self._publish("execution_completed", {
            "execution_round_id": self.execution_round_id,
            "status": "completed",
        })

    def on_execution_failed(self, error: str = "") -> None:
        """Emit execution_failed terminal event."""
        self._publish("execution_failed", {
            "execution_round_id": self.execution_round_id,
            "status": "failed",
            "error": error[:500],
        })

    def on_filetree_updated(
        self,
        new_files: list[str] | None = None,
        modified_files: list[str] | None = None,
        agent_name: str = "",
    ) -> None:
        """Emit filetree_updated event after artifacts are collected."""
        self._publish("filetree_updated", {
            "execution_round_id": self.execution_round_id,
            "new_files": new_files or [],
            "modified_files": modified_files or [],
            "files_count": len(new_files or []) + len(modified_files or []),
            "agent_name": agent_name,
        })


def _format_acceptance_tool_desc(
    tool_name: str, tool_input: dict[str, Any],
) -> str:
    """Build a short human-readable description for a tool call."""
    if tool_name == "Bash" or tool_name == "bash":
        cmd = tool_input.get("command", "")
        return cmd[:300] if cmd else "执行命令"
    if tool_name == "Read" or tool_name == "read":
        return tool_input.get("file_path", "读取文件")[:200]
    if tool_name in ("Edit", "Write"):
        return tool_input.get("file_path", "编辑文件")[:200]
    if tool_name == "Grep" or tool_name == "grep":
        pattern = tool_input.get("pattern", "")
        return f"搜索: {pattern[:100]}" if pattern else "搜索文件"
    # Fallback: show first value
    for v in tool_input.values():
        s = str(v)[:200]
        if s:
            return s
    return tool_name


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
    _, ext = os.path.splitext(file_path)
    return ext_map.get(ext.lower(), "")


# -----------------------------------------------------------------------
# A2A Orchestration (reuses protocol logic from orchestrator.py)
# -----------------------------------------------------------------------

class _A2AExecutor:
    """Lightweight A2A task executor for in-container use.

    Handles the A2A streaming protocol to communicate with local
    agent processes. Extracted from A2AOrchestrator to avoid importing
    the full Django-dependent orchestrator module.
    """

    def __init__(self, sse: ContainerSSEBridge) -> None:
        self.sse = sse
        self._httpx_clients: dict[str, Any] = {}

    async def execute_node(
        self,
        node_id: str,
        agent_url: str,
        agent_role: str,
        context: str,
    ) -> dict[str, Any]:
        """Send a task to a single A2A agent and collect the result.

        Args:
            node_id: TaskGraph node ID.
            agent_url: Agent A2A URL (e.g. http://127.0.0.1:8001).
            agent_role: Agent role name.
            context: Full task context string.

        Returns:
            Dict with keys: success, output_text, artifacts, usage, error.
        """
        from a2a.client import A2AClient, A2ACardResolver
        from a2a.types import (
            Message,
            MessageSendParams,
            Part,
            Role,
            SendStreamingMessageRequest,
            Task,
            TaskArtifactUpdateEvent,
            TaskStatusUpdateEvent,
            TextPart,
        )

        output = {
            "node_id": node_id,
            "agent_role": agent_role,
            "success": False,
            "output_text": "",
            "artifacts": [],
            "usage": {},
            "error": "",
        }

        self.sse.on_agent_status(node_id, agent_role, "working", "Starting...")

        try:
            # Get or create httpx client
            if agent_url not in self._httpx_clients:
                import httpx
                self._httpx_clients[agent_url] = httpx.AsyncClient(
                    timeout=600
                )
            http_client = self._httpx_clients[agent_url]

            resolver = A2ACardResolver(
                httpx_client=http_client, base_url=agent_url
            )
            card = await resolver.get_agent_card()
            client = A2AClient(
                httpx_client=http_client, agent_card=card, url=agent_url
            )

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

            async for event in client.send_message_streaming(request):
                result = event.root
                if hasattr(result, "error"):
                    output["error"] = str(result.error)
                    break

                inner = result.result

                if isinstance(inner, TaskStatusUpdateEvent):
                    state = inner.status.state.value
                    msg_text = ""
                    if inner.status.message and inner.status.message.parts:
                        for part in inner.status.message.parts:
                            root = (
                                part.root if hasattr(part, "root") else part
                            )
                            if hasattr(root, "text"):
                                msg_text += root.text
                    self.sse.on_agent_status(
                        node_id, agent_role, state, msg_text
                    )

                elif isinstance(inner, TaskArtifactUpdateEvent):
                    artifact = inner.artifact
                    art_data = _parse_artifact(artifact)
                    output["artifacts"].append(art_data)
                    if art_data.get("data"):
                        output["usage"] = art_data["data"].get("usage", {})
                    self.sse.on_agent_artifact(
                        node_id, agent_role, art_data.get("data", {})
                    )

                elif isinstance(inner, Task):
                    state = inner.status.state.value
                    output["success"] = state == "completed"
                    if not output["success"]:
                        output["error"] = f"Task ended: {state}"

                elif isinstance(inner, Message):
                    for part in inner.parts:
                        root = (
                            part.root if hasattr(part, "root") else part
                        )
                        if hasattr(root, "text"):
                            output["output_text"] += root.text

            if not output["error"] and output["artifacts"]:
                output["success"] = True

        except Exception as exc:
            logger.exception("[%s] A2A request failed", agent_role)
            output["error"] = str(exc)

        status = "completed" if output["success"] else "failed"
        msg = (
            output["output_text"][:200]
            if output["success"]
            else output["error"][:200]
        )
        self.sse.on_agent_status(node_id, agent_role, status, msg)
        return output

    # ------------------------------------------------------------------
    # Agent TaskBoard REST helpers
    # ------------------------------------------------------------------

    async def _get_http_client(self, agent_url: str) -> Any:
        """Get or create an httpx client for the given agent URL."""
        if agent_url not in self._httpx_clients:
            import httpx

            self._httpx_clients[agent_url] = httpx.AsyncClient(
                timeout=600
            )
        return self._httpx_clients[agent_url]

    async def push_tasks_to_agent(
        self,
        agent_url: str,
        tasks: list[dict],
    ) -> dict | None:
        """Push tasks to an agent's task board via POST /taskboard/tasks.

        Args:
            agent_url: Agent's base URL (e.g. http://127.0.0.1:8001).
            tasks: List of task dicts with keys: task_id, description,
                metadata, parent_task_id, etc.

        Returns:
            Updated board state dict, or None on failure.
        """
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.post(
                f"{agent_url}/taskboard/tasks",
                json={"tasks": tasks},
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to push tasks to %s", agent_url, exc_info=True,
            )
            return None

    async def update_agent_task(
        self,
        agent_url: str,
        task_id: str,
        status: str | None = None,
        output: str | None = None,
        error: str | None = None,
        metadata: dict[str, str] | None = None,
    ) -> dict | None:
        """Update a task on agent's board via PATCH /taskboard/tasks/{id}.

        Args:
            agent_url: Agent's base URL.
            task_id: Task ID to update.
            status: New status (pending, in_progress, completed, failed, blocked).
            output: Task output text.
            error: Error message.
            metadata: Additional metadata to merge.

        Returns:
            Updated task dict, or None on failure.
        """
        client = await self._get_http_client(agent_url)
        body: dict[str, Any] = {}
        if status is not None:
            body["status"] = status
        if output is not None:
            body["output"] = output
        if error is not None:
            body["error"] = error
        if metadata is not None:
            body["metadata"] = metadata

        try:
            resp = await client.patch(
                f"{agent_url}/taskboard/tasks/{task_id}",
                json=body,
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to update task %s on %s",
                task_id, agent_url, exc_info=True,
            )
            return None

    async def insert_tasks_to_agent(
        self,
        agent_url: str,
        tasks: list[dict],
        after_task_id: str | None = None,
    ) -> dict | None:
        """Insert new tasks into agent's board via POST /taskboard/tasks/insert.

        Used for mid-execution requirement changes.

        Args:
            agent_url: Agent's base URL.
            tasks: List of task dicts to insert.
            after_task_id: Insert after this task (None = append at end).

        Returns:
            Insert result dict, or None on failure.
        """
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.post(
                f"{agent_url}/taskboard/tasks/insert",
                json={
                    "after_task_id": after_task_id,
                    "tasks": tasks,
                },
            )
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to insert tasks to %s", agent_url, exc_info=True,
            )
            return None

    async def get_agent_taskboard(
        self,
        agent_url: str,
    ) -> dict | None:
        """Fetch agent's task board state via GET /taskboard.

        Returns:
            Board state dict, or None on failure.
        """
        client = await self._get_http_client(agent_url)
        try:
            resp = await client.get(f"{agent_url}/taskboard")
            resp.raise_for_status()
            return resp.json()
        except Exception:
            logger.warning(
                "Failed to get taskboard from %s", agent_url, exc_info=True,
            )
            return None

    async def execute_board(
        self,
        agent_url: str,
        agent_role: str,
        context: str,
        on_task_complete: Any = None,
        on_task_failed: Any = None,
    ) -> dict[str, Any]:
        """Trigger board-driven execution on an agent.

        Sends a single A2A message to the agent. Because the agent's board
        already has tasks, the executor enters board mode and processes all
        pending tasks sequentially.

        Per-task progress is reported via ``board-task-*`` artifacts.
        If *on_task_complete* / *on_task_failed* callbacks are provided
        they are called with ``(board_task_id, artifact_data)`` for each
        per-task artifact so the orchestrator can update its topology.

        Args:
            agent_url: Agent's A2A URL (e.g. ``http://127.0.0.1:8001``).
            agent_role: Agent role name.
            context: Supplementary context included in the A2A message.
            on_task_complete: ``async (task_id, data) -> None`` callback.
            on_task_failed: ``async (task_id, data) -> None`` callback.

        Returns:
            Dict with keys: success, task_results, usage, error.
        """
        from a2a.client import A2AClient, A2ACardResolver
        from a2a.types import (
            Message,
            MessageSendParams,
            Part,
            Role,
            SendStreamingMessageRequest,
            Task,
            TaskArtifactUpdateEvent,
            TaskStatusUpdateEvent,
            TextPart,
        )

        output: dict[str, Any] = {
            "agent_role": agent_role,
            "success": False,
            "task_results": [],
            "usage": {},
            "error": "",
        }

        self.sse.on_agent_status("board", agent_role, "working", "Board execution started")

        try:
            if agent_url not in self._httpx_clients:
                import httpx
                self._httpx_clients[agent_url] = httpx.AsyncClient(
                    timeout=1800  # board mode can run longer
                )
            http_client = self._httpx_clients[agent_url]

            resolver = A2ACardResolver(
                httpx_client=http_client, base_url=agent_url
            )
            card = await resolver.get_agent_card()
            client = A2AClient(
                httpx_client=http_client, agent_card=card, url=agent_url
            )

            request = SendStreamingMessageRequest(
                id=str(uuid.uuid4()),
                params=MessageSendParams(
                    message=Message(
                        role=Role.user,
                        parts=[Part(root=TextPart(text=context or "Execute your task board."))],
                        messageId=str(uuid.uuid4()),
                    ),
                ),
            )

            async for event in client.send_message_streaming(request):
                result = event.root
                if hasattr(result, "error"):
                    output["error"] = str(result.error)
                    break

                inner = result.result

                if isinstance(inner, TaskStatusUpdateEvent):
                    state = inner.status.state.value
                    msg_text = ""
                    if inner.status.message and inner.status.message.parts:
                        for part in inner.status.message.parts:
                            root = (
                                part.root if hasattr(part, "root") else part
                            )
                            if hasattr(root, "text"):
                                msg_text += root.text
                    self.sse.on_agent_status(
                        "board", agent_role, state, msg_text
                    )

                elif isinstance(inner, TaskArtifactUpdateEvent):
                    artifact = inner.artifact
                    art_data = _parse_artifact(artifact)
                    art_id = art_data.get("artifact_id", "")

                    if art_id.startswith("board-task-"):
                        # Per-task completion artifact
                        data = art_data.get("data", {})
                        board_tid = data.get("board_task_id", "")
                        task_success = data.get("success", False)
                        output["task_results"].append(data)

                        if board_tid:
                            if task_success and on_task_complete:
                                await on_task_complete(board_tid, data)
                            elif not task_success and on_task_failed:
                                await on_task_failed(board_tid, data)

                    elif art_id == "board-summary":
                        # Final summary
                        data = art_data.get("data", {})
                        output["usage"] = data.get("usage", {})
                        output["task_results"] = (
                            data.get("task_results", output["task_results"])
                        )

                elif isinstance(inner, Task):
                    state = inner.status.state.value
                    output["success"] = state == "completed"
                    if not output["success"]:
                        output["error"] = f"Board execution ended: {state}"

                elif isinstance(inner, Message):
                    pass  # Final message — already captured in artifacts

            if not output["error"] and output["task_results"]:
                output["success"] = all(
                    r.get("success") for r in output["task_results"]
                )

        except Exception as exc:
            logger.exception("[%s] Board execution failed", agent_role)
            output["error"] = str(exc)

        status = "completed" if output["success"] else "failed"
        self.sse.on_agent_status("board", agent_role, status, "")
        return output

    async def close(self) -> None:
        """Close all httpx clients."""
        for client in self._httpx_clients.values():
            await client.aclose()
        self._httpx_clients.clear()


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


# -----------------------------------------------------------------------
# Requirement watcher context (shared mutable state for the watcher task)
# -----------------------------------------------------------------------

from dataclasses import dataclass, field as dc_field


@dataclass
class _RequirementWatcherContext:
    """Mutable state shared between the requirement watcher and its handlers.

    Passed by reference to ``_requirement_watcher`` and all ``_handle_*``
    methods so they can update bookkeeping indices in-place.
    """

    conversation_id: str

    # Existing graph indices (same objects used by board execution)
    node_agent: dict[str, str]               # node_id -> agent_id
    agent_tasks_map: dict[str, list[dict]]   # agent_id -> [task dicts]
    dependents_map: dict[str, list[tuple[str, str]]]
    cross_blocks: dict[str, set[str]]
    completed: set[str]

    # Known requirement state — populated on first change event
    known_requirement_ids: set[str] = dc_field(default_factory=set)
    known_requirements: dict[str, dict] = dc_field(default_factory=dict)

    # requirement_id -> list of task_ids created for it
    requirement_task_map: dict[str, list[str]] = dc_field(default_factory=dict)

    # Tasks whose completion should trigger a rollback insertion
    # key: in-progress task_id, value: {requirement_id, content, agent_id}
    pending_rollbacks: dict[str, dict] = dc_field(default_factory=dict)


# -----------------------------------------------------------------------
# Main Container Orchestrator
# -----------------------------------------------------------------------

class ContainerOrchestrator:
    """Orchestrate multi-agent execution inside a single container.

    Manages the full lifecycle including multi-round retry:
    repo init, agent process spawning, DAG execution, branch merging,
    acceptance validation, retry on failure, and S3 upload.

    All rounds execute within the same container — no need to
    re-launch containers or involve Celery for retries.

    Args:
        config: Parsed configuration dict containing:
            - graph_data: TaskGraph dict (nodes, node_dependencies)
            - agent_configs: List of agent config dicts
            - llm_config: LLM credentials and settings
            - execution_round_id: UUID string
            - tenant_id: UUID string
            - project_id: Project ID string
            - requirement: Original user requirement text
            - max_rounds: Max retry rounds (default 3)
            - skip_acceptance: Whether to skip acceptance (default False)
    """

    # Acceptance threshold: 90% required for PASSED
    ACCEPTANCE_THRESHOLD = 0.9

    def __init__(self, config: dict[str, Any]) -> None:
        self.config = config
        self.execution_round_id = config["execution_round_id"]
        self.tenant_id = config["tenant_id"]
        self.project_id = config.get("project_id", "")
        self.requirement = config.get("requirement", "")
        self.max_rounds = config.get("max_rounds", 3)
        self.skip_acceptance = config.get("skip_acceptance", False)

        from .workspace_manager import WorkspaceManager
        from .process_launcher import ProcessLauncher

        self.workspace = WorkspaceManager(
            repo_dir="/workspace/repo",
            worktree_base="/workspace",
        )
        self._use_delivery_repo = config.get("use_delivery_repo", True)
        self._repo_layout: dict[str, list[str]] | None = None
        self.launcher = ProcessLauncher()
        self.sse = ContainerSSEBridge(
            execution_round_id=self.execution_round_id,
            tenant_id=self.tenant_id,
            project_id=self.project_id,
            redis_url=os.environ.get("REDIS_URL", ""),
        )
        self.executor = _A2AExecutor(sse=self.sse)

        self._agent_instances: dict[str, Any] = {}

        # Cumulative token usage across all agents
        self._cumulative_usage: dict[str, float] = {
            "input_tokens": 0,
            "output_tokens": 0,
            "total_cost_usd": 0.0,
            "num_turns": 0,
        }

        # --- API Client: for fetching data from Django backend ---
        from .api_client import HiveCoreAPIClient

        backend_url = config.get(
            "backend_api_url",
            os.environ.get("BACKEND_API_URL", ""),
        )
        auth_token = config.get(
            "backend_auth_token",
            os.environ.get("BACKEND_AUTH_TOKEN", ""),
        )
        self.api_client = HiveCoreAPIClient(
            base_url=backend_url,
            auth_token=auth_token,
        ) if backend_url else None

        # --- TaskBoard: project-level task board visible to all agents ---
        from hivecore_core.ones.task_board import (
            AgentTaskBoard,
            ProjectTaskBoard,
            TaskItem,
            TaskItemStatus,
        )
        from hivecore_core.ones.intent import AcceptanceCriteria

        self.task_board = ProjectTaskBoard(project_id=self.project_id)
        self.task_board.set_acceptance_criteria(AcceptanceCriteria(
            description=self.requirement[:500],
            metrics={"quality": 0.9, "completion": 0.9},
        ))

        # Shared directory for inter-agent communication
        self._shared_dir = "/workspace/shared"

        # Subtask → requirement mapping (populated after B.5 expansion)
        # Key: subtask node_id, Value: set of requirement node_ids
        self._subtask_to_reqs: dict[str, set[str]] = {}
        # Requirement → subtask mapping (reverse index)
        self._req_to_subtasks: dict[str, set[str]] = {}

        # Known requirement IDs — for change detection during execution
        self._known_requirement_ids: set[str] = set()
        # Conversation ID — resolved from project during Phase A-1
        self._conversation_id: str | int = ""

    def _accumulate_usage(self, usage: dict) -> None:
        """Accumulate agent usage data and emit a progress event with totals."""
        if not usage:
            return
        for k, v in usage.items():
            if isinstance(v, (int, float)):
                self._cumulative_usage[k] = (
                    self._cumulative_usage.get(k, 0) + v
                )
        total_tokens = int(
            self._cumulative_usage.get("input_tokens", 0)
            + self._cumulative_usage.get("output_tokens", 0)
        )
        self.sse.on_progress(
            phase="usage_update",
            total_tokens=total_tokens,
            total_cost_usd=self._cumulative_usage.get("total_cost_usd", 0),
            total_llm_calls=int(
                self._cumulative_usage.get("num_turns", 0)
            ),
        )

    # ------------------------------------------------------------------
    # Phase A-1: Fetch project data via API + AA analysis
    # ------------------------------------------------------------------

    async def _fetch_and_plan(self) -> tuple[dict, list[dict], dict]:
        """Fetch project data from Django API and build TaskGraph.

        Replaces the Celery-side ``_build_graph_and_configs()``: all AA
        analysis (requirement parsing, agent selection, graph construction)
        happens inside the container.

        Returns:
            Tuple of (graph_data, agent_configs, llm_config).

        Raises:
            RuntimeError: If API client is not configured or fetch fails.
        """
        if not self.api_client:
            raise RuntimeError(
                "API client not configured — cannot fetch project data. "
                "Set backend_api_url in config or BACKEND_API_URL env var."
            )

        self.sse.on_progress(
            phase="planning",
            message="Fetching project data from backend...",
        )

        # 1. Fetch execution round to get project_id + requirement
        round_data = await self.api_client.get_execution_round(
            self.execution_round_id
        )
        project_id = round_data.get("project")
        self.project_id = str(project_id) if project_id else self.project_id
        self.requirement = round_data.get("requirement_text", "") or self.requirement
        options = round_data.get("options") or {}
        self.max_rounds = options.get("max_rounds", self.max_rounds)
        self.skip_acceptance = options.get("skip_validation", self.skip_acceptance)

        # 2. Fetch project details
        project_data = await self.api_client.get_project(self.project_id)
        main_conv = project_data.get("main_conversation")
        self._conversation_id = (
            main_conv.get("id") if isinstance(main_conv, dict)
            else main_conv or ""
        )
        artifact_type = project_data.get("artifact_type", "")
        deliverables = project_data.get("deliverables", [])
        project_description = project_data.get("description", "")

        # Store in config for downstream phases (acceptance, etc.)
        self.config["artifact_type"] = artifact_type
        self.config["deliverables"] = deliverables

        # 3. Fetch requirements
        requirements_data: list[dict] = []
        if self._conversation_id:
            requirements_data = await self.api_client.get_requirements(
                self._conversation_id
            )
        self._known_requirement_ids = {
            str(r["id"]) for r in requirements_data
        }
        self._requirements_data = requirements_data

        # 4. Fetch team members
        team_members = await self.api_client.get_team_members(
            self.project_id
        )

        # 5. Fetch files + design sessions (for reference materials)
        project_files = await self.api_client.get_project_files(
            self.project_id
        )
        design_sessions = await self.api_client.get_design_sessions(
            self.project_id
        )
        self.config["project_files"] = project_files
        self.config["design_sessions"] = design_sessions

        logger.info(
            "Fetched project data: %d requirements, %d team members, "
            "%d files, %d design sessions",
            len(requirements_data),
            len(team_members),
            len(project_files),
            len(design_sessions),
        )

        self.sse.on_progress(
            phase="planning",
            message=(
                f"Analyzing {len(requirements_data)} requirements "
                f"with {len(team_members)} agents..."
            ),
        )

        # 6. Build IntentRequest from API data (no Django ORM needed)
        graph_data, agent_configs = self._build_graph_from_api_data(
            requirements_data=requirements_data,
            team_members=team_members,
            project_description=project_description,
            artifact_type=artifact_type,
        )

        # 7. LLM config from env (already available in container)
        llm_config = self.config.get("llm_config", {})
        if not llm_config:
            llm_config = {
                "anthropic_api_key": os.environ.get("ANTHROPIC_API_KEY", ""),
                "anthropic_base_url": os.environ.get("ANTHROPIC_BASE_URL", ""),
                "anthropic_auth_token": os.environ.get("ANTHROPIC_AUTH_TOKEN", ""),
                "model": os.environ.get("CLAUDE_CODE_MODEL", ""),
            }

        total_nodes = len(graph_data.get("nodes", []))
        self.sse.on_progress(
            phase="planning",
            message=(
                f"Task graph built: {total_nodes} task(s), "
                f"{len(agent_configs)} agent(s)"
            ),
            total_tasks=total_nodes,
        )

        return graph_data, agent_configs, llm_config

    def _build_graph_from_api_data(
        self,
        requirements_data: list[dict],
        team_members: list[dict],
        project_description: str,
        artifact_type: str,
    ) -> tuple[dict, list[dict]]:
        """Build TaskGraph and agent configs from API response data.

        Equivalent to ``hivecore_runner.build_task_graph_from_requirement``
        but operates on serialized dicts instead of Django ORM objects.

        Args:
            requirements_data: Requirements from API (id, content, type,
                delivery_standards).
            team_members: Team members from API (agent nested with
                id, name, agent_no, duty).
            project_description: Project description text.
            artifact_type: Project artifact type.

        Returns:
            Tuple of (graph_data dict, agent_configs list).
        """
        from hivecore_core.aa import Requirement as HiveCoreRequirement
        from hivecore_core.ones.intent import IntentRequest
        from hivecore_core.ones.task_graph import TaskGraphBuilder

        # --- Build IntentRequest from API data ---
        requirements: dict[str, HiveCoreRequirement] = {}
        utterance_parts: list[str] = []

        actionable = [
            r for r in requirements_data if r.get("type") == "requirement"
        ]
        constraints = [
            r for r in requirements_data
            if r.get("type") in ("constraint", "preference")
        ]

        for i, req in enumerate(actionable):
            req_id = f"req-{req['id']}"
            content = req.get("content", "")
            utterance_parts.append(f"{i + 1}. {content}")

            # Build delivery standards text
            standards = req.get("delivery_standards", [])
            standards_text = ""
            if standards:
                std_items = [
                    s.get("content", "") if isinstance(s, dict) else str(s)
                    for s in standards
                ]
                standards_text = "; ".join(std_items)

            hc_req = HiveCoreRequirement(
                tags=self._infer_tags(content, artifact_type),
                domains=[],
                notes=content + (
                    f"\n\nDelivery standards: {standards_text}"
                    if standards_text else ""
                ),
            )
            requirements[req_id] = hc_req

        # Add constraints to utterance
        if constraints:
            utterance_parts.append("\nConstraints:")
            for c in constraints:
                utterance_parts.append(f"- {c.get('content', '')}")

        utterance = "\n".join(utterance_parts) or project_description or ""
        self.requirement = utterance  # Update for downstream

        intent = IntentRequest(
            user_id=f"project-{self.project_id}",
            utterance=utterance,
            project_id=self.project_id,
            notes=project_description or "",
            requirements=requirements,
        )

        # --- Register team members as candidates ---
        from hivecore_core.aa import (
            AgentCapabilities,
            AgentProfile,
            StaticScore,
        )
        from hivecore_core.ones.intent import AssistantOrchestrator

        orchestrator = AssistantOrchestrator()
        candidate_profiles: list[AgentProfile] = []
        for tm in team_members:
            agent_data = tm.get("agent") or {}
            agent_no = agent_data.get("agent_no", "")
            agent_name = agent_data.get("name", "")
            duty = agent_data.get("duty", "")

            if not agent_no:
                continue

            duty_tags = {
                t.strip() for t in duty.split(",") if t.strip()
            }
            candidate_profiles.append(AgentProfile(
                agent_id=agent_no,
                name=agent_name,
                static_score=StaticScore(
                    performance=0.5,
                    recognition=0.5,
                    brand_certified=0.0,
                    metaso_generated=(
                        1.0 if agent_no.startswith("metaso_") else 0.0
                    ),
                ),
                capabilities=AgentCapabilities(
                    tags=duty_tags,
                    description=duty,
                ),
                is_cold_start=True,
                s_base=0.8,
            ))
        orchestrator.register_candidates(candidate_profiles)

        logger.info(
            "Registered %d candidates for %d requirements",
            len(orchestrator._candidates),
            len(requirements),
        )

        # --- AA strategy planning ---
        from hivecore_core.ones.intent import AcceptanceCriteria

        acceptance = AcceptanceCriteria(
            description=utterance[:500],
            metrics={"quality": 0.9, "completion": 0.9},
        )

        try:
            plan = orchestrator.plan_strategy(
                intent=intent,
                acceptance=acceptance,
            )
            logger.info(
                "AA plan: rankings=%d, team_selections=%d, edges=%d",
                len(plan.rankings),
                len(plan.team_selections),
                len(plan.edges),
            )
        except Exception as e:
            logger.warning("AA plan_strategy failed: %s, using fallback", e)
            plan = self._fallback_assignment(intent, team_members)

        # --- Build TaskGraph ---
        builder = TaskGraphBuilder()
        edges = plan.edges
        graph = builder.build(
            requirements=plan.requirement_map,
            rankings=plan.rankings,
            edges=edges,
            team_selections=plan.team_selections,
        )

        # --- Serialize to graph_data ---
        # Build agent_no → display_name mapping
        name_map = {}
        for tm in team_members:
            agent_data = tm.get("agent") or {}
            if agent_data.get("agent_no"):
                name_map[agent_data["agent_no"]] = agent_data.get("name", "")

        nodes_data = []
        node_dependencies: dict[str, list[str]] = {}
        for node in graph.nodes():
            raw_agent_id = node.assigned_agent_id or ""
            agent_name = (
                (node.metadata.get("agent_name") if node.metadata else None)
                or raw_agent_id
                or ""
            )
            # Resolve display name from team members
            if raw_agent_id:
                for tm_no, tm_name in name_map.items():
                    if (raw_agent_id == tm_no
                            or raw_agent_id in tm_no):
                        agent_name = tm_name
                        break
                # Prefix matching fallback
                if not any(
                    raw_agent_id == tm_no or raw_agent_id in tm_no
                    for tm_no in name_map
                ):
                    prefix = raw_agent_id.split("-")[0].split("_")[0]
                    for tm_no, tm_name in name_map.items():
                        if prefix and prefix == tm_no.split("_")[0]:
                            agent_name = tm_name
                            break

            # Final fallback: use metadata role or node_id
            if not agent_name:
                agent_name = (
                    (node.metadata.get("role") if node.metadata else None)
                    or (node.metadata.get("agent_role") if node.metadata else None)
                    or node.node_id
                )

            node_data = {
                "node_id": node.node_id,
                "agent_id": raw_agent_id,
                "agent_no": raw_agent_id,
                "agent_name": agent_name,
                "agent_ids": node.assigned_agent_ids,
                "assigned_agent_ids": node.assigned_agent_ids,
                "requirement": (
                    node.requirement.to_dict()
                    if hasattr(node.requirement, "to_dict")
                    else str(node.requirement)
                ),
                "status": (
                    node.status.value
                    if hasattr(node.status, "value")
                    else str(node.status)
                ),
                "metadata": node.metadata or {},
            }
            nodes_data.append(node_data)
            node_dependencies[node.node_id] = sorted(node.dependencies)

        graph_data = {
            "nodes": nodes_data,
            "node_dependencies": node_dependencies,
            "topological_order": graph.topological_order(),
            "completed_nodes": [],
        }

        # --- Build agent configs ---
        seen_roles: dict[str, dict] = {}
        for node_data in nodes_data:
            agent_ids = node_data.get("assigned_agent_ids") or []
            meta = node_data.get("metadata") or {}
            for aid in agent_ids:
                if aid not in seen_roles:
                    if meta.get("is_scaffold"):
                        seen_roles[aid] = {
                            "agent_id": aid,
                            "role": "scaffold",
                            "system_prompt": self._get_scaffold_prompt(),
                        }
                    else:
                        role = self._agent_id_to_role(aid)
                        seen_roles[aid] = {
                            "agent_id": aid,
                            "role": role,
                            "system_prompt": self._get_agent_prompt(role),
                        }

        agent_configs = list(seen_roles.values())
        if not agent_configs:
            agent_configs = [{
                "agent_id": "agent-general",
                "role": "developer",
                "system_prompt": "You are a full-stack developer.",
            }]

        # Build role → display_name mapping for SSE events
        role_name_map: dict[str, str] = {}
        for config in agent_configs:
            agent_id = config["agent_id"]
            role = config["role"]
            display_name = name_map.get(agent_id, "")
            if display_name:
                role_name_map[role] = display_name
        self.sse.set_agent_names(role_name_map)

        return graph_data, agent_configs

    @staticmethod
    def _infer_tags(content: str, artifact_type: str = "") -> list[str]:
        """Infer capability tags from requirement content.

        Args:
            content: Requirement text.
            artifact_type: Project artifact type.

        Returns:
            List of inferred tag strings.
        """
        tags: list[str] = []
        lower = content.lower()

        tag_keywords = {
            "frontend": ["前端", "页面", "ui", "界面", "react", "vue", "css"],
            "backend": ["后端", "api", "接口", "数据库", "服务端", "server"],
            "design": ["设计", "原型", "视觉", "ux", "ui设计"],
            "mobile": ["移动", "app", "ios", "android", "小程序"],
            "devops": ["部署", "ci", "docker", "运维", "监控"],
            "testing": ["测试", "qa", "自动化测试"],
        }
        for tag, keywords in tag_keywords.items():
            if any(kw in lower for kw in keywords):
                tags.append(tag)

        if artifact_type:
            tags.append(artifact_type)

        return tags or ["general"]

    @staticmethod
    def _agent_id_to_role(agent_id: str) -> str:
        """Convert agent ID to a role name."""
        role = agent_id.lower()
        for suffix in ("_agent", "-agent", "_specialist", "-specialist"):
            role = role.replace(suffix, "")
        role = role.rstrip("_-0123456789")
        return role or "developer"

    def _get_scaffold_prompt(self) -> str:
        """Generate system prompt for the scaffold agent."""
        return (
            "You are a project planner. Your job is to analyze the "
            "requirement and create the initial project structure "
            "(directory layout, config files, dependencies). "
            "Do NOT implement features — only scaffold.\n\n"
            f"Requirement:\n{self.requirement[:2000]}"
        )

    def _get_agent_prompt(self, role: str) -> str:
        """Generate system prompt for a work agent."""
        return (
            f"You are a {role} developer working on a team project. "
            "Complete your assigned tasks, write clean code, and "
            "commit your changes. Coordinate with other agents via "
            "the shared directory if needed."
        )

    def _fallback_assignment(
        self,
        intent: Any,
        team_members: list[dict],
    ) -> Any:
        """Fallback: round-robin assign requirements to team members.

        Used when AA plan_strategy fails.

        Args:
            intent: IntentRequest with requirements.
            team_members: Team member dicts from API.

        Returns:
            A StrategyPlan-compatible object.
        """
        from hivecore_core.aa import (
            AgentCapabilities,
            AgentProfile,
            CandidateRanking,
            RequirementFitBreakdown,
            StaticScore,
        )

        default_score = StaticScore()
        default_caps = AgentCapabilities()

        agent_profiles: list[AgentProfile] = []
        for tm in team_members:
            agent_data = tm.get("agent") or {}
            agent_no = agent_data.get("agent_no", "")
            if agent_no:
                agent_profiles.append(AgentProfile(
                    agent_id=agent_no,
                    name=agent_data.get("name", ""),
                    static_score=default_score,
                    capabilities=default_caps,
                    is_cold_start=True,
                    s_base=0.5,
                ))

        if not agent_profiles:
            agent_profiles = [AgentProfile(
                agent_id="agent-general",
                name="General Developer",
                static_score=default_score,
                capabilities=default_caps,
                is_cold_start=True,
                s_base=0.5,
            )]

        # Simple round-robin
        rankings: dict[str, CandidateRanking] = {}
        req_keys = list(intent.requirements.keys())
        for i, req_id in enumerate(req_keys):
            profile = agent_profiles[i % len(agent_profiles)]
            rankings[req_id] = CandidateRanking(
                profile=profile,
                s_base=0.5,
                requirement_fit=RequirementFitBreakdown(
                    score=0.5,
                    matched={},
                    missing={},
                    partial_matches={},
                    rationales=["fallback: round-robin assignment"],
                ),
                combined_score=0.5,
                cold_start_slot_reserved=False,
            )

        # Build a plan-like object
        class _FallbackPlan:
            def __init__(self, requirement_map, rankings_, edges_):
                self.requirement_map = requirement_map
                self.rankings = rankings_
                self.team_selections = {}
                self.edges = edges_

        return _FallbackPlan(
            requirement_map=intent.requirements,
            rankings_=rankings,
            edges_=[],
        )

    # ------------------------------------------------------------------
    # Phase A-0: Reference materials (user files + design prototypes)
    # ------------------------------------------------------------------

    def _prepare_reference_materials(self) -> None:
        """Download user-uploaded files and design prototypes into shared dir.

        Creates:
        - /workspace/shared/references/   — user-uploaded documents
        - /workspace/shared/prototypes/   — design session EPGZ files
        - /workspace/shared/references/_index.md — manifest for agents
        """
        refs_dir = os.path.join(self._shared_dir, "references")
        proto_dir = os.path.join(self._shared_dir, "prototypes")
        os.makedirs(refs_dir, exist_ok=True)
        os.makedirs(proto_dir, exist_ok=True)

        index_lines: list[str] = ["# Reference Materials\n"]

        # --- User-uploaded files ---
        project_files = self.config.get("project_files", [])
        if project_files:
            index_lines.append("## User-Uploaded Files\n")

        for finfo in project_files:
            name = finfo.get("name", "unknown")

            # Write extracted text as readable reference
            extracted = finfo.get("extracted_text", "")
            summary = finfo.get("content_summary", "")
            if extracted or summary:
                safe_name = name.replace("/", "_").replace("\\", "_")
                ref_path = os.path.join(refs_dir, f"{safe_name}.md")
                with open(ref_path, "w", encoding="utf-8") as f:
                    f.write(f"# {name}\n\n")
                    if summary:
                        f.write(f"## Summary\n\n{summary}\n\n")
                    if extracted:
                        f.write(f"## Content\n\n{extracted}\n")
                index_lines.append(
                    f"- **{name}** ({finfo.get('file_type', '?')}): "
                    f"`references/{safe_name}.md`"
                )
                logger.info("Reference file: %s → %s", name, ref_path)
            else:
                # No text content — just note the file in the index
                url = finfo.get("url", "")
                index_lines.append(
                    f"- **{name}** ({finfo.get('file_type', '?')})"
                    + (f" — URL: {url}" if url else " — no text content")
                )

            # Also try to download the raw file from S3 for binary refs
            url = finfo.get("url", "")
            if url and not extracted:
                self._download_s3_url(url, refs_dir, name)

        # --- Design prototypes ---
        design_sessions = self.config.get("design_sessions", [])
        if design_sessions:
            index_lines.append("\n## Design Prototypes\n")

        for ds in design_sessions:
            sid = ds.get("session_id", "?")
            pages = ds.get("page_names", [])
            page_info = ", ".join(pages[:10]) if pages else "no pages"
            index_lines.append(
                f"- **Design {sid}** ({ds.get('page_count', 0)} pages: "
                f"{page_info})"
            )

            # Write state summary as readable reference
            state_summary = ds.get("state_summary", {})
            if state_summary or pages:
                summary_path = os.path.join(
                    proto_dir, f"design_{sid[:8]}.md"
                )
                with open(summary_path, "w", encoding="utf-8") as f:
                    f.write(f"# Design Prototype {sid}\n\n")
                    f.write(f"Pages: {page_info}\n\n")
                    if state_summary:
                        f.write("## State Summary\n\n")
                        f.write(json.dumps(
                            state_summary, indent=2, ensure_ascii=False
                        ))
                        f.write("\n")

            # Download EPGZ from S3 if available
            epgz_key = ds.get("epgz_s3_key", "")
            if epgz_key:
                self._download_s3_key(
                    epgz_key, proto_dir, f"design_{sid[:8]}.epgz"
                )
                index_lines.append(
                    f"  - EPGZ file: `prototypes/design_{sid[:8]}.epgz`"
                )

        # Write index file
        index_path = os.path.join(refs_dir, "_index.md")
        with open(index_path, "w", encoding="utf-8") as f:
            f.write("\n".join(index_lines) + "\n")

        total = len(project_files) + len(design_sessions)
        if total:
            logger.info(
                "Prepared %d reference materials (%d files, %d prototypes)",
                total, len(project_files), len(design_sessions),
            )

    # ------------------------------------------------------------------
    # ------------------------------------------------------------------
    # Per-agent MCP configuration
    # ------------------------------------------------------------------

    async def _start_mcp_agent(
        self,
        agent_port_map: dict[str, dict],
        llm_config: dict,
    ) -> str | None:
        """Start the dedicated MCP Agent as a service agent.

        The MCP Agent runs alongside work agents and provides dynamic MCP
        server discovery, installation, and hot-reload for the team.  Other
        agents communicate with it via ``ask_peer("mcp-agent", ...)``.

        Args:
            agent_port_map: Pre-computed port map (will be mutated to
                include the MCP Agent entry).
            llm_config: LLM config dict (api key, model, etc.).

        Returns:
            The MCP Agent's agent_id, or ``None`` if startup failed.
        """
        mcp_agent_id = "mcp-agent"
        mcp_agent_role = "mcp-manager"

        # Build peers: MCP Agent can see all work agents
        peers = {
            k: v for k, v in agent_port_map.items() if k != mcp_agent_id
        }
        peers_json = json.dumps(peers, ensure_ascii=False)

        # MCP Agent's own MCP config: mcp_manager tools + peer-comm
        mcp_servers: dict = {}

        # mcp-manager: provides search/install/push tools
        mcp_servers["mcp-manager"] = {
            "command": "python3",
            "args": ["-m", "mcp_manager.server"],
            "env": {
                "TEAM_PEERS": peers_json,
                "AGENT_ID": mcp_agent_id,
                "SMITHERY_API_KEY": os.environ.get("SMITHERY_API_KEY", ""),
                "GITHUB_TOKEN": os.environ.get("GITHUB_TOKEN", ""),
            },
        }

        # peer-comm: so MCP Agent can also query work agents
        mcp_servers["peer-comm"] = {
            "command": "python3",
            "args": ["-m", "peer_comm.server"],
            "env": {
                "TEAM_PEERS": peers_json,
                "AGENT_ID": mcp_agent_id,
            },
        }

        mcp_config_json = json.dumps(
            {"mcpServers": mcp_servers}, ensure_ascii=False,
        )

        system_prompt = (
            "You are the **MCP Manager Agent** for this team. "
            "Your sole responsibility is to help team members get the "
            "MCP (Model Context Protocol) tool servers they need.\n\n"
            "When a team member asks for a new capability:\n"
            "1. Use `search_mcp_servers` to find relevant MCP servers.\n"
            "2. Evaluate the options (prefer Smithery websocket servers "
            "   — they need no local installation).\n"
            "3. Use `install_mcp_for_agent` to push the config to the "
            "   requesting agent.\n"
            "4. Confirm what was installed and that it will be available "
            "   for their next task.\n\n"
            "You can also proactively check what MCPs agents have via "
            "`list_agent_mcps` and suggest additions if you see gaps.\n\n"
            "IMPORTANT: You do NOT write code or modify files. "
            "You only manage MCP server configurations."
        )

        # MCP Agent uses a temp workspace (it doesn't produce code)
        mcp_work_dir = os.path.join(
            os.environ.get("WORKSPACE_DIR", "/workspace"),
            "mcp-agent",
        )
        os.makedirs(mcp_work_dir, exist_ok=True)

        try:
            inst = await self.launcher.start_agent(
                agent_id=mcp_agent_id,
                role=mcp_agent_role,
                system_prompt=system_prompt,
                workspace_dir=mcp_work_dir,
                team_peers=peers_json,
                mcp_config=mcp_config_json,
                **{k: v for k, v in llm_config.items()
                   if k not in ("agent_id", "role", "system_prompt",
                                "workspace_dir", "team_peers",
                                "mcp_config")},
            )
            ready = await self.launcher.wait_for_agents([inst])
            if ready:
                self._agent_instances[mcp_agent_id] = ready[0]
                logger.info(
                    "[MCP Agent] Started with %d peers: %s",
                    len(peers), list(peers.keys()),
                )
                return mcp_agent_id
            else:
                logger.warning("[MCP Agent] Failed to become ready")
                return None

        except Exception as exc:
            logger.warning("[MCP Agent] Failed to start: %s", exc)
            return None

    def _build_agent_mcp_config(
        self,
        agent_cfg: dict,
        peers: dict[str, dict],
    ) -> str:
        """Build per-agent MCP config JSON for ``--mcp-config``.

        Combines:
        1. **Base MCP servers** from container-level ``MCP_CONFIG`` env var
           (e.g. mcp-metaso configured in start.sh)
        2. **Manifest MCP servers** from agent's profile (role-specific tools)
        3. **peer-comm** MCP server for A2A inter-agent communication

        Additional MCP servers can be pushed dynamically by the MCP Agent
        via the ``PATCH /agent/mcp-config`` hot-reload endpoint.

        Returns:
            JSON string for Claude CLI ``--mcp-config`` flag, or empty string.
        """
        servers: dict[str, dict] = {}

        # 1. Base MCP servers (from container MCP_CONFIG)
        global_mcp = os.environ.get("MCP_CONFIG", "")
        if global_mcp:
            try:
                global_cfg = json.loads(global_mcp)
                servers.update(global_cfg.get("mcpServers", {}))
            except (json.JSONDecodeError, TypeError):
                pass

        # 2. Manifest MCP servers (agent-specific)
        manifest_mcp = agent_cfg.get("mcp_servers", {})
        if isinstance(manifest_mcp, dict):
            for name, cfg in manifest_mcp.items():
                if isinstance(cfg, dict):
                    servers[name] = {
                        "command": cfg.get("command", ""),
                        "args": cfg.get("args", []),
                        **({"env": cfg["env"]} if cfg.get("env") else {}),
                    }

        # 3. peer-comm MCP server for A2A inter-agent communication
        agent_id = agent_cfg.get("agent_id", "")
        if peers:
            peers_json = json.dumps(peers, ensure_ascii=False)
            servers["peer-comm"] = {
                "command": "python3",
                "args": ["-m", "peer_comm.server"],
                "env": {
                    "TEAM_PEERS": peers_json,
                    "AGENT_ID": agent_id,
                },
            }

        if not servers:
            return ""

        return json.dumps({"mcpServers": servers}, ensure_ascii=False)

    @staticmethod
    def _build_identity_prompt(
        agent_id: str,
        role: str,
        cfg: dict,
        peers: dict[str, dict],
    ) -> str:
        """Build an identity preamble for the agent's system prompt.

        Gives the agent self-awareness: who it is, what it's responsible
        for, who its teammates are, and communication guidelines.
        """
        tags = cfg.get("tags", [])
        domains = cfg.get("domains", [])
        assigned = cfg.get("assigned_requirements", [])

        lines = [f"# 身份: {role} ({agent_id})\n"]

        # Expertise areas
        expertise = list(dict.fromkeys(
            (tags if isinstance(tags, list) else [])
            + (domains if isinstance(domains, list) else [])
        ))
        if expertise:
            lines.append(f"**专长**: {', '.join(expertise)}")

        # Responsibility scope
        if assigned:
            lines.append("\n**职责范围**:")
            for req in assigned:
                if isinstance(req, str):
                    lines.append(f"- {req}")
                elif isinstance(req, dict):
                    lines.append(
                        f"- {req.get('title', req.get('id', ''))}"
                    )

        # Team awareness
        if peers:
            lines.append("\n**团队成员**:")
            for pid, pinfo in peers.items():
                prole = pinfo.get("role", pid)
                lines.append(f"- {prole} (`{pid}`)")
            lines.append(
                "\n如果你需要其他成员的信息（如 API 格式、设计规范），"
                "可以使用 `ask_peer` 工具直接询问，无需猜测。"
            )

        # Behavioral guidelines
        lines.append(
            "\n**行为准则**: 只做职责范围内的工作。"
            "遇到不确定的跨领域决策时，通过 `ask_peer` 确认或"
            "在 `/workspace/shared/messages/` 中留言。"
        )

        # MCP dynamic install protocol
        if any(
            p.get("role") == "mcp-manager" for p in peers.values()
        ):
            lines.append(
                "\n**MCP 动态安装**: 如果你的任务需要某种外部工具"
                "（如图片生成、数据库访问、PDF 解析等）但当前没有对应"
                "的 MCP 服务器，请通过 `ask_peer` 联系 `mcp-agent`，"
                "描述你需要的能力。MCP Agent 会搜索并安装到你的环境。"
                "安装完成后，在你的输出中包含标记 `[MCP_RELOAD]`，"
                "系统会自动用新的 MCP 重新执行当前任务。"
            )

        return "\n".join(lines)

    # ------------------------------------------------------------------
    # Phase A-1: Build agent skills (Metaso profile + search → SKILL.md)
    # ------------------------------------------------------------------

    async def _build_agent_skills(
        self, agent_configs: list[dict],
    ) -> None:
        """Package Metaso agent profiles as Claude Code skills.

        For each Metaso agent, generates a ``SKILL.md`` under
        ``/home/node/.claude/skills/{agent_id}/`` containing:
        - YAML frontmatter (name, description, tags)
        - System prompt (role definition from LLM)
        - Domain knowledge from Metaso search results
        - Task scope from assigned requirements

        Claude Code auto-discovers ``~/.claude/skills/*/SKILL.md``,
        so agents can invoke these via ``/skill`` without extra config.
        """
        # Collect Metaso agent data from agent_configs + team_members
        agents: list[dict] = []  # full profile dicts
        for cfg in agent_configs:
            if cfg.get("source_type") == "metaso":
                agents.append(cfg)

        for tm in self.config.get("team_members", []):
            if tm.get("source_type") != "metaso":
                continue
            aid = tm.get("agent_id", "")
            if aid and not any(a.get("agent_id") == aid for a in agents):
                profile = tm.get("profile", {})
                agents.append({
                    "agent_id": aid,
                    "name": tm.get("name", aid),
                    "role": tm.get("role", ""),
                    "tags": profile.get("tags", tm.get("tags", [])),
                    "domains": profile.get("domains", tm.get("domains", [])),
                    "system_prompt": profile.get("system_prompt", ""),
                    "search_query": profile.get("search_query", ""),
                    "assigned_requirements": profile.get(
                        "assigned_requirements", []
                    ),
                    "source_type": "metaso",
                })

        if not agents:
            return

        # Pre-search domain knowledge via Metaso API
        search_results = await self._metaso_batch_search(agents)

        # Fetch full-text for each search result URL via Metaso reader
        # reader_results: {agent_id: [{title, url, content}, ...]}
        reader_results = await self._metaso_batch_read(search_results)

        skills_base = "/home/node/.claude/skills"
        built = 0
        for agent_data in agents:
            aid = agent_data["agent_id"]
            search_data = search_results.get(aid, {})
            articles = reader_results.get(aid, [])

            skill_dir = os.path.join(skills_base, aid)
            os.makedirs(skill_dir, exist_ok=True)

            # Save full-text articles as references/*.md
            ref_dir = os.path.join(skill_dir, "references")
            if articles:
                os.makedirs(ref_dir, exist_ok=True)
            ref_files: list[dict] = []
            for i, article in enumerate(articles, 1):
                title = article.get("title", f"ref_{i}")
                safe_title = (
                    title[:60]
                    .replace("/", "_").replace("\\", "_")
                    .replace(":", "_").replace("?", "_")
                    .replace('"', "").replace("*", "")
                    .strip()
                )
                fname = f"{i}_{safe_title}.md"
                fpath = os.path.join(ref_dir, fname)
                content = article.get("content", "")
                url = article.get("url", "")
                with open(fpath, "w", encoding="utf-8") as f:
                    f.write(f"# {title}\n\n")
                    if url:
                        f.write(f"来源: {url}\n\n")
                    f.write(content)
                ref_files.append({
                    "title": title, "url": url, "file": fname,
                })

            skill_md = self._format_skill_md(
                agent_data, search_data, ref_files,
            )
            if not skill_md:
                continue

            path = os.path.join(skill_dir, "SKILL.md")
            with open(path, "w", encoding="utf-8") as f:
                f.write(skill_md)
            built += 1
            logger.info("Skill built: %s → %s (%d refs)", aid, path, len(ref_files))

        if built:
            logger.info("Built %d agent skill(s)", built)

    async def _metaso_batch_search(
        self, agents: list[dict],
    ) -> dict[str, dict]:
        """Search Metaso for each agent that has a search_query.

        Returns:
            Dict mapping agent_id → raw Metaso API response.
        """
        metaso_api_key = os.environ.get("METASO_API_KEY", "")
        if not metaso_api_key:
            logger.info("No METASO_API_KEY — skipping Metaso search")
            return {}

        import httpx

        headers = {
            "Authorization": f"Bearer {metaso_api_key}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        }

        results: dict[str, dict] = {}
        async with httpx.AsyncClient(timeout=30) as client:
            for agent_data in agents:
                sq = agent_data.get("search_query", "")
                aid = agent_data["agent_id"]
                if not sq:
                    continue
                try:
                    resp = await client.post(
                        "https://metaso.cn/api/v1/search",
                        headers=headers,
                        json={
                            "q": sq,
                            "scope": "webpage",
                            "includeSummary": True,
                            "size": "10",
                        },
                    )
                    resp.raise_for_status()
                    results[aid] = resp.json()
                    logger.info(
                        "Metaso search OK for %s: query=%s",
                        aid, sq[:40],
                    )
                except Exception as exc:
                    logger.warning(
                        "Metaso search failed for %s: %s", aid, exc,
                    )
        return results

    async def _metaso_batch_read(
        self, search_results: dict[str, dict],
    ) -> dict[str, list[dict]]:
        """Fetch full-text content for search result URLs via Metaso reader.

        Args:
            search_results: Dict mapping agent_id → Metaso search response.

        Returns:
            Dict mapping agent_id → list of {title, url, content} dicts.
        """
        metaso_api_key = os.environ.get("METASO_API_KEY", "")
        if not metaso_api_key:
            return {}

        import httpx

        headers = {
            "Authorization": f"Bearer {metaso_api_key}",
            "Content-Type": "application/json",
            "Accept": "text/plain",
        }

        all_articles: dict[str, list[dict]] = {}

        async with httpx.AsyncClient(timeout=30) as client:
            for aid, search_data in search_results.items():
                items = search_data.get("webpageList", [])
                if not items:
                    continue

                # Limit to top 5 articles to avoid excessive API calls
                articles: list[dict] = []
                for item in items[:5]:
                    url = item.get("url", "")
                    title = item.get("title", "无标题")
                    if not url:
                        continue
                    try:
                        resp = await client.post(
                            "https://metaso.cn/api/v1/reader",
                            headers=headers,
                            json={"url": url},
                        )
                        resp.raise_for_status()
                        articles.append({
                            "title": title,
                            "url": url,
                            "content": resp.text,
                        })
                        logger.debug(
                            "Metaso reader OK: %s (%d chars)",
                            url[:60], len(resp.text),
                        )
                    except Exception as exc:
                        logger.debug(
                            "Metaso reader failed for %s: %s",
                            url[:60], exc,
                        )
                if articles:
                    all_articles[aid] = articles
                    logger.info(
                        "Fetched %d/%d articles for %s",
                        len(articles), len(items), aid,
                    )

        return all_articles

    @staticmethod
    def _format_skill_md(
        agent_data: dict, search_data: dict,
        ref_files: list[dict] | None = None,
    ) -> str:
        """Format a Metaso agent profile + search results as SKILL.md.

        Domain knowledge full text is saved separately under ``references/``
        and referenced from SKILL.md. Claude Code loads SKILL.md on skill
        activation and reads reference files on demand, keeping context lean.

        Args:
            agent_data: Agent config dict with name, tags, system_prompt, etc.
            search_data: Raw Metaso search API response (may be empty).
            ref_files: List of {title, url, file} dicts for saved references.

        Returns:
            SKILL.md content string.
        """
        aid = agent_data.get("agent_id", "unknown")
        name = agent_data.get("name", aid)
        role = agent_data.get("role", "")
        tags = agent_data.get("tags", [])
        domains = agent_data.get("domains", [])
        system_prompt = agent_data.get("system_prompt", "")
        search_query = agent_data.get("search_query", "")
        requirements = agent_data.get("assigned_requirements", [])

        if not system_prompt and not search_data:
            return ""

        # --- Frontmatter ---
        all_tags = list(dict.fromkeys(tags + domains))  # dedupe, keep order
        tags_str = ", ".join(all_tags) if all_tags else name
        desc = f"{name} — {role}" if role else name
        lines = [
            "---",
            f"name: {aid}",
            f'description: "{desc}"',
            f"tags: [{tags_str}]",
            "user-invocable: false",
            "allowed-tools: Read, Grep, Glob, Bash(python3 *), "
            "mcp__mcp-metaso__metaso_search, mcp__mcp-metaso__metaso_reader",
            "---",
            "",
        ]

        # --- Role definition (from LLM-generated system_prompt) ---
        lines.append(f"# {name}\n")
        if system_prompt:
            lines.append(system_prompt)
            lines.append("")

        # --- Task scope ---
        if requirements:
            lines.append("## 任务范围\n")
            for req in requirements:
                if isinstance(req, str):
                    lines.append(f"- {req}")
                elif isinstance(req, dict):
                    lines.append(f"- {req.get('title', req.get('id', ''))}")
            lines.append("")

        # --- Domain knowledge ---
        summary = search_data.get("summary", "")
        refs = ref_files or []

        if summary or refs:
            lines.append("## 领域知识\n")
            if search_query:
                lines.append(f"*搜索关键词: {search_query}*\n")
            if summary:
                lines.append(f"{summary}\n")

            if refs:
                lines.append("### 参考资料\n")
                lines.append(
                    "以下资料原文已保存在 "
                    "`${CLAUDE_SKILL_DIR}/references/` 目录，"
                    "需要时可直接读取：\n"
                )
                for i, ref in enumerate(refs, 1):
                    title = ref.get("title", f"参考 {i}")
                    url = ref.get("url", "")
                    fname = ref.get("file", "")
                    lines.append(f"{i}. **{title}**")
                    if url:
                        lines.append(f"   来源: {url}")
                    if fname:
                        lines.append(
                            f"   文件: "
                            f"`${{CLAUDE_SKILL_DIR}}/references/{fname}`"
                        )
                    lines.append("")

        # --- Search tool hint ---
        lines.append("## 补充搜索\n")
        lines.append(
            "如果以上知识不够，可使用 `metaso_search` 工具"
            "搜索更多领域资料。"
        )
        lines.append("")

        return "\n".join(lines)

    @staticmethod
    def _download_s3_url(url: str, target_dir: str, name: str) -> bool:
        """Download a file from S3/CloudFront URL to target directory."""
        try:
            import httpx
            safe = name.replace("/", "_").replace("\\", "_")
            path = os.path.join(target_dir, safe)
            with httpx.Client(timeout=30, follow_redirects=True) as client:
                resp = client.get(url)
                if resp.status_code == 200:
                    with open(path, "wb") as f:
                        f.write(resp.content)
                    logger.debug("Downloaded %s → %s", url[:80], path)
                    return True
        except Exception as exc:
            logger.debug("Failed to download %s: %s", url[:80], exc)
        return False

    @staticmethod
    def _download_s3_key(
        s3_key: str, target_dir: str, filename: str,
    ) -> bool:
        """Download a file from S3 by key to target directory."""
        try:
            import boto3
            bucket = os.environ.get("S3_MEDIA_BUCKET", "hivecore-media")
            s3 = boto3.client("s3")
            path = os.path.join(target_dir, filename)
            s3.download_file(bucket, s3_key, path)
            logger.debug("Downloaded s3://%s/%s → %s", bucket, s3_key, path)
            return True
        except Exception as exc:
            logger.debug(
                "Failed to download s3 key %s: %s", s3_key[:80], exc
            )
        return False

    async def run(self) -> dict[str, Any]:
        """Execute the full orchestration pipeline with multi-round retry.

        Runs up to ``max_rounds`` iterations of:
            execute → merge → accept → (retry if score < 90%)

        Returns:
            Result dict with keys: success, summary, acceptance,
            files, s3_keys, rounds, total_rounds.
        """
        # Phase A-1: Fetch data from API and build TaskGraph (new mode)
        # Or use pre-built graph_data from config (legacy mode)
        if "graph_data" in self.config:
            # Legacy mode: Celery already built the graph
            graph_data = self.config["graph_data"]
            agent_configs = self.config["agent_configs"]
            llm_config = self.config.get("llm_config", {})
            # Store requirements_data for topology visualization
            if self.config.get("requirements_data"):
                self._requirements_data = self.config["requirements_data"]
        else:
            # New mode: fetch from API and build graph in-container
            graph_data, agent_configs, llm_config = await self._fetch_and_plan()

        # Phase A-0: Download user-uploaded files and design prototypes
        self._prepare_reference_materials()

        # Phase A-1: Build agent skills (Metaso profile → SKILL.md)
        await self._build_agent_skills(agent_configs)

        acceptance_feedback: list[str] | None = self.config.get(
            "acceptance_feedback"
        )
        rounds_history: list[dict] = []
        final_result: dict[str, Any] = {
            "success": False,
            "summary": "",
            "acceptance": {},
            "files": [],
            "s3_keys": {},
            "file_details": [],
            "rounds": [],
            "total_rounds": 0,
        }

        self.sse.on_execution_started()

        try:
            for round_num in range(1, self.max_rounds + 1):
                self.sse.on_progress(
                    phase="round_start",
                    message=f"Round {round_num}/{self.max_rounds}",
                )
                logger.info(
                    "=== Round %d/%d ===", round_num, self.max_rounds
                )

                round_result = await self._execute_single_round(
                    graph_data,
                    agent_configs,
                    llm_config,
                    acceptance_feedback,
                    round_num,
                )
                rounds_history.append(round_result)

                acceptance = round_result.get("acceptance", {})
                score = acceptance.get("score", 0)
                status = acceptance.get("status", "skipped")

                # Check if passed
                if (
                    round_result.get("success")
                    and (
                        status in ("passed", "skipped")
                        or score >= self.ACCEPTANCE_THRESHOLD
                    )
                ):
                    logger.info(
                        "Round %d passed (score=%.0f%%)",
                        round_num, score * 100,
                    )
                    final_result.update({
                        "success": True,
                        "acceptance": acceptance,
                        "files": round_result.get("files", []),
                        "s3_keys": round_result.get("s3_keys", {}),
                        "file_details": round_result.get("file_details", []),
                        "outputs": round_result.get("outputs", []),
                    })
                    break

                # Check if execution itself failed (not just acceptance)
                if not round_result.get("execution_ok"):
                    logger.error(
                        "Round %d execution failed, stopping retries",
                        round_num,
                    )
                    final_result["acceptance"] = acceptance
                    final_result["outputs"] = round_result.get("outputs", [])
                    break

                # Not passed — prepare feedback for next round
                if round_num < self.max_rounds:
                    acceptance_feedback = acceptance.get(
                        "recommendations", []
                    )
                    checks = acceptance.get("checks", [])
                    failed_checks = [
                        f"{c.get('name', '')}: {c.get('reason', '')}"
                        for c in checks
                        if not c.get("passed", True)
                    ]
                    acceptance_feedback = (acceptance_feedback or []) + failed_checks

                    # Per-requirement feedback for targeted retry
                    per_req = acceptance.get("per_requirement", {})
                    for rid, rdata in per_req.items():
                        if isinstance(rdata, dict) and not rdata.get("passed", True):
                            reason = rdata.get("reason", "failed")
                            acceptance_feedback.append(
                                f"Requirement [{rid}]: {reason}"
                            )

                    if not acceptance_feedback:
                        acceptance_feedback = [
                            f"Round {round_num} scored {score:.0%}, "
                            "below 90% threshold."
                        ]

                    self.sse.on_progress(
                        phase="retrying",
                        message=(
                            f"Round {round_num} acceptance {score:.0%} "
                            f"< 90%, retrying ({round_num + 1}/"
                            f"{self.max_rounds})..."
                        ),
                    )
                    logger.info(
                        "Round %d scored %.0f%%, retrying with %d feedback items",
                        round_num, score * 100, len(acceptance_feedback),
                    )

                    # Cleanup for next round.
                    # Score >= 50%: keep code, fix incrementally.
                    # Score < 50%: code is fundamentally broken, start fresh.
                    await self._cleanup_round(preserve_code=score >= 0.5)
                else:
                    logger.info(
                        "Round %d scored %.0f%%, max rounds reached",
                        round_num, score * 100,
                    )
                    # Max rounds exhausted — only deliver if score is
                    # at least 50% (partial).  Below 50% means the
                    # deliverable is fundamentally broken and should
                    # NOT be shipped to the user.
                    is_deliverable = score >= 0.5
                    final_result.update({
                        "success": is_deliverable,
                        "acceptance": acceptance,
                        "files": round_result.get("files", []),
                        "s3_keys": round_result.get("s3_keys", {}),
                        "file_details": round_result.get("file_details", []),
                        "outputs": round_result.get("outputs", []),
                    })

            # Build summary
            final_result["rounds"] = rounds_history
            final_result["total_rounds"] = len(rounds_history)
            acc = final_result.get("acceptance", {})
            final_result["summary"] = (
                f"{len(rounds_history)} round(s), "
                f"final acceptance: {acc.get('score', 0):.0%} "
                f"({acc.get('status', 'unknown')})"
            )

            self.sse.on_progress(
                phase="completed",
                message=final_result["summary"],
                progress_percent=100,
            )
            # Terminal event: tells SSE view to close connection
            self.sse.on_execution_completed()

        except Exception as exc:
            logger.exception("Container orchestration failed")
            final_result["summary"] = (
                f"{type(exc).__name__}: {str(exc)[:500]}"
            )
            self.sse.on_progress(
                phase="failed", message=final_result["summary"]
            )
            self.sse.on_execution_failed(str(exc))

        finally:
            await self._cleanup()

        return final_result

    async def _execute_single_round(
        self,
        graph_data: dict,
        agent_configs: list[dict],
        llm_config: dict,
        acceptance_feedback: list[str] | None,
        round_num: int,
    ) -> dict[str, Any]:
        """Execute one complete round: init → execute → merge → accept → upload.

        Returns:
            Round result dict with keys: execution_ok, success,
            outputs, acceptance, files, s3_keys.
        """
        round_result: dict[str, Any] = {
            "round": round_num,
            "execution_ok": False,
            "success": False,
            "outputs": [],
            "acceptance": {},
            "files": [],
            "s3_keys": {},
        }

        # Inject feedback into config for context builder
        self.config["acceptance_feedback"] = acceptance_feedback

        # Phase A: Init repo
        self._current_round = round_num
        self.sse.on_progress(
            phase="init",
            message=f"[Round {round_num}] Initialising workspace...",
        )
        if self._use_delivery_repo:
            self.workspace.init_delivery_repo()
        else:
            self.workspace.init_repo()

        # Phase B + C: Execute TaskGraph
        outputs = await self._execute_task_graph(
            graph_data, agent_configs, llm_config
        )
        round_result["outputs"] = outputs

        succeeded = [o for o in outputs if o["success"]]
        failed = [o for o in outputs if not o["success"]]

        if not succeeded:
            round_result["acceptance"] = {
                "status": "failed",
                "score": 0,
                "recommendations": [
                    f"[{o['agent_role']}] {o['error'][:200]}"
                    for o in failed
                ],
            }
            return round_result

        round_result["execution_ok"] = True

        if self._use_delivery_repo:
            # Delivery repo mode: agents already pushed during execution.
            # Clone delivery repo for acceptance.
            self.sse.on_topology_update("accept-main", "running")
            self.sse.on_progress(
                phase="merging",
                message=f"[Round {round_num}] Preparing delivery...",
            )
            delivery_dir = self.workspace.clone_for_acceptance(
                "/workspace/delivery"
            )
            # Point repo_dir to delivery clone for acceptance + upload
            self.workspace.repo_dir = delivery_dir
        else:
            # Legacy worktree mode: merge agent branches
            self.sse.on_topology_update("accept-main", "running")
            self.sse.on_progress(
                phase="merging",
                message=f"[Round {round_num}] Merging agent branches...",
            )
            merge = await self._smart_merge(llm_config, round_num)

            if not merge.success:
                self.sse.on_topology_update("accept-main", "failed")
                round_result["acceptance"] = {
                    "status": "failed",
                    "score": 0,
                    "recommendations": [
                        f"Merge conflict in: "
                        f"{', '.join(merge.conflict_files[:10])}"
                    ],
                }
                return round_result

        # Phase E: Acceptance
        if self.skip_acceptance:
            acceptance = {"status": "skipped", "score": 1.0, "recommendations": []}
        else:
            self.sse.on_progress(
                phase="acceptance",
                message=f"[Round {round_num}] Running acceptance...",
            )
            acceptance = await self._run_acceptance(llm_config)

        self.sse.on_topology_update("accept-main", "completed")
        round_result["acceptance"] = acceptance
        score = acceptance.get("score", 0)

        # Phase F: Upload (always upload, even if acceptance < threshold)
        self.sse.on_topology_update("deliver-main", "running")
        self.sse.on_progress(
            phase="uploading",
            message=f"[Round {round_num}] Uploading artifacts...",
        )
        if self._use_delivery_repo:
            files = self.workspace.list_files(self.workspace.repo_dir)
        else:
            files = self.workspace.list_merged_files()
        round_result["files"] = files

        s3_keys, file_details = await self._upload_to_s3(files)
        round_result["s3_keys"] = s3_keys
        round_result["file_details"] = file_details
        self.sse.on_topology_update("deliver-main", "completed")

        # Determine success
        round_result["success"] = (
            acceptance.get("status") in ("passed", "skipped")
            or score >= self.ACCEPTANCE_THRESHOLD
        )

        return round_result

    async def _cleanup_round(self, *, preserve_code: bool = False) -> None:
        """Clean up between retry rounds.

        Args:
            preserve_code: If True, keep the merged code on main and only
                clean up worktrees/agents. Agents in the next round work
                on top of existing code (incremental fix). If False,
                delete everything and start from scratch.
        """
        # Stop all running agent processes
        instances = list(self._agent_instances.values())
        if instances:
            await self.launcher.stop_all(instances)
        self._agent_instances.clear()

        # Reset launcher port counter
        self.launcher._next_port = self.launcher.base_port

        if self._use_delivery_repo:
            self.workspace.cleanup_clones()
            if preserve_code:
                # Delivery repos retain all pushed commits — no action needed
                self.config["_incremental_round"] = True
                logger.info("Incremental retry: delivery repos preserved")
            else:
                self.config.pop("_incremental_round", None)
                self.workspace.cleanup_delivery_repos()
                logger.info("Full retry: delivery repos wiped")
        else:
            # Legacy worktree mode
            self.workspace.cleanup()
            if preserve_code:
                self.config["_incremental_round"] = True
                logger.info("Incremental retry: preserving code on main branch")
            else:
                self.config.pop("_incremental_round", None)
                import shutil
                if os.path.exists(self.workspace.repo_dir):
                    shutil.rmtree(self.workspace.repo_dir)
                os.makedirs(self.workspace.repo_dir, exist_ok=True)
                logger.info("Full retry: repo wiped for fresh start")

    # ------------------------------------------------------------------
    # Phase B + C: Agent execution with worktree lifecycle
    # ------------------------------------------------------------------

    async def _execute_task_graph(
        self,
        graph_data: dict,
        agent_configs: list[dict],
        llm_config: dict,
    ) -> list[dict]:
        """Execute the TaskGraph with worktree-aware lifecycle.

        1. Start scaffold agent on main branch
        2. Execute scaffold node
        3. Create worktrees for remaining agents
        4. Start remaining agents on their worktrees
        5. Execute remaining nodes in topological order
        """
        from hivecore_core.ones.task_board import TaskItem

        nodes = graph_data.get("nodes", [])
        node_ids = {n.get("node_id", "") for n in nodes}
        dep_map: dict[str, set[str]] = {}
        for node in nodes:
            nid = node.get("node_id", "")
            raw_deps = set(
                graph_data.get("node_dependencies", {}).get(nid, [])
            )
            dep_map[nid] = raw_deps & node_ids

        # Separate scaffold from non-scaffold nodes
        scaffold_node = None
        work_nodes = []
        for node in nodes:
            meta = node.get("metadata", {}) or {}
            if meta.get("is_scaffold"):
                scaffold_node = node
            else:
                work_nodes.append(node)

        # Build agent_id -> config lookup
        config_map = {c["agent_id"]: c for c in agent_configs}

        # --- Phase 1: Populate ProjectTaskBoard from graph_data ---
        for node in nodes:
            nid = node.get("node_id", "")
            req_text = node.get("requirement", "")
            if isinstance(req_text, dict):
                req_text = (
                    req_text.get("description")
                    or req_text.get("notes")
                    or str(req_text)
                )
            agent_ids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = agent_ids[0] if agent_ids else "unassigned"
            meta = node.get("metadata", {}) or {}
            role = meta.get("agent_name", agent_id)

            task_item = TaskItem(
                task_id=nid, description=req_text[:300]
            )
            self.task_board.assign_task_to_agent(
                task_item, agent_id, role
            )

        # Create shared directory for inter-agent communication
        for subdir in ("contracts", "messages", "references", "prototypes"):
            os.makedirs(
                os.path.join(self._shared_dir, subdir), exist_ok=True
            )

        all_outputs: list[dict] = []
        completed: set[str] = set()
        total = len(nodes)

        # Emit topology snapshot for frontend task graph visualisation
        agent_map = {c["agent_id"]: c.get("role", c["agent_id"])
                     for c in agent_configs}
        rn = getattr(self, "_current_round", 1)
        self.sse.on_topology_init(
            graph_data, agent_map,
            round_number=rn, max_rounds=self.max_rounds,
            stage_status={"env-init": "completed", "plan-main": "completed"},
            requirements_data=getattr(self, "_requirements_data", None),
        )

        self.sse.on_progress(
            phase="executing",
            total_tasks=total,
            message=f"Executing {total} task(s)...",
        )

        # --- Scaffold phase (on main branch) ---
        # In incremental retry mode, scaffold already ran in a previous
        # round — skip it.  We detect this by checking if repo has more
        # than the initial empty commit.
        skip_scaffold = False
        if scaffold_node and self.config.get("_incremental_round"):
            try:
                ret = self.workspace._run_git(
                    "rev-list", "--count", "HEAD", check=False,
                )
                commit_count = int(ret.stdout.strip() or "0")
                if commit_count > 1:
                    skip_scaffold = True
                    nid = scaffold_node["node_id"]
                    completed.add(nid)
                    self.sse.on_topology_update(nid, "completed")
                    all_outputs.append({
                        "node_id": nid,
                        "agent_role": "scaffold",
                        "success": True,
                        "output_text": "(reused from previous round)",
                        "artifacts": [],
                        "usage": {},
                        "error": "",
                    })
                    logger.info(
                        "Incremental round: skipping scaffold (already committed)"
                    )
            except Exception:
                pass  # Fall through to normal scaffold execution

        if scaffold_node and not skip_scaffold:
            nid = scaffold_node["node_id"]
            agent_ids = (
                scaffold_node.get("assigned_agent_ids")
                or scaffold_node.get("agent_ids")
                or []
            )
            agent_id = agent_ids[0] if agent_ids else "scaffold"
            cfg = config_map.get(agent_id, {})

            self.sse.on_topology_update(
                nid, "running",
                started_at=datetime.now(timezone.utc).isoformat(),
            )

            # Start scaffold agent
            if self._use_delivery_repo:
                scaffold_dir = self.workspace.create_agent_clone(
                    agent_id, cfg.get("role", "scaffold"),
                )
            else:
                scaffold_dir = self.workspace.repo_dir
            instance = await self.launcher.start_agent(
                agent_id=agent_id,
                role=cfg.get("role", "scaffold"),
                system_prompt=cfg.get("system_prompt", ""),
                workspace_dir=scaffold_dir,
                **{k: v for k, v in llm_config.items()
                   if k not in ("agent_id", "role", "system_prompt",
                                "workspace_dir")},
            )
            ready = await self.launcher.wait_for_agents([instance])

            if not ready:
                all_outputs.append({
                    "node_id": nid,
                    "agent_role": "scaffold",
                    "success": False,
                    "output_text": "",
                    "artifacts": [],
                    "usage": {},
                    "error": "Scaffold agent failed to start",
                })
                return all_outputs

            self._agent_instances[agent_id] = instance

            context = self._build_context(scaffold_node, self.requirement, [])
            output = await self.executor.execute_node(
                nid, instance.url, instance.role, context
            )

            # Task-level validation: check for errors and retry once
            output = await self._validate_and_retry(
                output, nid, instance, scaffold_node,
            )
            all_outputs.append(output)
            self._accumulate_usage(output.get("usage", {}))

            if output["success"]:
                completed.add(nid)
                self.sse.on_topology_update(nid, "completed")
                if nid in self.task_board.global_tasks:
                    self.task_board.global_tasks[nid].complete(
                        output.get("output_text", "")[:200]
                    )
            else:
                self.sse.on_topology_update(nid, "failed")
                if nid in self.task_board.global_tasks:
                    self.task_board.global_tasks[nid].fail(
                        output.get("error", "")[:200]
                    )

            # Stop scaffold agent (done with it)
            await self.launcher.stop_agent(instance)

            # Check if scaffold created a multi-repo manifest
            if self._use_delivery_repo and output.get("success"):
                repo_layout = self.workspace.distribute_scaffold_to_repos(
                    scaffold_dir,
                )
                if repo_layout:
                    self._repo_layout = repo_layout
                    logger.info(
                        "Multi-repo layout from scaffold: %s", repo_layout,
                    )

        # --- Create worktrees and start work agents ---
        work_agent_ids = set()
        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            work_agent_ids.update(aids)

        # Pre-compute agent roles and ports for team_peers injection.
        # Port order must match the start order: work agents first,
        # then MCP Agent.
        agent_port_map: dict[str, dict] = {}
        current_port = self.launcher._next_port
        for aid in sorted(work_agent_ids):
            cfg = config_map.get(aid, {})
            agent_port_map[aid] = {
                "url": f"http://127.0.0.1:{current_port}",
                "role": cfg.get("role", aid),
            }
            current_port += 1

        # Pre-compute MCP Agent port (comes after all work agents).
        # Added to agent_port_map so work agents see it in TEAM_PEERS.
        agent_port_map["mcp-agent"] = {
            "url": f"http://127.0.0.1:{current_port}",
            "role": "mcp-manager",
        }

        agent_instances: list = []
        for aid in work_agent_ids:
            cfg = config_map.get(aid, {})
            role = cfg.get("role", aid)

            if self._use_delivery_repo:
                # Determine which repos this agent should access
                if self._repo_layout:
                    repos_for_agent = [
                        name for name, roles
                        in self._repo_layout.items()
                        if role in roles or not roles
                    ]
                else:
                    repos_for_agent = None  # single repo — clone all
                work_dir = self.workspace.create_agent_clone(
                    aid, role, repos=repos_for_agent,
                )
            else:
                work_dir = self.workspace.create_worktree(aid)

            # Build team_peers excluding self
            peers = {
                k: v for k, v in agent_port_map.items() if k != aid
            }
            team_peers_json = json.dumps(peers, ensure_ascii=False)

            # Build per-agent MCP config (base + peer-comm server)
            cfg.setdefault("agent_id", aid)
            agent_mcp_json = self._build_agent_mcp_config(
                cfg, peers,
            )

            # Build enriched system prompt with identity context
            base_prompt = cfg.get("system_prompt", "")
            identity_prompt = self._build_identity_prompt(
                aid, role, cfg, peers,
            )
            full_prompt = (
                f"{identity_prompt}\n\n{base_prompt}"
                if identity_prompt else base_prompt
            )

            inst = await self.launcher.start_agent(
                agent_id=aid,
                role=role,
                system_prompt=full_prompt,
                workspace_dir=work_dir,
                team_peers=team_peers_json,
                mcp_config=agent_mcp_json,
                **{k: v for k, v in llm_config.items()
                   if k not in ("agent_id", "role", "system_prompt",
                                "workspace_dir", "team_peers",
                                "mcp_config")},
            )
            agent_instances.append(inst)

        ready_agents = await self.launcher.wait_for_agents(agent_instances)
        for inst in ready_agents:
            self._agent_instances[inst.agent_id] = inst

        if not ready_agents and work_nodes:
            logger.error("No work agents became ready")

        # Start the dedicated MCP Agent AFTER work agents so that the
        # port allocation order matches the pre-computation above.
        # Work agents can reach it via ask_peer("mcp-agent", ...).
        await self._start_mcp_agent(agent_port_map, llm_config)

        # --- Phase B.5: Planning Phase (agents propose plans, AA reviews) ---
        enable_planning = self.config.get("enable_planning", True)
        if enable_planning and ready_agents and work_nodes:
            self.sse.on_progress(
                phase="planning",
                message="Agents creating execution plans...",
            )
            agent_plans = await self._run_planning_phase(
                work_nodes, config_map, llm_config,
            )

            if agent_plans:
                approved, review_feedback = await self._run_aa_review(
                    agent_plans, llm_config,
                )
                if not approved and review_feedback:
                    logger.info("AA review requested adjustments, re-planning")
                    agent_plans = await self._run_planning_phase(
                        work_nodes, config_map, llm_config,
                        review_feedback=review_feedback,
                    )

                # Merge confirmed plans into TaskBoard
                for agent_id, board in agent_plans.items():
                    self.task_board.agent_boards[agent_id] = board

                # Expand graph: replace requirement nodes with subtask nodes
                expanded_graph, expanded_work = (
                    self._expand_graph_with_subtasks(
                        graph_data, work_nodes, agent_plans, config_map,
                    )
                )
                # Update graph_data and work_nodes for execution
                graph_data = expanded_graph
                work_nodes = expanded_work
                # Rebuild dep_map from expanded graph
                expanded_node_ids = {
                    n.get("node_id", "") for n in graph_data["nodes"]
                }
                dep_map = {}
                for n in graph_data["nodes"]:
                    nid = n.get("node_id", "")
                    raw = set(
                        graph_data["node_dependencies"].get(nid, [])
                    )
                    dep_map[nid] = raw & expanded_node_ids

                # Re-emit topology with expanded graph, preserving
                # already-completed nodes (e.g. scaffold)
                self.sse.on_topology_init(
                    graph_data, agent_map, completed_nodes=completed,
                    round_number=rn, max_rounds=self.max_rounds,
                    stage_status={"env-init": "completed", "plan-main": "completed"},
                    requirements_data=getattr(self, "_requirements_data", None),
                )

                self.sse.on_progress(
                    phase="planning",
                    message=(
                        f"Planning complete: {len(agent_plans)} agent(s), "
                        f"{len(expanded_work)} subtask(s) to execute"
                    ),
                )

        # --- Push tasks to agent task boards ---
        # Group work nodes by assigned agent.  Tasks with unmet cross-agent
        # dependencies start as "blocked"; the orchestrator will PATCH them
        # to "pending" once their deps complete.
        node_agent: dict[str, str] = {}   # node_id -> agent_id
        agent_tasks_map: dict[str, list[dict]] = {}
        for node in work_nodes:
            nid = node.get("node_id", "")
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = aids[0] if aids else ""
            if not agent_id:
                continue
            node_agent[nid] = agent_id

            # Determine initial status: if all deps are completed or belong
            # to the same agent (same board will order them), start as pending.
            # If any dep is from a different agent and not yet completed, block.
            deps = dep_map.get(nid, set())
            cross_agent_deps = {
                d for d in deps
                if d not in completed
                and node_agent.get(d, agent_id) != agent_id
            }
            initial_status = "blocked" if cross_agent_deps else "pending"

            req_text = node.get("requirement", "")
            if isinstance(req_text, dict):
                req_text = (
                    req_text.get("description")
                    or req_text.get("notes")
                    or str(req_text)
                )
            meta = node.get("metadata", {}) or {}
            task_dict = {
                "task_id": nid,
                "description": req_text[:500],
                "status": initial_status,
                "parent_task_id": meta.get("parent_requirement_id"),
                "metadata": {
                    k: str(v) for k, v in meta.items()
                    if k in (
                        "is_subtask", "parent_requirement_id",
                        "agent_name", "is_scaffold",
                    )
                },
            }
            agent_tasks_map.setdefault(agent_id, []).append(task_dict)

        # Push to all agents
        push_coros = []
        for aid, task_list in agent_tasks_map.items():
            inst = self._agent_instances.get(aid)
            if inst:
                push_coros.append(
                    self.executor.push_tasks_to_agent(inst.url, task_list)
                )
        if push_coros:
            await asyncio.gather(*push_coros, return_exceptions=True)
            logger.info(
                "Pushed tasks to %d agent board(s)", len(push_coros),
            )

        # --- Build cross-agent dependency index ---
        # For each node, which nodes in OTHER agents are blocking it?
        # When a node completes, look up who to unblock.
        #   dependents_map[completed_nid] = [(blocked_nid, blocked_agent_id)]
        dependents_map: dict[str, list[tuple[str, str]]] = {}
        remaining_nodes = {n["node_id"]: n for n in work_nodes}
        for nid, agent_id in node_agent.items():
            for dep_nid in dep_map.get(nid, set()):
                dep_agent = node_agent.get(dep_nid, "")
                if dep_agent and dep_agent != agent_id:
                    dependents_map.setdefault(dep_nid, []).append(
                        (nid, agent_id)
                    )

        # Track which tasks are still blocked by cross-agent deps.
        # Key: blocked_nid, Value: set of dep nids from other agents
        # not yet completed.
        cross_blocks: dict[str, set[str]] = {}
        for nid, agent_id in node_agent.items():
            deps = dep_map.get(nid, set())
            x_deps = {
                d for d in deps
                if d not in completed
                and node_agent.get(d, agent_id) != agent_id
            }
            if x_deps:
                cross_blocks[nid] = x_deps

        # --- Callbacks for board-mode per-task completion ---

        async def _on_board_task_complete(
            board_task_id: str, data: dict,
        ) -> None:
            """Called when an agent completes a board task."""
            completed.add(board_task_id)
            self.sse.on_topology_update(board_task_id, "completed")
            if board_task_id in self.task_board.global_tasks:
                self.task_board.global_tasks[board_task_id].complete(
                    str(data.get("output", ""))[:200]
                )
            self._check_requirement_completion(board_task_id, completed)

            # Unblock dependent tasks on OTHER agents
            for blocked_nid, blocked_aid in dependents_map.get(
                board_task_id, []
            ):
                if blocked_nid in cross_blocks:
                    cross_blocks[blocked_nid].discard(board_task_id)
                    if not cross_blocks[blocked_nid]:
                        # All cross-agent deps met — unblock
                        del cross_blocks[blocked_nid]
                        inst = self._agent_instances.get(blocked_aid)
                        if inst:
                            logger.info(
                                "Unblocking task %s on agent %s",
                                blocked_nid, blocked_aid,
                            )
                            asyncio.create_task(
                                self.executor.update_agent_task(
                                    inst.url, blocked_nid,
                                    status="pending",
                                )
                            )

            # Check for pending rollbacks (requirement deleted/modified
            # while this task was in_progress)
            if hasattr(self, "_watcher_ctx") and self._watcher_ctx:
                rb_info = self._watcher_ctx.pending_rollbacks.pop(
                    board_task_id, None,
                )
                if rb_info:
                    logger.info(
                        "Task %s completed but requirement was "
                        "removed/modified — inserting rollback",
                        board_task_id,
                    )
                    asyncio.create_task(
                        self._insert_rollback_task(
                            rb_info["agent_id"],
                            board_task_id,
                            rb_info.get("requirement_content", ""),
                            str(data.get("output", ""))[:300],
                            self._watcher_ctx,
                        )
                    )

            # Emit per-node output for downstream consumption
            node = remaining_nodes.get(board_task_id, {})
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_role = aids[0] if aids else ""
            all_outputs.append({
                "node_id": board_task_id,
                "agent_role": agent_role,
                "success": True,
                "output_text": str(data.get("output", ""))[:10_000],
                "artifacts": [],
                "usage": data.get("usage", {}),
                "error": "",
            })
            self._accumulate_usage(data.get("usage", {}))

        async def _on_board_task_failed(
            board_task_id: str, data: dict,
        ) -> None:
            """Called when an agent fails a board task."""
            self.sse.on_topology_update(board_task_id, "failed")
            if board_task_id in self.task_board.global_tasks:
                self.task_board.global_tasks[board_task_id].fail(
                    str(data.get("error", ""))[:200]
                )
            node = remaining_nodes.get(board_task_id, {})
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_role = aids[0] if aids else ""
            all_outputs.append({
                "node_id": board_task_id,
                "agent_role": agent_role,
                "success": False,
                "output_text": "",
                "artifacts": [],
                "usage": data.get("usage", {}),
                "error": str(data.get("error", ""))[:2000],
            })
            self._accumulate_usage(data.get("usage", {}))

        # --- Execute: board mode per agent, concurrently ---
        board_coros = []
        board_agents: list[str] = []
        for aid in agent_tasks_map:
            inst = self._agent_instances.get(aid)
            if not inst:
                # Mark all this agent's tasks as failed
                for td in agent_tasks_map[aid]:
                    all_outputs.append({
                        "node_id": td["task_id"],
                        "agent_role": aid,
                        "success": False,
                        "output_text": "",
                        "artifacts": [],
                        "usage": {},
                        "error": f"Agent {aid} not found",
                    })
                continue

            cfg = config_map.get(aid, {})

            # Mark all pending (non-blocked) tasks as running in topology
            for td in agent_tasks_map[aid]:
                if td["status"] == "pending":
                    self.sse.on_topology_update(
                        td["task_id"], "running",
                        started_at=datetime.now(timezone.utc).isoformat(),
                    )

            # Build supplementary context from the overall requirement
            context = self._build_context(
                {"requirement": self.requirement, "metadata": {}},
                self.requirement,
                all_outputs,
            )

            board_coros.append(
                self.executor.execute_board(
                    agent_url=inst.url,
                    agent_role=inst.role,
                    context=context,
                    on_task_complete=_on_board_task_complete,
                    on_task_failed=_on_board_task_failed,
                )
            )
            board_agents.append(aid)

        if board_coros:
            self.sse.on_progress(
                phase="executing",
                message=(
                    f"Board execution started for {len(board_coros)} agent(s)"
                ),
            )

            # Start requirement change watcher concurrently
            watcher_task: asyncio.Task | None = None
            if self.api_client and self.config.get("conversation_id"):
                watcher_ctx = _RequirementWatcherContext(
                    conversation_id=str(self.config["conversation_id"]),
                    node_agent=node_agent,
                    agent_tasks_map=agent_tasks_map,
                    dependents_map=dependents_map,
                    cross_blocks=cross_blocks,
                    completed=completed,
                )
                # Build initial requirement task mapping from graph metadata
                for nid, tasks_list in agent_tasks_map.items():
                    for td in tasks_list:
                        meta = td.get("metadata", {})
                        rid = meta.get("parent_requirement_id", "")
                        if rid:
                            watcher_ctx.requirement_task_map.setdefault(
                                str(rid), [],
                            ).append(td["task_id"])
                # Make context accessible to callbacks
                self._watcher_ctx = watcher_ctx
                watcher_task = asyncio.create_task(
                    self._requirement_watcher(watcher_ctx)
                )
            else:
                self._watcher_ctx = None

            # Start AA chat loop (PokeBall) concurrently
            aa_chat_task: asyncio.Task | None = None
            if self.config.get("conversation_id"):
                aa_chat_task = asyncio.create_task(
                    self._aa_chat_loop(llm_config)
                )

            board_results = await asyncio.gather(
                *board_coros, return_exceptions=True
            )

            # --- Cancel AA chat loop ---
            if aa_chat_task is not None:
                aa_chat_task.cancel()
                try:
                    await aa_chat_task
                except asyncio.CancelledError:
                    pass

            # --- Graceful watcher shutdown + post-execution rollback ---
            if watcher_task is not None:
                # Grace period: let watcher process any buffered events
                # before cancelling.  The debounce is 3s, so 5s gives
                # enough margin for the final event + API calls.
                _WATCHER_GRACE_SECONDS = 5
                try:
                    await asyncio.wait_for(
                        asyncio.shield(watcher_task),
                        timeout=_WATCHER_GRACE_SECONDS,
                    )
                except (asyncio.TimeoutError, asyncio.CancelledError):
                    pass
                # Now cancel if still running
                if not watcher_task.done():
                    watcher_task.cancel()
                    try:
                        await watcher_task
                    except asyncio.CancelledError:
                        pass

                # Post-execution: check for pending_rollbacks that were
                # never consumed by _on_board_task_complete (race B).
                if self._watcher_ctx:
                    leftover = dict(self._watcher_ctx.pending_rollbacks)
                    if leftover:
                        logger.info(
                            "Post-execution: %d pending rollback(s) from "
                            "tasks that completed during watcher processing",
                            len(leftover),
                        )
                        for tid, rb_info in leftover.items():
                            await self._insert_rollback_task(
                                rb_info["agent_id"],
                                tid,
                                rb_info.get("requirement_content", ""),
                                "",  # output unavailable post-execution
                                self._watcher_ctx,
                            )

                    # Collect all rollback task IDs that were inserted
                    rollback_tids_by_agent: dict[str, list[str]] = {}
                    for tid, aid in self._watcher_ctx.node_agent.items():
                        if tid.startswith("rollback-"):
                            rollback_tids_by_agent.setdefault(
                                aid, [],
                            ).append(tid)

                    # Check which rollbacks are still pending (never
                    # executed because the agent's board loop exited).
                    for aid, rb_tids in rollback_tids_by_agent.items():
                        inst = self._agent_instances.get(aid)
                        if not inst:
                            continue
                        try:
                            board_data = (
                                await self.executor.get_agent_taskboard(
                                    inst.url,
                                )
                            )
                        except Exception:
                            continue
                        unexecuted = [
                            t for t in board_data.get("tasks", [])
                            if t["task_id"] in rb_tids
                            and t.get("status") == "pending"
                        ]
                        if unexecuted:
                            logger.info(
                                "Re-triggering agent %s for %d unexecuted "
                                "rollback task(s)",
                                aid, len(unexecuted),
                            )
                            try:
                                result = await asyncio.wait_for(
                                    self.executor.execute_board(
                                        agent_url=inst.url,
                                        agent_role=inst.role,
                                        context=(
                                            "Follow-up: execute remaining "
                                            "rollback tasks on your board."
                                        ),
                                        on_task_complete=(
                                            _on_board_task_complete
                                        ),
                                        on_task_failed=(
                                            _on_board_task_failed
                                        ),
                                    ),
                                    timeout=300,
                                )
                            except asyncio.TimeoutError:
                                logger.warning(
                                    "Rollback re-trigger timed out for "
                                    "agent %s", aid,
                                )
                            except Exception:
                                logger.exception(
                                    "Rollback re-trigger failed for "
                                    "agent %s", aid,
                                )

            for aid, res in zip(board_agents, board_results):
                if isinstance(res, Exception):
                    logger.error(
                        "Board execution failed for agent %s: %s", aid, res,
                    )
                elif isinstance(res, dict) and not res.get("success"):
                    logger.warning(
                        "Agent %s board completed with failures: %s",
                        aid, res.get("error", ""),
                    )

        return all_outputs

    # ------------------------------------------------------------------
    # AA Chat Loop (PokeBall execution-time chat)
    # ------------------------------------------------------------------

    async def _aa_chat_loop(self, llm_config: dict) -> None:
        """Listen for user messages via Redis, query taskboard, call LLM, output proposal."""
        redis_url = os.environ.get("REDIS_URL", "")
        if not redis_url:
            logger.info("No REDIS_URL — AA chat loop disabled")
            return

        queue_key = f"aa_chat:{self.execution_round_id}"
        logger.info("AA chat loop listening on %s", queue_key)

        try:
            import redis as _redis

            client = _redis.from_url(redis_url)
            while True:
                # BRPOP with 2s timeout to allow cooperative cancellation
                result = await asyncio.to_thread(client.brpop, queue_key, timeout=2)
                if not result:
                    continue
                try:
                    msg = json.loads(result[1])
                    await self._process_aa_chat(msg, llm_config)
                except Exception:
                    logger.exception("Error processing AA chat message")
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("AA chat loop fatal error")
        finally:
            try:
                client.close()
            except Exception:
                pass

    async def _process_aa_chat(self, msg: dict, llm_config: dict) -> None:
        """Process a single user chat message: gather context, call LLM, cache proposal."""
        user_content = msg["content"]
        conversation_id = msg.get("conversation_id", "")

        # 1. Gather execution context from agent taskboards
        context = await self._gather_execution_context()

        # 2. Fetch current requirements via API client
        requirements: list[dict] = []
        if self.api_client and conversation_id:
            try:
                requirements = await self.api_client.get_requirements(
                    conversation_id,
                )
            except Exception:
                logger.warning("Failed to fetch requirements for AA chat")

        # 3. Call LLM to produce structured proposal
        proposal = await asyncio.to_thread(
            self._call_aa_llm, user_content, requirements, context, llm_config,
        )

        # 4. Cache proposal in Redis (TTL 30 minutes)
        import uuid

        proposal_id = str(uuid.uuid4())
        proposal["proposal_id"] = proposal_id

        redis_url = os.environ.get("REDIS_URL", "")
        if redis_url:
            import redis as _redis

            client = _redis.from_url(redis_url)
            client.setex(
                f"aa_proposal:{proposal_id}", 1800, json.dumps(proposal),
            )
            client.close()

        # 5. Publish proposal via SSE
        self.sse._publish("aa_proposal", proposal)

    async def _gather_execution_context(self) -> dict:
        """Query agent taskboards for current execution state."""
        context: dict[str, Any] = {"agents": {}}
        for agent_id, inst in self._agent_instances.items():
            try:
                url = getattr(inst, "url", None) or getattr(inst, "base_url", "")
                if url:
                    board = await self.executor.get_agent_taskboard(url)
                    context["agents"][agent_id] = {
                        "role": getattr(inst, "role", ""),
                        "tasks": board.get("tasks", []),
                    }
            except Exception:
                pass
        return context

    def _call_aa_llm(
        self,
        user_content: str,
        requirements: list[dict],
        context: dict,
        llm_config: dict,
    ) -> dict:
        """Call LLM with tool_use to generate a structured requirement change proposal."""
        import anthropic

        # Build requirement list for context
        req_lines = []
        for r in requirements:
            rid = r.get("id", "?")
            content = r.get("content", "")
            ds = r.get("delivery_standards", [])
            ds_str = "; ".join(
                d.get("content", d) if isinstance(d, dict) else str(d)
                for d in ds
            )
            req_lines.append(f"[REQ-{rid}] {content} (验收标准: {ds_str})")

        # Build agent status for context
        agent_lines = []
        for aid, info in context.get("agents", {}).items():
            role = info.get("role", aid)
            tasks = info.get("tasks", [])
            summary = f"{role}: {len(tasks)} tasks"
            agent_lines.append(summary)

        system_prompt = (
            "你是执行中的 AA（Assistant Agent），负责分析用户的需求变更请求。\n"
            "当前需求列表：\n" + "\n".join(req_lines) + "\n\n"
            "当前 Agent 状态：\n" + "\n".join(agent_lines) + "\n\n"
            "规则：\n"
            "- action 只能是 create/update/cancel/keep\n"
            "- cancel 必须提供 reason\n"
            "- update 和 create 必须提供 new_content\n"
            "- 每条变更可填写 impact 字段描述预估影响\n"
            "- 你必须调用 requirement_changes 工具返回结构化方案\n"
        )

        tool_def = {
            "name": "requirement_changes",
            "description": "Output the structured requirement change proposal",
            "input_schema": {
                "type": "object",
                "properties": {
                    "explanation": {
                        "type": "string",
                        "description": "Brief explanation of the proposed changes",
                    },
                    "changes": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "requirement_id": {"type": ["integer", "null"]},
                                "action": {
                                    "type": "string",
                                    "enum": ["create", "update", "cancel", "keep"],
                                },
                                "current_content": {"type": "string"},
                                "new_content": {"type": "string"},
                                "new_delivery_standards": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "reason": {"type": "string"},
                                "impact": {"type": "string"},
                            },
                            "required": ["action"],
                        },
                    },
                },
                "required": ["explanation", "changes"],
            },
        }

        # Use model from llm config or default
        model = llm_config.get("model", "claude-sonnet-4-20250514")
        api_key = llm_config.get("api_key", os.environ.get("ANTHROPIC_API_KEY", ""))
        base_url = llm_config.get("base_url")

        client_kwargs: dict[str, Any] = {"api_key": api_key}
        if base_url:
            client_kwargs["base_url"] = base_url

        client = anthropic.Anthropic(**client_kwargs)
        response = client.messages.create(
            model=model,
            max_tokens=2048,
            system=system_prompt,
            messages=[{"role": "user", "content": user_content}],
            tools=[tool_def],
            tool_choice={"type": "tool", "name": "requirement_changes"},
        )

        # Extract tool_use result
        for block in response.content:
            if getattr(block, "type", "") == "tool_use":
                return block.input  # type: ignore[return-value]

        # Fallback: return empty proposal
        return {"explanation": "无法生成变更方案", "changes": [], "version": 1}

    # ------------------------------------------------------------------
    # Requirement change watcher (Redis Pub/Sub)
    # ------------------------------------------------------------------

    async def _requirement_watcher(
        self,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Subscribe to execution channel and handle requirement changes.

        Runs as a concurrent asyncio task alongside board execution.
        Filters for ``requirement_changed`` events and delegates to
        :meth:`_handle_requirement_change`.
        """
        redis_url = os.environ.get("REDIS_URL", "")
        if not redis_url:
            logger.info("No REDIS_URL — requirement watcher disabled")
            return

        channel = f"execution:{self.execution_round_id}"
        logger.info("Requirement watcher subscribing to %s", channel)

        try:
            import redis as _redis

            client = _redis.from_url(redis_url)
            pubsub = client.pubsub()
            pubsub.subscribe(channel)
        except Exception as exc:
            logger.warning("Requirement watcher Redis connect failed: %s", exc)
            return

        # Debounce: wait before processing to batch rapid changes
        _DEBOUNCE_SECONDS = 3.0
        pending_event: dict | None = None
        last_event_time: float = 0

        try:
            while True:
                msg = await asyncio.to_thread(
                    pubsub.get_message, ignore_subscribe_messages=True,
                    timeout=2.0,
                )
                if msg and msg.get("type") == "message":
                    try:
                        event = json.loads(msg["data"])
                    except (json.JSONDecodeError, TypeError):
                        continue
                    if event.get("type") == "requirement_changed":
                        pending_event = event
                        last_event_time = time.monotonic()

                # Process debounced event
                if (
                    pending_event is not None
                    and time.monotonic() - last_event_time >= _DEBOUNCE_SECONDS
                ):
                    try:
                        await self._handle_requirement_change(
                            pending_event["data"], ctx,
                        )
                    except Exception:
                        logger.exception("Failed to handle requirement change")
                    pending_event = None

        except asyncio.CancelledError:
            # Process any remaining buffered event before exit
            if pending_event is not None:
                try:
                    await self._handle_requirement_change(
                        pending_event["data"], ctx,
                    )
                except Exception:
                    logger.exception(
                        "Failed to handle final requirement change"
                    )
            raise
        finally:
            try:
                pubsub.unsubscribe()
                pubsub.close()
                client.close()
            except Exception:
                pass

    async def _handle_requirement_change(
        self,
        event_data: dict,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Process a requirement change event.

        Fetches the current requirement list from Django and diffs against
        the known set.  Dispatches to specific handlers:
        - created: assign to agent + insert new tasks
        - deleted: cancel pending tasks + insert rollback tasks
        - updated: cancel pending + rollback completed + insert new tasks

        Args:
            event_data: The ``data`` payload from the requirement_changed event.
            ctx: Shared mutable context for the watcher.
        """
        if not self.api_client:
            return

        change_type = event_data.get("change_type", "")
        req_id = str(event_data.get("requirement_id", ""))
        logger.info(
            "Requirement change: %s id=%s", change_type, req_id,
        )

        self.sse.on_progress(
            phase="requirement_change",
            message=f"Requirement {change_type}: {req_id}",
        )

        # Fetch current full requirement list for diff
        try:
            current_reqs = await self.api_client.get_requirements(
                ctx.conversation_id,
            )
        except Exception:
            logger.exception("Failed to fetch requirements for diff")
            return

        current_ids = {str(r["id"]) for r in current_reqs}
        known_ids = set(ctx.known_requirement_ids)

        added = [r for r in current_reqs if str(r["id"]) not in known_ids]
        removed = [rid for rid in known_ids if rid not in current_ids]

        if added:
            await self._handle_new_requirements(added, ctx)
        if removed:
            await self._handle_removed_requirements(removed, ctx)

        # Handle updated (known ID still exists but content may have changed)
        if change_type == "updated" and req_id in known_ids and req_id in current_ids:
            updated_req = next(
                (r for r in current_reqs if str(r["id"]) == req_id), None,
            )
            if updated_req:
                await self._handle_modified_requirement(updated_req, ctx)

        # Update known state
        ctx.known_requirement_ids = {str(r["id"]) for r in current_reqs}
        ctx.known_requirements = {str(r["id"]): r for r in current_reqs}

    async def _handle_new_requirements(
        self,
        new_reqs: list[dict],
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Handle newly added requirements by creating tasks on agents.

        Uses simple tag-matching against running agents (no full AA cycle).
        """
        for req in new_reqs:
            req_id = str(req["id"])
            content = req.get("content", "")
            logger.info("New requirement %s: %s", req_id, content[:80])

            # Simple agent selection: assign to the first available agent
            # (container has limited agents; full AA is overkill here)
            target_agent_id = self._select_agent_for_requirement(req, ctx)
            if not target_agent_id:
                logger.warning(
                    "No agent available for new requirement %s", req_id,
                )
                continue

            inst = self._agent_instances.get(target_agent_id)
            if not inst:
                continue

            task_id = f"hotfix-req{req_id}-{target_agent_id}"
            task_dict = {
                "task_id": task_id,
                "description": content[:500],
                "status": "pending",
                "metadata": {
                    "requirement_id": req_id,
                    "change_type": "new_requirement",
                },
            }

            try:
                await self.executor.insert_tasks_to_agent(
                    inst.url, [task_dict], after_task_id=None,
                )
                # Track mapping
                ctx.requirement_task_map.setdefault(req_id, []).append(task_id)
                ctx.node_agent[task_id] = target_agent_id
                logger.info(
                    "Inserted task %s on agent %s for new requirement",
                    task_id, target_agent_id,
                )
            except Exception:
                logger.exception(
                    "Failed to insert task for new requirement %s", req_id,
                )

    async def _handle_removed_requirements(
        self,
        removed_ids: list[str],
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Handle removed requirements.

        - pending/blocked tasks: mark cancelled (agent skips)
        - completed tasks: insert rollback task on same agent
        - in_progress tasks: leave alone, insert rollback after completion
        """
        for req_id in removed_ids:
            task_ids = ctx.requirement_task_map.get(req_id, [])
            if not task_ids:
                # Try to find tasks by metadata scan on boards
                task_ids = self._find_tasks_for_requirement(req_id, ctx)

            req_content = ""
            known_req = ctx.known_requirements.get(req_id)
            if known_req:
                req_content = known_req.get("content", "")

            for tid in task_ids:
                agent_id = ctx.node_agent.get(tid, "")
                inst = self._agent_instances.get(agent_id)
                if not inst:
                    continue

                # Get task status from agent board
                try:
                    board_data = await self.executor.get_agent_taskboard(
                        inst.url,
                    )
                    task_info = next(
                        (t for t in board_data.get("tasks", [])
                         if t["task_id"] == tid),
                        None,
                    )
                except Exception:
                    logger.warning("Failed to get board for agent %s", agent_id)
                    continue

                if not task_info:
                    continue

                status = task_info.get("status", "")

                if status in ("pending", "blocked"):
                    # Cancel — agent will skip
                    try:
                        await self.executor.update_agent_task(
                            inst.url, tid, status="cancelled",
                        )
                        logger.info("Cancelled task %s (was %s)", tid, status)
                    except Exception:
                        logger.warning("Failed to cancel task %s", tid)

                elif status == "completed":
                    # Insert rollback task
                    output = task_info.get("output", "")
                    await self._insert_rollback_task(
                        agent_id, tid, req_content, output, ctx,
                    )

                elif status == "in_progress":
                    # Check if the task actually completed during the
                    # debounce window (race: board callback already fired
                    # before watcher processed the event).
                    if tid in ctx.completed:
                        output = task_info.get("output", "")
                        await self._insert_rollback_task(
                            agent_id, tid, req_content, output, ctx,
                        )
                    else:
                        # Genuinely in progress — defer rollback to the
                        # _on_board_task_complete callback.
                        ctx.pending_rollbacks.setdefault(tid, {
                            "requirement_id": req_id,
                            "requirement_content": req_content,
                            "agent_id": agent_id,
                        })

    async def _handle_modified_requirement(
        self,
        updated_req: dict,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Handle a modified requirement.

        - Cancel pending/blocked tasks for old version
        - Insert rollback tasks for completed tasks
        - Insert new tasks with updated content
        """
        req_id = str(updated_req["id"])
        new_content = updated_req.get("content", "")

        task_ids = ctx.requirement_task_map.get(req_id, [])
        if not task_ids:
            task_ids = self._find_tasks_for_requirement(req_id, ctx)

        old_content = ""
        known_req = ctx.known_requirements.get(req_id)
        if known_req:
            old_content = known_req.get("content", "")

        # If content hasn't changed, skip
        if old_content == new_content:
            return

        logger.info(
            "Requirement %s modified, processing %d existing tasks",
            req_id, len(task_ids),
        )

        rollback_needed = False
        for tid in task_ids:
            agent_id = ctx.node_agent.get(tid, "")
            inst = self._agent_instances.get(agent_id)
            if not inst:
                continue

            try:
                board_data = await self.executor.get_agent_taskboard(inst.url)
                task_info = next(
                    (t for t in board_data.get("tasks", [])
                     if t["task_id"] == tid),
                    None,
                )
            except Exception:
                continue

            if not task_info:
                continue

            status = task_info.get("status", "")

            if status in ("pending", "blocked"):
                try:
                    await self.executor.update_agent_task(
                        inst.url, tid, status="cancelled",
                    )
                except Exception:
                    pass

            elif status == "completed":
                rollback_needed = True
                output = task_info.get("output", "")
                await self._insert_rollback_task(
                    agent_id, tid, old_content, output, ctx,
                )

            elif status == "in_progress":
                if tid in ctx.completed:
                    rollback_needed = True
                    output = task_info.get("output", "")
                    await self._insert_rollback_task(
                        agent_id, tid, old_content, output, ctx,
                    )
                else:
                    ctx.pending_rollbacks.setdefault(tid, {
                        "requirement_id": req_id,
                        "requirement_content": old_content,
                        "agent_id": agent_id,
                    })

        # Insert new tasks with updated content
        target_agent_id = self._select_agent_for_requirement(
            updated_req, ctx,
        )
        if not target_agent_id:
            return

        inst = self._agent_instances.get(target_agent_id)
        if not inst:
            return

        new_task_id = f"hotfix-req{req_id}-v2-{target_agent_id}"
        task_dict = {
            "task_id": new_task_id,
            "description": new_content[:500],
            "status": "pending",
            "metadata": {
                "requirement_id": req_id,
                "change_type": "updated_requirement",
            },
        }

        try:
            await self.executor.insert_tasks_to_agent(
                inst.url, [task_dict], after_task_id=None,
            )
            ctx.requirement_task_map.setdefault(req_id, []).append(
                new_task_id,
            )
            ctx.node_agent[new_task_id] = target_agent_id
        except Exception:
            logger.exception(
                "Failed to insert updated task for requirement %s", req_id,
            )

    async def _insert_rollback_task(
        self,
        agent_id: str,
        original_task_id: str,
        requirement_content: str,
        task_output: str,
        ctx: "_RequirementWatcherContext",
    ) -> None:
        """Insert a rollback task for a completed task whose requirement was
        removed or modified.
        """
        inst = self._agent_instances.get(agent_id)
        if not inst:
            return

        rollback_id = f"rollback-{original_task_id}"
        description = (
            f"Rollback task {original_task_id}.\n\n"
            f"The original requirement has been removed or changed.\n"
            f"Original requirement: {requirement_content[:300]}\n"
            f"Original task output: {task_output[:300]}\n\n"
            f"Please revert or remove the files and code changes "
            f"produced by the original task."
        )

        task_dict = {
            "task_id": rollback_id,
            "description": description,
            "status": "pending",
            "metadata": {
                "type": "rollback",
                "rollback_for": original_task_id,
            },
        }

        try:
            await self.executor.insert_tasks_to_agent(
                inst.url, [task_dict], after_task_id=None,
            )
            ctx.node_agent[rollback_id] = agent_id
            logger.info(
                "Inserted rollback task %s on agent %s",
                rollback_id, agent_id,
            )
        except Exception:
            logger.exception(
                "Failed to insert rollback task for %s", original_task_id,
            )

    def _select_agent_for_requirement(
        self,
        req: dict,
        ctx: "_RequirementWatcherContext",
    ) -> str | None:
        """Simple agent selection for a hot-inserted requirement.

        Uses the agent with the fewest tasks. Full AA is not run because
        the container has a fixed set of agents.

        Returns:
            Agent ID or None.
        """
        if not ctx.agent_tasks_map:
            return None
        # Pick agent with fewest total tasks
        best_aid = min(
            ctx.agent_tasks_map.keys(),
            key=lambda aid: len(ctx.agent_tasks_map.get(aid, [])),
        )
        return best_aid

    @staticmethod
    def _find_tasks_for_requirement(
        req_id: str,
        ctx: "_RequirementWatcherContext",
    ) -> list[str]:
        """Find task IDs associated with a requirement from the task map."""
        return ctx.requirement_task_map.get(req_id, [])

    # ------------------------------------------------------------------
    # Task-level validation
    # ------------------------------------------------------------------

    @staticmethod
    def _check_output_errors(output_text: str) -> str | None:
        """Check agent output for error markers.

        Returns:
            Error description if found, None if output looks clean.
        """
        if not output_text:
            return None

        if "[ERROR]" in output_text:
            idx = output_text.find("[ERROR]")
            snippet = output_text[idx : idx + 300].split("\n")[0]
            return f"Agent reported error: {snippet}"

        if "[TIMEOUT:STALLED]" in output_text:
            idx = output_text.find("[TIMEOUT:STALLED]")
            snippet = output_text[idx : idx + 300].split("\n")[0]
            return f"Task stalled: {snippet}"

        return None

    async def _validate_and_retry(
        self,
        output: dict[str, Any],
        node_id: str,
        instance: Any,
        node: dict,
    ) -> dict[str, Any]:
        """Validate task output and retry once if errors are detected.

        Checks for [ERROR] or [TIMEOUT:STALLED] markers in the output.
        If found, sends a fix prompt to the same agent and returns the
        new output. Only retries once — not a loop.

        Args:
            output: Result dict from execute_node.
            node_id: TaskGraph node ID.
            instance: Running AgentInstance.
            node: TaskGraph node dict.

        Returns:
            Original or fixed output dict.
        """
        if not output["success"]:
            return output

        error_desc = self._check_output_errors(output.get("output_text", ""))
        if not error_desc:
            return output

        logger.info(
            "[%s] Task-level validation failed: %s — sending fix task",
            node_id, error_desc[:100],
        )
        self.sse.on_agent_status(
            node_id, output.get("agent_role", ""),
            "working", f"Fixing: {error_desc[:80]}...",
        )

        requirement = node.get("requirement", "")
        if isinstance(requirement, dict):
            requirement = (
                requirement.get("description")
                or requirement.get("notes")
                or str(requirement)
            )

        fix_prompt = (
            "## Fix Required\n\n"
            f"Your previous output for task `{node_id}` contained an error:\n\n"
            f"> {error_desc}\n\n"
            f"## Original Requirement\n\n{requirement}\n\n"
            "## Instructions\n\n"
            "1. Analyze the error and fix the root cause\n"
            "2. Run verification commands to confirm the fix works\n"
            "3. Commit your changes\n\n"
            "Only fix the error — do not rewrite unrelated code."
        )

        try:
            fix_output = await self.executor.execute_node(
                node_id=f"{node_id}-fix",
                agent_url=instance.url,
                agent_role=instance.role,
                context=fix_prompt,
            )
            if fix_output["success"]:
                # Check the fix output for errors too (but no more retries)
                fix_error = self._check_output_errors(
                    fix_output.get("output_text", "")
                )
                if fix_error:
                    logger.warning(
                        "[%s] Fix attempt still has errors: %s",
                        node_id, fix_error[:100],
                    )
                    # Mark original as failed since fix didn't help
                    output["success"] = False
                    output["error"] = error_desc
                    return output

                logger.info("[%s] Fix succeeded", node_id)
                # Merge fix info into original output
                output["output_text"] += (
                    "\n\n--- Fix Applied ---\n"
                    + fix_output.get("output_text", "")
                )
                return output

            logger.warning("[%s] Fix task failed", node_id)
            output["success"] = False
            output["error"] = error_desc
            return output

        except Exception as exc:
            logger.warning(
                "[%s] Fix task exception: %s", node_id, exc,
            )
            output["success"] = False
            output["error"] = error_desc
            return output

    # ------------------------------------------------------------------
    # Phase B.5: Agent Planning + AA Review
    # ------------------------------------------------------------------

    async def _run_planning_phase(
        self,
        work_nodes: list[dict],
        config_map: dict[str, dict],
        llm_config: dict,
        review_feedback: str | None = None,
    ) -> dict[str, "AgentTaskBoard"]:
        """Ask each agent to create its own execution plan.

        Each agent receives the full ProjectTaskBoard and proposes
        subtasks. Plans are collected for AA review.

        Args:
            work_nodes: Non-scaffold task nodes.
            config_map: agent_id -> config dict.
            llm_config: LLM credentials.
            review_feedback: Optional feedback from AA review (re-plan).

        Returns:
            Dict of agent_id -> AgentTaskBoard with proposed subtasks.
        """
        from hivecore_core.ones.task_board import AgentTaskBoard, TaskItem

        project_summary = self.task_board.to_summary()
        plans: dict[str, AgentTaskBoard] = {}

        # Group nodes by agent
        agent_nodes: dict[str, list[dict]] = {}
        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = aids[0] if aids else ""
            if agent_id:
                agent_nodes.setdefault(agent_id, []).append(node)

        # Build planning prompts and send concurrently
        coros = []
        agent_ids_ordered: list[str] = []

        for agent_id, nodes in agent_nodes.items():
            inst = self._agent_instances.get(agent_id)
            if not inst:
                continue

            # Build requirement descriptions for this agent
            req_parts = []
            for node in nodes:
                nid = node.get("node_id", "")
                req_text = node.get("requirement", "")
                if isinstance(req_text, dict):
                    req_text = (
                        req_text.get("description")
                        or req_text.get("notes")
                        or str(req_text)
                    )
                req_parts.append(f"- [{nid}] {req_text[:300]}")

            # Team info
            team_lines = []
            for aid, other_inst in self._agent_instances.items():
                if aid != agent_id:
                    team_lines.append(
                        f"- {other_inst.role} ({aid}): {other_inst.url}"
                    )

            prompt = (
                "## Planning Phase\n\n"
                "You are creating an execution plan. Do NOT write any code yet.\n\n"
                f"## Project Task Board\n\n{project_summary}\n\n"
                f"## Your Assigned Requirements\n\n"
                + "\n".join(req_parts)
                + "\n\n"
            )

            if team_lines:
                prompt += (
                    "## Team Members (A2A Endpoints)\n\n"
                    + "\n".join(team_lines)
                    + "\n\n"
                )

            prompt += (
                "## Shared Directory\n\n"
                f"- `{self._shared_dir}/contracts/` — API schemas and "
                "interface agreements\n"
                f"- `{self._shared_dir}/messages/` — notes to other agents\n"
            )

            # Reference materials — user-uploaded files
            refs_index = os.path.join(
                self._shared_dir, "references", "_index.md"
            )
            if os.path.isfile(refs_index):
                prompt += (
                    f"- `{self._shared_dir}/references/` — **User-uploaded "
                    "reference files** (requirements docs, specs, images). "
                    f"Read `{refs_index}` for the full manifest.\n"
                    "\n**IMPORTANT**: Review the reference files BEFORE "
                    "planning. They contain the user's original documents "
                    "and may define requirements, constraints, or data "
                    "schemas that affect your plan.\n"
                )

            # Design prototypes
            proto_dir = os.path.join(self._shared_dir, "prototypes")
            if os.path.isdir(proto_dir) and os.listdir(proto_dir):
                prompt += (
                    f"- `{proto_dir}/` — **UI/UX design prototypes** from "
                    "the requirement phase. Review for visual design "
                    "guidance, page layouts, and component specifications.\n"
                )

            prompt += "\n"

            if review_feedback:
                prompt += (
                    "## AA Review Feedback (address these issues)\n\n"
                    f"{review_feedback}\n\n"
                )

            prompt += (
                '## Output Format\n\n'
                'Output EXACTLY this JSON block:\n'
                '```json\n'
                '{\n'
                '  "subtasks": [\n'
                '    {"id": "sub-1", "description": "...", '
                '"files": ["path/to/file.py"]},\n'
                '    {"id": "sub-2", "description": "...", '
                '"depends_on": ["sub-1"], "files": ["..."]}\n'
                '  ],\n'
                '  "dependencies_on_others": [\n'
                '    {"agent": "agent-id", "what": "API schema", '
                '"blocking": false}\n'
                '  ],\n'
                '  "estimated_files": ["src/models.py", "src/api.py"]\n'
                '}\n'
                '```\n\n'
                'Rules:\n'
                '- Only plan what is assigned to you\n'
                '- Be specific about files you will create/modify\n'
                '- Declare dependencies on other agents if any\n'
            )

            coros.append(
                self.executor.execute_node(
                    node_id=f"plan-{agent_id}",
                    agent_url=inst.url,
                    agent_role=inst.role,
                    context=prompt,
                )
            )
            agent_ids_ordered.append(agent_id)

        if not coros:
            return plans

        results = await asyncio.gather(*coros, return_exceptions=True)

        for agent_id, res in zip(agent_ids_ordered, results):
            if isinstance(res, Exception) or not isinstance(res, dict):
                logger.warning(
                    "[%s] Planning failed: %s", agent_id, res
                )
                continue
            if not res.get("success"):
                logger.warning(
                    "[%s] Planning task failed: %s",
                    agent_id, res.get("error", "")[:200],
                )
                continue

            # Parse plan from output
            output_text = res.get("output_text", "")
            plan_data = self._parse_plan_output(output_text)

            cfg = config_map.get(agent_id, {})
            board = AgentTaskBoard(
                agent_id=agent_id,
                agent_name=cfg.get("role", agent_id),
                role=cfg.get("role", "developer"),
            )

            for st in plan_data.get("subtasks", []):
                task = TaskItem(
                    task_id=st.get("id", f"sub-{agent_id}"),
                    description=st.get("description", ""),
                    metadata={
                        "files": ",".join(st.get("files", [])),
                        "depends_on": ",".join(st.get("depends_on", [])),
                    },
                )
                board.add_task(task)

            # Store cross-agent dependencies in metadata
            deps = plan_data.get("dependencies_on_others", [])
            if deps:
                board.tasks.setdefault("_meta", TaskItem(
                    task_id="_meta",
                    description="Agent dependencies metadata",
                ))
                board.tasks["_meta"].metadata["cross_deps"] = json.dumps(
                    deps, ensure_ascii=False
                )

            plans[agent_id] = board
            logger.info(
                "[%s] Plan: %d subtasks, %d files",
                agent_id,
                len(plan_data.get("subtasks", [])),
                len(plan_data.get("estimated_files", [])),
            )

        return plans

    @staticmethod
    def _parse_plan_output(output: str) -> dict[str, Any]:
        """Extract JSON plan from agent output."""
        import re

        # Strip <think>...</think> blocks (reasoning models like MiniMax)
        output = re.sub(r"<think>.*?</think>", "", output, flags=re.DOTALL).strip()

        json_match = re.search(
            r"```(?:json)?\s*\n(.*?)\n```", output, re.DOTALL
        )
        if json_match:
            try:
                return json.loads(json_match.group(1))
            except json.JSONDecodeError:
                pass

        try:
            return json.loads(output.strip())
        except (json.JSONDecodeError, ValueError):
            pass

        return {"subtasks": [], "estimated_files": []}

    def _expand_graph_with_subtasks(
        self,
        graph_data: dict[str, Any],
        work_nodes: list[dict],
        agent_plans: dict[str, "AgentTaskBoard"],
        config_map: dict[str, dict],
    ) -> tuple[dict[str, Any], list[dict]]:
        """Expand graph_data by replacing work nodes with subtask nodes.

        Each agent's planned subtasks become individual executable nodes.
        The original requirement nodes are removed from the execution graph
        but tracked via _req_to_subtasks / _subtask_to_reqs mappings so
        that requirement-level completion can be derived.

        Subtask intra-agent dependencies (depends_on within the same agent)
        are converted to graph edges. Cross-agent dependencies declared in
        ``dependencies_on_others`` are resolved to the last subtask of the
        target agent (conservative: wait until that agent finishes).

        Nodes without plans (agent didn't produce subtasks) are kept as-is.

        Args:
            graph_data: Original graph dict with nodes + node_dependencies.
            work_nodes: Non-scaffold nodes from the original graph.
            agent_plans: agent_id -> AgentTaskBoard from B.5 planning.
            config_map: agent_id -> config dict.

        Returns:
            Tuple of (expanded_graph_data, expanded_work_nodes).
        """
        original_deps = graph_data.get("node_dependencies", {})
        work_node_map = {n["node_id"]: n for n in work_nodes}

        # Group work nodes by agent
        agent_work_nodes: dict[str, list[str]] = {}
        for node in work_nodes:
            aids = (
                node.get("assigned_agent_ids")
                or node.get("agent_ids")
                or []
            )
            agent_id = aids[0] if aids else ""
            if agent_id:
                agent_work_nodes.setdefault(agent_id, []).append(
                    node["node_id"]
                )

        expanded_nodes: list[dict] = []
        expanded_deps: dict[str, list[str]] = {}
        # Track last subtask per agent for cross-agent dependency resolution
        agent_last_subtask: dict[str, str] = {}
        # Track first subtask per agent (inherits original node's incoming deps)
        agent_first_subtasks: dict[str, list[str]] = {}

        # Nodes that had no plan — keep original
        kept_node_ids: set[str] = set()

        for agent_id, req_node_ids in agent_work_nodes.items():
            board = agent_plans.get(agent_id)
            subtasks = [
                (tid, t) for tid, t in (board.tasks if board else {}).items()
                if tid != "_meta"
            ] if board else []

            if not subtasks:
                # No plan for this agent — keep original nodes
                for nid in req_node_ids:
                    kept_node_ids.add(nid)
                    node_copy = dict(work_node_map[nid])
                    # Ensure parent_reqs is set so topology can map to
                    # requirements (this node IS the requirement itself)
                    meta = dict(node_copy.get("metadata") or {})
                    if "parent_reqs" not in meta:
                        meta["parent_reqs"] = nid
                    node_copy["metadata"] = meta
                    expanded_nodes.append(node_copy)
                    # Map this node as its own "subtask" for requirement
                    # completion tracking
                    self._req_to_subtasks.setdefault(nid, set()).add(nid)
                    self._subtask_to_reqs[nid] = {nid}
                    # Preserve original dependencies
                    orig = original_deps.get(nid, [])
                    if orig:
                        expanded_deps[nid] = list(orig)
                continue

            # Build subtask nodes
            cfg = config_map.get(agent_id, {})
            subtask_id_map: dict[str, str] = {}  # local id -> global id
            first_ids: list[str] = []
            last_id = ""

            for task_id, task_item in subtasks:
                # Global subtask node_id: agent_id/local_id
                global_id = f"{agent_id}/{task_id}"
                subtask_id_map[task_id] = global_id

                subtask_node = {
                    "node_id": global_id,
                    "requirement": task_item.description,
                    "assigned_agent_ids": [agent_id],
                    "agent_ids": [agent_id],
                    "metadata": {
                        "agent_name": cfg.get("role", agent_id),
                        "is_subtask": True,
                        "parent_reqs": ",".join(req_node_ids),
                        "files": task_item.metadata.get("files", ""),
                    },
                }
                expanded_nodes.append(subtask_node)

                # Map subtask → requirements
                self._subtask_to_reqs[global_id] = set(req_node_ids)
                for rid in req_node_ids:
                    self._req_to_subtasks.setdefault(rid, set()).add(
                        global_id
                    )

                # Intra-agent dependencies
                local_deps = task_item.metadata.get("depends_on", "")
                dep_ids = [
                    d.strip() for d in local_deps.split(",") if d.strip()
                ]
                resolved = []
                for d in dep_ids:
                    if d in subtask_id_map:
                        resolved.append(subtask_id_map[d])
                if resolved:
                    expanded_deps[global_id] = resolved
                else:
                    first_ids.append(global_id)

                last_id = global_id

            if not first_ids:
                # All subtasks had depends_on — first created is the root
                first_ids = [subtask_id_map[subtasks[0][0]]]

            agent_first_subtasks[agent_id] = first_ids
            agent_last_subtask[agent_id] = last_id

        # Resolve original inter-node dependencies for expanded subtasks.
        # If original REQ-B depended on REQ-A, then first subtasks of REQ-B's
        # agent should depend on last subtask of REQ-A's agent.
        node_to_agent: dict[str, str] = {}
        for agent_id, nids in agent_work_nodes.items():
            for nid in nids:
                node_to_agent[nid] = agent_id

        # Scaffold node IDs for dependency resolution
        scaffold_ids = {
            n["node_id"] for n in graph_data.get("nodes", [])
            if (n.get("metadata") or {}).get("is_scaffold")
        }

        for agent_id, first_ids in agent_first_subtasks.items():
            # Collect all original deps of this agent's requirement nodes
            incoming_agents: set[str] = set()
            for nid in agent_work_nodes.get(agent_id, []):
                for dep_nid in original_deps.get(nid, []):
                    dep_agent = node_to_agent.get(dep_nid, "")
                    if dep_agent and dep_agent != agent_id:
                        incoming_agents.add(dep_agent)
                    elif dep_nid in kept_node_ids or dep_nid in scaffold_ids:
                        # Depend on kept/scaffold node directly
                        for fid in first_ids:
                            expanded_deps.setdefault(fid, []).append(dep_nid)

            for dep_agent in incoming_agents:
                dep_last = agent_last_subtask.get(dep_agent)
                if dep_last:
                    for fid in first_ids:
                        expanded_deps.setdefault(fid, []).append(dep_last)

        # Resolve cross-agent dependencies from planning output
        for agent_id, board in agent_plans.items():
            meta = board.tasks.get("_meta")
            if not meta:
                continue
            cross_deps_raw = meta.metadata.get("cross_deps", "")
            if not cross_deps_raw:
                continue
            try:
                cross_deps = json.loads(cross_deps_raw)
            except (json.JSONDecodeError, ValueError):
                continue

            first_ids = agent_first_subtasks.get(agent_id, [])
            for dep in cross_deps:
                target_agent = dep.get("agent", "")
                blocking = dep.get("blocking", False)
                if not blocking or not target_agent:
                    continue
                dep_last = agent_last_subtask.get(target_agent)
                if dep_last:
                    for fid in first_ids:
                        existing = expanded_deps.setdefault(fid, [])
                        if dep_last not in existing:
                            existing.append(dep_last)

        # Merge scaffold node (unchanged) back into expanded graph
        scaffold_nodes = [
            n for n in graph_data.get("nodes", [])
            if (n.get("metadata") or {}).get("is_scaffold")
        ]

        all_nodes = scaffold_nodes + expanded_nodes
        # Scaffold deps stay as-is
        for sn in scaffold_nodes:
            sid = sn["node_id"]
            orig = original_deps.get(sid, [])
            if orig:
                expanded_deps.setdefault(sid, list(orig))

        expanded_graph = {
            "nodes": all_nodes,
            "node_dependencies": expanded_deps,
        }

        expanded_work = [
            n for n in expanded_nodes
            if not (n.get("metadata") or {}).get("is_scaffold")
        ]

        logger.info(
            "Graph expanded: %d original nodes -> %d subtask nodes "
            "(%d requirement mappings)",
            len(work_nodes),
            len(expanded_work),
            len(self._req_to_subtasks),
        )

        return expanded_graph, expanded_work

    def _check_requirement_completion(
        self,
        subtask_id: str,
        completed: set[str],
    ) -> None:
        """Check if completing a subtask completes any parent requirements.

        When all subtasks for a requirement are in ``completed``, marks
        the requirement's global task as completed on the TaskBoard.

        Args:
            subtask_id: The subtask node_id that just completed.
            completed: Set of all completed node_ids so far.
        """
        from hivecore_core.ones.task_board import TaskItemStatus

        parent_reqs = self._subtask_to_reqs.get(subtask_id, set())
        for req_id in parent_reqs:
            sibling_subtasks = self._req_to_subtasks.get(req_id, set())
            if not sibling_subtasks:
                continue
            if sibling_subtasks.issubset(completed):
                # All subtasks for this requirement are done
                if req_id in self.task_board.global_tasks:
                    task = self.task_board.global_tasks[req_id]
                    if task.status != TaskItemStatus.COMPLETED:
                        task.complete(
                            f"All {len(sibling_subtasks)} subtasks completed"
                        )
                        logger.info(
                            "Requirement %s completed "
                            "(%d/%d subtasks done)",
                            req_id,
                            len(sibling_subtasks),
                            len(sibling_subtasks),
                        )

    async def _run_aa_review(
        self,
        agent_plans: dict[str, "AgentTaskBoard"],
        llm_config: dict,
    ) -> tuple[bool, str]:
        """AA reviews all agent plans for coverage and conflicts.

        Uses Claude Code CLI to analyze whether all requirements
        are covered and no critical file conflicts exist.

        Args:
            agent_plans: agent_id -> AgentTaskBoard with proposed subtasks.
            llm_config: LLM credentials.

        Returns:
            Tuple of (approved, feedback_string).
        """
        if not agent_plans:
            return True, ""

        # Build review context
        plan_summaries = []
        all_files: dict[str, list[str]] = {}  # file -> [agent_ids]

        for agent_id, board in agent_plans.items():
            tasks_desc = []
            for tid, task in board.tasks.items():
                if tid == "_meta":
                    continue
                files = task.metadata.get("files", "")
                tasks_desc.append(
                    f"  - {task.description}"
                    + (f" (files: {files})" if files else "")
                )

                # Track file conflicts
                for f in files.split(","):
                    f = f.strip()
                    if f:
                        all_files.setdefault(f, []).append(agent_id)

            plan_summaries.append(
                f"### {board.agent_name} ({agent_id})\n"
                + "\n".join(tasks_desc)
            )

        # Detect obvious file conflicts locally (no LLM needed)
        conflicts = {
            f: agents for f, agents in all_files.items()
            if len(agents) > 1
        }

        # Build project requirements for coverage check
        req_summary = []
        for tid, task in self.task_board.global_tasks.items():
            req_summary.append(f"- [{tid}] {task.description}")

        prompt = (
            "You are the AA (Acceptance Authority) reviewing agent plans.\n\n"
            "## Project Requirements\n\n"
            + "\n".join(req_summary)
            + "\n\n## Agent Plans\n\n"
            + "\n\n".join(plan_summaries)
            + "\n\n"
        )

        if conflicts:
            conflict_lines = [
                f"- {f}: {', '.join(agents)}"
                for f, agents in conflicts.items()
            ]
            prompt += (
                "## File Conflicts Detected\n\n"
                + "\n".join(conflict_lines)
                + "\n\n"
            )

        # Reference materials context for AA review
        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            try:
                with open(refs_index, encoding="utf-8") as f:
                    index_content = f.read()
                prompt += (
                    "## User Reference Materials\n\n"
                    "The user uploaded the following reference files. "
                    "Verify that agent plans account for requirements "
                    "and constraints from these documents.\n\n"
                    f"{index_content}\n\n"
                )
            except OSError:
                pass

        proto_dir = os.path.join(self._shared_dir, "prototypes")
        if os.path.isdir(proto_dir):
            proto_files = [
                f for f in os.listdir(proto_dir) if f.endswith(".md")
            ]
            if proto_files:
                proto_parts = []
                for pf in proto_files[:5]:
                    try:
                        with open(
                            os.path.join(proto_dir, pf), encoding="utf-8"
                        ) as f:
                            proto_parts.append(f.read()[:2000])
                    except OSError:
                        pass
                if proto_parts:
                    prompt += (
                        "## Design Prototypes\n\n"
                        "UI/UX prototypes from the requirement phase. "
                        "Verify that frontend/UI agent plans align with "
                        "these designs.\n\n"
                        + "\n\n---\n\n".join(proto_parts)
                        + "\n\n"
                    )

        prompt += (
            "## Review Criteria\n\n"
            "1. Every requirement must be covered by at least one agent's subtasks\n"
            "2. File conflicts (same file modified by multiple agents) should be minimized\n"
            "3. Cross-agent dependencies should be reasonable\n"
            "4. Plans should be consistent with user reference documents and design prototypes\n\n"
            "## Output Format\n\n"
            "```json\n"
            "{\n"
            '  "approved": true/false,\n'
            '  "coverage_gaps": ["REQ-xxx not covered by any agent"],\n'
            '  "file_conflicts": ["file.py claimed by agent-a and agent-b"],\n'
            '  "suggestions": ["Agent-a should handle X instead of Y"]\n'
            "}\n"
            "```\n"
        )

        cmd_parts = [
            "claude",
            "--print",
            "--output-format", "text",
            "--max-turns", "3",
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd_parts,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.workspace.repo_dir,
                env=env,
            )
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            stdout, _ = await asyncio.wait_for(
                proc.communicate(), timeout=120
            )
            output = stdout.decode("utf-8", errors="replace")

            review = self._parse_plan_output(output)
            approved = review.get("approved", True)
            feedback_parts = (
                review.get("coverage_gaps", [])
                + review.get("file_conflicts", [])
                + review.get("suggestions", [])
            )
            feedback = "\n".join(f"- {f}" for f in feedback_parts)

            logger.info(
                "AA Review: approved=%s, gaps=%d, conflicts=%d",
                approved,
                len(review.get("coverage_gaps", [])),
                len(review.get("file_conflicts", [])),
            )
            return approved, feedback

        except asyncio.TimeoutError:
            logger.warning("AA review timed out, auto-approving")
            return True, ""
        except Exception as exc:
            logger.warning("AA review failed: %s, auto-approving", exc)
            return True, ""

    # ------------------------------------------------------------------
    # Phase D: Smart Merge
    # ------------------------------------------------------------------

    # Max attempts per branch (1 merge agent try + 1 agent fix + retry)
    _MAX_MERGE_ATTEMPTS = 2

    async def _smart_merge(
        self, llm_config: dict, round_num: int,
    ) -> MergeResult:
        """Merge all agent branches with intelligent conflict resolution.

        Strategy:
        1. Try octopus merge (fast path).
        2. On failure, merge branches sequentially.
        3. On per-branch conflict:
           a. Run Merge Agent (Claude Code CLI) to resolve in-place.
           b. If Merge Agent fails, ask the responsible Agent to fix
              its code, then retry the merge for that branch.

        Returns:
            MergeResult with merged/conflicted branch details.
        """
        from .workspace_manager import MergeResult

        result = MergeResult()
        branches = self.workspace.get_branches()

        if not branches:
            result.success = True
            return result

        self.workspace.checkout_main()

        # ── Fast path: octopus merge ──
        initial = self.workspace.merge_all()
        if initial.success:
            return initial

        # ── Sequential merge with conflict resolution ──
        log_parts: list[str] = []

        for branch in branches:
            merged = False

            for attempt in range(1, self._MAX_MERGE_ATTEMPTS + 1):
                success, conflicts = self.workspace.merge_branch(branch)

                if success:
                    result.merged_branches.append(branch)
                    log_parts.append(f"OK: {branch}")
                    merged = True
                    break

                # ── Conflict detected ──
                agent_id = self.workspace.get_agent_for_branch(branch)
                conflict_info = self.workspace.get_conflict_details(branch)

                self.sse.on_progress(
                    phase="merging",
                    message=(
                        f"[Round {round_num}] Conflict in {branch}: "
                        f"{len(conflicts)} file(s), "
                        f"attempt {attempt}/{self._MAX_MERGE_ATTEMPTS}"
                    ),
                )

                # ── Attempt A: Merge Agent resolves in-place ──
                logger.info(
                    "Running Merge Agent for %s (%d conflicts)",
                    branch, len(conflicts),
                )
                resolved = await self._run_merge_agent(
                    llm_config, conflict_info
                )

                if resolved:
                    self.workspace.stage_and_commit_merge(
                        f"Merge {branch} (resolved by Merge Agent)"
                    )
                    result.merged_branches.append(branch)
                    log_parts.append(
                        f"OK: {branch} (resolved by Merge Agent)"
                    )
                    merged = True
                    break

                # ── Merge Agent failed → abort merge ──
                self.workspace.abort_merge()

                if attempt >= self._MAX_MERGE_ATTEMPTS:
                    break

                # ── Attempt B: ask responsible Agent to fix ──
                inst = self._agent_instances.get(agent_id)
                if not inst:
                    logger.warning(
                        "Agent %s not running, cannot request fix",
                        agent_id,
                    )
                    break

                self.sse.on_progress(
                    phase="merging",
                    message=(
                        f"[Round {round_num}] Asking {agent_id} "
                        f"to fix conflicts..."
                    ),
                )
                fixed = await self._request_agent_fix(
                    agent_id, inst, conflict_info, llm_config
                )
                if not fixed:
                    logger.warning(
                        "Agent %s could not fix conflicts", agent_id
                    )
                    break
                # Agent committed a fix — loop retries merge_branch()

            if not merged:
                result.conflict_branches.append(branch)
                result.conflict_files.extend(conflicts)
                log_parts.append(
                    f"CONFLICT: {branch} ({len(conflicts)} files)"
                )

        result.merge_log = "\n".join(log_parts)
        result.success = len(result.merged_branches) > 0
        logger.info(
            "Smart merge: %d merged, %d conflicted",
            len(result.merged_branches),
            len(result.conflict_branches),
        )
        return result

    async def _run_merge_agent(
        self, llm_config: dict, conflict: "ConflictInfo",
    ) -> bool:
        """Run Claude Code CLI to resolve merge conflicts in-place.

        The repo is in a merge-conflict state with conflict markers in
        files. Claude Code reads and edits the files to resolve them.

        Args:
            llm_config: LLM credentials for Claude Code CLI.
            conflict: ConflictInfo with file paths and contents.

        Returns:
            True if all conflicts were resolved.
        """
        file_list = "\n".join(f"  - {f}" for f in conflict.files)
        prompt = (
            "You are a merge conflict resolver. The current git repository "
            "has merge conflicts from merging branch "
            f"`{conflict.branch}` into `main`.\n\n"
            f"## Conflicting files\n\n{file_list}\n\n"
            "Each file contains standard git conflict markers:\n"
            "```\n<<<<<<< HEAD\n(main version)\n=======\n"
            "(branch version)\n>>>>>>> branch\n```\n\n"
            "## Your task\n\n"
            "1. Read each conflicting file\n"
            "2. Understand the intent from BOTH sides\n"
            "3. Write a resolved version that preserves the best of both\n"
            "4. Remove ALL conflict markers\n"
            "5. After resolving each file, run `git add <file>`\n\n"
            "IMPORTANT:\n"
            "- Do NOT run `git commit` — the orchestrator handles that\n"
            "- Do NOT delete code unless it is truly redundant\n"
            "- When in doubt, keep both changes integrated together\n"
        )

        cmd_parts = [
            "claude",
            "--print",
            "--output-format", "text",
            "--max-turns", "15",
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]

        try:
            proc = await asyncio.create_subprocess_exec(
                *cmd_parts,
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self.workspace.repo_dir,
                env=env,
            )
            proc.stdin.write(prompt.encode("utf-8"))
            await proc.stdin.drain()
            proc.stdin.close()
            await asyncio.wait_for(proc.communicate(), timeout=180)

            # Check if conflicts are resolved
            if not self.workspace.has_unresolved_conflicts():
                logger.info(
                    "Merge Agent resolved all conflicts for %s",
                    conflict.branch,
                )
                return True

            logger.warning(
                "Merge Agent did not resolve all conflicts for %s",
                conflict.branch,
            )
            return False

        except asyncio.TimeoutError:
            logger.warning("Merge Agent timed out for %s", conflict.branch)
            return False
        except Exception as exc:
            logger.exception("Merge Agent failed for %s", conflict.branch)
            return False

    async def _request_agent_fix(
        self,
        agent_id: str,
        instance: Any,
        conflict: "ConflictInfo",
        llm_config: dict,
    ) -> bool:
        """Ask a running agent to fix its code to avoid merge conflicts.

        Sends a new A2A task to the agent with conflict context. The
        agent modifies its worktree, commits, and we retry the merge.

        Args:
            agent_id: Agent identifier.
            instance: Running AgentInstance with URL.
            conflict: ConflictInfo with file paths and both-side contents.
            llm_config: LLM config (unused, for future extension).

        Returns:
            True if the agent committed a fix.
        """
        # Build context showing what main has vs what the agent has
        file_context_parts: list[str] = []
        for fpath, content in list(conflict.file_contents.items())[:5]:
            # Content has conflict markers — extract both sides
            file_context_parts.append(
                f"### {fpath}\n\n"
                f"This file has a merge conflict. The content below "
                f"shows the conflict markers. YOUR version is between "
                f"`=======` and `>>>>>>> {conflict.branch}`.\n\n"
                f"```\n{content[:3000]}\n```"
            )

        context = (
            "## Merge Conflict — Fix Required\n\n"
            f"Your branch `{conflict.branch}` conflicts with changes "
            f"already merged into `main`.\n\n"
            f"**Conflicting files:** {', '.join(conflict.files)}\n\n"
            + "\n\n".join(file_context_parts)
            + "\n\n## Your Task\n\n"
            "Modify your versions of these files so they are compatible "
            "with the main branch changes. After fixing:\n"
            "1. `git add` the modified files\n"
            "2. `git commit -m 'fix: resolve merge conflicts'`\n\n"
            "Do NOT change files that don't have conflicts."
        )

        try:
            output = await self.executor.execute_node(
                node_id=f"merge-fix-{agent_id}",
                agent_url=instance.url,
                agent_role=instance.role,
                context=context,
            )
            if output["success"]:
                logger.info(
                    "Agent %s committed a fix for merge conflicts",
                    agent_id,
                )
                return True

            logger.warning(
                "Agent %s failed to fix conflicts: %s",
                agent_id, output.get("error", "")[:200],
            )
            return False
        except Exception as exc:
            logger.exception(
                "Failed to request fix from agent %s", agent_id
            )
            return False

    # ------------------------------------------------------------------
    # Context builder
    # ------------------------------------------------------------------

    def _build_context(
        self,
        node: dict,
        intent: str,
        previous_outputs: list[dict],
    ) -> str:
        """Build task context for an agent.

        Includes: global TaskBoard, agent's own plan, scaffold spec,
        team info, shared directory, previous outputs, and acceptance
        feedback from prior rounds (if any).
        """
        parts: list[str] = []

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

        # --- Global TaskBoard: project-wide visibility ---
        try:
            board_summary = self.task_board.to_summary()
            if board_summary:
                parts.append(
                    f"## Project Task Board (Global)\n\n{board_summary}"
                )
        except Exception:
            pass

        # --- Agent's own approved plan ---
        agent_ids = (
            node.get("assigned_agent_ids")
            or node.get("agent_ids")
            or []
        )
        agent_id = agent_ids[0] if agent_ids else ""
        meta = node.get("metadata") or {}
        is_subtask = meta.get("is_subtask", False)

        if agent_id and agent_id in self.task_board.agent_boards:
            agent_board = self.task_board.agent_boards[agent_id]
            if is_subtask:
                # Subtask-driven execution: show plan for context,
                # but emphasize this specific subtask only.
                files_hint = meta.get("files", "")
                parts.append(
                    "## Your Full Plan (for context)\n\n"
                    f"{agent_board.to_summary()}\n\n"
                    "## Current Subtask\n\n"
                    f"You are executing **this subtask only**: "
                    f"{requirement}\n"
                    + (
                        f"\nTarget files: {files_hint}\n"
                        if files_hint else ""
                    )
                    + "\nComplete this subtask, commit your changes, "
                    "then stop. Do NOT work on other subtasks."
                )
            else:
                parts.append(
                    "## Your Execution Plan (AA Approved)\n\n"
                    f"{agent_board.to_summary()}\n\n"
                    "Follow this plan step by step. "
                    "Focus only on YOUR assigned files and tasks."
                )

        # --- Team members (A2A endpoints) ---
        if self._agent_instances:
            team_lines = []
            for aid, inst in self._agent_instances.items():
                if aid != agent_id:
                    team_lines.append(
                        f"- **{inst.role}** ({aid}): {inst.url}"
                    )
            if team_lines:
                parts.append(
                    "## Team Members\n\n"
                    "Other agents working on this project:\n"
                    + "\n".join(team_lines)
                )

        # --- Shared directory for inter-agent communication ---
        shared_sections = [
            "## Shared Directory\n",
            f"- API contracts / schemas: `{self._shared_dir}/contracts/`",
            f"- Messages to other agents: `{self._shared_dir}/messages/`",
        ]

        # Reference materials (user-uploaded files)
        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            shared_sections.append(
                f"- **User reference files**: `{self._shared_dir}/references/`\n"
                f"  Read `{refs_index}` for the full list of user-uploaded "
                "documents. These contain the user's original requirements, "
                "specifications, or reference materials."
            )

        # Design prototypes
        proto_dir = os.path.join(self._shared_dir, "prototypes")
        if os.path.isdir(proto_dir) and os.listdir(proto_dir):
            shared_sections.append(
                f"- **Design prototypes**: `{proto_dir}/`\n"
                "  Contains UI/UX prototypes generated during the "
                "requirement phase. Review these for visual design "
                "guidance and layout specifications."
            )

        shared_sections.append(
            "\nIf you define APIs that other agents will consume, write the "
            "schema to the contracts directory. Check this directory for "
            "schemas published by other agents."
        )
        parts.append("\n".join(shared_sections))

        # Acceptance feedback from previous round
        feedback = self.config.get("acceptance_feedback")
        if feedback:
            parts.append(
                "## Feedback from Previous Round\n\n"
                "The previous execution round did NOT pass acceptance. "
                "You MUST address the following issues:\n\n"
                + (
                    "\n".join(f"- {f}" for f in feedback)
                    if isinstance(feedback, list)
                    else str(feedback)
                )
            )

        # Prior outputs (scaffold spec + agent summaries)
        if previous_outputs:
            arch_spec = None
            context_lines = []

            for out in previous_outputs:
                if not out.get("success"):
                    continue

                if out.get("agent_role") == "scaffold" and out.get("output_text"):
                    arch_spec = out["output_text"]
                    continue

                if out.get("output_text"):
                    summary = out["output_text"][:2000]
                    context_lines.append(
                        f"- **{out.get('agent_role', '?')}** "
                        f"(node {out.get('node_id', '?')}): {summary}"
                    )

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

    # ------------------------------------------------------------------
    # Phase E: Acceptance
    # ------------------------------------------------------------------

    def _build_acceptance_reference_context(self) -> str:
        """Build reference materials context for acceptance prompt.

        Reads the references index and prototype summaries so the
        acceptance validator can check deliverables against original
        user documents and design prototypes.

        Returns:
            Prompt section string (may be empty if no materials exist).
        """
        parts: list[str] = []

        refs_index = os.path.join(
            self._shared_dir, "references", "_index.md"
        )
        if os.path.isfile(refs_index):
            try:
                with open(refs_index, encoding="utf-8") as f:
                    index_content = f.read()
                parts.append(
                    "## User Reference Materials\n\n"
                    "The user provided the following reference documents. "
                    "Verify that the delivered code fulfills requirements "
                    "and constraints described in these documents.\n\n"
                    f"{index_content}\n"
                )
            except OSError:
                pass

        proto_dir = os.path.join(self._shared_dir, "prototypes")
        if os.path.isdir(proto_dir):
            proto_files = [
                f for f in os.listdir(proto_dir) if f.endswith(".md")
            ]
            if proto_files:
                proto_parts = []
                for pf in proto_files[:5]:
                    try:
                        with open(
                            os.path.join(proto_dir, pf), encoding="utf-8"
                        ) as f:
                            proto_parts.append(f.read()[:2000])
                    except OSError:
                        pass
                if proto_parts:
                    parts.append(
                        "## Design Prototypes\n\n"
                        "UI/UX prototypes from the requirement phase. "
                        "Verify that the frontend implementation matches "
                        "these designs (pages, layout, components).\n\n"
                        + "\n\n---\n\n".join(proto_parts)
                        + "\n"
                    )

        if not parts:
            return ""
        return "\n".join(parts) + "\n"

    async def _run_claude_cli(
        self,
        prompt: str,
        llm_config: dict,
        max_turns: int = 15,
        timeout: int = 600,
        sse_node: str = "",
        sse_agent: str = "",
    ) -> tuple[str, int]:
        """Run Claude Code CLI and return (full_text, return_code).

        Shared helper for acceptance preparation and validation phases.

        Args:
            prompt: The prompt to send to Claude CLI.
            llm_config: LLM configuration dict.
            max_turns: Max agentic turns for the CLI.
            timeout: Timeout in seconds.
            sse_node: SSE node identifier for status events.
            sse_agent: SSE agent name for status events.

        Returns:
            Tuple of (extracted text output, process return code).
        """
        cmd_parts = [
            "claude",
            "--print",
            "--verbose",
            "--output-format", "stream-json",
            "--include-partial-messages",
            "--max-turns", str(max_turns),
            "--dangerously-skip-permissions",
        ]
        model = llm_config.get("model", "")
        if model:
            cmd_parts.extend(["--model", model])

        env = {**os.environ}
        if llm_config.get("anthropic_api_key"):
            env["ANTHROPIC_API_KEY"] = llm_config["anthropic_api_key"]
        if llm_config.get("anthropic_base_url"):
            env["ANTHROPIC_BASE_URL"] = llm_config["anthropic_base_url"]
        # Disable extended thinking for third-party API providers
        # that don't support Anthropic's thinking parameter format.
        if llm_config.get("disable_thinking"):
            env["CLAUDE_CODE_DISABLE_THINKING"] = "1"

        logger.info(
            "Claude CLI: max_turns=%d, timeout=%d, cwd=%s, model=%s, prompt_len=%d",
            max_turns, timeout, self.workspace.repo_dir,
            llm_config.get("model", ""), len(prompt),
        )

        proc = await asyncio.create_subprocess_exec(
            *cmd_parts,
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
            cwd=self.workspace.repo_dir,
            env=env,
        )
        proc.stdin.write(prompt.encode("utf-8"))
        await proc.stdin.drain()
        proc.stdin.close()

        output_lines: list[str] = []
        text_chunks: list[str] = []

        async def _read_stream() -> bytes:
            stderr_chunks: list[bytes] = []

            async def _drain_stderr() -> None:
                try:
                    while True:
                        chunk = await asyncio.wait_for(
                            proc.stderr.read(4096), timeout=0.1
                        )
                        if not chunk:
                            break
                        stderr_chunks.append(chunk)
                except (asyncio.TimeoutError, Exception):
                    pass

            while True:
                line = await proc.stdout.readline()
                if not line:
                    break
                decoded = line.decode("utf-8", errors="replace").rstrip()
                if not decoded:
                    continue
                output_lines.append(decoded)

                try:
                    evt = json.loads(decoded)
                except (json.JSONDecodeError, ValueError):
                    continue
                if sse_node and sse_agent:
                    self._emit_acceptance_sse(
                        evt, text_chunks, sse_node, sse_agent,
                    )
                else:
                    # Still collect text chunks even without SSE
                    etype = evt.get("type", "")
                    if etype == "assistant" and "message" in evt:
                        msg = evt["message"]
                        for block in msg.get("content", []):
                            if block.get("type") == "text":
                                text_chunks.append(block["text"])

            await _drain_stderr()
            await proc.wait()
            return b"".join(stderr_chunks)

        try:
            stderr_bytes = await asyncio.wait_for(
                _read_stream(), timeout=timeout
            )
        except asyncio.TimeoutError:
            proc.kill()
            return "", -1

        if proc.returncode != 0:
            stderr_text = stderr_bytes.decode("utf-8", errors="replace")
            logger.warning(
                "Claude CLI returned rc=%d, stderr=%s",
                proc.returncode, stderr_text[:500],
            )

        full_text = "\n".join(text_chunks)
        if not full_text.strip():
            raw_output = "\n".join(output_lines)
            full_text = self._extract_text_from_stream_json(raw_output)

        return full_text, proc.returncode

    async def _run_acceptance(
        self, llm_config: dict
    ) -> dict[str, Any]:
        """Run two-phase acceptance: preparation then validation.

        Phase 1 (Preparation): Analyze the project, install any tools
        needed for validation (browsers, test runners, servers, etc.),
        and start services. The AI decides what to install based on
        the project type — no hardcoded tool list.

        Phase 2 (Validation): Using the environment prepared in phase 1,
        run multi-phase validation (technical, fulfillment, UX).

        Both phases share the same working directory so the environment
        persists across invocations.

        Uses acceptance-specific LLM (e.g. Qwen3-VL multimodal) for
        CLI phases so the model can install tools and visually verify
        deliverables.  Scoring uses a separate model via function calling.

        Returns:
            Dict with keys: status, score, checks, recommendations,
            per_requirement.
        """
        skip = self.config.get("skip_acceptance", False)
        if skip:
            return {"status": "skipped", "score": 1.0, "recommendations": []}

        if self._use_delivery_repo:
            files = self.workspace.list_files(self.workspace.repo_dir)
        else:
            files = self.workspace.list_merged_files()
        if not files:
            return {
                "status": "skipped",
                "score": 1.0,
                "recommendations": [],
                "reason": "No files to validate",
            }

        file_list = "\n".join(f"- {f['path']}" for f in files[:50])

        # Build per-requirement acceptance criteria
        req_sections = []
        req_ids = []
        for tid, task_item in self.task_board.global_tasks.items():
            if tid.startswith("_"):
                continue
            req_ids.append(tid)
            req_sections.append(
                f"### Requirement [{tid}]\n{task_item.description}"
            )

        requirements_block = "\n\n".join(req_sections) if req_sections else (
            f"### Single Requirement\n{self.requirement}"
        )

        # Project metadata for context-aware validation
        artifact_type = self.config.get("artifact_type", "")
        deliverables = self.config.get("deliverables", [])

        artifact_desc = ""
        if artifact_type:
            artifact_desc = f"**Artifact type**: {artifact_type}\n"
        if deliverables:
            dl_lines = []
            for d in deliverables[:10]:
                if isinstance(d, dict):
                    dl_lines.append(
                        f"- {d.get('name', '?')} "
                        f"({d.get('format', '?')}): "
                        f"{d.get('description', '')}"
                    )
                else:
                    dl_lines.append(f"- {d}")
            artifact_desc += (
                "**Expected deliverables**:\n"
                + "\n".join(dl_lines)
                + "\n"
            )

        # SSE identity for acceptance agent
        _ACCEPT_NODE = "accept-main"
        _ACCEPT_AGENT = "验收验证"

        # ── Phase 1: Acceptance Preparation ─────────────────────
        self.sse.on_agent_status(
            _ACCEPT_NODE, _ACCEPT_AGENT, "working",
            message="验收准备：分析项目并搭建验证环境...",
        )

        prep_prompt = (
            "You are a QA environment engineer. Your job is to analyze "
            "a project and set up everything needed for a THOROUGH "
            "acceptance test — then hand off to a validator.\n\n"
            f"## Original Requirement\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            prep_prompt += f"## Project Type\n\n{artifact_desc}\n\n"
        prep_prompt += (
            f"## Files in Project\n\n{file_list}\n\n"
            "## Your Task\n\n"
            "Analyze the project files and set up a complete validation "
            "environment. You MUST install tools and start services — "
            "do NOT just read files.\n\n"
            "### Step 1: Identify project type and tech stack\n"
            "Read key files (package.json, requirements.txt, index.html, "
            "etc.) to understand what this project is.\n\n"
            "### Step 2: Install dependencies\n"
            "If there are dependency manifests, install them. If not, "
            "that's fine.\n\n"
            "### Step 3: Install validation tools\n"
            "Based on the project type, install appropriate tools. "
            "Think about what a human QA engineer would need:\n\n"
            "- For projects with **any visual output** (HTML, CSS, web "
            "pages, dashboards, charts): install a headless browser so "
            "you can render the page and take a screenshot to verify "
            "layout. For example: `apt-get install -y chromium` or "
            "`npx puppeteer browsers install chromium`, etc.\n"
            "- For **API / backend**: install HTTP testing tools (curl "
            "is likely available, but consider httpie, etc.)\n"
            "- For **CLI tools**: ensure the runtime is available\n"
            "- For **documents**: ensure you can read/parse the format\n\n"
            "### Step 4: Start services\n"
            "If the project is a web app or API, start it in the "
            "background (e.g., `python -m http.server 8080 &` for "
            "static sites, `npm start &` for Node apps, etc.).\n\n"
            "### Step 5: Verify environment\n"
            "Do a quick smoke test to confirm your environment works "
            "(e.g., take a screenshot of the page, make a test API "
            "call, etc.).\n\n"
            "## Output\n\n"
            "After setup, output a summary of what you set up:\n"
            "```\n"
            "PREP_COMPLETE\n"
            "- Project type: <type>\n"
            "- Tools installed: <list>\n"
            "- Services running: <list>\n"
            "- Validation approach: <what the validator should do>\n"
            "- Smoke test: <passed/failed>\n"
            "```\n"
        )

        # Use acceptance LLM (multimodal, e.g. Qwen3-VL) for CLI phases
        # so the model can install tools and visually validate.
        accept_cfg = self.config.get("acceptance_llm_config") or {}
        cli_config = {
            "anthropic_api_key": accept_cfg.get("anthropic_api_key", ""),
            "anthropic_base_url": accept_cfg.get("anthropic_base_url", ""),
            "model": accept_cfg.get("model", ""),
            "disable_thinking": True,
        } if accept_cfg.get("model") else llm_config

        try:
            prep_text, prep_rc = await self._run_claude_cli(
                prep_prompt, cli_config,
                max_turns=10, timeout=300,
            )
        except Exception as exc:
            logger.warning("Acceptance prep failed: %s", exc)
            prep_text = ""

        # Extract prep summary for the validation phase
        prep_summary = ""
        if prep_text and "PREP_COMPLETE" in prep_text:
            idx = prep_text.index("PREP_COMPLETE")
            prep_summary = prep_text[idx:idx + 500]
        elif prep_text:
            # Use last 500 chars as context
            prep_summary = prep_text[-500:]
        logger.info(
            "Acceptance prep done (rc=%s): %s",
            prep_rc if prep_text else "skipped",
            prep_summary[:200],
        )

        # ── Phase 2: Acceptance Validation ──────────────────────
        self.sse.on_agent_status(
            _ACCEPT_NODE, _ACCEPT_AGENT, "working",
            message="开始多阶段验收验证...",
        )

        val_prompt = (
            "You are a QA acceptance validator. A preparation engineer "
            "has already set up the validation environment for you. "
            "You MUST use the installed tools to actually run and test "
            "the project — do NOT just read code.\n\n"
            f"## Original Requirement\n\n{self.requirement}\n\n"
        )
        if artifact_desc:
            val_prompt += f"## Project Type\n\n{artifact_desc}\n\n"
        if prep_summary:
            val_prompt += (
                f"## Environment Setup (done by prep engineer)\n\n"
                f"{prep_summary}\n\n"
            )
        val_prompt += (
            f"## Requirements to Validate\n\n{requirements_block}\n\n"
            f"## Files in Project\n\n{file_list}\n\n"
            + self._build_acceptance_reference_context()
            + "## Validation Phases\n\n"
            "### Phase 1: Technical Validation (critical)\n\n"
            "Verify the project can build and run:\n"
            "- Compile / syntax check (no import errors or build failures)\n"
            "- Run tests if test files exist\n"
            "- Start the application if it's runnable\n"
            "- **Runtime error check**: If the project includes any "
            "browser-based code (HTML/JS), you MUST open it in a "
            "headless browser and capture console errors. Any runtime "
            "error (TypeError, ReferenceError, SyntaxError, unhandled "
            "exceptions) means the application is broken — score < 40.\n\n"
            "If technical validation fails critically, stop and report.\n\n"
            "### Phase 2: Per-Requirement Fulfillment\n\n"
            "For EACH requirement, verify its implementation. "
            "Check for missing features, incomplete logic, edge cases.\n\n"
            "### Phase 3: User Experience Validation (MANDATORY)\n\n"
            "This is the most important phase. You must validate the "
            "deliverable as a real end user would experience it.\n\n"
            "The prep engineer has already installed the necessary tools. "
            "USE THEM:\n"
            "- If a headless browser was installed, use it to render "
            "pages, take screenshots, capture console errors, and "
            "check for visual issues (broken layouts, overlapping "
            "elements, misaligned buttons, missing content).\n"
            "- Test interactive features: click buttons, fill forms, "
            "verify dynamic behavior actually works.\n"
            "- If an API server is running, make real HTTP requests and "
            "verify response correctness.\n"
            "- If it's a CLI tool, run it with various inputs.\n"
            "- If it's a document, check structure and content quality.\n\n"
            "**Critical UX rules**:\n"
            "- A page with JS console errors is NOT acceptable — "
            "score < 40, regardless of how it looks.\n"
            "- A page that looks correct but has non-functional "
            "interactive elements is NOT 95% — it is a failure.\n"
            "- Visual validation alone is not enough. You must also "
            "verify that the code actually runs without errors.\n\n"
            "## Output\n\n"
            "After running all checks, write a detailed validation "
            "report summarizing:\n"
            "1. Technical validation results (build, tests, runtime)\n"
            "2. Per-requirement fulfillment findings\n"
            "3. User experience observations and issues found\n"
            "4. Specific recommendations for fixing any problems\n\n"
            "Be detailed about what you tested, what passed, what "
            "failed, and include exact error messages.\n"
        )

        try:
            full_text, val_rc = await self._run_claude_cli(
                val_prompt, cli_config,
                max_turns=20, timeout=600,
                sse_node=_ACCEPT_NODE, sse_agent=_ACCEPT_AGENT,
            )
        except asyncio.TimeoutError:
            logger.warning("Acceptance validation timed out")
            self.sse.on_agent_status(
                _ACCEPT_NODE, _ACCEPT_AGENT, "failed",
                message="验收超时",
            )
            return {
                "status": "error",
                "score": 0,
                "recommendations": ["Acceptance validation timed out"],
            }
        except Exception as exc:
            logger.exception("Acceptance validation failed")
            self.sse.on_agent_status(
                _ACCEPT_NODE, _ACCEPT_AGENT, "failed",
                message=f"验收异常: {str(exc)[:200]}",
            )
            return {
                "status": "error",
                "score": 0,
                "recommendations": [str(exc)],
            }

        if not full_text.strip():
            logger.warning("Acceptance: validation returned empty text")

        # Score via tool call (structured output) instead of parsing
        # free-form text.  Falls back to regex parsing on failure.
        acceptance = await self._score_via_tool_call(
            full_text, requirements_block, req_ids, llm_config,
        )

        if acceptance.get("status") == "error":
            logger.warning(
                "Acceptance scoring failed. full_text (%d chars): %s",
                len(full_text),
                full_text[:1000],
            )

        # Post-process per_requirement results
        per_req = acceptance.get("per_requirement", {})
        if per_req:
            # Normalise per-requirement scores
            for rid, rdata in per_req.items():
                if isinstance(rdata, dict):
                    s = rdata.get("score", 0)
                    if isinstance(s, (int, float)) and s > 1:
                        rdata["score"] = s / 100.0

            # Build targeted recommendations from failed requirements
            failed_reqs = [
                f"[{rid}] {rdata.get('reason', 'failed')}"
                for rid, rdata in per_req.items()
                if isinstance(rdata, dict)
                and not rdata.get("passed", True)
            ]
            if failed_reqs:
                existing_recs = acceptance.get("recommendations", [])
                acceptance["recommendations"] = (
                    failed_reqs + existing_recs
                )

        # Emit final acceptance status via SSE
        score = acceptance.get("score", 0)
        status = acceptance.get("status", "error")
        if status in ("passed", "partial"):
            self.sse.on_agent_status(
                _ACCEPT_NODE, _ACCEPT_AGENT, "completed",
                message=f"验收完成: {status} ({int(score * 100)}%)",
            )
        else:
            self.sse.on_agent_status(
                _ACCEPT_NODE, _ACCEPT_AGENT, "failed",
                message=f"验收失败: {status} ({int(score * 100)}%)",
            )

        logger.info(
            "Acceptance result: score=%s, status=%s, per_req=%d",
            acceptance.get("score"),
            acceptance.get("status"),
            len(per_req),
        )

        # Generate and upload Markdown acceptance report
        report_s3_key = self._upload_acceptance_report(
            full_text, acceptance, requirements_block,
        )
        if report_s3_key:
            acceptance["report_s3_key"] = report_s3_key

        return acceptance

    @staticmethod
    def _extract_text_from_stream_json(raw: str) -> str:
        """Extract assistant text from stream-json output.

        Each line is a JSON object. We collect text from 'assistant'
        type messages to reconstruct the full response.
        """
        texts: list[str] = []
        for line in raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except (json.JSONDecodeError, ValueError):
                # Not JSON — might be plain text mixed in
                texts.append(line)
                continue

            # stream-json format: {"type": "assistant", "message": {...}}
            # or {"type": "result", "result": "..."}
            msg_type = obj.get("type", "")
            if msg_type == "assistant":
                msg = obj.get("message", {})
                content = msg.get("content", "")
                if isinstance(content, str):
                    texts.append(content)
                elif isinstance(content, list):
                    for block in content:
                        if isinstance(block, dict):
                            texts.append(block.get("text", ""))
                        elif isinstance(block, str):
                            texts.append(block)
            elif msg_type == "result":
                result_text = obj.get("result", "")
                if isinstance(result_text, str):
                    texts.append(result_text)

        return "\n".join(texts)

    def _emit_acceptance_sse(
        self,
        evt: dict[str, Any],
        text_chunks: list[str],
        node_id: str,
        agent_name: str,
    ) -> None:
        """Parse a single stream-json event and emit SSE for observability.

        Handles three event types from Claude Code stream-json output:
        - ``assistant``: text (thinking) and tool_use blocks
        - ``user``: tool_result blocks
        - ``result``: final result text

        Args:
            evt: Parsed JSON event from stream-json output.
            text_chunks: Accumulator for assistant text (for final parsing).
            node_id: Topology node ID for SSE events.
            agent_name: Display name for SSE events.
        """
        evt_type = evt.get("type", "")

        if evt_type == "assistant" and evt.get("message"):
            content = evt["message"].get("content", [])
            if isinstance(content, str):
                if content:
                    text_chunks.append(content)
                    self.sse.on_agent_status(
                        node_id, agent_name, "working",
                        message=f"[{agent_name}] [thinking]{content[:300]}",
                    )
                return

            for block in content:
                if not isinstance(block, dict):
                    continue
                block_type = block.get("type", "")

                if block_type == "text":
                    text = block.get("text", "")
                    if text:
                        text_chunks.append(text)
                        self.sse.on_agent_status(
                            node_id, agent_name, "working",
                            message=(
                                f"[{agent_name}] [thinking]"
                                f"{text[:300]}"
                            ),
                        )
                elif block_type == "tool_use":
                    tool_name = block.get("name", "unknown")
                    tool_input = block.get("input", {})
                    desc = _format_acceptance_tool_desc(
                        tool_name, tool_input,
                    )
                    self.sse.on_tool_event(
                        node_id, agent_name,
                        tool_name, desc,
                        subtype="tool_call",
                    )

        elif evt_type == "user" and evt.get("message"):
            content = evt["message"].get("content", [])
            for block in content:
                if (
                    isinstance(block, dict)
                    and block.get("type") == "tool_result"
                ):
                    is_error = block.get("is_error", False)
                    self.sse.on_tool_event(
                        node_id, agent_name,
                        "", f"Result: {'error' if is_error else 'ok'}",
                        subtype="tool_result",
                        success=not is_error,
                    )

        elif evt_type == "result":
            result_text = evt.get("result", "")
            if isinstance(result_text, str) and result_text:
                text_chunks.append(result_text)

    async def _score_via_tool_call(
        self,
        validation_text: str,
        requirements_block: str,
        req_ids: list[str],
        llm_config: dict,
    ) -> dict[str, Any]:
        """Score acceptance results via OpenAI-compatible function calling.

        Sends the CLI validation output to the acceptance LLM with a
        ``submit_acceptance_result`` tool, forcing structured output.
        Falls back to ``_parse_acceptance_output`` on failure.

        Args:
            validation_text: Free-form text from the Claude Code CLI run.
            requirements_block: Formatted requirements for context.
            req_ids: List of requirement IDs.
            llm_config: LLM config (should be acceptance-specific).

        Returns:
            Acceptance result dict with score, status, checks, etc.
        """
        if not validation_text.strip():
            return {
                "status": "error",
                "score": 0,
                "recommendations": ["No validation output to score"],
            }

        # Build per-requirement properties for the tool schema
        per_req_props = {}
        for rid in req_ids:
            per_req_props[rid] = {
                "type": "object",
                "properties": {
                    "score": {
                        "type": "integer",
                        "description": f"Score for requirement {rid} (0-100)",
                    },
                    "passed": {"type": "boolean"},
                    "reason": {"type": "string"},
                },
                "required": ["score", "passed", "reason"],
            }

        tool_def = {
            "type": "function",
            "function": {
                "name": "submit_acceptance_result",
                "description": (
                    "Submit the structured acceptance validation result. "
                    "You MUST call this function with the scoring."
                ),
                "parameters": {
                    "type": "object",
                    "properties": {
                        "score": {
                            "type": "integer",
                            "description": (
                                "Overall score 0-100. "
                                "90-100=passed, 50-89=partial, 0-49=failed. "
                                "Runtime errors → <40. "
                                "Critical build failures → <50."
                            ),
                        },
                        "status": {
                            "type": "string",
                            "enum": ["passed", "partial", "failed"],
                        },
                        "checks": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "phase": {
                                        "type": "string",
                                        "enum": [
                                            "technical",
                                            "fulfillment",
                                            "user_experience",
                                        ],
                                    },
                                    "passed": {"type": "boolean"},
                                    "reason": {"type": "string"},
                                },
                                "required": [
                                    "name", "phase", "passed", "reason",
                                ],
                            },
                        },
                        "per_requirement": {
                            "type": "object",
                            "properties": per_req_props,
                        } if per_req_props else {
                            "type": "object",
                            "additionalProperties": {
                                "type": "object",
                                "properties": {
                                    "score": {"type": "integer"},
                                    "passed": {"type": "boolean"},
                                    "reason": {"type": "string"},
                                },
                            },
                        },
                        "user_experience": {
                            "type": "object",
                            "properties": {
                                "environment": {"type": "string"},
                                "findings": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "visual_issues": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                                "score": {"type": "integer"},
                            },
                            "required": ["score"],
                        },
                        "recommendations": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": [
                        "score", "status", "checks", "recommendations",
                    ],
                },
            },
        }

        scoring_prompt = (
            "You are a QA scoring engine. Based on the validation report "
            "below, call the `submit_acceptance_result` function with "
            "accurate scores.\n\n"
            f"## Requirements\n\n{requirements_block}\n\n"
            f"## Validation Report\n\n{validation_text[-6000:]}\n\n"
            "## Scoring Rules\n\n"
            "- Overall score 90-100 = passed, 50-89 = partial, 0-49 = failed\n"
            "- Runtime errors (JS exceptions, Python tracebacks, "
            "build failures) → overall score < 40\n"
            "- Critical technical failures → overall score < 50\n"
            "- UX score weighs 30% of overall\n"
            "- Non-functional interactive features = failure, not 95%\n"
            "- Be specific in recommendations — include exact errors\n"
        )

        try:
            from openai import AsyncOpenAI

            # Use acceptance-specific LLM for scoring.  The scoring
            # model (e.g. Kimi-K2.5) may differ from the CLI model
            # (e.g. Qwen3-VL) since scoring needs reliable tool calling.
            accept_cfg = self.config.get("acceptance_llm_config") or llm_config
            base_url = accept_cfg.get("anthropic_base_url", "")
            api_key = accept_cfg.get("anthropic_api_key", "")
            model = (
                accept_cfg.get("scoring_model")
                or accept_cfg.get("model", "")
            )

            if not base_url or not api_key or not model:
                logger.warning(
                    "Acceptance LLM config incomplete, falling back to parse"
                )
                return self._parse_acceptance_output(validation_text)

            # SiliconFlow uses OpenAI-compatible endpoint at /v1
            if not base_url.endswith("/v1") and not base_url.endswith("/v1/"):
                base_url = base_url.rstrip("/") + "/v1"

            client = AsyncOpenAI(base_url=base_url, api_key=api_key)

            # Use tool_choice="auto" because some providers
            # (e.g. SiliconFlow) don't support "required" or
            # specific function names.  The prompt strongly
            # instructs the model to call the tool.
            response = await asyncio.wait_for(
                client.chat.completions.create(
                    model=model,
                    messages=[
                        {"role": "user", "content": scoring_prompt},
                    ],
                    tools=[tool_def],
                    tool_choice="auto",
                    temperature=0,
                ),
                timeout=60,
            )

            # Extract the tool call arguments
            choice = response.choices[0]
            tool_calls = getattr(choice.message, "tool_calls", None)
            if not tool_calls:
                logger.warning(
                    "No tool_calls in response, falling back to parse. "
                    "content=%s",
                    getattr(choice.message, "content", "")[:500],
                )
                return self._parse_acceptance_output(validation_text)

            args_str = tool_calls[0].function.arguments
            data = json.loads(args_str)

            # Normalise score to 0.0-1.0
            score = data.get("score", 0)
            if isinstance(score, (int, float)) and score > 1:
                score = score / 100.0
            data["score"] = score

            logger.info(
                "Acceptance scored via tool_call: score=%s, status=%s",
                data.get("score"), data.get("status"),
            )
            return data

        except Exception as exc:
            logger.warning(
                "Tool-call scoring failed (%s), falling back to parse",
                exc,
            )
            return self._parse_acceptance_output(validation_text)

    @staticmethod
    def _parse_acceptance_output(output: str) -> dict[str, Any]:
        """Extract JSON acceptance result from Claude Code output."""
        import re

        # Strip <think>...</think> blocks (reasoning models like MiniMax)
        output = re.sub(r"<think>.*?</think>", "", output, flags=re.DOTALL).strip()

        # Try to find JSON block
        json_match = re.search(
            r"```(?:json)?\s*\n(.*?)\n```", output, re.DOTALL
        )
        if json_match:
            try:
                data = json.loads(json_match.group(1))
                # Normalise score to 0.0-1.0
                score = data.get("score", 0)
                if isinstance(score, (int, float)) and score > 1:
                    score = score / 100.0
                data["score"] = score
                return data
            except json.JSONDecodeError:
                pass

        # Fallback: try parsing entire output as JSON
        try:
            data = json.loads(output.strip())
            score = data.get("score", 0)
            if isinstance(score, (int, float)) and score > 1:
                score = score / 100.0
            data["score"] = score
            return data
        except (json.JSONDecodeError, ValueError):
            pass

        # Fallback: try to find any JSON object in output (without
        # code fences) — models sometimes output bare JSON
        json_obj_match = re.search(
            r'\{\s*"score"\s*:', output, re.DOTALL
        )
        if json_obj_match:
            # Find matching closing brace
            start = json_obj_match.start()
            depth = 0
            for i in range(start, len(output)):
                if output[i] == '{':
                    depth += 1
                elif output[i] == '}':
                    depth -= 1
                    if depth == 0:
                        try:
                            data = json.loads(output[start:i + 1])
                            score = data.get("score", 0)
                            if isinstance(score, (int, float)) and score > 1:
                                score = score / 100.0
                            data["score"] = score
                            return data
                        except json.JSONDecodeError:
                            break

        # Fallback: try to extract score from natural language
        # e.g. "score: 85", "Score: 90/100", "Overall score is 75"
        score_match = re.search(
            r'(?:overall\s+)?score[:\s]+(\d+)', output, re.IGNORECASE
        )
        if score_match:
            raw_score = int(score_match.group(1))
            score = raw_score / 100.0 if raw_score > 1 else raw_score
            status = (
                "passed" if score >= 0.9
                else "partial" if score >= 0.5
                else "failed"
            )
            logger.info(
                "Acceptance: extracted score %s from text fallback",
                score,
            )
            return {
                "status": status,
                "score": score,
                "recommendations": [],
                "raw_output": output[:2000],
            }

        # Could not parse — return cautious result
        return {
            "status": "error",
            "score": 0.0,
            "recommendations": [
                "Could not parse acceptance output",
                output[:500],
            ],
            "raw_output": output[:2000],
        }

    # ------------------------------------------------------------------
    # Phase F: S3 upload
    # ------------------------------------------------------------------

    async def _upload_to_s3(
        self, files: list[dict]
    ) -> tuple[dict[str, str], list[dict]]:
        """Upload merged files to S3.

        Returns:
            Tuple of (s3_keys mapping, file_details list).
            s3_keys: ``{relative_path: s3_key}``
            file_details: ``[{path, s3_key, size_bytes, content_hash}, ...]``
        """
        import hashlib

        try:
            import boto3
        except ImportError:
            logger.warning("boto3 not available, skipping S3 upload")
            return {}, []

        bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
        prefix = (
            f"deliveries/{self.tenant_id}/{self.project_id}/"
            f"{self.execution_round_id}"
        )

        import mimetypes

        s3 = boto3.client("s3")
        s3_keys: dict[str, str] = {}
        file_details: list[dict] = []

        for file_info in files:
            rel_path = file_info["path"]
            full_path = os.path.join(self.workspace.repo_dir, rel_path)

            try:
                with open(full_path, "rb") as f:
                    content = f.read()

                content_hash = hashlib.sha256(content).hexdigest()
                s3_key = f"{prefix}/{rel_path}"

                content_type, _ = mimetypes.guess_type(rel_path)
                extra = {}
                if content_type:
                    extra["ContentType"] = content_type

                s3.put_object(
                    Bucket=bucket,
                    Key=s3_key,
                    Body=content,
                    **extra,
                )
                s3_keys[rel_path] = s3_key
                file_details.append({
                    "path": rel_path,
                    "s3_key": s3_key,
                    "size_bytes": len(content),
                    "content_hash": content_hash,
                })

            except Exception as exc:
                logger.warning("Failed to upload %s: %s", rel_path, exc)

        logger.info("Uploaded %d files to S3", len(s3_keys))
        return s3_keys, file_details

    def _upload_acceptance_report(
        self,
        validation_text: str,
        acceptance: dict[str, Any],
        requirements_block: str,
    ) -> str:
        """Generate Markdown acceptance report and upload to S3.

        Args:
            validation_text: Raw text output from the validation CLI.
            acceptance: Structured acceptance result dict.
            requirements_block: Formatted requirements text.

        Returns:
            S3 key of the uploaded report, or empty string on failure.
        """
        try:
            import boto3
        except ImportError:
            return ""

        score = acceptance.get("score", 0)
        status = acceptance.get("status", "unknown")
        score_pct = int(score * 100) if isinstance(score, float) and score <= 1 else score

        # Build Markdown report
        lines = [
            "# 验收报告",
            "",
            f"**总分**: {score_pct}% | **状态**: {status}",
            "",
            "---",
            "",
            "## 需求",
            "",
            requirements_block,
            "",
        ]

        # Per-requirement results
        per_req = acceptance.get("per_requirement", {})
        if per_req:
            lines.append("## 各需求验收结果")
            lines.append("")
            lines.append("| 需求 | 得分 | 通过 | 说明 |")
            lines.append("|------|------|------|------|")
            for rid, rdata in per_req.items():
                if not isinstance(rdata, dict):
                    continue
                rscore = rdata.get("score", 0)
                if isinstance(rscore, float) and rscore <= 1:
                    rscore = int(rscore * 100)
                passed = "✅" if rdata.get("passed") else "❌"
                reason = rdata.get("reason", "").replace("|", "\\|")
                lines.append(f"| {rid} | {rscore}% | {passed} | {reason} |")
            lines.append("")

        # Checks
        checks = acceptance.get("checks", [])
        if checks:
            lines.append("## 检查项")
            lines.append("")
            lines.append("| 检查 | 阶段 | 通过 | 说明 |")
            lines.append("|------|------|------|------|")
            for c in checks:
                name = c.get("name", "")
                phase = c.get("phase", "")
                passed = "✅" if c.get("passed") else "❌"
                reason = c.get("reason", "").replace("|", "\\|")
                lines.append(f"| {name} | {phase} | {passed} | {reason} |")
            lines.append("")

        # UX
        ux = acceptance.get("user_experience", {})
        if ux:
            ux_score = ux.get("score", "N/A")
            if isinstance(ux_score, float) and ux_score <= 1:
                ux_score = int(ux_score * 100)
            lines.append(f"## 用户体验 (得分: {ux_score}%)")
            lines.append("")
            if ux.get("environment"):
                lines.append(f"**验证工具**: {ux['environment']}")
                lines.append("")
            for finding in ux.get("findings", []):
                lines.append(f"- {finding}")
            for issue in ux.get("visual_issues", []):
                lines.append(f"- ⚠️ {issue}")
            lines.append("")

        # Recommendations
        recs = acceptance.get("recommendations", [])
        if recs:
            lines.append("## 改进建议")
            lines.append("")
            for rec in recs:
                lines.append(f"- {rec}")
            lines.append("")

        # Raw validation output (truncated)
        if validation_text.strip():
            lines.append("## 详细验证过程")
            lines.append("")
            lines.append("```")
            lines.append(validation_text[-4000:])
            lines.append("```")

        md_content = "\n".join(lines)

        bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
        key = (
            f"deliveries/{self.tenant_id}/{self.project_id}/"
            f"{self.execution_round_id}/"
            f"reports/acceptance_report_{status}.md"
        )

        try:
            s3 = boto3.client("s3")
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=md_content.encode("utf-8"),
                ContentType="text/markdown; charset=utf-8",
            )
            logger.info("Acceptance report uploaded: s3://%s/%s", bucket, key)
            return key
        except Exception as exc:
            logger.warning("Failed to upload acceptance report: %s", exc)
            return ""

    def _upload_final_result(self, result: dict[str, Any]) -> None:
        """Upload the full orchestration result to S3 for EC2 to read."""
        try:
            import boto3
        except ImportError:
            logger.warning("boto3 not available, skipping result upload")
            return

        bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
        key = (
            f"deliveries/{self.tenant_id}/{self.project_id}/"
            f"{self.execution_round_id}/final_result.json"
        )

        # Strip large fields to keep result.json reasonable
        serializable = {
            k: v for k, v in result.items()
            if k != "outputs"
        }
        serializable["outputs_summary"] = [
            {
                "node_id": o.get("node_id"),
                "agent_role": o.get("agent_role"),
                "success": o.get("success"),
                "error": o.get("error", "")[:200],
            }
            for o in result.get("outputs", [])
        ]

        try:
            s3 = boto3.client("s3")
            s3.put_object(
                Bucket=bucket,
                Key=key,
                Body=json.dumps(serializable, indent=2, default=str),
                ContentType="application/json",
            )
            logger.info("Final result uploaded to s3://%s/%s", bucket, key)
        except Exception as exc:
            logger.warning("Failed to upload final result: %s", exc)

    # ------------------------------------------------------------------
    # Cleanup
    # ------------------------------------------------------------------

    async def _cleanup(self) -> None:
        """Stop all agents and clean up worktrees."""
        instances = list(self._agent_instances.values())
        if instances:
            await self.launcher.stop_all(instances)
        self.workspace.cleanup()
        await self.executor.close()


# -----------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------

def _load_config() -> dict[str, Any]:
    """Load orchestration config from environment or file.

    Tries in order:
    1. ORCHESTRATOR_CONFIG_B64 env var (base64-encoded JSON)
    2. CONFIG_FILE env var (path to JSON file)
    3. CONFIG_S3_KEY env var (S3 object key)
    """
    # Option 1: Base64 env var
    b64 = os.environ.get("ORCHESTRATOR_CONFIG_B64", "")
    if b64:
        raw = base64.b64decode(b64).decode("utf-8")
        return json.loads(raw)

    # Option 2: Local file
    config_file = os.environ.get("CONFIG_FILE", "")
    if config_file and os.path.exists(config_file):
        with open(config_file, encoding="utf-8") as f:
            return json.load(f)

    # Option 3: S3
    s3_key = os.environ.get("CONFIG_S3_KEY", "")
    if s3_key:
        import boto3
        bucket = os.environ.get("S3_BUCKET", "hivecore-media-1766251565")
        s3 = boto3.client("s3")
        obj = s3.get_object(Bucket=bucket, Key=s3_key)
        return json.loads(obj["Body"].read().decode("utf-8"))

    raise RuntimeError(
        "No config found. Set ORCHESTRATOR_CONFIG_B64, CONFIG_FILE, "
        "or CONFIG_S3_KEY."
    )


async def main() -> int:
    """Main entry point for container orchestration."""
    logger.info("Container Orchestrator starting...")

    config = _load_config()
    orchestrator = ContainerOrchestrator(config)
    result = await orchestrator.run()

    # Upload final result to S3 for EC2/Celery side to read
    orchestrator._upload_final_result(result)

    # Also write to local file for debugging
    result_path = "/workspace/result.json"
    try:
        serializable = {
            k: v for k, v in result.items()
            if k != "outputs"
        }
        serializable["outputs_summary"] = [
            {
                "node_id": o.get("node_id"),
                "agent_role": o.get("agent_role"),
                "success": o.get("success"),
                "error": o.get("error", "")[:200],
            }
            for o in result.get("outputs", [])
        ]
        with open(result_path, "w", encoding="utf-8") as f:
            json.dump(serializable, f, indent=2, default=str)
        logger.info("Result written to %s", result_path)
    except Exception as exc:
        logger.warning("Failed to write result file: %s", exc)

    if result["success"]:
        logger.info("Execution completed successfully: %s", result["summary"])
        return 0
    else:
        logger.error("Execution failed: %s", result["summary"])
        return 1


if __name__ == "__main__":
    exit_code = asyncio.run(main())
    sys.exit(exit_code)
