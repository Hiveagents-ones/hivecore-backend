# -*- coding: utf-8 -*-
"""TDD companion tests for v105 P5.14 WARN-proceed audit upgrades.

Each test asserts the NEW hard-stop behavior of a warning site that
previously silently degraded.  See
``docs/superpowers/audits/2026-04-19-warning-audit.md`` for the full
inventory.
"""
from __future__ import annotations

import asyncio
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest


def _make_orchestrator(shared_dir: str | None = None):
    """Light-weight orchestrator stub matching tests/test_consensus.py."""
    from orchestration.container_orchestrator import ContainerOrchestrator

    obj = object.__new__(ContainerOrchestrator)
    obj.config = {"_incremental_round": False, "acceptance_feedback": None}
    obj.requirement = "任意需求"
    obj._shared_dir = shared_dir or tempfile.mkdtemp()
    obj.sse = MagicMock()
    obj.sse.on_progress = MagicMock()
    obj.sse.on_collaboration = MagicMock()
    for sub in ("contracts", "messages"):
        os.makedirs(os.path.join(obj._shared_dir, sub), exist_ok=True)
    return obj


def _work_nodes_2agents():
    return [
        {
            "node_id": "req-fe",
            "requirement": "实现前端",
            "assigned_agent_ids": ["agent-fe"],
            "metadata": {"agent_name": "前端工程师"},
        },
        {
            "node_id": "req-be",
            "requirement": "实现后端",
            "assigned_agent_ids": ["agent-be"],
            "metadata": {"agent_name": "后端工程师"},
        },
    ]


def _config_map_2agents():
    return {
        "agent-fe": {"agent_id": "agent-fe", "role": "前端"},
        "agent-be": {"agent_id": "agent-be", "role": "后端"},
    }


# ---------------------------------------------------------------------
# Upgrade 1: _run_consensus — incomplete LLM config must HARD_STOP
# ---------------------------------------------------------------------
# Before: logger.warning + return (None, None) silently skipped
#   consensus planning, leaving fix/execute rounds to run without
#   coordinated file-ownership, coordinated contracts, or plans.
# After: logger.error + raise RuntimeError — the round dies loudly so
#   operators notice the missing secret / env var rather than shipping
#   a degraded run with no team coordination.

class TestConsensusHardStopOnMissingConfig:
    """v105 P5.14 — consensus must fail fast when LLM config is absent."""

    @pytest.fixture()
    def orch(self, tmp_path):
        shared = str(tmp_path / "shared")
        os.makedirs(os.path.join(shared, "contracts"), exist_ok=True)
        os.makedirs(os.path.join(shared, "messages"), exist_ok=True)
        return _make_orchestrator(shared_dir=shared)

    def _run(self, orch, llm_config):
        # Use a fresh loop per call — avoids cross-test leakage when this
        # module is collected alongside other tests that also poke the
        # default event loop (pytest-asyncio STRICT mode does not auto-
        # create one for non-async tests).
        loop = asyncio.new_event_loop()
        try:
            return loop.run_until_complete(
                orch._run_consensus(
                    _work_nodes_2agents(),
                    _config_map_2agents(),
                    llm_config,
                ),
            )
        finally:
            loop.close()

    def test_missing_base_url_raises(self, orch):
        with pytest.raises(RuntimeError, match="Consensus"):
            self._run(
                orch,
                {
                    "anthropic_base_url": "",
                    "anthropic_api_key": "sk-x",
                    "model": "m",
                },
            )

    def test_missing_api_key_raises(self, orch):
        with pytest.raises(RuntimeError, match="Consensus"):
            self._run(
                orch,
                {
                    "anthropic_base_url": "https://a",
                    "anthropic_api_key": "",
                    "model": "m",
                },
            )

    def test_missing_model_raises(self, orch):
        with pytest.raises(RuntimeError, match="Consensus"):
            self._run(
                orch,
                {
                    "anthropic_base_url": "https://a",
                    "anthropic_api_key": "sk-x",
                    "model": "",
                },
            )

    def test_single_node_no_longer_short_circuits(self, orch):
        """P-G.5 方案 C: the ``len(work_nodes) < 2`` short-circuit has
        been removed so single-node / single-agent rounds can still
        produce a plan via _run_consensus R4. With missing config the
        hard-stop in the config check now fires uniformly, regardless
        of work_node count — matching the multi-agent path.
        """
        loop = asyncio.new_event_loop()
        try:
            with pytest.raises(RuntimeError, match="Consensus"):
                loop.run_until_complete(
                    orch._run_consensus(
                        [_work_nodes_2agents()[0]],
                        _config_map_2agents(),
                        {
                            "anthropic_base_url": "",
                            "anthropic_api_key": "",
                            "model": "",
                        },
                    ),
                )
        finally:
            loop.close()
