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
import logging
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


def test_legacy_owner_resolves_provider_from_repo_agents():
    """A legacy endpoint owner must select its uniquely owned repo."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express", "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": {
            "paths": {
                "/api/v1/owned": {
                    "method": "GET",
                    "owner": "Agent-1",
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
    assert error.get("service") == "backend"
    assert error.get("path") == "/api/v1/owned"
    assert error.get("agents") == ["Agent-1"]


def test_openapi_operations_expand_with_x_provider_and_owner():
    """Every OpenAPI verb must retain its independently resolved provider."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express", "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": {
            "paths": {
                "/api/v1/multi": {
                    "get": {"x-provider": "backend"},
                    "post": {"owner": "Agent-1"},
                },
            },
        },
    }
    fake_exec = _make_curl_sequence([0, 22, 22])

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    assert issues == []
    errors = orch._pending_precheck_api_errors
    assert len(errors) == 2
    assert [error.get("method") for error in errors] == ["GET", "POST"]
    assert [error.get("service") for error in errors] == [
        "backend", "backend",
    ]
    assert [error.get("path") for error in errors] == [
        "/api/v1/multi", "/api/v1/multi",
    ]


def test_malformed_contract_fields_are_normalized_or_skipped(caplog):
    """Malformed fields must not crash or silently bypass API probing."""
    orch = _build_orch()
    consensus = {
        "repos": [{
            "name": "backend", "port": 8080,
            "framework": "Express", "agents": ["Agent-1"], "health": "",
        }],
        "api_contracts": [
            {
                "path": "/api/v1/default-method",
                "method": None,
                "provider": "backend",
            },
            {
                "path": "/api/v1/bad-method",
                "method": ["POST"],
                "provider": "backend",
            },
            {
                "path": "/api/v1/owner-fallback",
                "method": "GET",
                "provider": 42,
                "owner": "Agent-1",
            },
            {"path": 123, "method": "GET", "provider": "backend"},
            {"path": "   ", "method": "GET", "provider": "backend"},
            {
                "path": "/api/v1/trimmed",
                "method": " post ",
                "provider": " backend ",
            },
            {
                "path": "/api/v1/unknown-provider",
                "method": "GET",
                "provider": "missing",
            },
            "not-a-contract",
        ],
    }
    fake_exec = _make_curl_sequence([0, 22, 22, 22])
    caught = None
    logger = logging.getLogger("orchestration.container_orchestrator")
    logger.propagate = True
    logger.disabled = False
    logger.setLevel(logging.WARNING)

    with caplog.at_level(
        logging.WARNING, logger="orchestration.container_orchestrator",
    ), patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        try:
            issues = asyncio.run(
                orch._pre_acceptance_check(consensus, service_url=None),
            )
        except Exception as exc:  # regression guard: no malformed crash
            caught = exc
            issues = []

    assert caught is None
    assert issues == []
    errors = orch._pending_precheck_api_errors
    assert [error.get("path") for error in errors] == [
        "/api/v1/default-method",
        "/api/v1/owner-fallback",
        "/api/v1/trimmed",
    ]
    assert [error.get("method") for error in errors] == [
        "GET", "GET", "POST",
    ]
    assert all(error.get("service") == "backend" for error in errors)
    warning_text = "\n".join(record.message for record in caplog.records)
    assert "/api/v1/bad-method" in warning_text
    assert "/api/v1/unknown-provider" in warning_text


def test_openapi_operation_ownership_overrides_path_level(caplog):
    """Operation ownership must beat path ownership without wrong probes."""
    orch = _build_orch()
    consensus = {
        "repos": [
            {
                "name": "backend-a", "port": 8080,
                "framework": "Express", "agents": ["Agent-A"],
                "health": "",
            },
            {
                "name": "backend-b", "port": 9090,
                "framework": "Express", "agents": ["Agent-B"],
                "health": "",
            },
        ],
        "api_contracts": {
            "paths": {
                "/api/v1/layered": {
                    "provider": "backend-a",
                    "x-provider": "backend-b",
                    "get": {},
                    "post": {"owner": "Agent-B"},
                    "patch": {
                        "provider": "backend-b",
                        "owner": "Agent-A",
                    },
                },
            },
        },
    }
    return_codes = iter([0, 0, 22, 22, 22])
    calls = []

    async def fake_exec(*args, **kwargs):
        calls.append(args)
        proc = MagicMock()
        proc.returncode = next(return_codes)
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    logger = logging.getLogger("orchestration.container_orchestrator")
    logger.propagate = True
    logger.disabled = False
    logger.setLevel(logging.WARNING)

    with caplog.at_level(
        logging.WARNING, logger="orchestration.container_orchestrator",
    ), patch(
        "asyncio.create_subprocess_exec", side_effect=fake_exec,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(consensus, service_url=None),
        )

    assert issues == []
    api_urls = [
        args[-1] for args in calls
        if isinstance(args[-1], str) and "/api/" in args[-1]
    ]
    assert api_urls == [
        "http://localhost:8080/api/v1/layered",
        "http://localhost:9090/api/v1/layered",
        "http://localhost:9090/api/v1/layered",
    ]
    errors = orch._pending_precheck_api_errors
    assert [error.get("method") for error in errors] == [
        "GET", "POST", "PATCH",
    ]
    assert [error.get("service") for error in errors] == [
        "backend-a", "backend-b", "backend-b",
    ]
    warning_text = "\n".join(record.message for record in caplog.records)
    assert "ownership conflict" in warning_text
    assert "GET" in warning_text
    assert "PATCH" in warning_text
