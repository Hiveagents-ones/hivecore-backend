"""Runtime gate scanner only exposes a gate after backend CAS persistence."""
from __future__ import annotations

import asyncio
import hashlib
from types import SimpleNamespace

import pytest


@pytest.mark.asyncio
async def test_runtime_scan_retries_conflict_before_emitting_or_auditing(
    monkeypatch,
):
    """A 409/transport miss must not create a ghost card or poison seen."""
    from orchestration import container_orchestrator as module
    from orchestration.container_orchestrator import ContainerOrchestrator

    question = "是否允许继续发布？"
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    board = {
        "tasks": [{
            "task_id": "task-1",
            "status": "blocked",
            "metadata": {
                "user_gate_question": question,
                "user_gate_request_id": "runtime-1",
                "user_gate_question_digest": digest,
            },
        }],
    }
    calls = {"mark": 0, "sse": [], "audit": []}

    class _API:
        async def mark_round_waiting_user(self, _round_id, **kwargs):
            calls["mark"] += 1
            if calls["mark"] == 1:
                return None
            return {
                "status": "waiting_user",
                "gate": {
                    "execution_round_id": "round-1",
                    "request_id": "runtime-1",
                    "scope": "task_runtime",
                    "question_digest": digest,
                    **kwargs,
                },
            }

    class _Executor:
        async def get_agent_taskboard(self, _url):
            return board

    class _SSE:
        def on_user_gate_request(self, *args):
            calls["sse"].append(args)

    orchestrator = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orchestrator.execution_round_id = "round-1"
    orchestrator._agent_instances = {"agent-a": SimpleNamespace(url="http://a")}
    orchestrator.api_client = _API()
    orchestrator.executor = _Executor()
    orchestrator.sse = _SSE()
    orchestrator._append_user_gate_log = calls["audit"].append

    original_sleep = asyncio.sleep
    sleep_calls = 0

    async def _scan_sleep(_seconds):
        nonlocal sleep_calls
        sleep_calls += 1
        if sleep_calls >= 3:
            raise asyncio.CancelledError
        await original_sleep(0)

    monkeypatch.setattr(module.asyncio, "sleep", _scan_sleep)
    with pytest.raises(asyncio.CancelledError):
        await orchestrator._user_gate_scan_loop()

    assert calls["mark"] == 2
    assert len(calls["sse"]) == 1
    assert len(calls["audit"]) == 1
    assert calls["audit"][0]["request_id"] == "runtime-1"
