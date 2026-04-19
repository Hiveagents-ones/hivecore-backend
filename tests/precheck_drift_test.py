# -*- coding: utf-8 -*-
"""v103 #3: PreCheck drift-aware reporting.

Production source of truth is ``self._healthy_services``, a
structured ``list[dict]`` populated by CollectURLs with entries like
``{"name": "backend", "port": 3014, "url": "http://localhost:3014"}``.
``_collect_agent_service_urls()`` itself returns a primary URL
string (or None), not a text summary — we only call it to refresh
the attribute, then read the attribute.
"""
import asyncio
from unittest.mock import AsyncMock, MagicMock, patch


def test_precheck_reports_drift_when_actual_alive_on_other_port():
    """
    consensus says backend on 8000; curl :8000 fails; but
    _healthy_services reports the service alive at 3014.
    Expect port_drifted issue.
    """
    from orchestration.container_orchestrator import (
        ContainerOrchestrator,
    )

    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._agent_instances = {}
    orch.workspace = MagicMock()
    orch.sse = MagicMock()
    orch._healthy_services = [
        {
            "name": "backend",
            "port": 3014,
            "url": "http://localhost:3014",
        },
    ]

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

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch,
        "_collect_agent_service_urls",
        new=AsyncMock(return_value=None),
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
    orch._healthy_services = []  # nothing alive anywhere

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

    with patch(
        "asyncio.create_subprocess_exec", side_effect=fake_curl_fail,
    ), patch.object(
        orch,
        "_collect_agent_service_urls",
        new=AsyncMock(return_value=None),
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
    orch._healthy_services = [
        {
            "name": "backend",
            "port": 8000,
            "url": "http://localhost:8000",
        },
    ]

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


def test_alive_ports_from_healthy_services_structured():
    """Direct helper: list of dicts with explicit 'port' key."""
    from orchestration.container_orchestrator import (
        _alive_ports_from_healthy_services,
    )
    healthy = [
        {"name": "backend", "port": 3014,
         "url": "http://localhost:3014"},
        {"name": "frontend", "port": 5173,
         "url": "http://localhost:5173"},
    ]
    assert _alive_ports_from_healthy_services(healthy) == {
        "backend": 3014,
        "frontend": 5173,
    }


def test_alive_ports_from_healthy_services_empty_or_none():
    from orchestration.container_orchestrator import (
        _alive_ports_from_healthy_services,
    )
    assert _alive_ports_from_healthy_services([]) == {}
    assert _alive_ports_from_healthy_services(None) == {}


def test_alive_ports_from_healthy_services_legacy_url_only():
    """Legacy entries without explicit 'port' key: fall back to
    parsing the 'url' field so older recorded services still work."""
    from orchestration.container_orchestrator import (
        _alive_ports_from_healthy_services,
    )
    healthy = [
        {"name": "backend", "url": "http://localhost:3014"},
        {"name": "frontend", "url": "http://localhost:5173/"},
    ]
    assert _alive_ports_from_healthy_services(healthy) == {
        "backend": 3014,
        "frontend": 5173,
    }


def test_alive_ports_from_healthy_services_skips_garbage():
    from orchestration.container_orchestrator import (
        _alive_ports_from_healthy_services,
    )
    healthy = [
        "not a dict",
        {"name": "", "port": 1234},           # empty name
        {"port": 1234},                        # missing name
        {"name": "ok", "port": 9090},          # valid
        {"name": "nou", "url": "not-a-url"},   # no port in url
    ]
    assert _alive_ports_from_healthy_services(healthy) == {"ok": 9090}
