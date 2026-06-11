# -*- coding: utf-8 -*-
"""Integration test for self-test phase.

Skips the full coding phase — creates a pre-built project, then
tests only the self-test and acceptance flows with real LLM.

Run: PYTHONPATH=. python tests/test_self_test_integration.py
"""
import asyncio
import json
import os
import subprocess
import shutil
import sys
import tempfile
import time

import pytest

# These are standalone integration tests (see module docstring: run via
# `python tests/test_self_test_integration.py`). Under pytest they require
# external runtime that is unavailable here:
#   - a live LLM API (hardcoded DashScope key + qwen model below) for the
#     real _run_prep_phase call
#   - the `claude_runner` module, which only exists in the deployed
#     ECI/sidecar runtime, not in the backend repo
#   - an async test runner (asyncio_mode is not enabled for these bare
#     `async def test_*` functions, so pytest cannot drive them natively)
# Skip at module level so collection reports them as skipped, not errored.
pytestmark = pytest.mark.skip(
    reason="requires external runtime: live LLM API (DashScope) + "
    "claude_runner module + async test runner; standalone integration "
    "script, run manually via `python tests/test_self_test_integration.py`"
)

# ---------------------------------------------------------------------------
# Config
# ---------------------------------------------------------------------------
LLM_CONFIG = {
    "anthropic_api_key": "YOUR_LLM_API_KEY",
    "anthropic_base_url": "https://dashscope.aliyuncs.com/apps/anthropic",
    "model": "qwen3-coder-flash",
}


def create_sample_project(project_dir: str) -> None:
    """Create a simple but real web project in project_dir."""
    # index.html
    with open(os.path.join(project_dir, "index.html"), "w") as f:
        f.write("""<!DOCTYPE html>
<html lang="zh-CN">
<head><meta charset="UTF-8"><title>Todo App</title>
<style>
body { font-family: sans-serif; max-width: 600px; margin: 40px auto; }
.task { padding: 10px; margin: 5px 0; border: 1px solid #ddd; border-radius: 4px; display: flex; justify-content: space-between; }
.done { text-decoration: line-through; color: #999; }
input { padding: 8px; width: 70%; }
button { padding: 8px 16px; cursor: pointer; }
</style></head>
<body>
<h1>待办事项</h1>
<div><input id="taskInput" placeholder="添加新任务..."><button onclick="addTask()">添加</button></div>
<div id="taskList"></div>
<script>
let tasks = JSON.parse(localStorage.getItem('tasks') || '[]');
function render() {
  const list = document.getElementById('taskList');
  list.innerHTML = tasks.map((t, i) =>
    `<div class="task ${t.done ? 'done' : ''}">
      <span onclick="toggle(${i})">${t.text}</span>
      <button onclick="remove(${i})">删除</button>
    </div>`
  ).join('');
}
function addTask() {
  const input = document.getElementById('taskInput');
  if (input.value.trim()) { tasks.push({text: input.value.trim(), done: false}); input.value = ''; save(); }
}
function toggle(i) { tasks[i].done = !tasks[i].done; save(); }
function remove(i) { tasks.splice(i, 1); save(); }
function save() { localStorage.setItem('tasks', JSON.stringify(tasks)); render(); }
render();
</script></body></html>""")

    # package.json (simple static server)
    with open(os.path.join(project_dir, "package.json"), "w") as f:
        json.dump({
            "name": "todo-app",
            "scripts": {"start": "npx serve -l 8080 ."},
            "dependencies": {"serve": "^14.0.0"},
        }, f, indent=2)

    # Init git repo
    subprocess.run(["git", "init"], cwd=project_dir, capture_output=True)
    subprocess.run(["git", "add", "."], cwd=project_dir, capture_output=True)
    subprocess.run(
        ["git", "commit", "-m", "initial"],
        cwd=project_dir, capture_output=True,
        env={**os.environ, "GIT_AUTHOR_NAME": "test", "GIT_AUTHOR_EMAIL": "t@t",
             "GIT_COMMITTER_NAME": "test", "GIT_COMMITTER_EMAIL": "t@t"},
    )
    # Create bare repo and push
    bare_dir = os.path.join(project_dir, "..", "main.git")
    subprocess.run(["git", "clone", "--bare", project_dir, bare_dir], capture_output=True)
    subprocess.run(["git", "remote", "add", "origin", bare_dir], cwd=project_dir, capture_output=True)


