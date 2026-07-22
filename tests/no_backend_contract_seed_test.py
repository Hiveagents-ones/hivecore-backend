"""Tests for the phantom-owner api_spec seeding guard.

When a plan produces no ``code-backend`` agent (pure doc / content /
frontend-only projects), ``_generate_and_persist_contract`` must NOT
invoke the ArchitectAgent nor seed any endpoints. Seeding endpoints
owned by a non-existent ``backend-agent`` strands every endpoint at
``status='claimed'``, which the peer-comm acceptance gate reads as an
unverified backend and forces api_score to 0 — an unreachable 0.9
threshold for projects that have no backend at all.

Covered:
- (a) no code-backend agent → architect not called, empty skeleton written
- (b) code-backend agent present → architect called, endpoints seeded
      with owner=<backend agent_id> (unchanged behaviour)
"""
import asyncio
import json
import sys
import types

import pytest

from orchestration.container_orchestrator import ContainerOrchestrator


def _bare_orchestrator(shared_dir: str) -> ContainerOrchestrator:
    """Build a ContainerOrchestrator skipping its heavy ``__init__``.

    Args:
        shared_dir (`str`):
            Directory used as ``self._shared_dir`` (contracts land under
            ``<shared_dir>/contracts/api_spec.json``).

    Returns:
        `ContainerOrchestrator`:
            An instance with only the attributes the contract-seeding
            method reads populated.
    """
    orch = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orch._shared_dir = shared_dir
    orch.config = {"llm_config": {}}
    orch.project_id = "test-project"
    return orch


def _install_fake_architect(monkeypatch, calls, endpoints):
    """Install fake ArchitectAgent / model / memory modules.

    Records every ArchitectAgent instantiation in ``calls`` and makes
    ``generate_contract`` return a message whose metadata carries the
    supplied ``endpoints`` list.
    """
    architect_mod = types.ModuleType("hivecore_core.ones.architect_agent")

    class _FakeMsg:
        def __init__(self, contract):
            self.metadata = {"contract": contract}

    class _FakeArchitect:
        def __init__(self, *args, **kwargs):
            calls.append(kwargs)

        async def generate_contract(self, requirements):
            return _FakeMsg({"api_endpoints": endpoints, "data_models": []})

    architect_mod.ArchitectAgent = _FakeArchitect

    memory_mod = types.ModuleType("hivecore_core.ones.memory")
    memory_mod.MemoryPool = lambda *a, **k: object()

    model_mod = types.ModuleType("agentscope.model._anthropic_model")
    model_mod.AnthropicChatModel = lambda *a, **k: object()

    monkeypatch.setitem(
        sys.modules, "hivecore_core.ones.architect_agent", architect_mod,
    )
    monkeypatch.setitem(sys.modules, "hivecore_core.ones.memory", memory_mod)
    monkeypatch.setitem(
        sys.modules, "agentscope.model._anthropic_model", model_mod,
    )


def test_no_backend_agent_skips_seeding(tmp_path, monkeypatch):
    """(a) No code-backend agent → no architect call, empty skeleton."""
    orch = _bare_orchestrator(str(tmp_path))
    calls: list = []
    _install_fake_architect(monkeypatch, calls, endpoints=[
        {"path": "/api/items", "methods": ["GET"]},
    ])

    agent_configs = [
        {"agent_id": "writer-1", "template": "code-frontend"},
        {"agent_id": "doc-1", "template": "design"},
    ]

    asyncio.run(orch._generate_and_persist_contract(
        requirements=[{"id": "1", "content": "write docs"}],
        agent_configs=agent_configs,
    ))

    # Architect must never be constructed on the no-backend path.
    assert calls == []

    spec_path = tmp_path / "contracts" / "api_spec.json"
    assert spec_path.exists()
    spec = json.loads(spec_path.read_text())
    assert spec == {"paths": {}}


def test_backend_agent_seeds_endpoints(tmp_path, monkeypatch):
    """(b) code-backend agent present → architect called, endpoints seeded."""
    orch = _bare_orchestrator(str(tmp_path))
    calls: list = []
    _install_fake_architect(monkeypatch, calls, endpoints=[
        {"path": "/api/items", "methods": ["POST"],
         "description": "create item"},
    ])

    agent_configs = [
        {"agent_id": "fe-1", "template": "code-frontend"},
        {"agent_id": "be-1", "template": "code-backend"},
    ]

    asyncio.run(orch._generate_and_persist_contract(
        requirements=[{"id": "1", "content": "build api"}],
        agent_configs=agent_configs,
    ))

    # Architect must be invoked exactly once when a backend agent exists.
    assert len(calls) == 1

    spec_path = tmp_path / "contracts" / "api_spec.json"
    assert spec_path.exists()
    spec = json.loads(spec_path.read_text())
    paths = spec["paths"]
    assert "/api/items" in paths
    ep = paths["/api/items"]
    assert ep["status"] == "claimed"
    assert ep["owner"] == "be-1"
    assert ep["method"] == "POST"


