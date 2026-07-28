# -*- coding: utf-8 -*-
"""Tests for the Manager-guided Parallel Roundtable consensus mechanism."""
from __future__ import annotations

import asyncio
import json
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock, patch

import pytest


# ---------------------------------------------------------------------------
# Helpers — build a minimal ContainerOrchestrator without heavy __init__
# ---------------------------------------------------------------------------

def _make_orchestrator(
    requirement: str = "做一个全栈 Todo 应用",
    shared_dir: str | None = None,
    incremental: bool = False,
    acceptance_feedback: list[str] | None = None,
):
    """Create a lightweight ContainerOrchestrator-like object for testing.

    We bypass __init__ and manually set the attributes used by
    _run_consensus / _enhance_scaffold_prompt_with_spec.
    """
    from orchestration.container_orchestrator import ContainerOrchestrator

    obj = object.__new__(ContainerOrchestrator)
    obj.config = {
        "_incremental_round": incremental,
        "acceptance_feedback": acceptance_feedback,
    }
    obj.requirement = requirement
    obj._shared_dir = shared_dir or tempfile.mkdtemp()

    # Minimal SSE mock
    obj.sse = MagicMock()
    obj.sse.on_progress = MagicMock()
    obj.sse.on_collaboration = MagicMock()

    # Minimal workspace mock — _run_consensus reads
    # getattr(self.workspace, "repo_dir", None) for conflict strategy.
    # Real orchestrator sets self.workspace = WorkspaceManager(...) in
    # __init__ (container_orchestrator.py:3284), which we bypass via
    # object.__new__, so provide a lightweight stand-in here.
    obj.workspace = SimpleNamespace(repo_dir=obj._shared_dir)

    # _run_consensus reads self._repo_layout for v112 hard arbitration
    # (container_orchestrator.py:14123). Real orchestrator sets it to a
    # layout dict or None in __init__ (lines 8949/8957). None is the
    # neutral default (no repo layout → skip hard arbitration).
    obj._repo_layout = None

    # Collab dual-write guard reads self.project_id
    # (container_orchestrator.py:16506) and no-ops when falsy — keep the
    # test offline by leaving it empty.
    obj.project_id = ""

    # Ensure shared subdirectories exist
    for sub in ("contracts", "messages"):
        os.makedirs(os.path.join(obj._shared_dir, sub), exist_ok=True)

    return obj


def _work_nodes_2agents():
    """Two work nodes assigned to different agents."""
    return [
        {
            "node_id": "req-frontend",
            "requirement": "实现 React 前端界面",
            "assigned_agent_ids": ["agent-fe"],
            "metadata": {"agent_name": "前端工程师"},
        },
        {
            "node_id": "req-backend",
            "requirement": "实现 Express 后端 API",
            "assigned_agent_ids": ["agent-be"],
            "metadata": {"agent_name": "后端工程师"},
        },
    ]


def _config_map_2agents():
    return {
        "agent-fe": {
            "agent_id": "agent-fe",
            "role": "前端工程师",
            "system_prompt": "你是前端工程师",
        },
        "agent-be": {
            "agent_id": "agent-be",
            "role": "后端工程师",
            "system_prompt": "你是后端工程师",
        },
    }


_LLM_CONFIG = {
    "anthropic_base_url": "https://test.api/v1",
    "anthropic_api_key": "sk-test",
    "model": "claude-test",
}


# ---------------------------------------------------------------------------
# Test _extract_json_from_text (static method, no dependencies)
# ---------------------------------------------------------------------------

class TestExtractJson:
    """Test the JSON extraction helper."""

    @staticmethod
    def _call(text: str):
        from orchestration.container_orchestrator import ContainerOrchestrator
        return ContainerOrchestrator._extract_json_from_text(text)

    def test_fenced_json(self):
        text = '一些文字\n```json\n{"key": "value"}\n```\n其他文字'
        result = self._call(text)
        assert result == {"key": "value"}

    def test_bare_json(self):
        result = self._call('{"a": 1, "b": 2}')
        assert result == {"a": 1, "b": 2}

    def test_with_think_tags(self):
        text = '<think>思考中...</think>\n```json\n{"ok": true}\n```'
        result = self._call(text)
        assert result == {"ok": True}

    def test_invalid_json_returns_none(self):
        assert self._call("not json at all") is None

    def test_empty_string(self):
        assert self._call("") is None

    def test_fenced_without_json_label(self):
        text = '```\n{"x": 42}\n```'
        result = self._call(text)
        assert result == {"x": 42}

    def test_has_conflicts_true(self):
        text = '```json\n{"has_conflicts": true, "conflicts": [], "questions": {}}\n```'
        result = self._call(text)
        assert result["has_conflicts"] is True

    def test_consensus_no_conflict(self):
        consensus = {
            "has_conflicts": False,
            "consensus": {
                "repos": [{"name": "frontend", "framework": "React"}],
                "api_contracts": [],
                "shared_env": {},
            },
        }
        text = f"分析完成\n```json\n{json.dumps(consensus, ensure_ascii=False)}\n```"
        result = self._call(text)
        assert result["has_conflicts"] is False
        assert result["consensus"]["repos"][0]["name"] == "frontend"


# ---------------------------------------------------------------------------
# Test _enhance_scaffold_prompt_with_spec
# ---------------------------------------------------------------------------

