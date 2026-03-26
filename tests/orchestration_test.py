# -*- coding: utf-8 -*-
"""Integration tests for A2A Orchestrator, SSEBridge, and ArtifactCollector."""
from __future__ import annotations

import asyncio
import os
import shutil
import time
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestration.artifact_collector import ArtifactCollector, CollectionResult
from orchestration.ecs_launcher import AgentInstance, ECSAgentLauncher
from orchestration.orchestrator import A2AOrchestrator, AgentOutput
from orchestration.sse_bridge import SSEBridge


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_agent_instance(
    agent_id: str, role: str, url: str = "http://10.0.1.5:8000",
) -> AgentInstance:
    return AgentInstance(
        agent_id=agent_id,
        role=role,
        task_arn=f"arn:aws:ecs:ap-northeast-1:123456:task/fake-{agent_id}",
        url=url,
        private_ip=url.split("//")[1].split(":")[0],
        status="running",
    )


# ---------------------------------------------------------------------------
# TestA2AOrchestrator
# ---------------------------------------------------------------------------

class TestA2AOrchestrator:
    """Test the A2A orchestrator DAG execution logic."""

    @pytest.fixture()
    def mock_launcher(self):
        launcher = MagicMock(spec=ECSAgentLauncher)
        launcher.launch_agents = AsyncMock()
        launcher.wait_for_agents = AsyncMock()
        launcher.stop_all = AsyncMock()
        return launcher

    @pytest.fixture()
    def mock_sse(self):
        return MagicMock(spec=SSEBridge)

    @pytest.fixture()
    def orchestrator(self, mock_launcher, mock_sse):
        return A2AOrchestrator(launcher=mock_launcher, sse_bridge=mock_sse)

    # -- DAG tests --

    @pytest.mark.asyncio
    async def test_execute_task_graph_two_agents_dag(self, orchestrator, mock_sse):
        """Backend -> frontend dependency: backend must run first."""
        backend = _make_agent_instance("agent-backend", "backend", "http://10.0.1.5:8000")
        frontend = _make_agent_instance("agent-frontend", "frontend", "http://10.0.1.6:8000")
        orchestrator.agents = {
            "agent-backend": backend,
            "agent-frontend": frontend,
        }

        graph_data = {
            "nodes": [
                {"node_id": "REQ-001", "requirement": "Build REST API", "assigned_agent_ids": ["agent-backend"]},
                {"node_id": "REQ-002", "requirement": "Build React UI", "assigned_agent_ids": ["agent-frontend"]},
            ],
            "node_dependencies": {
                "REQ-001": [],
                "REQ-002": ["REQ-001"],
            },
        }

        execution_order: list[str] = []
        original_execute = orchestrator._execute_single_node

        async def tracking_execute(node_id, agent_id, context):
            execution_order.append(node_id)
            return AgentOutput(
                node_id=node_id,
                agent_id=agent_id,
                role=orchestrator.agents.get(agent_id, backend).role,
                success=True,
                output_text=f"Completed {node_id}",
            )

        orchestrator._execute_single_node = tracking_execute

        outputs = await orchestrator.execute_task_graph(graph_data, "Build a web app")

        assert len(outputs) == 2
        assert all(o.success for o in outputs)
        # Backend must execute before frontend
        assert execution_order == ["REQ-001", "REQ-002"]
        # topology_init emitted once
        mock_sse.on_topology_init.assert_called_once()

    @pytest.mark.asyncio
    async def test_execute_task_graph_parallel_nodes(self, orchestrator, mock_sse):
        """Two independent nodes should be dispatched in the same level."""
        backend = _make_agent_instance("agent-backend", "backend", "http://10.0.1.5:8000")
        frontend = _make_agent_instance("agent-frontend", "frontend", "http://10.0.1.6:8000")
        orchestrator.agents = {
            "agent-backend": backend,
            "agent-frontend": frontend,
        }

        graph_data = {
            "nodes": [
                {"node_id": "REQ-001", "requirement": "Build API", "assigned_agent_ids": ["agent-backend"]},
                {"node_id": "REQ-002", "requirement": "Build UI", "assigned_agent_ids": ["agent-frontend"]},
            ],
            "node_dependencies": {
                "REQ-001": [],
                "REQ-002": [],
            },
        }

        timestamps: dict[str, float] = {}

        async def tracking_execute(node_id, agent_id, context):
            timestamps[node_id] = time.monotonic()
            await asyncio.sleep(0.05)
            return AgentOutput(
                node_id=node_id,
                agent_id=agent_id,
                role=orchestrator.agents.get(agent_id, backend).role,
                success=True,
            )

        orchestrator._execute_single_node = tracking_execute

        outputs = await orchestrator.execute_task_graph(graph_data, "Build app")

        assert len(outputs) == 2
        # Both started nearly simultaneously (within 20ms)
        assert abs(timestamps["REQ-001"] - timestamps["REQ-002"]) < 0.02

    @pytest.mark.asyncio
    async def test_deadlock_detection(self, orchestrator, mock_sse):
        """Circular dependency should produce error outputs, not hang."""
        orchestrator.agents = {
            "agent-a": _make_agent_instance("agent-a", "dev-a"),
            "agent-b": _make_agent_instance("agent-b", "dev-b"),
        }

        graph_data = {
            "nodes": [
                {"node_id": "REQ-001", "requirement": "Task A", "assigned_agent_ids": ["agent-a"]},
                {"node_id": "REQ-002", "requirement": "Task B", "assigned_agent_ids": ["agent-b"]},
            ],
            "node_dependencies": {
                "REQ-001": ["REQ-002"],
                "REQ-002": ["REQ-001"],
            },
        }

        execute_called = False

        async def should_not_run(node_id, agent_id, context):
            nonlocal execute_called
            execute_called = True
            return AgentOutput(node_id=node_id, agent_id=agent_id, role="x", success=True)

        orchestrator._execute_single_node = should_not_run

        outputs = await orchestrator.execute_task_graph(graph_data, "Deadlock test")

        assert len(outputs) == 2
        assert all(not o.success for o in outputs)
        assert all("Deadlock" in o.error for o in outputs)
        assert not execute_called

    @pytest.mark.asyncio
    async def test_agent_failure_does_not_block_independent(self, orchestrator, mock_sse):
        """One agent failure should not prevent independent nodes from completing."""
        orchestrator.agents = {
            "agent-a": _make_agent_instance("agent-a", "dev-a"),
            "agent-b": _make_agent_instance("agent-b", "dev-b"),
        }

        graph_data = {
            "nodes": [
                {"node_id": "REQ-001", "requirement": "Task A", "assigned_agent_ids": ["agent-a"]},
                {"node_id": "REQ-002", "requirement": "Task B", "assigned_agent_ids": ["agent-b"]},
            ],
            "node_dependencies": {"REQ-001": [], "REQ-002": []},
        }

        async def mixed_execute(node_id, agent_id, context):
            if node_id == "REQ-001":
                return AgentOutput(
                    node_id=node_id, agent_id=agent_id, role="dev-a",
                    success=False, error="Connection refused",
                )
            return AgentOutput(
                node_id=node_id, agent_id=agent_id, role="dev-b", success=True,
            )

        orchestrator._execute_single_node = mixed_execute

        outputs = await orchestrator.execute_task_graph(graph_data, "Mixed test")

        succeeded = [o for o in outputs if o.success]
        failed = [o for o in outputs if not o.success]
        assert len(succeeded) == 1
        assert len(failed) == 1
        assert failed[0].node_id == "REQ-001"

    # -- Context building --

    def test_build_task_context_with_previous_outputs(self, orchestrator):
        """_build_task_context should inject prior agent outputs."""
        node = {"node_id": "REQ-002", "requirement": "Build React UI"}
        intent = "Build a web application"
        previous = [
            AgentOutput(
                node_id="REQ-001",
                agent_id="agent-backend",
                role="backend",
                success=True,
                output_text="Created Django REST API with 5 endpoints",
                artifacts=[{
                    "data": {
                        "files": [
                            {"path": "api/views.py"},
                            {"path": "api/models.py"},
                        ],
                    },
                }],
            ),
        ]

        ctx = orchestrator._build_task_context(node, intent, previous)

        assert "## User Requirement" in ctx
        assert "Build a web application" in ctx
        assert "## Your Specific Task" in ctx
        assert "Build React UI" in ctx
        assert "## Previous Agent Outputs" in ctx
        assert "backend" in ctx
        assert "api/views.py" in ctx
        assert "Created Django REST API" in ctx

    def test_build_task_context_same_intent_no_duplicate(self, orchestrator):
        """When requirement == intent, should not show 'Your Specific Task'."""
        node = {"node_id": "REQ-001", "requirement": "Build a web app"}

        ctx = orchestrator._build_task_context(node, "Build a web app", [])

        assert "## User Requirement" in ctx
        assert "## Your Specific Task" not in ctx