def _install_counting_architect(monkeypatch, gen_calls, endpoints):
    """Like ``_install_fake_architect`` but records every
    ``generate_contract`` call in ``gen_calls`` so retry behaviour can
    be asserted."""
    architect_mod = types.ModuleType("hivecore_core.ones.architect_agent")

    class _FakeMsg:
        def __init__(self, contract):
            self.metadata = {"contract": contract}

    class _FakeArchitect:
        def __init__(self, *args, **kwargs):
            pass

        async def generate_contract(self, requirements):
            gen_calls.append(1)
            return _FakeMsg({"api_endpoints": endpoints, "data_models": []})

    architect_mod.ArchitectAgent = _FakeArchitect

    memory_mod = types.ModuleType("hivecore_core.ones.memory")
    memory_mod.MemoryPool = lambda *a, **k: object()

    model_mod = types.ModuleType("agentscope.model._anthropic_model")
    model_mod.AnthropicChatModel = lambda *a, **k: object()

    monkeypatch.setitem(
        sys.modules, "hivecore_core.ones.architect_agent", architect_mod,
    )
    monkeypatch.setitem(sys.modules, "hivecore_core.ones.memory", memory_mod)
    monkeypatch.setitem(
        sys.modules, "agentscope.model._anthropic_model", model_mod,
    )


def test_backend_agent_empty_endpoints_retries_then_defers(tmp_path, monkeypatch):
    """问题B: backend agent present but architect yields 0 endpoints →
    retry once (2 calls total), then write NO skeleton (defer to /verify).

    Regression guard for round 83981bf5 where architect produced 0
    endpoints and an empty {"paths": {}} skeleton was seeded, letting the
    completion gate pass trivially and the api component get stripped.
    """
    orch = _bare_orchestrator(str(tmp_path))
    gen_calls: list = []
    _install_counting_architect(monkeypatch, gen_calls, endpoints=[])

    agent_configs = [
        {"agent_id": "fe-1", "template": "code-frontend"},
        {"agent_id": "be-1", "template": "code-backend"},
    ]

    asyncio.run(orch._generate_and_persist_contract(
        requirements=[{"id": "1", "content": "build api"}],
        agent_configs=agent_configs,
    ))

    # Retried exactly once (two attempts) before giving up.
    assert len(gen_calls) == 2

    # No skeleton written — the file must be absent so the backend agent
    # publishes the real contract via /verify.
    spec_path = tmp_path / "contracts" / "api_spec.json"
    assert not spec_path.exists()


def test_backend_agent_empty_then_no_retry_needed_when_populated(
    tmp_path, monkeypatch,
):
    """问题B: architect yields endpoints on the first call → no retry."""
    orch = _bare_orchestrator(str(tmp_path))
    gen_calls: list = []
    _install_counting_architect(monkeypatch, gen_calls, endpoints=[
        {"path": "/api/items", "methods": ["GET"]},
    ])

    agent_configs = [
        {"agent_id": "be-1", "template": "code-backend"},
    ]

    asyncio.run(orch._generate_and_persist_contract(
        requirements=[{"id": "1", "content": "build api"}],
        agent_configs=agent_configs,
    ))

    # Populated on first attempt → no retry.
    assert len(gen_calls) == 1
    spec_path = tmp_path / "contracts" / "api_spec.json"
    assert spec_path.exists()


def _install_capturing_architect(monkeypatch, captured, endpoints):
    """Fake ArchitectAgent recording the requirements list handed to
    ``generate_contract`` so the tail-anchor injection can be asserted."""
    architect_mod = types.ModuleType("hivecore_core.ones.architect_agent")

    class _FakeMsg:
        def __init__(self, contract):
            self.metadata = {"contract": contract}

    class _FakeArchitect:
        def __init__(self, *args, **kwargs):
            pass

        async def generate_contract(self, requirements):
            captured.append(requirements)
            return _FakeMsg({"api_endpoints": endpoints, "data_models": []})

    architect_mod.ArchitectAgent = _FakeArchitect

    memory_mod = types.ModuleType("hivecore_core.ones.memory")
    memory_mod.MemoryPool = lambda *a, **k: object()

    model_mod = types.ModuleType("agentscope.model._anthropic_model")
    model_mod.AnthropicChatModel = lambda *a, **k: object()

    monkeypatch.setitem(
        sys.modules, "hivecore_core.ones.architect_agent", architect_mod,
    )
    monkeypatch.setitem(sys.modules, "hivecore_core.ones.memory", memory_mod)
    monkeypatch.setitem(
        sys.modules, "agentscope.model._anthropic_model", model_mod,
    )


def test_architect_receives_tail_anchor_as_last_requirement(
    tmp_path, monkeypatch,
):
    """问题2: the anti-drift tail anchor is appended as the final
    requirement handed to the architect, without mutating the caller's
    original list."""
    from orchestration.container_orchestrator import _ARCHITECT_TAIL_ANCHOR

    orch = _bare_orchestrator(str(tmp_path))
    captured: list = []
    _install_capturing_architect(monkeypatch, captured, endpoints=[
        {"path": "/api/items", "methods": ["GET"]},
    ])

    original_reqs = [{"id": "1", "content": "build api"}]
    asyncio.run(orch._generate_and_persist_contract(
        requirements=original_reqs,
        agent_configs=[{"agent_id": "be-1", "template": "code-backend"}],
    ))

    assert len(captured) == 1
    passed = captured[0]
    # Anchor is the final entry and carries the hard output constraint.
    assert passed[-1] == _ARCHITECT_TAIL_ANCHOR
    assert passed[-1]["id"] == "__contract_output_anchor__"
    assert "api_endpoints" in passed[-1]["description"]
    # Original user requirements preserved and unmutated.
    assert passed[:-1] == original_reqs
    assert original_reqs == [{"id": "1", "content": "build api"}]


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-v"]))
