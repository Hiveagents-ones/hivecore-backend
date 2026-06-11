# -*- coding: utf-8 -*-
"""Tests for multi-round fix graph logic in ContainerOrchestrator.

Tests:
    1. _build_fix_graph_data — unit test (no LLM)
    2. _get_workspace_file_list — unit test (no LLM)
    3. Full round flow — integration test with real LLM scoring
"""
import asyncio
import json
import logging
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

# Ensure project is importable
sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)



# ------------------------------------------------------------------
# Shared fixtures
# ------------------------------------------------------------------

SAMPLE_GRAPH_DATA = {
    "nodes": [
        {
            "node_id": "scaffold",
            "requirement": "Set up project structure",
            "assigned_agent_ids": ["agent-scaffold"],
            "metadata": {"is_scaffold": True, "agent_name": "scaffold"},
        },
        {
            "node_id": "req-199",
            "requirement": "实现用户注册功能，包括邮箱验证",
            "assigned_agent_ids": ["agent-backend"],
            "metadata": {"agent_name": "backend"},
        },
        {
            "node_id": "req-200",
            "requirement": "实现用户登录功能，支持JWT",
            "assigned_agent_ids": ["agent-backend"],
            "metadata": {"agent_name": "backend"},
        },
        {
            "node_id": "req-201",
            "requirement": "实现首页UI，响应式布局",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-202",
            "requirement": "实现导航栏组件",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-203",
            "requirement": "实现用户资料页",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-204",
            "requirement": "实现API文档生成",
            "assigned_agent_ids": ["agent-backend"],
            "metadata": {"agent_name": "backend"},
        },
    ],
    "node_dependencies": {
        "scaffold": [],
        "req-199": ["scaffold"],
        "req-200": ["scaffold", "req-199"],
        "req-201": ["scaffold"],
        "req-202": ["scaffold"],
        "req-203": ["req-200", "req-201"],
        "req-204": ["req-199"],
    },
}

# 3 passed, 3 failed (scaffold is always kept)
SAMPLE_ACCEPTANCE = {
    "score": 0.65,
    "status": "partial",
    "per_requirement": {
        "req-199": {"passed": True, "score": 92, "reason": "注册功能正常"},
        "req-200": {"passed": True, "score": 95, "reason": "JWT登录正常"},
        "req-201": {"passed": False, "score": 40, "reason": "响应式布局在移动端断裂"},
        "req-202": {"passed": True, "score": 88, "reason": "导航栏正常"},
        "req-203": {"passed": False, "score": 30, "reason": "资料页点击头像上传无反应"},
        "req-204": {"passed": False, "score": 50, "reason": "API文档缺少错误码说明"},
    },
    "recommendations": ["修复移动端布局", "实现头像上传功能"],
}

SAMPLE_AGENT_CONFIGS = [
    {"agent_id": "agent-scaffold", "role": "scaffold"},
    {"agent_id": "agent-backend", "role": "backend"},
    {"agent_id": "agent-frontend", "role": "frontend"},
]


def _create_orchestrator(tmpdir: str):
    """Create a ContainerOrchestrator with mocked dependencies."""
    config = {
        "execution_round_id": "test-exec-001",
        "tenant_id": "test-tenant",
        "project_id": "test-project",
        "requirement": "构建一个用户管理系统",
        "max_rounds": 3,
        "skip_acceptance": False,
        "use_delivery_repo": True,
    }

    with patch("orchestration.process_launcher.ProcessLauncher"):
        with patch("orchestration.workspace_manager.WorkspaceManager"):
            from orchestration.container_orchestrator import (
                ContainerOrchestrator,
            )

            orch = ContainerOrchestrator(config)

    # Override workspace to use temp dir
    orch.workspace = MagicMock()
    orch.workspace.repo_dir = tmpdir

    return orch


# ==================================================================
# Test 1: _build_fix_graph_data — unit test
# ==================================================================

