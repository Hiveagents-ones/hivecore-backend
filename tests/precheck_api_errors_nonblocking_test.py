# -*- coding: utf-8 -*-
"""v108.1 — unit tests for PreCheck api_unreachable demotion.

Background: v108.0 smoke round (project 335) looped three times on
``env_failed`` because ``_pre_acceptance_check`` flagged
``api_unreachable`` (curl returned non-2xx on ``/api/*`` routes) as
a blocking issue.  The backend process WAS running on the correct
port — one or more routes just had a code bug.  micro-fix cannot
repair code bugs, the agent returned ``success=False``, and
``env_failed`` short-circuited the LLM Acceptance phase entirely.

Fix: demote ``api_unreachable`` the same way T3 demoted
``contract_drift`` — log a warning, stash to
``self._pending_precheck_api_errors``, and do NOT append to the
blocking issues list.  ``port_unreachable`` / ``port_drifted`` /
``health_unreachable`` remain blocking (true env failures).
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


def _build_orch():
    """Construct a bare orchestrator for the PreCheck path only."""
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock(repo_dir="/nonexistent")
    orch.sse = MagicMock()
    orch._healthy_services = []
    return orch


def _make_curl_sequence(return_codes):
    """Yield successive ``MagicMock`` procs with the given rc sequence.

    Once the sequence is exhausted, every further call returns rc=0.
    """
    it = iter(return_codes)

    async def fake_exec(*a, **kw):
        try:
            rc = next(it)
        except StopIteration:
            rc = 0
        proc = MagicMock()
        proc.returncode = rc
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    return fake_exec


def test_api_unreachable_not_in_issues():
    """/api/* non-2xx must NOT produce a blocking issue."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express",
            "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": [
            {"path": "/api/v1/foo", "method": "GET",
             "provider": "backend"},
        ],
    }
    # 1st curl is the port-root probe → 0 (service reachable)
    # 2nd curl is the contract probe → 22 (HTTP 4xx/5xx)
    fake_exec = _make_curl_sequence([0, 22])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    assert all(
        i.get("type") != "api_unreachable" for i in issues
    ), (
        "api_unreachable must be demoted; "
        f"got blocking issues={issues!r}"
    )


def test_api_unreachable_stashed_on_instance():
    """Demoted api errors must land on _pending_precheck_api_errors."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express",
            "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": [
            {"path": "/api/v1/foo", "method": "GET",
             "provider": "backend"},
        ],
    }
    fake_exec = _make_curl_sequence([0, 22])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    stash = getattr(orch, "_pending_precheck_api_errors", None)
    assert stash is not None, (
        "_pending_precheck_api_errors attribute must exist after "
        "_pre_acceptance_check runs"
    )
    assert len(stash) == 1, (
        f"expected 1 api error stashed, got {stash!r}"
    )
    entry = stash[0]
    assert entry.get("type") == "api_unreachable"
    assert entry.get("path") == "/api/v1/foo"
    msg = entry.get("message", "")
    assert "/api/v1/foo" in msg, (
        f"message must mention path; got {msg!r}"
    )
    assert "backend" in msg, (
        f"message must mention provider service; got {msg!r}"
    )


def test_port_unreachable_still_blocks():
    """port_unreachable remains blocking — the env safety net."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express",
            "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": [],  # keep this test focused on port failure
    }
    # Port-root probe fails with rc=7 (curl: failed to connect).
    fake_exec = _make_curl_sequence([7])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ), patch.object(
        orch,
        "_collect_agent_service_urls",
        new=AsyncMock(return_value=None),
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    types = [i.get("type") for i in issues]
    assert (
        "port_unreachable" in types or "port_drifted" in types
    ), (
        "port failure must still block; got types="
        f"{types!r}, issues={issues!r}"
    )


def test_no_errors_empty_stash():
    """All curls OK → stash is empty list AND no api_unreachable."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express",
            "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": [
            {"path": "/api/v1/foo", "method": "GET",
             "provider": "backend"},
        ],
    }
    # Every curl returns 0.
    fake_exec = _make_curl_sequence([0, 0])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    assert orch._pending_precheck_api_errors == [], (
        "stash must be an empty list when no api errors occurred; "
        f"got {orch._pending_precheck_api_errors!r}"
    )
    assert all(
        i.get("type") != "api_unreachable" for i in issues
    ), (
        f"no api_unreachable should be in issues; got {issues!r}"
    )


def test_legacy_empty_paths_survives_initial_and_rerun_precheck():
    """A remembered ``{"paths": {}}`` contract must stay a no-API spec."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "frontend", "port": 5173,
            "framework": "Vite", "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": {"paths": {}},
    }
    fake_exec = _make_curl_sequence([0, 0])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        initial_issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )
        rerun_issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    assert initial_issues == []
    assert rerun_issues == []
    assert orch._pending_precheck_api_errors == []


def test_legacy_paths_contract_is_probed_like_current_list_shape():
    """Legacy path metadata must retain its method/provider semantics."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express", "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": {
            "paths": {
                "/api/v1/legacy": {
                    "method": "POST",
                    "provider": "backend",
                },
            },
        },
    }
    fake_exec = _make_curl_sequence([0, 22])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    assert issues == []
    assert len(orch._pending_precheck_api_errors) == 1
    error = orch._pending_precheck_api_errors[0]
    assert error.get("type") == "api_unreachable"
    assert error.get("service") == "backend"
    assert error.get("path") == "/api/v1/legacy"
    assert error.get("method") == "POST"
    assert error.get("port") == 8080
    assert error.get("agents") == ["Agent-1"]
