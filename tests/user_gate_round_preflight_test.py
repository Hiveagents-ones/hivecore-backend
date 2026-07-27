"""Round-owned deterministic confirmation barrier behavior."""
from __future__ import annotations

import asyncio

import pytest


class _API:
    def __init__(self):
        self.calls = []

    async def mark_round_waiting_user(self, round_id, **gate):
        self.calls.append((round_id, gate))
        return {
            "status": "waiting_user",
            "gate": {
                "execution_round_id": round_id, "state": "pending", **gate,
            },
        }


class _SSE:
    def __init__(self):
        self.requests = []

    def on_user_gate_request(self, question, agent_id, task_id, request_id):
        self.requests.append((question, agent_id, task_id, request_id))


class _RestartAPI(_API):
    def __init__(self, persisted_gate):
        super().__init__()
        self.persisted_gate = persisted_gate

    async def mark_round_waiting_user(self, round_id, **gate):
        self.calls.append((round_id, gate))
        return None

    async def get_execution_round(self, _round_id):
        return {"user_gate": self.persisted_gate}


class _BlockingAPI(_API):
    def __init__(self):
        super().__init__()
        self.entered = asyncio.Event()
        self.release = asyncio.Event()

    async def mark_round_waiting_user(self, round_id, **gate):
        self.calls.append((round_id, gate))
        self.entered.set()
        await self.release.wait()
        return {
            "status": "waiting_user",
            "gate": {
                "execution_round_id": round_id, "state": "pending", **gate,
            },
        }


def _orchestrator():
    from orchestration.container_orchestrator import ContainerOrchestrator

    orchestrator = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orchestrator.execution_round_id = "round-a"
    orchestrator.requirement = "上线前必须先向我确认文案"
    orchestrator.api_client = _API()
    orchestrator.sse = _SSE()
    orchestrator._shared_dir = "/tmp"
    return orchestrator


@pytest.mark.asyncio
async def test_round_preflight_two_boards_emits_one_request_and_waits_before_execute():
    orchestrator = _orchestrator()
    board_execute_calls = []

    async def execute_board(*_args, **_kwargs):
        board_execute_calls.append(True)

    task = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)

    assert len(orchestrator.api_client.calls) == 1
    assert len(orchestrator.sse.requests) == 1
    assert board_execute_calls == []
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id,
        "answer": "yes",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate["question_digest"],
    }) is True
    gate = await task
    assert gate["request_id"] == request_id
    assert gate["answer"] == "yes"
    assert board_execute_calls == []


@pytest.mark.asyncio
async def test_round_preflight_no_returns_rejected_without_starting_boards():
    orchestrator = _orchestrator()
    task = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id,
        "answer": "no",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate["question_digest"],
    }) is True
    assert await task is None


@pytest.mark.asyncio
async def test_round_preflight_duplicate_waiters_reuse_one_complete_gate_result():
    orchestrator = _orchestrator()
    first = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)
    second = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)
    assert len(orchestrator.api_client.calls) == 1
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id,
        "answer": "yes",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate["question_digest"],
    }) is True
    first_gate, second_gate = await asyncio.gather(first, second)
    assert first_gate == second_gate
    assert first_gate["request_id"] == request_id
    assert first_gate["execution_round_id"] == "round-a"


@pytest.mark.asyncio
async def test_round_preflight_singleflight_holds_during_persist_call():
    orchestrator = _orchestrator()
    api = _BlockingAPI()
    orchestrator.api_client = api
    first = asyncio.create_task(orchestrator._await_round_preflight())
    await api.entered.wait()
    second = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)
    assert len(api.calls) == 1
    api.release.set()
    await asyncio.sleep(0)
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": orchestrator.sse.requests[0][3], "answer": "yes",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate["question_digest"],
    }) is True
    first_gate, second_gate = await asyncio.gather(first, second)
    assert first_gate == second_gate


@pytest.mark.asyncio
async def test_round_preflight_restart_reuses_persisted_request_identity():
    orchestrator = _orchestrator()
    question = "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n上线前必须先向我确认文案"
    import hashlib
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    orchestrator.api_client = _RestartAPI({
        "execution_round_id": "round-a", "scope": "round_preflight",
        "state": "pending", "question": question,
        "question_digest": digest, "request_id": "persisted-request",
        "agent_id": "orchestrator", "task_id": "round-preflight",
    })
    pending = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)
    assert orchestrator.sse.requests[0][3] == "persisted-request"
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": "persisted-request", "answer": "yes",
        "execution_round_id": "round-a", "question_digest": digest,
    }) is True
    assert (await pending)["request_id"] == "persisted-request"


def test_round_preflight_approval_token_binds_every_board_task():
    orchestrator = _orchestrator()
    gate = {
        "request_id": "req-a", "question_digest": "digest-a",
        "answer": "yes", "execution_round_id": "round-a",
    }
    boards = {
        "agent-a": [{"task_id": "a1", "metadata": {}}, {"task_id": "a2"}],
        "agent-b": [{"task_id": "b1", "metadata": {}}],
    }
    orchestrator._attach_round_preflight_approval(boards, gate)
    for tasks in boards.values():
        for item in tasks:
            metadata = item["metadata"]
            assert metadata["execution_round_id"] == "round-a"
            assert metadata["user_gate_preflight_request_id"] == "req-a"
            assert metadata["user_gate_preflight_question_digest"] == "digest-a"
            assert metadata["user_gate_preflight_approved"] == "true"


@pytest.mark.asyncio
async def test_round_dispatch_starts_two_boards_only_after_matching_yes():
    orchestrator = _orchestrator()
    dispatched = []

    async def execute_board(agent_id, tasks):
        dispatched.append((agent_id, [item["task_id"] for item in tasks]))

    boards = {
        "agent-a": [{"task_id": "a1", "metadata": {}}, {"task_id": "a2", "metadata": {}}],
        "agent-b": [{"task_id": "b1", "metadata": {}}, {"task_id": "b2", "metadata": {}}],
    }
    dispatch = asyncio.create_task(
        orchestrator._dispatch_after_round_preflight(boards, execute_board),
    )
    await asyncio.sleep(0)
    assert dispatched == []
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id, "answer": "yes",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate["question_digest"],
    }) is True
    assert await dispatch is True
    assert dispatched == [("agent-a", ["a1", "a2"]), ("agent-b", ["b1", "b2"])]


@pytest.mark.asyncio
async def test_round_dispatch_no_starts_zero_boards():
    orchestrator = _orchestrator()
    dispatched = []

    async def execute_board(agent_id, _tasks):
        dispatched.append(agent_id)

    dispatch = asyncio.create_task(orchestrator._dispatch_after_round_preflight(
        {"agent-a": [{"task_id": "a1", "metadata": {}}], "agent-b": [{"task_id": "b1", "metadata": {}}]},
        execute_board,
    ))
    await asyncio.sleep(0)
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": orchestrator.sse.requests[0][3], "answer": "no",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate["question_digest"],
    }) is True
    assert await dispatch is False
    assert dispatched == []