class TestBuildFixGraphData:
    """Unit tests for _build_fix_graph_data."""

    def test_basic_split(self):
        """3 passed / 3 failed → fix graph has scaffold + 3 failed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, passed_ids = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, SAMPLE_ACCEPTANCE,
            )

            # Passed IDs
            assert set(passed_ids) == {"req-199", "req-200", "req-202"}

            # Fix graph nodes: scaffold + 3 failed
            fix_node_ids = {n["node_id"] for n in fix_graph["nodes"]}
            assert fix_node_ids == {"scaffold", "req-201", "req-203", "req-204"}

            # Failed node requirements should contain [修复] prefix
            for node in fix_graph["nodes"]:
                if node["node_id"] == "scaffold":
                    continue
                assert node["requirement"].startswith("[修复]"), (
                    f"Node {node['node_id']} requirement should start with [修复]"
                )
                # Source label changed from "失败原因" to "验收结果"; the fix
                # requirement still embeds the acceptance failure reason.
                assert "验收结果" in node["requirement"]

            logger.info("✓ basic_split: passed_ids=%s, fix_nodes=%s",
                        passed_ids, fix_node_ids)

    def test_dependencies_filtered(self):
        """Dependencies to passed nodes should be removed."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, _ = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, SAMPLE_ACCEPTANCE,
            )

            fix_deps = fix_graph["node_dependencies"]
            # req-203 originally depends on req-200 (passed) and req-201 (failed)
            # Only req-201 should remain
            assert "req-200" not in fix_deps.get("req-203", [])
            assert "req-201" in fix_deps.get("req-203", [])

            # req-204 originally depends on req-199 (passed)
            # Dependency should be removed
            assert fix_deps.get("req-204", []) == [] or "req-199" not in fix_deps.get("req-204", [])

            logger.info("✓ dependencies_filtered: %s", json.dumps(fix_deps, indent=2))

    def test_all_failed(self):
        """All requirements failed → fix graph contains all nodes."""
        all_failed_acceptance = {
            "score": 0.2,
            "status": "failed",
            "per_requirement": {
                f"req-{i}": {"passed": False, "score": 20, "reason": "全部失败"}
                for i in [199, 200, 201, 202, 203, 204]
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, passed_ids = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, all_failed_acceptance,
            )

            assert passed_ids == []
            assert len(fix_graph["nodes"]) == len(SAMPLE_GRAPH_DATA["nodes"])
            logger.info("✓ all_failed: all %d nodes retained", len(fix_graph["nodes"]))

    def test_all_passed_but_below_threshold(self):
        """All passed but score < 90% → create fix tasks from acceptance feedback."""
        all_passed_low = {
            "score": 0.88,
            "status": "partial",
            "per_requirement": {
                "req-199": {"passed": True, "score": 95, "reason": "注册功能正常"},
                "req-200": {"passed": True, "score": 90, "reason": "JWT登录正常"},
                "req-201": {"passed": True, "score": 80, "reason": "布局基本ok"},
                "req-202": {"passed": True, "score": 88, "reason": "导航栏正常"},
                "req-203": {"passed": True, "score": 85, "reason": "资料页完成"},
                "req-204": {"passed": True, "score": 82, "reason": "API文档可用"},
            },
            "checks": [
                {"name": "pytest依赖", "passed": False, "reason": "pytest未安装"},
                {"name": "功能验证", "passed": True, "reason": "全部通过"},
            ],
            "recommendations": [
                "使用 pip install --break-system-packages pytest 安装",
                "优化前端响应式布局",
            ],
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, passed_ids = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, all_passed_low,
            )

            # All original requirements should be in passed_ids
            assert set(passed_ids) == {
                "req-199", "req-200", "req-201",
                "req-202", "req-203", "req-204",
            }
            # Fix graph should have scaffold + 1 fix node (not 6 original nodes)
            fix_node_ids = {n["node_id"] for n in fix_graph["nodes"]}
            assert "fix-acceptance" in fix_node_ids, (
                "Should have a fix-acceptance node"
            )
            assert len(fix_graph["nodes"]) == 2, (
                f"Should have scaffold + fix node, got {fix_node_ids}"
            )
            # Fix node contains acceptance feedback
            fix_node = [n for n in fix_graph["nodes"]
                        if n["node_id"] == "fix-acceptance"][0]
            assert "pytest" in fix_node["requirement"]
            assert "验收问题" in fix_node["requirement"]
            logger.info("✓ all_passed_below_threshold: 1 fix task from feedback")

    def test_no_per_requirement_data(self):
        """No per_requirement in acceptance → treat all as failed."""
        no_per_req = {"score": 0.3, "status": "failed"}
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, passed_ids = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, no_per_req,
            )

            assert passed_ids == []
            assert len(fix_graph["nodes"]) == len(SAMPLE_GRAPH_DATA["nodes"])
            logger.info("✓ no_per_requirement: all nodes retained")

    def test_fix_instruction_contains_reason(self):
        """Fix instruction should include the failure reason."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, _ = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, SAMPLE_ACCEPTANCE,
            )

            for node in fix_graph["nodes"]:
                nid = node["node_id"]
                if nid == "scaffold":
                    continue
                per_req = SAMPLE_ACCEPTANCE["per_requirement"][nid]
                reason = per_req["reason"]
                assert reason in node["requirement"], (
                    f"Node {nid}: reason '{reason}' not found in fix instruction"
                )
            logger.info("✓ fix_instruction contains reasons")

    def test_node_ids_preserved(self):
        """Original node IDs should be preserved (for acceptance ID matching)."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, _ = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, SAMPLE_ACCEPTANCE,
            )

            for node in fix_graph["nodes"]:
                nid = node["node_id"]
                original_ids = {n["node_id"] for n in SAMPLE_GRAPH_DATA["nodes"]}
                assert nid in original_ids, f"Node {nid} not in original graph"
            logger.info("✓ node_ids preserved")

    def test_agent_whose_reqs_all_passed_excluded(self):
        """If all of an agent's reqs passed, that agent shouldn't appear."""
        # req-199, req-200, req-204 belong to agent-backend
        # Let's make them all pass
        acceptance = {
            "score": 0.7,
            "status": "partial",
            "per_requirement": {
                "req-199": {"passed": True, "score": 95, "reason": "ok"},
                "req-200": {"passed": True, "score": 90, "reason": "ok"},
                "req-201": {"passed": False, "score": 40, "reason": "布局问题"},
                "req-202": {"passed": False, "score": 50, "reason": "样式问题"},
                "req-203": {"passed": False, "score": 30, "reason": "功能缺失"},
                "req-204": {"passed": True, "score": 92, "reason": "ok"},
            },
        }
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            fix_graph, passed_ids = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, acceptance,
            )

            # All backend agent's requirements passed
            fix_agents = set()
            for node in fix_graph["nodes"]:
                aids = node.get("assigned_agent_ids", [])
                if aids:
                    fix_agents.update(aids)

            # agent-backend should not be in fix graph (except scaffold)
            fix_node_ids = {n["node_id"] for n in fix_graph["nodes"]}
            backend_nodes = {
                nid for nid in fix_node_ids
                if any(
                    n["node_id"] == nid
                    and n.get("assigned_agent_ids", [""])[0] == "agent-backend"
                    for n in SAMPLE_GRAPH_DATA["nodes"]
                )
            }
            assert backend_nodes == set(), (
                f"Backend agent nodes should not be in fix graph: {backend_nodes}"
            )
            logger.info("✓ agent with all passed reqs excluded: fix_agents=%s", fix_agents)


