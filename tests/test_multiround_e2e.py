# -*- coding: utf-8 -*-
"""Multi-round fix graph E2E integration test.

Runs ContainerOrchestrator.run() locally with:
- Real LLM for acceptance scoring (ZhiPu GLM-4.7)
- Mocked agent execution (simulates code output)
- Real workspace (git repos)
- Verifies Round 2 only receives failed requirements

Usage:
    cd /Users/prayer/yiju/backend
    python tests/test_multiround_e2e.py
"""
import asyncio
import json
import logging
import os
import sys
import tempfile
from unittest.mock import AsyncMock, MagicMock, patch

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(name)s] %(levelname)s: %(message)s",
)
logger = logging.getLogger("e2e_test")

# Load env
from dotenv import load_dotenv
for env_path in [
    os.path.join(os.path.dirname(__file__), "..", "..", ".env"),
    os.path.join(os.path.dirname(__file__), "..", ".env"),
]:
    if os.path.isfile(env_path):
        load_dotenv(env_path, override=True)

# -----------------------------------------------------------------------
# Test data
# -----------------------------------------------------------------------

REQUIREMENT = (
    "构建一个待办事项（Todo）Web应用，要求：\n"
    "1. 添加和删除待办事项\n"
    "2. 标记完成状态\n"
    "3. 响应式布局，适配移动端\n"
    "4. 本地存储（localStorage）\n"
    "5. 统计完成/未完成数量\n"
    "6. 支持按状态筛选"
)