# ---------------------------------------------------------------------------
# TestSSEBridge
# ---------------------------------------------------------------------------

class TestSSEBridge:
    """Test SSE event generation."""

    @pytest.fixture()
    def bridge(self):
        return SSEBridge(
            execution_round_id="exec-001",
            tenant_id="tenant-001",
            project_id="proj-001",
        )

    @patch("observability.pubsub.publish_event")
    def test_on_agent_status_working(self, mock_publish, bridge):
        """First 'working' emits agent_started + agent_thinking."""
        bridge.on_agent_status("REQ-001", "backend", "working", "Starting...")

        calls = mock_publish.call_args_list
        event_types = [c.kwargs.get("event_type", "") for c in calls]

        assert "agent_started" in event_types
        assert "agent_thinking" in event_types

    @patch("observability.pubsub.publish_event")
    def test_on_agent_status_second_working_no_started(self, mock_publish, bridge):
        """Second 'working' should not emit agent_started again."""
        bridge.on_agent_status("REQ-001", "backend", "working", "First")
        mock_publish.reset_mock()

        bridge.on_agent_status("REQ-001", "backend", "working", "Second thought")

        calls = mock_publish.call_args_list
        event_types = [c.kwargs.get("event_type", "") for c in calls]
        assert "agent_started" not in event_types
        assert "agent_thinking" in event_types

    @patch("observability.pubsub.publish_event")
    def test_on_agent_status_completed(self, mock_publish, bridge):
        bridge.on_agent_status("REQ-001", "backend", "completed", "Done")

        calls = mock_publish.call_args_list
        assert len(calls) == 1
        assert calls[0].kwargs["event_type"] == "agent_completed"
        assert calls[0].kwargs["data"]["agent_name"] == "backend"

    @patch("observability.pubsub.publish_event")
    def test_on_agent_status_failed(self, mock_publish, bridge):
        bridge.on_agent_status("REQ-001", "frontend", "failed", "Crash")

        calls = mock_publish.call_args_list
        assert len(calls) == 1
        assert calls[0].kwargs["event_type"] == "agent_error"
        assert "Crash" in calls[0].kwargs["data"]["error"]

    @patch("observability.pubsub.publish_event")
    def test_on_topology_init(self, mock_publish, bridge):
        """topology_init should emit correct pipeline structure."""
        graph_data = {
            "nodes": [
                {"node_id": "REQ-001", "requirement": "Build API", "assigned_agent_ids": ["agent-backend"]},
                {"node_id": "REQ-002", "requirement": "Build UI", "assigned_agent_ids": ["agent-frontend"]},
            ],
            "node_dependencies": {
                "REQ-001": [],
                "REQ-002": ["REQ-001"],
            },
        }
        agent_map = {"agent-backend": "backend", "agent-frontend": "frontend"}

        bridge.on_topology_init(graph_data, agent_map)

        calls = mock_publish.call_args_list
        assert len(calls) == 1
        assert calls[0].kwargs["event_type"] == "topology_init"

        data = calls[0].kwargs["data"]
        assert data["status"] == "running"
        pipeline = data["pipeline"]
        assert len(pipeline) == 1
        assert pipeline[0]["id"] == "exec"

        nodes = pipeline[0]["nodes"]
        assert len(nodes) == 2
        assert nodes[0]["id"] == "REQ-001"
        assert nodes[0]["agent_name"] == "backend"
        assert nodes[0]["status"] == "waiting"

        edges = data["edges"]
        assert {"from": "REQ-001", "to": "REQ-002"} in edges

        assert data["progress"]["completed_nodes"] == 0
        assert data["progress"]["total_nodes"] == 2

    @patch("observability.pubsub.publish_execution_progress")
    @patch("orchestration.sse_bridge.SSEBridge._query_usage_stats")
    def test_on_progress_includes_token_stats(
        self, mock_stats, mock_publish, bridge
    ):
        """on_progress should include token stats from UsageRecord."""
        mock_stats.return_value = (12345, 0.56, 8)

        bridge.on_progress(
            phase="executing",
            current_agent="backend",
            progress_percent=50,
            message="Working...",
        )

        mock_publish.assert_called_once()
        kwargs = mock_publish.call_args.kwargs
        assert kwargs["total_tokens"] == 12345
        assert kwargs["total_cost_usd"] == 0.56
        assert kwargs["total_llm_calls"] == 8
        assert kwargs["phase"] == "executing"

    @patch("observability.pubsub.publish_execution_progress")
    @patch("orchestration.sse_bridge.SSEBridge._query_usage_stats")
    def test_on_progress_failed_still_has_tokens(
        self, mock_stats, mock_publish, bridge
    ):
        """Even for failed phase, token stats should be included."""
        mock_stats.return_value = (500, 0.01, 2)

        bridge.on_progress(phase="failed", message="Execution failed: timeout")

        kwargs = mock_publish.call_args.kwargs
        assert kwargs["total_tokens"] == 500
        assert kwargs["phase"] == "failed"

    @patch("observability.pubsub.publish_execution_progress")
    def test_on_progress_no_project_id_returns_zero(self, mock_publish):
        """Without project_id, token stats default to 0."""
        bridge_no_proj = SSEBridge(
            execution_round_id="exec-002",
            tenant_id="tenant-001",
            project_id=None,
        )

        bridge_no_proj.on_progress(phase="planning", message="Planning...")

        kwargs = mock_publish.call_args.kwargs
        assert kwargs["total_tokens"] == 0
        assert kwargs["total_cost_usd"] == 0.0
        assert kwargs["total_llm_calls"] == 0

    @patch("observability.pubsub.publish_event")
    def test_on_topology_update(self, mock_publish, bridge):
        bridge.on_topology_update(
            "REQ-001", "completed",
            completed_at="2026-03-09T12:00:00Z",
            completed_nodes=1,
            total_nodes=2,
        )

        calls = mock_publish.call_args_list
        assert len(calls) == 1
        assert calls[0].kwargs["event_type"] == "topology_update"

        data = calls[0].kwargs["data"]
        assert data["updates"][0]["node_id"] == "REQ-001"
        assert data["updates"][0]["status"] == "completed"
        assert data["progress"]["percent"] == 50