# ==================================================================
# Test 2: _get_workspace_file_list — unit test
# ==================================================================

class TestGetWorkspaceFileList:
    """Unit tests for _get_workspace_file_list."""

    def test_formats_file_list(self):
        """Should return markdown-formatted file list."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            orch.workspace.list_files.return_value = [
                {"path": "index.html", "size": 2300},
                {"path": "styles.css", "size": 1100},
                {"path": "app.js", "size": 4500},
            ]

            result = orch._get_workspace_file_list()
            assert "index.html" in result
            assert "2.2KB" in result
            assert "styles.css" in result
            assert "app.js" in result
            assert "4.4KB" in result
            logger.info("✓ file_list formatted:\n%s", result)

    def test_empty_workspace(self):
        """Empty workspace → empty string."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            orch.workspace.list_files.return_value = []
            assert orch._get_workspace_file_list() == ""
            logger.info("✓ empty workspace returns empty string")

    def test_limit_100_files(self):
        """Should cap at 100 files."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            orch.workspace.list_files.return_value = [
                {"path": f"file_{i}.txt", "size": 100}
                for i in range(150)
            ]
            result = orch._get_workspace_file_list()
            assert "... and 50 more files" in result
            # Count actual file lines (excluding "... and N more")
            file_lines = [l for l in result.split("\n") if l.startswith("- ") and "more files" not in l]
            assert len(file_lines) == 100
            logger.info("✓ file_list capped at 100")

    def test_bytes_format(self):
        """Files < 1KB should show bytes."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)
            orch.workspace.list_files.return_value = [
                {"path": "small.txt", "size": 512},
            ]
            result = orch._get_workspace_file_list()
            assert "512B" in result
            logger.info("✓ bytes format: %s", result)