async def test_self_test_phase():
    """Test the self-test prompt with a real agent and LLM."""
    from orchestration._acceptance import AcceptanceValidator

    tmpdir = tempfile.mkdtemp(prefix="selftest_")
    project_dir = os.path.join(tmpdir, "project")
    os.makedirs(project_dir)

    print(f"[1/4] Creating sample project in {project_dir}...")
    create_sample_project(project_dir)

    # Verify files
    files = os.listdir(project_dir)
    print(f"  Files: {files}")
    assert "index.html" in files
    assert "package.json" in files

    # Test _auto_install_deps
    print("[2/4] Testing _auto_install_deps...")
    from unittest.mock import MagicMock
    workspace = MagicMock()
    workspace.repo_dir = project_dir
    workspace.list_files.return_value = [
        {"path": "index.html"}, {"path": "package.json"},
    ]

    validator = AcceptanceValidator(
        config={},
        workspace=workspace,
        sse=MagicMock(),
        task_board=MagicMock(),
        requirement="做一个待办事项管理应用",
    )
    await validator._auto_install_deps()
    print("  _auto_install_deps completed")

    # Test prep phase with real LLM
    print("[3/4] Testing _run_prep_phase with real LLM...")
    cli_config = dict(LLM_CONFIG)
    cli_config["disable_thinking"] = True

    file_list = "- index.html\n- package.json"
    result = await validator._run_prep_phase(cli_config, file_list, "Web application")

    print(f"  Result: success={result['success']}")
    if result["success"]:
        print(f"  Summary: {result['summary'][:200]}")
    else:
        print(f"  Error: {result.get('error', '')[:200]}")

    # Test self-test prompt parsing
    print("[4/4] Testing self-test URL parsing...")
    from orchestration.container_orchestrator import ContainerOrchestrator

    # Simulate various outputs
    test_cases = [
        ("SELF_TEST_COMPLETE: http://localhost:8080", "http://localhost:8080"),
        ("SELF_TEST_FAILED: npm not found", None),
        ("random output", None),
    ]
    for text, expected in test_cases:
        got = ContainerOrchestrator._parse_self_test_url(text)
        status = "✓" if got == expected else "✗"
        print(f"  {status} parse('{text[:40]}...') = {got}")
        assert got == expected, f"Expected {expected}, got {got}"

    # Cleanup
    shutil.rmtree(tmpdir, ignore_errors=True)
    print("\n=== All integration tests passed ===")
    return result


async def test_acceptance_with_service_url():
    """Test acceptance validator skips prep when service_url is provided."""
    from orchestration._acceptance import AcceptanceValidator
    from unittest.mock import MagicMock, AsyncMock

    print("\n[Bonus] Testing acceptance with service_url (mock validation)...")

    workspace = MagicMock()
    workspace.repo_dir = "/tmp/test"
    workspace.list_files.return_value = [{"path": "index.html"}]

    task_board = MagicMock()
    task_board.global_tasks = {
        "req-1": MagicMock(description="Task list with status display"),
        "req-2": MagicMock(description="Add/edit/delete tasks"),
    }

    v = AcceptanceValidator(
        config={},
        workspace=workspace,
        sse=MagicMock(),
        task_board=task_board,
        requirement="Build a todo app",
        service_url="http://localhost:8080",
    )

    # Mock CLI to avoid real LLM call for validation
    v._run_claude_cli = AsyncMock(return_value=(
        "Validation done. All features working.\n"
        "ACCEPTANCE_SCORE: 85\n"
        "Per requirement:\n"
        "- req-1: 90/100 passed\n"
        "- req-2: 80/100 passed\n",
        0,
    ))
    v._score_acceptance = MagicMock(return_value={
        "status": "passed", "score": 0.85,
        "per_requirement": {"req-1": {"score": 0.9}, "req-2": {"score": 0.8}},
    })
    v._upload_report = MagicMock(return_value=None)

    result = await v.run({"model": "test"})

    assert result["score"] >= 0.8, f"Expected score >= 0.8, got {result['score']}"
    print(f"  ✓ Acceptance with service_url: status={result['status']}, score={result['score']}")

    # Verify prep was NOT called (no _run_prep_phase mock set)
    # The validation prompt should contain the service URL
    call_args = v._run_claude_cli.call_args
    prompt = call_args[0][0]
    assert "http://localhost:8080" in prompt, "service_url not in validation prompt"
    assert "Running Service" in prompt, "Running Service section not in prompt"
    print("  ✓ Validation prompt contains service_url and 'Running Service' section")

    print("\n=== Bonus test passed ===")


if __name__ == "__main__":
    print("=" * 60)
    print("Self-Test Integration Test (with real LLM for prep phase)")
    print("=" * 60)

    loop = asyncio.new_event_loop()
    try:
        result = loop.run_until_complete(test_self_test_phase())
        loop.run_until_complete(test_acceptance_with_service_url())
    finally:
        loop.close()
