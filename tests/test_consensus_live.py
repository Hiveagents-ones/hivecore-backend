# -*- coding: utf-8 -*-
"""Live integration test for consensus mechanism using real LLM (Qwen3.5-plus).

Run:
    python -m pytest tests/test_consensus_live.py -v -s
"""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from unittest.mock import MagicMock

import pytest

# ---------------------------------------------------------------------------
# LLM config — DashScope Qwen3.5-plus (Anthropic-compatible)
# ---------------------------------------------------------------------------

_LLM_CONFIG = {
    "anthropic_api_key": "YOUR_LLM_API_KEY",
    "anthropic_base_url": "https://dashscope.aliyuncs.com/apps/anthropic",
    "model": "qwen3.5-plus",
}


def _make_orchestrator(shared_dir: str, **config_overrides):
    """Create a minimal ContainerOrchestrator bypassing heavy __init__."""
    from orchestration.container_orchestrator import ContainerOrchestrator

    obj = object.__new__(ContainerOrchestrator)
    obj.config = {
        "_incremental_round": False,
        "acceptance_feedback": None,
        **config_overrides,
    }
    obj.requirement = (
        "做一个全栈待办事项 (Todo) 应用。"
        "前端用 React + Vite，后端用 Express + SQLite。"
        "支持任务增删改查、状态切换、本地持久化。"
    )
    obj._shared_dir = shared_dir

    # Minimal SSE mock — print events for visibility
    obj.sse = MagicMock()

    def _on_progress(**kwargs):
        print(f"\n  [SSE progress] {kwargs.get('phase', '')} — {kwargs.get('message', '')}")

    def _on_collab(**kwargs):
        role = kwargs.get("sender_role", "?")
        mtype = kwargs.get("msg_type", "?")
        content = kwargs.get("content", "")[:200]
        print(f"\n  [SSE collab] {role} ({mtype}): {content}")

    obj.sse.on_progress = lambda **kw: _on_progress(**kw)
    obj.sse.on_collaboration = lambda **kw: _on_collab(**kw)

    for sub in ("contracts", "messages"):
        os.makedirs(os.path.join(shared_dir, sub), exist_ok=True)

    return obj


def _work_nodes():
    return [
        {
            "node_id": "req-frontend",
            "requirement": "实现 React 前端界面：任务列表、添加/编辑/删除任务、状态切换",
            "assigned_agent_ids": ["agent-fe"],
            "metadata": {"agent_name": "前端工程师"},
        },
        {
            "node_id": "req-backend",
            "requirement": "实现 Express 后端 API：RESTful CRUD 接口、SQLite 数据存储",
            "assigned_agent_ids": ["agent-be"],
            "metadata": {"agent_name": "后端工程师"},
        },
    ]


def _config_map():
    return {
        "agent-fe": {
            "agent_id": "agent-fe",
            "role": "前端工程师",
            "system_prompt": "你是一名资深前端工程师",
        },
        "agent-be": {
            "agent_id": "agent-be",
            "role": "后端工程师",
            "system_prompt": "你是一名资深后端工程师",
        },
    }


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

@pytest.mark.timeout(120)
class TestConsensusLive:
    """Live tests hitting real Qwen3.5-plus via DashScope Anthropic API."""

    @pytest.fixture()
    def shared_dir(self, tmp_path):
        d = str(tmp_path / "shared")
        os.makedirs(d, exist_ok=True)
        return d

    def test_full_consensus_flow(self, shared_dir):
        """End-to-end: 2 agents discuss, Manager synthesises → project_spec.json."""
        orch = _make_orchestrator(shared_dir)

        print("\n===== Starting live consensus test (Qwen3.5-plus) =====")

        spec, plans = asyncio.get_event_loop().run_until_complete(
            orch._run_consensus(
                _work_nodes(),
                _config_map(),
                _LLM_CONFIG,
            ),
        )

        print(f"\n===== Consensus result =====")
        print(json.dumps(spec, ensure_ascii=False, indent=2) if spec else "None")
        if plans:
            print(f"\n===== Agent plans ({len(plans)} agents) =====")
            for aid, p in plans.items():
                print(f"  {aid}: {len(p.get('subtasks', []))} subtasks")

        # --- Assertions ---
        assert spec is not None, "Consensus should produce a result"

        # Should have repos
        repos = spec.get("repos", [])
        assert len(repos) >= 1, f"Expected at least 1 repo, got {repos}"
        print(f"\n  Repos: {[r.get('name') for r in repos]}")

        # Each repo should have key fields
        for repo in repos:
            assert "name" in repo, f"Repo missing 'name': {repo}"
            assert "framework" in repo or "language" in repo, (
                f"Repo missing 'framework' or 'language': {repo}"
            )

        # Should write project_spec.json
        spec_path = os.path.join(shared_dir, "project_spec.json")
        assert os.path.isfile(spec_path), "project_spec.json should be written"
        with open(spec_path) as f:
            saved = json.load(f)
        assert "repos" in saved

        # Round 4: Agent plans via tool_use
        assert plans is not None, "Round 4 should produce agent plans"
        assert len(plans) >= 1, f"Expected at least 1 agent plan, got {plans}"
        print(f"\n===== Agent Plans =====")
        for aid, p in plans.items():
            subtasks = p.get("subtasks", [])
            est_files = p.get("estimated_files", [])
            print(f"\n  [{aid}] {len(subtasks)} subtasks, {len(est_files)} files")
            for st in subtasks:
                files = st.get("files", [])
                reqs = st.get("parent_requirements", [])
                print(f"    - {st.get('id','?')}: {st.get('description','')[:80]}")
                if files:
                    print(f"      files: {', '.join(files)}")
                if reqs:
                    print(f"      reqs: {', '.join(reqs)}")
            # Each plan should have subtasks
            assert len(subtasks) >= 1, f"Agent {aid} has no subtasks"

        print("\n===== PASSED =====")

    def test_fix_strategy_with_feedback(self, shared_dir):
        """Retry mode: acceptance_feedback → fix_strategy.json."""
        orch = _make_orchestrator(
            shared_dir,
            _incremental_round=True,
            acceptance_feedback=[
                "前端页面无法渲染，缺少 index.html",
                "后端 API 返回 500 错误，SQLite 表未创建",
            ],
        )

        print("\n===== Starting fix strategy test (Qwen3.5-plus) =====")

        spec, plans = asyncio.get_event_loop().run_until_complete(
            orch._run_consensus(
                _work_nodes(),
                _config_map(),
                _LLM_CONFIG,
                acceptance_feedback=orch.config["acceptance_feedback"],
            ),
        )

        print(f"\n===== Fix strategy result =====")
        print(json.dumps(spec, ensure_ascii=False, indent=2) if spec else "None")

        assert spec is not None, "Fix strategy should produce a result"

        fix_path = os.path.join(shared_dir, "fix_strategy.json")
        assert os.path.isfile(fix_path), "fix_strategy.json should be written"

        # project_spec.json should NOT exist
        spec_path = os.path.join(shared_dir, "project_spec.json")
        assert not os.path.isfile(spec_path), (
            "project_spec.json should NOT exist in fix mode"
        )

        # Round 4: Agent fix plans via tool_use
        if plans:
            print(f"\n===== Fix Plans ({len(plans)} agents) =====")
            for aid, p in plans.items():
                subtasks = p.get("subtasks", [])
                print(f"  [{aid}] {len(subtasks)} subtasks")
                for st in subtasks[:5]:
                    print(f"    - {st.get('description', '')[:80]}")

        print("\n===== PASSED =====")