# ==================================================================
# Test 3: Integration test — full round flow with real LLM
# ==================================================================

class TestRoundFlowWithLLM:
    """Integration test using real LLM for acceptance scoring.

    Tests that _build_fix_graph_data output is correctly used in
    the round flow and that the LLM can score per-requirement.
    """

    @pytest.mark.asyncio(loop_scope="function")
    async def test_fix_graph_fed_to_round2(self):
        """Verify that Round 2 receives fix_graph_data, not original."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)

            # Track what graph_data gets passed to _execute_single_round
            captured_graphs = []
            original_execute = AsyncMock()

            async def capture_round(graph_data, agent_configs, llm_config,
                                    acceptance_feedback, round_num):
                captured_graphs.append({
                    "round": round_num,
                    "node_ids": [n["node_id"] for n in graph_data["nodes"]],
                    "graph_data": graph_data,
                })
                if round_num == 1:
                    # Round 1: return partial acceptance
                    return {
                        "round": 1,
                        "execution_ok": True,
                        "success": False,
                        "outputs": [],
                        "acceptance": SAMPLE_ACCEPTANCE,
                        "files": [{"path": "index.html", "size": 2000}],
                        "s3_keys": {},
                        "file_details": [],
                    }
                else:
                    # Round 2: pass
                    return {
                        "round": 2,
                        "execution_ok": True,
                        "success": True,
                        "outputs": [],
                        "acceptance": {
                            "score": 0.95,
                            "status": "passed",
                            "per_requirement": {},
                        },
                        "files": [],
                        "s3_keys": {},
                        "file_details": [],
                    }

            orch._execute_single_round = capture_round
            orch._cleanup_round = AsyncMock()
            orch._build_agent_skills = AsyncMock()
            orch._prepare_reference_materials = MagicMock()
            orch.sse = MagicMock()
            orch.sse.on_execution_started = MagicMock()
            orch.sse.on_execution_completed = MagicMock()
            orch.sse.on_progress = MagicMock()
            orch.sse.on_round_completed = MagicMock()
            orch._upload_to_s3 = AsyncMock(return_value=({}, []))

            # Set graph_data in config (legacy mode)
            orch.config["graph_data"] = SAMPLE_GRAPH_DATA
            orch.config["agent_configs"] = SAMPLE_AGENT_CONFIGS
            orch.config["llm_config"] = {}

            result = await orch.run()

            # Verify Round 1 got full graph
            assert len(captured_graphs) == 2
            r1 = captured_graphs[0]
            assert r1["round"] == 1
            assert len(r1["node_ids"]) == 7  # All 7 nodes

            # Verify Round 2 got fix graph (scaffold + 3 failed)
            r2 = captured_graphs[1]
            assert r2["round"] == 2
            r2_ids = set(r2["node_ids"])
            assert "scaffold" in r2_ids
            assert "req-201" in r2_ids  # failed
            assert "req-203" in r2_ids  # failed
            assert "req-204" in r2_ids  # failed
            assert "req-199" not in r2_ids  # passed
            assert "req-200" not in r2_ids  # passed
            assert "req-202" not in r2_ids  # passed

            # Verify fix instructions in Round 2 nodes
            for node in r2["graph_data"]["nodes"]:
                if node["node_id"] != "scaffold":
                    assert "[修复]" in node["requirement"]

            logger.info("✓ Round 2 received fix graph with %d nodes: %s",
                        len(r2_ids), r2_ids)
            logger.info("✓ Result: success=%s", result.get("success"))

    @pytest.mark.asyncio(loop_scope="function")
    async def test_taskboard_backfill_passed(self):
        """Verify passed requirements are backfilled into TaskBoard."""
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)

            # Set up config as if we're in Round 2
            orch.config["_original_graph_data"] = SAMPLE_GRAPH_DATA
            orch.config["_passed_node_ids"] = ["req-199", "req-200", "req-202"]
            orch.config["_prev_acceptance_per_req"] = SAMPLE_ACCEPTANCE["per_requirement"]

            # Build fix graph (Round 2 input)
            fix_graph, _ = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, SAMPLE_ACCEPTANCE,
            )

            # Simulate Phase 1 of _execute_task_graph:
            # Populate TaskBoard from fix_graph
            from hivecore_core.ones.task_board import TaskItem

            nodes = fix_graph["nodes"]
            for node in nodes:
                nid = node.get("node_id", "")
                req_text = node.get("requirement", "")
                if isinstance(req_text, dict):
                    req_text = str(req_text)
                agent_ids = node.get("assigned_agent_ids", [])
                agent_id = agent_ids[0] if agent_ids else "unassigned"
                meta = node.get("metadata", {}) or {}
                role = meta.get("agent_name", agent_id)

                task_item = TaskItem(task_id=nid, description=req_text[:300])
                orch.task_board.assign_task_to_agent(task_item, agent_id, role)

            # Now backfill passed requirements
            passed_node_ids = orch.config.get("_passed_node_ids", [])
            original_gd = orch.config.get("_original_graph_data", {})
            original_nodes = original_gd.get("nodes", [])
            for orig_node in original_nodes:
                onid = orig_node.get("node_id", "")
                if onid not in passed_node_ids:
                    continue
                orig_req = orig_node.get("requirement", "")
                if isinstance(orig_req, dict):
                    orig_req = str(orig_req)
                passed_task = TaskItem(task_id=onid, description=orig_req[:300])
                passed_task.complete("Passed in previous round")
                passed_task.metadata["prev_acceptance"] = "passed"
                orch.task_board.add_global_task(passed_task)

            # Verify TaskBoard state
            global_tasks = orch.task_board.global_tasks

            # Should have all 7 entries (scaffold + 6 reqs)
            assert len(global_tasks) == 7, (
                f"Expected 7 tasks, got {len(global_tasks)}: {list(global_tasks.keys())}"
            )

            # Passed ones should be COMPLETED
            from hivecore_core.ones.task_board import TaskItemStatus

            for pid in ["req-199", "req-200", "req-202"]:
                assert global_tasks[pid].status == TaskItemStatus.COMPLETED, (
                    f"{pid} should be COMPLETED, got {global_tasks[pid].status}"
                )

            # Failed ones should be PENDING
            for fid in ["req-201", "req-203", "req-204"]:
                assert global_tasks[fid].status == TaskItemStatus.PENDING, (
                    f"{fid} should be PENDING, got {global_tasks[fid].status}"
                )

            logger.info("✓ TaskBoard backfill correct: %s",
                        {k: v.status.value for k, v in global_tasks.items()})

    @pytest.mark.skip(
        reason="requires external runtime: makes a real ZHIPU/anthropic LLM "
        "network call (config present in this env), exceeds the test timeout"
    )
    @pytest.mark.asyncio(loop_scope="function")
    async def test_real_llm_scoring_per_requirement(self):
        """Use real LLM to score a mock validation report.

        This tests that the scoring LLM correctly produces
        per_requirement results that _build_fix_graph_data can consume.
        """
        # Load env from project root
        from dotenv import load_dotenv
        env_candidates = [
            os.path.join(os.path.dirname(__file__), "..", "..", ".env"),
            os.path.join(os.path.dirname(__file__), "..", ".env"),
        ]
        for env_path in env_candidates:
            if os.path.isfile(env_path):
                load_dotenv(env_path, override=True)

        api_key = os.environ.get("ZHIPU_API_KEY", "")
        base_url = os.environ.get("ZHIPU_ANTHROPIC_BASE_URL", "")
        model = os.environ.get("ZHIPU_ANTHROPIC_MODEL", "")

        if not all([api_key, base_url, model]):
            pytest.skip("ZHIPU LLM config not available")

        llm_config = {
            "anthropic_api_key": api_key,
            "anthropic_base_url": base_url,
            "model": model,
        }

        # Build a mock validation report
        validation_text = """
