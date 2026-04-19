# -*- coding: utf-8 -*-
"""v108 T3 — contract drift is demoted from blocking PreCheck issue
to non-blocking acceptance feedback.

Background: v107.0 smoke round death-looped because
``_pre_acceptance_check`` returned ``contract_drift`` issues,
``_send_precheck_fixes`` could not resolve them (R1 7->7, R2 6->6),
the caller tripped ``env_failed`` early exit, and every round scored
0 without the LLM ever judging the real code.  This test pins the
fix: drift alone must never appear in the returned blocking-issues
list; instead it is stashed on the orchestrator for the acceptance
phase to surface as recommendations/feedback.
"""
import asyncio
import os
import tempfile
import textwrap
from unittest.mock import AsyncMock, MagicMock, patch


def _make_frontend_tree(base: str, files: dict[str, str]) -> None:
    for rel, content in files.items():
        path = os.path.join(base, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            f.write(content)


def _build_orch_with_repos(repos_dir: str):
    """Construct a bare orchestrator wired to a temp repos dir."""
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    workspace = MagicMock()
    workspace.repo_dir = repos_dir
    orch.workspace = workspace
    orch.sse = MagicMock()
    orch._healthy_services = [
        {
            "name": "backend",
            "port": 8000,
            "url": "http://localhost:8000",
        },
    ]
    return orch


def test_contract_drift_becomes_feedback_not_env_failed():
    """Services reachable + 7 contract_drift URLs → PreCheck must
    return an empty blocking-issues list (so the caller does NOT
    trip env_failed) and stash the 7 drift entries on
    ``self._pending_precheck_drift`` for acceptance to surface."""
    with tempfile.TemporaryDirectory() as repos:
        _make_frontend_tree(repos, {
            "frontend/src/api.ts": textwrap.dedent(
                """\
                fetch('/api/undeclared/a');
                fetch('/api/undeclared/b');
                fetch('/api/undeclared/c');
                fetch('/api/undeclared/d');
                fetch('/api/undeclared/e');
                fetch('/api/undeclared/f');
                fetch('/api/undeclared/g');
                """,
            ),
        })
        orch = _build_orch_with_repos(repos)
        consensus = {
            "repos": [{
                "name": "backend",
                "port": 8000,
                "framework": "Express",
                "agents": ["Agent-2"],
                "health": "",
            }],
            "api_contracts": [],  # nothing declared → all 7 drift
        }

        async def fake_curl_ok(*a, **kw):
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate = AsyncMock(return_value=(b"{}", b""))
            return proc

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=fake_curl_ok,
        ):
            issues = asyncio.run(
                orch._pre_acceptance_check(
                    consensus, service_url=None,
                ),
            )

    # Blocking-issues list must NOT contain contract_drift entries.
    assert all(
        i.get("type") != "contract_drift" for i in issues
    ), (
        "contract_drift must be demoted to feedback; "
        f"got blocking issues={issues!r}"
    )
    # No other blocking issue should exist in this fixture either
    # (service is 'reachable' via fake curl_ok).
    assert issues == [], (
        f"expected empty blocking issues, got {issues!r}"
    )

    # Drift must be stashed on the orchestrator for acceptance.
    pending = getattr(orch, "_pending_precheck_drift", None)
    assert pending is not None, (
        "_pending_precheck_drift attribute must exist after "
        "_pre_acceptance_check runs"
    )
    assert len(pending) == 7, (
        f"expected 7 drift feedback items, got {len(pending)}"
    )
    assert all(
        f.get("type") == "contract_drift" for f in pending
    ), (
        "all pending drift entries must carry type=contract_drift"
    )


def test_drift_alone_does_not_trigger_precheck_fail_early():
    """End-to-end: mimic the caller's decision branch.

    The caller checks ``if _pre_issues and self._agent_instances``
    before dispatching micro-fix / env_failed.  With drift demoted,
    a round whose ONLY findings are contract_drift must pass the
    gate without engaging the fix / env_failed machinery.
    """
    with tempfile.TemporaryDirectory() as repos:
        _make_frontend_tree(repos, {
            "frontend/src/api.ts": (
                "fetch('/api/x/one');\n"
                "fetch('/api/x/two');\n"
            ),
        })
        orch = _build_orch_with_repos(repos)
        # Simulate sidecars being present (so the original code would
        # have engaged micro-fix); test still passes because drift is
        # no longer in the returned list.
        orch._agent_instances = {"Agent-1": MagicMock()}

        consensus = {
            "repos": [{
                "name": "backend", "port": 8000,
                "framework": "Express",
                "agents": ["Agent-1"], "health": "",
            }],
            "api_contracts": [],
        }

        async def fake_curl_ok(*a, **kw):
            proc = MagicMock()
            proc.returncode = 0
            proc.communicate = AsyncMock(return_value=(b"{}", b""))
            return proc

        with patch(
            "asyncio.create_subprocess_exec",
            side_effect=fake_curl_ok,
        ):
            issues = asyncio.run(
                orch._pre_acceptance_check(consensus, None),
            )

    # Caller's gate: `if _pre_issues and self._agent_instances`.
    # With drift demoted and services reachable, `issues` is empty
    # → gate is false → no micro-fix → no env_failed.
    trigger_micro_fix = bool(issues) and bool(orch._agent_instances)
    assert trigger_micro_fix is False, (
        "drift alone must not arm the micro-fix / env_failed path"
    )
    # Drift is still surfaced — just via the stash, not the blocking
    # return value.
    assert len(orch._pending_precheck_drift) == 2


def test_real_blocking_issue_still_triggers_env_failed_path():
    """Regression guard: genuine env issues (port_unreachable,
    health_unreachable) must STILL populate the returned list so
    the caller's env_failed short-circuit can fire. Code-quality
    issues (contract_drift, api_unreachable) are demoted to
    non-blocking stashes after v108 T3 / v108.1.
    """
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.workspace.repo_dir = "/nonexistent"  # no frontend tree
    orch.sse = MagicMock()
    orch._healthy_services = []

    consensus = {
        "repos": [{
            "name": "backend",
            "port": 8000,
            "framework": "Express",
            "agents": ["Agent-2"],
            "health": "",
        }],
        "api_contracts": [],
    }

    async def fake_curl_fail(*a, **kw):
        proc = MagicMock()
        proc.returncode = 7  # curl: Failed to connect
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch,
        "_collect_agent_service_urls",
        new=AsyncMock(return_value=None),
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, None),
        )

    types = [i.get("type") for i in issues]
    assert "port_unreachable" in types, (
        f"port_unreachable must still be returned; got {types}"
    )
