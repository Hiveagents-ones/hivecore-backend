# -*- coding: utf-8 -*-
"""v103 #3: PreCheck drift-aware reporting."""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


def test_precheck_reports_drift_when_actual_alive_on_other_port():
    """
    consensus says backend on 8000; curl :8000 fails; but CollectURLs
    reports the service alive at 3014.  Expect port_drifted issue.
    """
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()

    consensus = {
        "repos": [{
            "name": "backend",
            "port": 8000,
            "framework": "Express",
            "agents": ["Agent-2"],
            "health": "/health",
        }],
        "api_contracts": [],
    }

    async def fake_curl_fail(*a, **kw):
        proc = MagicMock()
        proc.returncode = 7   # curl: Failed to connect
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    async def fake_collect():
        return (
            "all-services:\n"
            "  backend alive at port 3014 "
            "(http://localhost:3014/)\n"
        )

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch, "_collect_agent_service_urls", side_effect=fake_collect,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(
                consensus, service_url=None,
            ),
        )

    assert any(i["type"] == "port_drifted" for i in issues), (
        f"expected port_drifted issue, got {[i['type'] for i in issues]}"
    )
    drift = next(i for i in issues if i["type"] == "port_drifted")
    assert drift.get("declared_port") == 8000
    assert drift.get("actual_port") == 3014


def test_precheck_reports_plain_unreachable_when_nothing_alive():
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()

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
        proc.returncode = 7
        proc.communicate = AsyncMock(return_value=(b"", b""))
        return proc

    async def fake_collect_empty():
        return "all-services:\n  (none detected)\n"

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch, "_collect_agent_service_urls", side_effect=fake_collect_empty,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(
                consensus, service_url=None,
            ),
        )

    types = [i["type"] for i in issues]
    assert "port_unreachable" in types
    assert "port_drifted" not in types


def test_precheck_no_issues_when_service_on_declared_port():
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()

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

    async def fake_curl_ok(*a, **kw):
        proc = MagicMock()
        proc.returncode = 0
        proc.communicate = AsyncMock(return_value=(b"{}", b""))
        return proc

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_ok,
    ):
        issues = asyncio.run(
            orch._pre_acceptance_check(
                consensus, service_url=None,
            ),
        )

    # No port_unreachable / port_drifted for this repo
    for i in issues:
        assert i["type"] not in ("port_unreachable", "port_drifted"), (
            f"unexpected issue: {i}"
        )


def test_parse_alive_ports_from_collect_output():
    from orchestration.container_orchestrator import (
        _parse_alive_ports_from_collect_output,
    )
    text = (
        "all-services:\n"
        "  backend alive at port 3014 (http://localhost:3014/)\n"
        "  frontend alive at port 5173 (http://localhost:5173/)\n"
        "  qa (inactive)\n"
    )
    out = _parse_alive_ports_from_collect_output(text)
    assert out == {"backend": 3014, "frontend": 5173}


def test_parse_alive_ports_empty_text_returns_empty_dict():
    from orchestration.container_orchestrator import (
        _parse_alive_ports_from_collect_output,
    )
    assert _parse_alive_ports_from_collect_output("") == {}
    assert _parse_alive_ports_from_collect_output(None) == {}