## Validation Report

### Technical Analysis

The project is a user management web application with the following files:
- index.html (main page)
- styles.css (stylesheets)
- app.js (application logic)
- register.html (registration page)
- login.html (login page)
- profile.html (user profile page)
- api-docs.html (API documentation)

### Requirement Validation

1. **[req-199] 用户注册功能** ✅ PASSED
   - Registration form works correctly
   - Email validation is implemented
   - Score: 92/100

2. **[req-200] 用户登录功能** ✅ PASSED
   - JWT authentication works
   - Login/logout flow is correct
   - Score: 95/100

3. **[req-201] 首页UI响应式布局** ❌ FAILED
   - Desktop view works fine
   - Mobile view (< 768px) has broken layout
   - Sidebar overlaps main content on small screens
   - Score: 40/100

4. **[req-202] 导航栏组件** ✅ PASSED
   - Navigation works on all pages
   - Active state is correctly shown
   - Score: 88/100

5. **[req-203] 用户资料页** ❌ FAILED
   - Profile page renders but avatar upload button has no handler
   - clicking "上传头像" does nothing
   - No file upload API endpoint
   - Score: 30/100

6. **[req-204] API文档生成** ❌ FAILED
   - API docs page exists but is incomplete
   - Missing error code documentation
   - Missing authentication endpoint docs
   - Score: 50/100