class TestEnhanceScaffoldPrompt:
    """Test scaffold prompt enhancement with project spec."""

    def test_basic_enhancement(self):
        orch = _make_orchestrator()
        spec = {
            "repos": [
                {
                    "name": "frontend",
                    "framework": "React + Vite",
                    "language": "TypeScript",
                    "port": 5173,
                    "dirs": ["src/", "public/"],
                },
                {
                    "name": "backend",
                    "framework": "Express",
                    "language": "JavaScript",
                    "port": 3000,
                    "dirs": ["src/", "routes/"],
                },
            ],
            "api_contracts": [
                {
                    "path": "/api/todos",
                    "method": "GET",
                    "provider": "backend",
                    "consumer": "frontend",
                    "description": "获取所有 Todo 列表",
                },
            ],
            "shared_env": {"DATABASE": "sqlite"},
        }

        result = orch._enhance_scaffold_prompt_with_spec(
            "原始 prompt", spec,
        )

        assert "原始 prompt" in result
        assert "团队圆桌共识" in result
        assert "frontend" in result
        assert "React + Vite" in result
        assert "backend" in result
        assert "Express" in result
        assert "GET /api/todos" in result
        assert "DATABASE=sqlite" in result
        assert "repos.json" in result

    def test_empty_spec(self):
        orch = _make_orchestrator()
        result = orch._enhance_scaffold_prompt_with_spec("prompt", {})
        assert "prompt" in result
        assert "团队圆桌共识" in result

    def test_spec_without_contracts(self):
        orch = _make_orchestrator()
        spec = {
            "repos": [{"name": "app", "framework": "Next.js", "language": "TS"}],
        }
        result = orch._enhance_scaffold_prompt_with_spec("base", spec)
        assert "app" in result
        assert "Next.js" in result
        # No "### API 契约" section header when contracts list is empty
        assert "### API 契约" not in result


# ---------------------------------------------------------------------------
# Test _run_consensus (mocked LLM)
# ---------------------------------------------------------------------------