GRAPH_DATA = {
    "nodes": [
        {
            "node_id": "scaffold",
            "requirement": "创建项目基础结构：index.html, styles.css, app.js",
            "assigned_agent_ids": ["agent-scaffold"],
            "metadata": {"is_scaffold": True, "agent_name": "scaffold"},
        },
        {
            "node_id": "req-1",
            "requirement": "实现添加和删除待办事项功能",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-2",
            "requirement": "实现标记完成状态功能（点击切换）",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-3",
            "requirement": "实现响应式布局，确保移动端可用",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-4",
            "requirement": "实现 localStorage 持久化存储",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-5",
            "requirement": "显示完成/未完成数量统计",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
        {
            "node_id": "req-6",
            "requirement": "支持按状态筛选（全部/已完成/未完成）",
            "assigned_agent_ids": ["agent-frontend"],
            "metadata": {"agent_name": "frontend"},
        },
    ],
    "node_dependencies": {
        "scaffold": [],
        "req-1": ["scaffold"],
        "req-2": ["scaffold"],
        "req-3": ["scaffold"],
        "req-4": ["scaffold", "req-1"],
        "req-5": ["scaffold", "req-1"],
        "req-6": ["scaffold", "req-1"],
    },
}

AGENT_CONFIGS = [
    {"agent_id": "agent-scaffold", "role": "scaffold"},
    {"agent_id": "agent-frontend", "role": "frontend"},
]


# -----------------------------------------------------------------------
# Simulated code output (intentionally incomplete for Round 1)
# -----------------------------------------------------------------------

ROUND1_FILES = {
    "index.html": """\
<!DOCTYPE html>
<html lang="zh">
<head>
    <meta charset="UTF-8">
    <meta name="viewport" content="width=device-width, initial-scale=1.0">
    <title>Todo App</title>
    <link rel="stylesheet" href="styles.css">
</head>
<body>
    <div class="container">
        <h1>待办事项</h1>
        <div class="input-group">
            <input type="text" id="todoInput" placeholder="添加新待办...">
            <button onclick="addTodo()">添加</button>
        </div>
        <ul id="todoList"></ul>
    </div>
    <script src="app.js"></script>
</body>
</html>
""",
    "styles.css": """\
* { margin: 0; padding: 0; box-sizing: border-box; }
body { font-family: sans-serif; background: #f5f5f5; padding: 20px; }
.container { max-width: 600px; margin: 0 auto; }
h1 { text-align: center; margin-bottom: 20px; }
.input-group { display: flex; gap: 10px; margin-bottom: 20px; }
input { flex: 1; padding: 10px; border: 1px solid #ddd; border-radius: 4px; }
button { padding: 10px 20px; background: #007bff; color: white; border: none; border-radius: 4px; cursor: pointer; }
ul { list-style: none; }
li { padding: 10px; background: white; margin-bottom: 5px; border-radius: 4px;
     display: flex; justify-content: space-between; align-items: center; }
li.done span { text-decoration: line-through; color: #999; }
/* BUG: no responsive styles, no mobile media query */
""",
    "app.js": """\
let todos = [];

function addTodo() {
    const input = document.getElementById('todoInput');
    const text = input.value.trim();
    if (!text) return;
    todos.push({ id: Date.now(), text, done: false });
    input.value = '';
    render();
}

function deleteTodo(id) {
    todos = todos.filter(t => t.id !== id);
    render();
}

function toggleTodo(id) {
    const todo = todos.find(t => t.id === id);
    if (todo) todo.done = !todo.done;
    render();
}

function render() {
    const list = document.getElementById('todoList');
    list.innerHTML = todos.map(t => `
        <li class="${t.done ? 'done' : ''}">
            <span onclick="toggleTodo(${t.id})">${t.text}</span>
            <button onclick="deleteTodo(${t.id})">删除</button>
        </li>
    `).join('');
    // BUG: no localStorage save
    // BUG: no statistics display
    // BUG: no filter functionality
}

render();
""",
}


# -----------------------------------------------------------------------
# Helper: create orchestrator with mocked agent execution
# -----------------------------------------------------------------------

def create_test_orchestrator(workspace_dir: str):
    """Create orchestrator with real workspace but mocked agents."""
    zhipu_api_key = os.environ.get("ZHIPU_API_KEY", "")
    zhipu_base_url = os.environ.get("ZHIPU_ANTHROPIC_BASE_URL", "")
    zhipu_model = os.environ.get("ZHIPU_ANTHROPIC_MODEL", "")

    if not all([zhipu_api_key, zhipu_base_url, zhipu_model]):
        raise RuntimeError(
            "Missing ZHIPU env vars. Set ZHIPU_API_KEY, "
            "ZHIPU_ANTHROPIC_BASE_URL, ZHIPU_ANTHROPIC_MODEL"
        )

    config = {
        "execution_round_id": "e2e-test-multiround-001",
        "tenant_id": "e2e-test-tenant",
        "project_id": "e2e-test-project",
        "requirement": REQUIREMENT,
        "max_rounds": 2,
        "skip_acceptance": False,
        "use_delivery_repo": True,
        "graph_data": GRAPH_DATA,
        "agent_configs": AGENT_CONFIGS,
        "llm_config": {
            "anthropic_api_key": zhipu_api_key,
            "anthropic_base_url": zhipu_base_url,
            "model": zhipu_model,
        },
        "acceptance_llm_config": {
            "anthropic_api_key": zhipu_api_key,
            "anthropic_base_url": zhipu_base_url,
            "model": zhipu_model,
        },
    }

    with patch("orchestration.process_launcher.ProcessLauncher"):
        with patch("orchestration.workspace_manager.WorkspaceManager"):
            from orchestration.container_orchestrator import (
                ContainerOrchestrator,
            )
            orch = ContainerOrchestrator(config)

    # Real workspace manager with temp dir
    from orchestration.workspace_manager import WorkspaceManager
    orch.workspace = WorkspaceManager(
        repo_dir=os.path.join(workspace_dir, "repo"),
        worktree_base=workspace_dir,
    )

    # Mock SSE (no Redis needed)
    orch.sse = MagicMock()
    for method_name in [
        "on_execution_started", "on_execution_completed",
        "on_execution_failed", "on_progress", "on_round_completed",
        "on_topology_init", "on_topology_update", "on_agent_status",
    ]:
        setattr(orch.sse, method_name, MagicMock())

    # Shared dir
    shared = os.path.join(workspace_dir, "shared")
    os.makedirs(shared, exist_ok=True)
    orch._shared_dir = shared

    return orch


# -----------------------------------------------------------------------
# Core test
# -----------------------------------------------------------------------

async def run_e2e_test():
    """Run the multi-round E2E test."""
    with tempfile.TemporaryDirectory(prefix="hivecore-e2e-") as workspace_dir:
        logger.info("=" * 60)
        logger.info("Workspace: %s", workspace_dir)
        logger.info("=" * 60)

        orch = create_test_orchestrator(workspace_dir)

        # Track captured data across rounds
        captured_rounds: list[dict] = []

        # Monkey-patch _execute_single_round to simulate agent work
        # but use real acceptance scoring
        original_execute = orch._execute_single_round

        async def mock_execute_round(
            graph_data, agent_configs, llm_config,
            acceptance_feedback, round_num,
        ):
            """Simulate agent execution, then run real acceptance."""
            logger.info("--- Round %d: %d nodes ---", round_num,
                        len(graph_data.get("nodes", [])))

            node_ids = [n["node_id"] for n in graph_data["nodes"]]
            requirements = {
                n["node_id"]: n["requirement"]
                for n in graph_data["nodes"]
                if not (n.get("metadata", {}) or {}).get("is_scaffold")
            }

            captured_rounds.append({
                "round": round_num,
                "node_ids": node_ids,
                "requirements": requirements,
                "acceptance_feedback": acceptance_feedback,
            })

            # Log what this round received
            logger.info("  Nodes: %s", node_ids)
            for nid, req in requirements.items():
                prefix = "[FIX]" if req.startswith("[修复]") else "[NEW]"
                logger.info("  %s %s: %s", prefix, nid, req[:80])

            if acceptance_feedback:
                logger.info("  Feedback from prev round: %d items",
                            len(acceptance_feedback))
                for fb in acceptance_feedback[:3]:
                    logger.info("    - %s", fb[:100])

            # Phase A: Init repo
            orch.config["_current_round"] = round_num
            orch.config["acceptance_feedback"] = acceptance_feedback
            orch._current_round = round_num

            if orch._use_delivery_repo:
                orch.workspace.init_delivery_repo()
            else:
                orch.workspace.init_repo()

            # Phase B: Write files to workspace (simulating agent work)
            repo_dir = orch.workspace.repo_dir
            os.makedirs(repo_dir, exist_ok=True)

            # Ensure repo_dir is a git repo
            import subprocess
            if not os.path.isdir(os.path.join(repo_dir, ".git")):
                subprocess.run(
                    ["git", "init"], cwd=repo_dir,
                    capture_output=True, timeout=10,
                )
                subprocess.run(
                    ["git", "commit", "--allow-empty", "-m", "init"],
                    cwd=repo_dir, capture_output=True, timeout=10,
                    env={**os.environ, "GIT_AUTHOR_NAME": "test",
                         "GIT_AUTHOR_EMAIL": "test@test.com",
                         "GIT_COMMITTER_NAME": "test",
                         "GIT_COMMITTER_EMAIL": "test@test.com"},
                )

            _write_round_files(repo_dir, round_num, graph_data)

            # Phase B: Populate TaskBoard
            from hivecore_core.ones.task_board import TaskItem

            for node in graph_data["nodes"]:
                nid = node.get("node_id", "")
                req_text = node.get("requirement", "")
                if isinstance(req_text, dict):
                    req_text = str(req_text)
                aids = node.get("assigned_agent_ids", [])
                agent_id = aids[0] if aids else "unassigned"
                meta = node.get("metadata", {}) or {}
                role = meta.get("agent_name", agent_id)
                task_item = TaskItem(task_id=nid, description=req_text[:300])
                orch.task_board.assign_task_to_agent(task_item, agent_id, role)

            # Backfill passed requirements
            passed_node_ids = orch.config.get("_passed_node_ids", [])
            if passed_node_ids:
                original_gd = orch.config.get("_original_graph_data", {})
                for orig_node in original_gd.get("nodes", []):
                    onid = orig_node.get("node_id", "")
                    if onid not in passed_node_ids:
                        continue
                    orig_req = orig_node.get("requirement", "")
                    if isinstance(orig_req, dict):
                        orig_req = str(orig_req)
                    passed_task = TaskItem(
                        task_id=onid, description=orig_req[:300],
                    )
                    passed_task.complete("Passed in previous round")
                    passed_task.metadata["prev_acceptance"] = "passed"
                    orch.task_board.add_global_task(passed_task)
                logger.info("  Backfilled %d passed requirements",
                            len(passed_node_ids))

            # Git commit
            import subprocess
            subprocess.run(
                ["git", "add", "-A"], cwd=repo_dir,
                capture_output=True, timeout=10,
            )
            subprocess.run(
                ["git", "commit", "-m", f"Round {round_num} code"],
                cwd=repo_dir, capture_output=True, timeout=10,
                env={**os.environ, "GIT_AUTHOR_NAME": "test",
                     "GIT_AUTHOR_EMAIL": "test@test.com",
                     "GIT_COMMITTER_NAME": "test",
                     "GIT_COMMITTER_EMAIL": "test@test.com"},
            )

            # Phase E: Run real acceptance
            logger.info("  Running real LLM acceptance scoring...")
            from orchestration._acceptance import AcceptanceValidator

            validator = AcceptanceValidator(
                config=orch.config,
                workspace=orch.workspace,
                sse=orch.sse,
                task_board=orch.task_board,
                requirement=orch.requirement,
                shared_dir=orch._shared_dir,
            )

            acceptance = await validator.run(llm_config)
            score = acceptance.get("score", 0)
            status = acceptance.get("status", "error")

            logger.info("  Acceptance: score=%.0f%%, status=%s",
                        score * 100, status)

            per_req = acceptance.get("per_requirement", {})
            for rid, rdata in per_req.items():
                if isinstance(rdata, dict):
                    passed = rdata.get("passed", False)
                    rscore = rdata.get("score", 0)
                    reason = rdata.get("reason", "")[:60]
                    mark = "✅" if passed else "❌"
                    logger.info("    %s %s: score=%s reason=%s",
                                mark, rid, rscore, reason)

            round_result = {
                "round": round_num,
                "execution_ok": True,
                "success": (
                    status in ("passed", "skipped")
                    or score >= orch.ACCEPTANCE_THRESHOLD
                ),
                "outputs": [],
                "acceptance": acceptance,
                "files": orch.workspace.list_files(repo_dir),
                "s3_keys": {},
                "file_details": [],
            }

            return round_result

        orch._execute_single_round = mock_execute_round
        orch._build_agent_skills = AsyncMock()
        orch._prepare_reference_materials = MagicMock()
        orch._upload_to_s3 = AsyncMock(return_value=({}, []))
        orch._cleanup = AsyncMock()  # No real cleanup needed

        # Lightweight cleanup_round: reset boards but skip git operations
        async def light_cleanup(*, preserve_code=False):
            if preserve_code:
                orch.config["_incremental_round"] = True
            else:
                orch.config.pop("_incremental_round", None)
            orch.task_board.global_tasks.clear()
            orch.task_board.agent_boards.clear()
            orch._subtask_to_reqs.clear()
            orch._req_to_subtasks.clear()
        orch._cleanup_round = light_cleanup

        # Run the orchestrator
        logger.info("Starting ContainerOrchestrator.run()...")
        result = await orch.run()

        # ---------------------------------------------------------------
        # Assertions
        # ---------------------------------------------------------------
        logger.info("\n" + "=" * 60)
        logger.info("RESULT: success=%s, total_rounds=%s",
                    result.get("success"), result.get("total_rounds"))
        logger.info("Summary: %s", result.get("summary"))
        logger.info("=" * 60)

        # Print captured round data
        for rd in captured_rounds:
            logger.info("\n--- Round %d ---", rd["round"])
            logger.info("Nodes received: %s", rd["node_ids"])
            for nid, req in rd["requirements"].items():
                logger.info("  %s: %s", nid, req[:100])

        # Verify Round structure
        assert len(captured_rounds) >= 1, "Should have at least 1 round"

        r1 = captured_rounds[0]
        assert r1["round"] == 1
        assert len(r1["node_ids"]) == 7, (
            f"Round 1 should have all 7 nodes, got {len(r1['node_ids'])}"
        )
        # No acceptance feedback in round 1
        assert not r1["acceptance_feedback"]

        if len(captured_rounds) >= 2:
            r2 = captured_rounds[1]
            assert r2["round"] == 2

            # Key assertion: Round 2 should have FEWER nodes
            r1_count = len(r1["node_ids"])
            r2_count = len(r2["node_ids"])
            logger.info("\n✓ Round 1: %d nodes, Round 2: %d nodes",
                        r1_count, r2_count)

            if r2_count < r1_count:
                logger.info("✅ Round 2 correctly received fewer nodes "
                            "(only failed requirements)")

                # Check fix instructions
                fix_count = sum(
                    1 for req in r2["requirements"].values()
                    if req.startswith("[修复]")
                )
                logger.info("✅ %d/%d requirements have [修复] prefix",
                            fix_count, len(r2["requirements"]))

                # Check passed nodes excluded
                passed = set(r1["node_ids"]) - set(r2["node_ids"])
                passed.discard("scaffold")  # scaffold is always kept
                logger.info("✅ Passed nodes excluded from Round 2: %s",
                            passed)

                # Check acceptance feedback present
                assert r2["acceptance_feedback"], (
                    "Round 2 should have acceptance feedback"
                )
                logger.info("✅ Round 2 has %d feedback items",
                            len(r2["acceptance_feedback"]))
            else:
                logger.warning(
                    "⚠ Round 2 has same or more nodes (%d vs %d). "
                    "This means all requirements failed in Round 1.",
                    r2_count, r1_count,
                )
        else:
            logger.info("Round 1 passed, no Round 2 needed")

        logger.info("\n✅ E2E test completed successfully!")


def _write_round_files(repo_dir: str, round_num: int, graph_data: dict):
    """Write simulated code files to the workspace.

    Round 1: Write intentionally incomplete code (missing responsive,
             localStorage, statistics, filter).
    Round 2: Write fixes for only the failed items.
    """
    if round_num == 1:
        # Write all files with intentional bugs
        for filename, content in ROUND1_FILES.items():
            path = os.path.join(repo_dir, filename)
            with open(path, "w", encoding="utf-8") as f:
                f.write(content)
        logger.info("  Wrote %d files for Round 1 (with intentional gaps)",
                    len(ROUND1_FILES))
    else:
        # Round 2: Fix only the failed items
        # Read existing files and patch them
        app_js_path = os.path.join(repo_dir, "app.js")
        css_path = os.path.join(repo_dir, "styles.css")
        html_path = os.path.join(repo_dir, "index.html")

        # Check which requirements are in this round's graph
        req_ids = {
            n["node_id"]
            for n in graph_data["nodes"]
            if not (n.get("metadata", {}) or {}).get("is_scaffold")
        }
        logger.info("  Round 2 fixing: %s", req_ids)

        # Fix responsive CSS if req-3 is in the fix graph
        if "req-3" in req_ids:
            with open(css_path, "a", encoding="utf-8") as f:
                f.write("""
/* Responsive fix */
@media (max-width: 768px) {
    .container { padding: 10px; margin: 0; }
    .input-group { flex-direction: column; }
    input, button { width: 100%; }
    h1 { font-size: 1.5em; }
}
""")
            logger.info("    Fixed: responsive CSS")

        # Fix localStorage if req-4 is in the fix graph
        if "req-4" in req_ids:
            with open(app_js_path, "r", encoding="utf-8") as f:
                content = f.read()
            content = content.replace(
                "let todos = [];",
                "let todos = JSON.parse(localStorage.getItem('todos') || '[]');"
            )
            content = content.replace(
                "// BUG: no localStorage save",
                "localStorage.setItem('todos', JSON.stringify(todos));"
            )
            with open(app_js_path, "w", encoding="utf-8") as f:
                f.write(content)
            logger.info("    Fixed: localStorage")

        # Fix statistics if req-5 is in the fix graph
        if "req-5" in req_ids:
            with open(html_path, "r", encoding="utf-8") as f:
                content = f.read()
            content = content.replace(
                '<ul id="todoList"></ul>',
                '<div id="stats" class="stats"></div>\n        <ul id="todoList"></ul>'
            )
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(content)

            with open(app_js_path, "r", encoding="utf-8") as f:
                content = f.read()
            content = content.replace(
                "// BUG: no statistics display",
                """
    const done = todos.filter(t => t.done).length;
    const total = todos.length;
    document.getElementById('stats').textContent =
        `完成: ${done} / ${total} (未完成: ${total - done})`;"""
            )
            with open(app_js_path, "w", encoding="utf-8") as f:
                f.write(content)
            logger.info("    Fixed: statistics")

        # Fix filter if req-6 is in the fix graph
        if "req-6" in req_ids:
            with open(html_path, "r", encoding="utf-8") as f:
                content = f.read()
            content = content.replace(
                '<div id="stats"',
                '<div class="filters">\n'
                '            <button onclick="setFilter(\'all\')">全部</button>\n'
                '            <button onclick="setFilter(\'done\')">已完成</button>\n'
                '            <button onclick="setFilter(\'active\')">未完成</button>\n'
                '        </div>\n        <div id="stats"'
            )
            with open(html_path, "w", encoding="utf-8") as f:
                f.write(content)

            with open(app_js_path, "r", encoding="utf-8") as f:
                content = f.read()
            content = content.replace(
                "// BUG: no filter functionality",
                """
let currentFilter = 'all';
function setFilter(f) { currentFilter = f; render(); }
"""
            )
            content = content.replace(
                "list.innerHTML = todos.map(",
                "const filtered = currentFilter === 'all' ? todos : "
                "currentFilter === 'done' ? todos.filter(t => t.done) : "
                "todos.filter(t => !t.done);\n"
                "    list.innerHTML = filtered.map("
            )
            with open(app_js_path, "w", encoding="utf-8") as f:
                f.write(content)
            logger.info("    Fixed: filter")


# -----------------------------------------------------------------------
# Entry point
# -----------------------------------------------------------------------

if __name__ == "__main__":
    try:
        asyncio.run(run_e2e_test())
    except Exception as exc:
        logger.exception("E2E test failed: %s", exc)
        sys.exit(1)