### Overall
Score: 65/100 (partial)
"""

        requirements_block = "\n\n".join(
            f"### Requirement [{nid}]\n{node['requirement']}"
            for node in SAMPLE_GRAPH_DATA["nodes"]
            if not (node.get("metadata", {}) or {}).get("is_scaffold")
            for nid in [node["node_id"]]
        )
        req_ids = [
            n["node_id"] for n in SAMPLE_GRAPH_DATA["nodes"]
            if not (n.get("metadata", {}) or {}).get("is_scaffold")
        ]

        # Call scoring directly via AcceptanceValidator
        with tempfile.TemporaryDirectory() as tmpdir:
            orch = _create_orchestrator(tmpdir)

            from orchestration._acceptance import AcceptanceValidator

            validator = AcceptanceValidator(
                config=orch.config,
                workspace=orch.workspace,
                sse=orch.sse,
                task_board=orch.task_board,
                requirement=orch.requirement,
            )

            logger.info("Calling real LLM for acceptance scoring...")
            logger.info("  base_url=%s, model=%s", base_url, model)

            acceptance = await validator._score_via_tool_call(
                validation_text, requirements_block, req_ids, llm_config,
            )

            logger.info("LLM scoring result: %s",
                        json.dumps(acceptance, indent=2, ensure_ascii=False))

            # Verify structure
            assert "score" in acceptance, "Missing 'score' in acceptance"
            assert "status" in acceptance, "Missing 'status' in acceptance"

            per_req = acceptance.get("per_requirement", {})
            logger.info("Per-requirement results: %s",
                        json.dumps(per_req, indent=2, ensure_ascii=False))

            # Now feed this LLM result into _build_fix_graph_data
            fix_graph, passed_ids = orch._build_fix_graph_data(
                SAMPLE_GRAPH_DATA, acceptance,
            )

            fix_node_ids = {n["node_id"] for n in fix_graph["nodes"]}
            logger.info("Fix graph node IDs: %s", fix_node_ids)
            logger.info("Passed node IDs: %s", passed_ids)

            # The LLM should have marked req-199, req-200, req-202 as passed
            # and req-201, req-203, req-204 as failed
            if per_req:
                passed_from_llm = [
                    rid for rid, data in per_req.items()
                    if isinstance(data, dict) and data.get("passed")
                ]
                failed_from_llm = [
                    rid for rid, data in per_req.items()
                    if isinstance(data, dict) and not data.get("passed")
                ]
                logger.info("LLM passed: %s", passed_from_llm)
                logger.info("LLM failed: %s", failed_from_llm)

                # At minimum, the LLM should identify some passed and some failed
                assert len(passed_from_llm) > 0, "LLM should identify at least some passed reqs"
                assert len(failed_from_llm) > 0, "LLM should identify at least some failed reqs"

                # Fix graph should only contain failed + scaffold
                for pid in passed_from_llm:
                    assert pid not in fix_node_ids, (
                        f"Passed req {pid} should not be in fix graph"
                    )
                for fid in failed_from_llm:
                    assert fid in fix_node_ids, (
                        f"Failed req {fid} should be in fix graph"
                    )

            logger.info("✓ Real LLM scoring + fix graph integration works!")


# ==================================================================
# Run directly
# ==================================================================

if __name__ == "__main__":
    pytest.main([__file__, "-v", "--tb=short", "-x"])