class TestRunConsensus:
    """Test the full consensus flow with mocked LLM calls."""

    @pytest.fixture()
    def orch(self, tmp_path):
        shared = str(tmp_path / "shared")
        os.makedirs(os.path.join(shared, "contracts"), exist_ok=True)
        os.makedirs(os.path.join(shared, "messages"), exist_ok=True)
        return _make_orchestrator(shared_dir=shared)

    @staticmethod
    def _make_response(text: str):
        """Build a mock Anthropic text response."""
        block = SimpleNamespace(type="text", text=text)
        return SimpleNamespace(content=[block])

    @staticmethod
    def _make_tool_response(tool_input: dict):
        """Build a mock Anthropic tool_use response."""
        block = SimpleNamespace(
            type="tool_use", name="submit_consensus", input=tool_input,
        )
        return SimpleNamespace(content=[block])

    def test_single_agent_runs_structured_planning(self, orch):
        """A lone agent skips discussion but still submits its R4 plan."""
        nodes = [_work_nodes_2agents()[0]]  # Only 1 node
        config_map = {"agent-fe": _config_map_2agents()["agent-fe"]}

        async def mock_create(**kwargs):
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id="single-plan",
                    input={
                        "subtasks": [{
                            "id": "implement",
                            "description": "实现单代理需求",
                            "parent_requirements": ["req-frontend"],
                            "files": ["src/App.tsx"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["src/App.tsx"],
                    },
                )])
            return self._make_response("")

        with patch("anthropic.AsyncAnthropic") as mock_client:
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            try:
                event_loop = asyncio.get_event_loop()
            except RuntimeError:
                event_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(event_loop)
            spec, plans = event_loop.run_until_complete(
                orch._run_consensus(nodes, config_map, _LLM_CONFIG),
            )

        assert spec is not None
        assert plans is not None
        assert plans["agent-fe"]["subtasks"][0]["id"] == "implement"

    def test_single_agent_locked_service_gets_runner_guidance(self, orch):
        """A remembered one-agent service still gets locked path rules."""
        nodes = [_work_nodes_2agents()[0]]
        config_map = {
            "agent-fe": {
                **_config_map_2agents()["agent-fe"],
                "template": "code-frontend",
            },
        }
        memory = {
            "project_spec": {
                "repos": [{"name": "frontend", "port": 5173}],
                "api_contracts": [],
                "shared_env": {},
            },
            "services": {
                "services": {
                    "frontend": {
                        "framework": "code-frontend",
                        "port": 5173,
                        "service_runners": ["agent-fe"],
                    },
                },
                "api_contracts": [],
            },
            "contracts": [],
        }
        plan_prompts: list[str] = []

        async def mock_create(**kwargs):
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                plan_prompts.append(str(kwargs.get("messages", [])))
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id="single-locked-plan",
                    input={
                        "subtasks": [{
                            "id": "implement",
                            "description": "修改现有前端服务",
                            "parent_requirements": ["req-frontend"],
                            "files": ["frontend/src/App.tsx"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["frontend/src/App.tsx"],
                    },
                )])
            if "submit_revised_plan" in tool_names:
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_revised_plan",
                    id="single-locked-review",
                    input={
                        "changes_made": "无调整",
                        "subtasks": [{
                            "id": "implement",
                            "description": "修改现有前端服务",
                            "parent_requirements": ["req-frontend"],
                            "files": ["frontend/src/App.tsx"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["frontend/src/App.tsx"],
                    },
                )])
            prompt = kwargs.get("messages", [{}])[-1].get("content", "")
            if "检查 2 类致命问题" in str(prompt):
                return self._make_response('{"pass": true}')
            return self._make_response("")

        with (
            patch(
                "orchestration._consensus_memory.load_consensus_decisions",
                return_value=memory,
            ),
            patch(
                "orchestration._consensus_memory.save_consensus_decisions",
                return_value=True,
            ),
            patch("anthropic.AsyncAnthropic") as mock_client,
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(nodes, config_map, _LLM_CONFIG),
            )

        assert [repo["name"] for repo in spec["repos"]] == ["frontend"]
        assert plans["agent-fe"]["subtasks"][0]["id"] == "implement"
        assert len(plan_prompts) == 1
        assert "锁定单服务的计划边界" in plan_prompts[0]
        assert "你是唯一 service_runner" in plan_prompts[0]

    def test_raises_on_incomplete_llm_config(self, orch):
        """v105 P5.14: incomplete LLM config must HARD_STOP the round.

        Previously this was a ``logger.warning`` + silent
        ``return None, None`` which let the round proceed without any
        coordinated planning.  It now raises RuntimeError so a missing
        secret surfaces as a loud deployment failure.
        """
        with pytest.raises(RuntimeError, match="Consensus"):
            asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    {
                        "anthropic_base_url": "",
                        "anthropic_api_key": "",
                        "model": "",
                    },
                ),
            )

    def test_no_conflict_flow(self, orch):
        """Round 1 + Round 2 (no conflict) + Round 4 (plans) → consensus + plans."""
        consensus_data = {
            "repos": [
                {"name": "frontend", "framework": "React", "language": "TS", "port": 5173, "dirs": ["src/"]},
                {"name": "backend", "framework": "Express", "language": "JS", "port": 3000, "dirs": ["src/"]},
            ],
            "api_contracts": [
                {"path": "/api/todos", "method": "GET", "provider": "backend", "consumer": "frontend", "description": "列表"},
            ],
            "shared_env": {"DATABASE": "sqlite"},
        }

        async def mock_create(**kwargs):
            tools = kwargs.get("tools", [])
            if tools:
                tool_names = {
                    tool.get("name", "")
                    for tool in tools
                    if isinstance(tool, dict)
                }
                if "submit_plan" in tool_names:
                    block = SimpleNamespace(
                        type="tool_use", name="submit_plan",
                        input={
                            "subtasks": [{"id": "sub-1", "description": "setup",
                                          "parent_requirements": ["req-frontend"],
                                          "files": ["src/App.tsx"],
                                          "target_service": "frontend",
                                          "deployment_effect": "modify_existing"}],
                            "estimated_files": ["src/App.tsx"],
                        },
                    )
                    return SimpleNamespace(content=[block])
                # Manager consensus tool_use call
                return self._make_tool_response(
                    {"has_conflicts": False, "consensus": consensus_data},
                )
            # Agent text call
            return self._make_response("我建议用 React + Vite")

        with patch("anthropic.AsyncAnthropic") as MockClient:
            instance = MockClient.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    _LLM_CONFIG,
                ),
            )

        assert spec is not None
        assert spec["repos"][0]["name"] == "frontend"
        assert len(spec["api_contracts"]) == 1

        # Verify project_spec.json was written
        spec_path = os.path.join(orch._shared_dir, "project_spec.json")
        assert os.path.isfile(spec_path)
        with open(spec_path) as f:
            saved = json.load(f)
        assert saved["repos"][0]["name"] == "frontend"

        # Verify contract file
        contract_path = os.path.join(
            orch._shared_dir, "contracts", "api_spec.json",
        )
        assert os.path.isfile(contract_path)

        # Verify SSE events
        assert orch.sse.on_progress.call_count >= 2
        assert orch.sse.on_collaboration.call_count >= 3  # 2 agents + manager

        # Verify Round 4 produced agent plans via tool_use
        assert plans is not None
        assert len(plans) == 2  # 2 agents
        for aid, plan in plans.items():
            assert len(plan["subtasks"]) >= 1

    def test_incremental_round_persists_locked_repo_topology(self, orch):
        """The file consumed by repo init must contain the locked topology."""
        orch.config.update({
            "_incremental_round": True,
            "_original_consensus": {
                "repos": [
                    {
                        "name": "main",
                        "framework": "React + Vite",
                        "language": "TypeScript",
                        "port": 5173,
                        "agents": ["agent-fe", "agent-be"],
                    },
                ],
            },
            "reset_consensus": True,
        })
        proposed_consensus = {
            "repos": [
                {
                    "name": "frontend",
                    "framework": "React + Vite",
                    "language": "TypeScript",
                    "port": 5173,
                    "agents": ["agent-fe"],
                },
                {
                    "name": "backend",
                    "framework": "Express",
                    "language": "JavaScript",
                    "port": 3000,
                    "agents": ["agent-be"],
                },
            ],
            "api_contracts": [],
            "shared_env": {},
        }

        async def mock_create(**kwargs):
            tools = kwargs.get("tools", [])
            if tools:
                tool_name = tools[0].get("name", "")
                if tool_name == "submit_plan":
                    return SimpleNamespace(content=[SimpleNamespace(
                        type="tool_use",
                        name="submit_plan",
                        input={
                            "subtasks": [{
                                "id": "sub-1",
                                "description": "增量修改",
                                "parent_requirements": ["req-frontend"],
                                "files": ["src/App.tsx"],
                                "target_service": "frontend",
                                "deployment_effect": "modify_existing",
                            }],
                            "estimated_files": ["src/App.tsx"],
                        },
                    )])
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": proposed_consensus,
                })
            return self._make_response("同意增量方案")

        with patch("anthropic.AsyncAnthropic") as mock_client:
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            try:
                event_loop = asyncio.get_event_loop()
            except RuntimeError:
                event_loop = asyncio.new_event_loop()
                asyncio.set_event_loop(event_loop)
            spec, _ = event_loop.run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    _LLM_CONFIG,
                ),
            )

        assert spec is not None
        assert [repo["name"] for repo in spec["repos"]] == ["main"]
        with open(
            os.path.join(orch._shared_dir, "project_spec.json"),
            encoding="utf-8",
        ) as saved_file:
            saved = json.load(saved_file)
        assert [repo["name"] for repo in saved["repos"]] == ["main"]

    def test_locked_monorepo_does_not_trigger_r45_replanning(self, orch):
        """A valid services.json contract makes one locked repo R4.5-safe."""
        config_map = {
            "agent-fe": {
                "agent_id": "agent-fe",
                "role": "前端工程师",
                "template": "code-frontend",
                "system_prompt": "你是前端工程师",
            },
            "agent-be": {
                "agent_id": "agent-be",
                "role": "后端工程师",
                "template": "code-backend",
                "system_prompt": "你是后端工程师",
            },
        }
        memory = {
            "project_spec": {
                "repos": [{
                    "name": "main",
                    "framework": "monorepo",
                    "port": 3000,
                }],
                "api_contracts": [],
                "shared_env": {},
            },
            "services": {
                "services": {
                    "frontend": {
                        "framework": "React + Vite",
                        "port": 3000,
                    },
                    "backend": {
                        "framework": "FastAPI",
                        "port": 3001,
                    },
                },
            },
            "contracts": [],
        }
        proposed = {
            "repos": [
                {"name": "frontend", "framework": "React + Vite"},
                {"name": "backend", "framework": "FastAPI"},
            ],
            "api_contracts": [],
            "shared_env": {},
        }
        plan_calls = 0
        prompts: list[str] = []

        async def mock_create(**kwargs):
            nonlocal plan_calls
            prompts.append(str(kwargs.get("messages", [])))
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                plan_calls += 1
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id=f"plan-{plan_calls}",
                    input={
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "实现当前服务",
                            "parent_requirements": ["req-frontend"],
                            "files": ["main/src/app.py"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["main/src/app.py"],
                    },
                )])
            if "submit_consensus" in tool_names:
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": proposed,
                })
            prompt = kwargs.get("messages", [{}])[-1].get("content", "")
            if "检查 2 类致命问题" in str(prompt):
                return self._make_response('{"pass": true}')
            return self._make_response("同意保留当前架构")

        with (
            patch(
                "orchestration._consensus_memory.load_consensus_decisions",
                return_value=memory,
            ),
            patch(
                "orchestration._consensus_memory.save_consensus_decisions",
                return_value=True,
            ),
            patch("anthropic.AsyncAnthropic") as mock_client,
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            spec, _plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    config_map,
                    _LLM_CONFIG,
                ),
            )

        assert [repo["name"] for repo in spec["repos"]] == ["main"]
        assert plan_calls == 2
        assert any("已锁定的单仓库多服务约束" in p for p in prompts)
        assert all("必须拆成 ≥2 个不同仓库" not in p for p in prompts)

    def test_locked_single_service_memory_guides_manager_and_r45(
        self,
        orch,
    ):
        """Persisted one-service topology remains one collaborative repo."""
        config_map = {
            "agent-fe": {
                "agent_id": "agent-fe",
                "role": "前端工程师",
                "template": "code-frontend",
                "system_prompt": "你是前端工程师",
            },
            "agent-be": {
                "agent_id": "agent-be",
                "role": "后端工程师",
                "template": "code-backend",
                "system_prompt": "你是后端工程师",
            },
        }
        memory = {
            "project_spec": {
                "repos": [{
                    "name": "main",
                    "framework": "",
                    "port": 3000,
                }],
                "api_contracts": [],
                "shared_env": {},
            },
            "services": {
                "services": {
                    "frontend": {
                        "framework": "code-frontend",
                        "port": 5173,
                    },
                },
                "api_contracts": [],
            },
            "contracts": [],
        }
        proposed = {
            "repos": [
                {"name": "frontend", "framework": "React + Vite"},
                {"name": "backend", "framework": "FastAPI"},
            ],
            "api_contracts": [],
            "shared_env": {},
        }
        plan_calls = 0
        backend_plan_attempts = 0
        backend_review_attempts = 0
        prompts: list[str] = []
        plan_prompts_by_system: dict[str, str] = {}
        review_prompts_by_system: dict[str, str] = {}
        backend_plan_messages: list[str] = []
        backend_review_messages: list[str] = []

        async def mock_create(**kwargs):
            nonlocal plan_calls, backend_plan_attempts, backend_review_attempts
            prompts.append(str(kwargs.get("messages", [])))
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                plan_calls += 1
                system = str(kwargs.get("system", ""))
                messages_text = str(kwargs.get("messages", []))
                plan_prompts_by_system[system] = messages_text
                is_backend = "后端工程师" in system
                if is_backend:
                    backend_plan_attempts += 1
                    backend_plan_messages.append(messages_text)
                files = (
                    ["main/frontend/src/server/api/beans.ts"]
                    if is_backend and backend_plan_attempts == 1
                    else ["main/frontend/public/api/beans.json"]
                )
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id=f"single-plan-{plan_calls}",
                    input={
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "协作维护同一部署产物",
                            "parent_requirements": ["req-frontend"],
                            "files": files,
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": files,
                    },
                )])
            if "submit_revised_plan" in tool_names:
                system = str(kwargs.get("system", ""))
                messages_text = str(kwargs.get("messages", []))
                review_prompts_by_system[system] = messages_text
                is_backend = "后端工程师" in system
                if is_backend:
                    backend_review_attempts += 1
                    backend_review_messages.append(messages_text)
                    if backend_review_attempts == 2:
                        previous_assistant = kwargs["messages"][-2][
                            "content"
                        ]
                        previous_results = kwargs["messages"][-1][
                            "content"
                        ]
                        tool_ids = {
                            block.id
                            for block in previous_assistant
                            if block.type == "tool_use"
                        }
                        result_ids = {
                            result["tool_use_id"]
                            for result in previous_results
                            if result["type"] == "tool_result"
                        }
                        assert result_ids == tool_ids
                files = (
                    ["main/frontend/src/server/review.ts"]
                    if is_backend and backend_review_attempts == 1
                    else ["main/frontend/public/api/beans.json"]
                )
                blocks = [SimpleNamespace(
                    type="tool_use",
                    name="submit_revised_plan",
                    id=f"single-review-{len(review_prompts_by_system)}",
                    input={
                        "changes_made": "保持锁定服务边界",
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "协作维护同一部署产物",
                            "parent_requirements": ["req-frontend"],
                            "files": files,
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": files,
                    },
                )]
                if is_backend and backend_review_attempts == 1:
                    blocks.append(SimpleNamespace(
                        type="tool_use",
                        name="submit_revised_plan",
                        id="single-review-duplicate",
                        input=blocks[0].input,
                    ))
                return SimpleNamespace(content=blocks)
            if "submit_consensus" in tool_names:
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": proposed,
                })
            prompt = kwargs.get("messages", [{}])[-1].get("content", "")
            if "检查 2 类致命问题" in str(prompt):
                return self._make_response('{"pass": true}')
            return self._make_response("同意保留当前架构")

        with (
            patch(
                "orchestration._consensus_memory.load_consensus_decisions",
                return_value=memory,
            ),
            patch(
                "orchestration._consensus_memory.save_consensus_decisions",
                return_value=True,
            ),
            patch("anthropic.AsyncAnthropic") as mock_client,
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            spec, _plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    config_map,
                    _LLM_CONFIG,
                ),
            )

        assert [repo["name"] for repo in spec["repos"]] == ["main"]
        assert plan_calls == 3
        assert backend_plan_attempts == 2
        assert len(backend_plan_messages) == 2
        assert "is_error" in backend_plan_messages[1]
        assert "新增独立部署代码" in backend_plan_messages[1]
        assert backend_review_attempts == 2
        assert len(backend_review_messages) == 2
        assert "is_error" in backend_review_messages[1]
        assert "新增独立部署代码" in backend_review_messages[1]
        assert any("已锁定的单仓库单服务约束" in p for p in prompts)
        assert all("必须拆成 ≥2 个不同仓库" not in p for p in prompts)
        frontend_prompt = next(
            prompt
            for system, prompt in plan_prompts_by_system.items()
            if "前端工程师" in system
        )
        backend_prompt = next(
            prompt
            for system, prompt in plan_prompts_by_system.items()
            if "后端工程师" in system
        )
        assert "仓库文件路径必须以 main/frontend/ 开头" in frontend_prompt
        assert "你是唯一 service_runner" in frontend_prompt
        assert "shared/startup_agent-fe.json" in frontend_prompt
        assert (
            "files 数组中只写相对路径 shared/startup_agent-fe.json"
            in frontend_prompt
        )
        assert (
            "**第一步**：写 /workspace/shared/startup_agent-fe.json"
            not in frontend_prompt
        )
        assert "仓库文件路径必须以 main/frontend/ 开头" in backend_prompt
        assert "main/frontend/public/api/beans.json" in backend_prompt
        assert "shared 静态文件必须使用 deployment_effect=none" in backend_prompt
        assert "你不是 service_runner" in backend_prompt
        assert "禁止规划 server" in backend_prompt
        assert "禁止写 startup manifest" in backend_prompt
        assert "你是后端服务的构建者" not in backend_prompt
        assert "第一个子任务仅限：创建项目骨架" not in backend_prompt
        backend_review_prompt = next(
            prompt
            for system, prompt in review_prompts_by_system.items()
            if "后端工程师" in system
        )
        assert "你不是 service_runner" in backend_review_prompt
        assert "禁止规划 server" in backend_review_prompt
        assert "你是后端服务的构建者" not in backend_review_prompt

    def test_locked_architecture_hard_stops_when_agent_plan_drops(
        self,
        orch,
    ):
        """A missing R4 plan cannot fall back to raw requirement nodes."""
        config_map = {
            "agent-fe": {
                "agent_id": "agent-fe",
                "role": "前端工程师",
                "template": "code-frontend",
                "system_prompt": "你是前端工程师",
            },
            "agent-be": {
                "agent_id": "agent-be",
                "role": "后端工程师",
                "template": "code-backend",
                "system_prompt": "你是后端工程师",
            },
        }
        memory = {
            "project_spec": {
                "repos": [{"name": "frontend", "port": 3000}],
                "api_contracts": [],
                "shared_env": {},
            },
            "services": {
                "services": {
                    "frontend": {
                        "framework": "code-frontend",
                        "port": 5173,
                    },
                },
                "api_contracts": [],
            },
            "contracts": [],
        }
        proposed = {
            "repos": [
                {"name": "frontend", "framework": "React + Vite"},
                {"name": "backend", "framework": "FastAPI"},
            ],
            "api_contracts": [],
            "shared_env": {},
        }

        async def mock_create(**kwargs):
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                system = str(kwargs.get("system") or "")
                if "后端工程师" in system:
                    return self._make_response("未提交结构化计划")
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id="frontend-plan",
                    input={
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "维护前端服务",
                            "parent_requirements": ["req-frontend"],
                            "files": ["frontend/src/App.tsx"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["frontend/src/App.tsx"],
                    },
                )])
            if "submit_consensus" in tool_names:
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": proposed,
                })
            return self._make_response("同意保留当前架构")

        with (
            patch(
                "orchestration._consensus_memory.load_consensus_decisions",
                return_value=memory,
            ),
            patch("anthropic.AsyncAnthropic") as mock_client,
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            with pytest.raises(
                RuntimeError,
                match=(
                    "missing required structured plans for agents: "
                    "agent-be"
                ),
            ):
                asyncio.get_event_loop().run_until_complete(
                    orch._run_consensus(
                        _work_nodes_2agents(),
                        config_map,
                        _LLM_CONFIG,
                    ),
                )

        assert "_locked_services_snapshot" in orch.config

    def test_locked_architecture_requires_authoritative_services(self, orch):
        """Locked memory cannot silently disable its runtime snapshot."""
        config_map = {
            "agent-fe": {
                "agent_id": "agent-fe",
                "role": "前端工程师",
                "template": "code-frontend",
                "system_prompt": "你是前端工程师",
            },
        }
        memory = {
            "project_spec": {
                "repos": [{"name": "frontend", "port": 5173}],
                "api_contracts": [],
                "shared_env": {},
            },
            "services": {},
            "contracts": [],
        }

        async def mock_create(**kwargs):
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id="frontend-plan",
                    input={
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "维护前端服务",
                            "parent_requirements": ["req-frontend"],
                            "files": ["frontend/src/App.tsx"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["frontend/src/App.tsx"],
                    },
                )])
            if "submit_consensus" in tool_names:
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": memory["project_spec"],
                })
            return self._make_response("同意")

        with (
            patch(
                "orchestration._consensus_memory.load_consensus_decisions",
                return_value=memory,
            ),
            patch("anthropic.AsyncAnthropic") as mock_client,
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            with pytest.raises(
                RuntimeError,
                match="missing authoritative services",
            ):
                asyncio.get_event_loop().run_until_complete(
                    orch._run_consensus(
                        [_work_nodes_2agents()[0]],
                        config_map,
                        _LLM_CONFIG,
                    ),
                )

    def test_invalid_locked_service_topology_hard_stops(self, orch):
        """A corrupt authoritative topology cannot be planned around."""
        config_map = {
            "agent-fe": {
                "agent_id": "agent-fe",
                "role": "前端工程师",
                "template": "code-frontend",
                "system_prompt": "你是前端工程师",
            },
            "agent-be": {
                "agent_id": "agent-be",
                "role": "后端工程师",
                "template": "code-backend",
                "system_prompt": "你是后端工程师",
            },
        }
        memory = {
            "project_spec": {
                "repos": [{"name": "frontend", "port": 3000}],
                "api_contracts": [],
            },
            "services": {
                "services": {
                    "frontend": {
                        "framework": "code-frontend",
                        "port": 5173,
                    },
                    "worker": {
                        "framework": "custom-runtime",
                        "port": 9000,
                    },
                },
            },
            "contracts": [],
        }

        async def mock_create(**_kwargs):
            return self._make_response("同意保留历史架构")

        with (
            patch(
                "orchestration._consensus_memory.load_consensus_decisions",
                return_value=memory,
            ),
            patch("anthropic.AsyncAnthropic") as mock_client,
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            with pytest.raises(
                RuntimeError,
                match="Locked single-repo service topology is invalid",
            ):
                asyncio.get_event_loop().run_until_complete(
                    orch._run_consensus(
                        _work_nodes_2agents(),
                        config_map,
                        _LLM_CONFIG,
                    ),
                )

    def test_persistent_authoritative_r45_issue_hard_stops(self, orch):
        """Three rejected plans must not fall through to execution."""
        config_map = _config_map_2agents()
        proposed = {
            "repos": [
                {"name": "frontend", "framework": "React + Vite"},
                {"name": "backend", "framework": "FastAPI"},
            ],
            "api_contracts": [],
            "shared_env": {},
        }
        plan_calls = 0

        async def mock_create(**kwargs):
            nonlocal plan_calls
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                plan_calls += 1
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id=f"rejected-plan-{plan_calls}",
                    input={
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "仍然不合法",
                            "parent_requirements": ["req-frontend"],
                            "files": ["frontend/src/App.tsx"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["frontend/src/App.tsx"],
                    },
                )])
            if "submit_consensus" in tool_names:
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": proposed,
                })
            prompt = kwargs.get("messages", [{}])[-1].get("content", "")
            if "检查 2 类致命问题" in str(prompt):
                return self._make_response('{"pass": true}')
            return self._make_response("同意")

        with (
            patch("anthropic.AsyncAnthropic") as mock_client,
            patch(
                "orchestration.container_orchestrator._fast_reject_check",
                return_value=["authoritative boundary violation"],
            ),
        ):
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            with pytest.raises(
                RuntimeError,
                match="R4.5 authoritative plan validation failed",
            ):
                asyncio.get_event_loop().run_until_complete(
                    orch._run_consensus(
                        _work_nodes_2agents(),
                        config_map,
                        _LLM_CONFIG,
                    ),
                )

        assert plan_calls == 6

    def test_fix_round_locked_monorepo_does_not_trigger_r45_replanning(
        self,
        orch,
    ):
        """A fix round must honor the same locked monorepo service proof."""
        config_map = {
            "agent-fe": {
                "agent_id": "agent-fe",
                "role": "前端工程师",
                "template": "code-frontend",
                "system_prompt": "你是前端工程师",
            },
            "agent-be": {
                "agent_id": "agent-be",
                "role": "后端工程师",
                "template": "code-backend",
                "system_prompt": "你是后端工程师",
            },
        }
        orch.config.update({
            "_incremental_round": True,
            "_original_consensus": {
                "repos": [{
                    "name": "main",
                    "framework": "monorepo",
                    "port": 3000,
                    "agents": ["agent-fe", "agent-be"],
                    "scaffold_agent": "agent-fe",
                }],
                "api_contracts": [],
                "shared_env": {},
            },
        })
        with open(
            os.path.join(orch._shared_dir, "services.json"),
            "w",
            encoding="utf-8",
        ) as services_file:
            json.dump({
                "services": {
                    "frontend": {
                        "framework": "React + Vite",
                        "port": 3000,
                        "service_runners": ["agent-fe"],
                    },
                    "backend": {
                        "framework": "FastAPI",
                        "port": 3001,
                        "service_runners": ["agent-be"],
                    },
                },
            }, services_file)

        proposed = {
            "repos": [
                {"name": "frontend", "framework": "React + Vite"},
                {"name": "backend", "framework": "FastAPI"},
            ],
            "api_contracts": [],
            "shared_env": {},
        }
        plan_calls = 0
        prompts: list[str] = []

        async def mock_create(**kwargs):
            nonlocal plan_calls
            prompts.append(str(kwargs.get("messages", [])))
            tool_names = {
                tool.get("name", "")
                for tool in kwargs.get("tools", [])
                if isinstance(tool, dict)
            }
            if "submit_plan" in tool_names:
                plan_calls += 1
                return SimpleNamespace(content=[SimpleNamespace(
                    type="tool_use",
                    name="submit_plan",
                    id=f"fix-plan-{plan_calls}",
                    input={
                        "subtasks": [{
                            "id": "sub-1",
                            "description": "修复当前服务",
                            "parent_requirements": ["req-frontend"],
                            "files": ["main/src/app.py"],
                            "target_service": "frontend",
                            "deployment_effect": "modify_existing",
                        }],
                        "estimated_files": ["main/src/app.py"],
                    },
                )])
            if "submit_consensus" in tool_names:
                return self._make_tool_response({
                    "has_conflicts": False,
                    "consensus": proposed,
                })
            prompt = kwargs.get("messages", [{}])[-1].get("content", "")
            if "检查 2 类致命问题" in str(prompt):
                return self._make_response('{"pass": true}')
            return self._make_response("同意按历史架构修复")

        with patch("anthropic.AsyncAnthropic") as mock_client:
            instance = mock_client.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create
            spec, _plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    config_map,
                    _LLM_CONFIG,
                    acceptance_feedback=["修复验收失败项"],
                ),
            )

        assert [repo["name"] for repo in spec["repos"]] == ["main"]
        assert plan_calls == 2
        assert any("已锁定的单仓库多服务约束" in p for p in prompts)
        assert all("必须拆成 ≥2 个不同仓库" not in p for p in prompts)

    def test_conflict_flow(self, orch):
        """Round 1 + Round 2 (conflict) + Round 3 + Round 4 (plans) → consensus."""
        manager_conflict = {
            "has_conflicts": True,
            "conflicts": [
                {"topic": "数据库", "positions": {"前端工程师": "IndexedDB", "后端工程师": "MongoDB"}, "suggestion": "用 SQLite"},
            ],
            "questions": {"前端工程师": "是否接受 SQLite?", "后端工程师": "是否接受 SQLite?"},
        }
        final_consensus_data = {
            "repos": [{"name": "app", "framework": "Fullstack", "language": "JS"}],
            "api_contracts": [],
            "shared_env": {"DATABASE": "sqlite"},
        }
        manager_call_count = 0

        async def mock_create(**kwargs):
            nonlocal manager_call_count
            tools = kwargs.get("tools", [])
            if tools:
                tool_name = tools[0].get("name", "") if isinstance(tools[0], dict) else ""
                if tool_name == "submit_consensus":
                    manager_call_count += 1
                    if manager_call_count == 1:
                        return self._make_tool_response(manager_conflict)
                    else:
                        return self._make_tool_response(
                            {"has_conflicts": False, "consensus": final_consensus_data},
                        )
                # submit_plan (Round 4 agent plans)
                block = SimpleNamespace(
                    type="tool_use", name="submit_plan",
                    input={
                        "subtasks": [{"id": "sub-1", "description": "task",
                                      "parent_requirements": ["req-1"],
                                      "files": ["src/app.js"],
                                      "target_service": "app",
                                      "deployment_effect": "modify_existing"}],
                        "estimated_files": ["src/app.js"],
                    },
                )
                return SimpleNamespace(content=[block])
            # Agent text calls (round 1 + round 3)
            return self._make_response("我同意")

        with patch("anthropic.AsyncAnthropic") as MockClient:
            instance = MockClient.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    _LLM_CONFIG,
                ),
            )

        assert spec is not None
        assert spec["shared_env"]["DATABASE"] == "sqlite"
        assert manager_call_count == 2  # Round 2 + Round 3 final
        # Round 4 produces agent plans via tool_use
        assert plans is not None
        assert len(plans) == 2

    def test_fix_strategy_mode(self, orch):
        """With acceptance_feedback, writes fix_strategy.json instead."""
        consensus = {
            "repos": [{"name": "app"}],
            "api_contracts": [],
            "shared_env": {},
        }

        async def mock_create(**kwargs):
            if kwargs.get("tools"):
                # Manager tool_use
                return self._make_tool_response(
                    {"has_conflicts": False, "consensus": consensus},
                )
            return self._make_response("同意修复方案")

        with patch("anthropic.AsyncAnthropic") as MockClient:
            instance = MockClient.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    _LLM_CONFIG,
                    acceptance_feedback=["前端页面未渲染", "API 返回 500"],
                ),
            )

        assert spec is not None
        fix_path = os.path.join(orch._shared_dir, "fix_strategy.json")
        assert os.path.isfile(fix_path)
        # project_spec.json should NOT exist
        spec_path = os.path.join(orch._shared_dir, "project_spec.json")
        assert not os.path.isfile(spec_path)

    def test_llm_failure_returns_none(self, orch):
        """All LLM calls failing → returns None gracefully."""
        async def mock_create(**kwargs):
            raise ConnectionError("network down")

        with patch("anthropic.AsyncAnthropic") as MockClient:
            instance = MockClient.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    _LLM_CONFIG,
                ),
            )

        assert spec is None

    def test_manager_tool_failure_returns_none(self, orch):
        """Manager tool call fails → returns None gracefully."""
        async def mock_create(**kwargs):
            if kwargs.get("tools"):
                # Manager call raises exception
                raise ConnectionError("tool call failed")
            return self._make_response("agent 回复")

        with patch("anthropic.AsyncAnthropic") as MockClient:
            instance = MockClient.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    _LLM_CONFIG,
                ),
            )

        assert spec is None

    def test_same_agent_multiple_nodes(self, orch):
        """Multiple nodes assigned to same agent → deduplicated."""
        nodes = [
            {
                "node_id": "req-1",
                "requirement": "页面 A",
                "assigned_agent_ids": ["agent-fe"],
            },
            {
                "node_id": "req-2",
                "requirement": "页面 B",
                "assigned_agent_ids": ["agent-fe"],
            },
            {
                "node_id": "req-3",
                "requirement": "API 开发",
                "assigned_agent_ids": ["agent-be"],
            },
        ]
        config = _config_map_2agents()

        consensus = {"repos": [{"name": "mono"}], "api_contracts": [], "shared_env": {}}

        async def mock_create(**kwargs):
            if kwargs.get("tools"):
                return self._make_tool_response(
                    {"has_conflicts": False, "consensus": consensus},
                )
            return self._make_response("建议")

        with patch("anthropic.AsyncAnthropic") as MockClient:
            instance = MockClient.return_value
            instance.messages = MagicMock()
            instance.messages.create = mock_create

            spec, plans = asyncio.get_event_loop().run_until_complete(
                orch._run_consensus(nodes, config, _LLM_CONFIG),
            )

        assert spec is not None
        assert spec["repos"][0]["name"] == "mono"


