# -*- coding: utf-8 -*-
"""v110 — PreCheck never returns env_failed; issues stashed as LLM hints."""

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch
import pytest

from orchestration.container_orchestrator import ContainerOrchestrator


def _make_orch():
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._pending_precheck_drift = []
    orch._pending_precheck_api_errors = []
    orch._pending_precheck_env_issues = []
    orch.workspace = MagicMock(repo_dir="/tmp/nowhere")
    orch._shared_dir = "/tmp/nowhere"
    orch._healthy_services = []
    orch._agent_instances = {}
    orch.sse = MagicMock()

    async def _noop(*a, **kw):
        return None
    orch._collect_agent_service_urls = _noop
    return orch


def _fake_proc(rc):
    p = MagicMock()
    p.returncode = rc
    p.communicate = AsyncMock(return_value=(b"", b""))
    return p


def test_port_unreachable_is_stashed_not_returned_as_blocking_env_failed():
    """When a service is unreachable, issues still return (caller can
    still try micro-fix), but they MUST also be stashed so LLM sees
    them even if fixer fails. This test verifies the stash side-effect."""
    orch = _make_orch()
    consensus = {
        "repos": [{"name": "backend", "port": 8000,
                   "agents": ["Agent-1"], "health": ""}],
        "api_contracts": [],
    }
    # Every curl fails → port_unreachable
    with patch(
        "asyncio.create_subprocess_exec",
        side_effect=lambda *a, **k: _return_fail(a),
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, None),
        )
    # Stash populated with the same issues list
    assert orch._pending_precheck_env_issues, (
        "port_unreachable issues must be stashed for LLM hints"
    )
    assert len(orch._pending_precheck_env_issues) >= 1


async def _return_fail(a):
    return _fake_proc(7)


def test_format_precheck_hints_accepts_env_issues():
    """v110 E helper now takes optional env_issues parameter."""
    from orchestration._acceptance import _format_precheck_hints
    env = [{
        "type": "port_unreachable",
        "message": "服务 backend 在端口 8000 不可达",
    }]
    block = _format_precheck_hints([], [], env_issues=env)
    assert "环境问题" in block or "PreCheck 拦截" in block
    assert "服务 backend 在端口 8000 不可达" in block


def test_format_precheck_hints_all_three_types():
    """Helper must render all 3 stashes when all non-empty."""
    from orchestration._acceptance import _format_precheck_hints
    drift = [{"message": "drift-x"}]
    api = [{"message": "api-x"}]
    env = [{"message": "env-x"}]
    block = _format_precheck_hints(drift, api, env_issues=env)
    assert "drift-x" in block
    assert "api-x" in block
    assert "env-x" in block


def test_format_precheck_hints_env_issues_defaults_to_empty():
    """Backward-compat: callers that don't pass env_issues still work."""
    from orchestration._acceptance import _format_precheck_hints
    block = _format_precheck_hints(
        [{"message": "drift-x"}], [],
    )
    assert "drift-x" in block


def test_run_round_never_calls_build_precheck_failed_round_result():
    """Regression guard: v110 removed the early-exit. If someone
    reintroduces `return self._build_precheck_failed_round_result(...)`
    at either call site (lines ~5507 or ~6195), this test fires."""
    import inspect
    from orchestration import container_orchestrator as co

    # Source-level assertion (simpler and less fragile than async
    # mocking of the full _run_round pipeline). If the early-exit
    # comes back, one of these line signatures will reappear.
    src = inspect.getsource(co)
    # The dead builder itself still exists for backward-compat
    # compatibility, but no caller inside _run_round or fix-round
    # paths should CALL it. A future caller would look like:
    #   return self._build_precheck_failed_round_result(...)
    # Count "return self._build_precheck_failed_round_result" and
    # assert zero.
    bad = src.count("return self._build_precheck_failed_round_result")
    assert bad == 0, (
        f"v110: found {bad} call sites reintroducing env_failed "
        "early-exit. The dead function should have zero callers."
    )