# ---------------------------------------------------------------------------
# TestArtifactCollector
# ---------------------------------------------------------------------------

class TestArtifactCollector:
    """Test file merging logic (pure filesystem, no network)."""

    @pytest.fixture()
    def collector(self):
        return ArtifactCollector()

    def _create_file(self, base_dir: str, rel_path: str, content: str) -> None:
        full = os.path.join(base_dir, rel_path)
        os.makedirs(os.path.dirname(full), exist_ok=True)
        with open(full, "w") as f:
            f.write(content)

    def test_merge_no_conflict(self, collector, tmp_path):
        """Disjoint files from two agents merge cleanly."""
        backend_dir = str(tmp_path / "agents" / "agent-backend")
        frontend_dir = str(tmp_path / "agents" / "agent-frontend")
        merged_dir = str(tmp_path / "merged")
        os.makedirs(merged_dir)

        self._create_file(backend_dir, "api/views.py", "# backend views")
        self._create_file(backend_dir, "api/models.py", "# backend models")
        self._create_file(frontend_dir, "src/App.tsx", "// frontend app")
        self._create_file(frontend_dir, "src/index.tsx", "// frontend index")

        agent_dirs = {"agent-backend": backend_dir, "agent-frontend": frontend_dir}
        conflicts = collector._merge_dirs(agent_dirs, merged_dir, "last_wins")

        assert len(conflicts) == 0

        merged_files = set()
        for root, _, files in os.walk(merged_dir):
            for f in files:
                merged_files.add(os.path.relpath(os.path.join(root, f), merged_dir))

        assert merged_files == {"api/views.py", "api/models.py", "src/App.tsx", "src/index.tsx"}

        with open(os.path.join(merged_dir, "api/views.py")) as f:
            assert f.read() == "# backend views"

    def test_merge_last_wins(self, collector, tmp_path):
        """last_wins: later agent overwrites the same file."""
        backend_dir = str(tmp_path / "agents" / "agent-backend")
        frontend_dir = str(tmp_path / "agents" / "agent-frontend")
        merged_dir = str(tmp_path / "merged")
        os.makedirs(merged_dir)

        self._create_file(backend_dir, "shared/config.py", "# backend config")
        self._create_file(frontend_dir, "shared/config.py", "# frontend config")

        agent_dirs = {"agent-backend": backend_dir, "agent-frontend": frontend_dir}
        conflicts = collector._merge_dirs(agent_dirs, merged_dir, "last_wins")

        assert len(conflicts) == 1
        assert conflicts[0].path == "shared/config.py"
        assert "agent-backend" in conflicts[0].agents
        assert "agent-frontend" in conflicts[0].agents
        assert conflicts[0].resolution.startswith("last_wins:")

        # Last agent (frontend) wins
        with open(os.path.join(merged_dir, "shared/config.py")) as f:
            assert f.read() == "# frontend config"

    def test_merge_no_overlap_blocks(self, collector, tmp_path):
        """no_overlap: conflict file is skipped, first writer kept."""
        backend_dir = str(tmp_path / "agents" / "agent-backend")
        frontend_dir = str(tmp_path / "agents" / "agent-frontend")
        merged_dir = str(tmp_path / "merged")
        os.makedirs(merged_dir)

        self._create_file(backend_dir, "shared/config.py", "# backend config")
        self._create_file(frontend_dir, "shared/config.py", "# frontend config")

        agent_dirs = {"agent-backend": backend_dir, "agent-frontend": frontend_dir}
        conflicts = collector._merge_dirs(agent_dirs, merged_dir, "no_overlap")

        assert len(conflicts) >= 1
        conflict_paths = [c.path for c in conflicts]
        assert "shared/config.py" in conflict_paths

        # First writer (backend) is kept in no_overlap
        with open(os.path.join(merged_dir, "shared/config.py")) as f:
            assert f.read() == "# backend config"

    def test_merge_mixed_files(self, collector, tmp_path):
        """Some overlapping, some unique files."""
        a_dir = str(tmp_path / "agents" / "a")
        b_dir = str(tmp_path / "agents" / "b")
        merged_dir = str(tmp_path / "merged")
        os.makedirs(merged_dir)

        self._create_file(a_dir, "unique_a.py", "a")
        self._create_file(a_dir, "shared.py", "from a")
        self._create_file(b_dir, "unique_b.py", "b")
        self._create_file(b_dir, "shared.py", "from b")

        agent_dirs = {"a": a_dir, "b": b_dir}
        conflicts = collector._merge_dirs(agent_dirs, merged_dir, "last_wins")

        assert len(conflicts) == 1
        assert os.path.exists(os.path.join(merged_dir, "unique_a.py"))
        assert os.path.exists(os.path.join(merged_dir, "unique_b.py"))
        assert os.path.exists(os.path.join(merged_dir, "shared.py"))

    def test_cleanup(self, collector, tmp_path):
        """cleanup() removes the temp directory."""
        merged_dir = str(tmp_path / "a2a-merge-test" / "merged")
        os.makedirs(merged_dir)

        result = CollectionResult(success=True, merged_dir=merged_dir)
        collector.cleanup(result)

        assert not os.path.exists(str(tmp_path / "a2a-merge-test"))