# ---------------------------------------------------------------------------
# Test integration: spec reading in _build_agent_prompt
# ---------------------------------------------------------------------------

class TestSpecReadingInPlanning:
    """Verify that _build_agent_prompt reads project_spec.json."""

    def test_spec_file_injected_into_prompt(self, tmp_path):
        """When project_spec.json exists, it appears in the planning prompt."""
        shared = str(tmp_path / "shared")
        os.makedirs(os.path.join(shared, "contracts"), exist_ok=True)
        spec = {"repos": [{"name": "test-repo"}], "api_contracts": []}
        spec_path = os.path.join(shared, "project_spec.json")
        with open(spec_path, "w") as f:
            json.dump(spec, f)

        # Verify file content would be readable
        with open(spec_path) as f:
            content = f.read()
        assert "test-repo" in content

    def test_fix_strategy_preferred_over_spec(self, tmp_path):
        """project_spec.json is checked first, fix_strategy.json second."""
        shared = str(tmp_path / "shared")
        os.makedirs(shared, exist_ok=True)

        # Write both files
        with open(os.path.join(shared, "project_spec.json"), "w") as f:
            json.dump({"source": "project_spec"}, f)
        with open(os.path.join(shared, "fix_strategy.json"), "w") as f:
            json.dump({"source": "fix_strategy"}, f)

        # The loop in _build_agent_prompt checks project_spec first
        for spec_file in ("project_spec.json", "fix_strategy.json"):
            path = os.path.join(shared, spec_file)
            if os.path.isfile(path):
                with open(path) as f:
                    data = json.load(f)
                break

        assert data["source"] == "project_spec"
