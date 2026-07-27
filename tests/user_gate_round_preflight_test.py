"""Round-owned deterministic confirmation barrier behavior."""
from __future__ import annotations

import asyncio
import hashlib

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


class _HistoryAPI(_API):
    def __init__(self, history):
        super().__init__()
        self.history = history

    async def get_execution_round(self, _round_id):
        return {"user_gate_history": self.history}


class _PollingHistoryAPI(_API):
    def __init__(self, history):
        super().__init__()
        self.history = history
        self.reads = 0

    async def mark_round_waiting_user(self, round_id, **gate):
        response = await super().mark_round_waiting_user(round_id, **gate)
        self.history[0]["request_id"] = gate["request_id"]
        return response

    async def get_execution_round(self, _round_id):
        self.reads += 1
        if self.reads == 1:
            return {}
        return {"user_gate_history": self.history}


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


@pytest.mark.asyncio
async def test_round_preflight_restart_recovers_persisted_yes_without_new_gate():
    """A Redis-lost reply is recovered from immutable backend history."""
    orchestrator = _orchestrator()
    question = (
        "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n"
        "上线前必须先向我确认文案"
    )
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    orchestrator.api_client = _HistoryAPI([{
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "request_id": "persisted-yes",
        "question_digest": digest,
        "answer": "yes",
        "state": "approved",
    }])

    gate = await asyncio.wait_for(
        orchestrator._await_round_preflight(), timeout=0.2,
    )

    assert gate["request_id"] == "persisted-yes"
    assert gate["answer"] == "yes"
    assert orchestrator.api_client.calls == []
    assert orchestrator.sse.requests == []


@pytest.mark.asyncio
async def test_round_preflight_waiter_polls_durable_yes_after_lost_redis_reply():
    """The active waiter must not depend forever on one Redis delivery."""
    orchestrator = _orchestrator()
    question = (
        "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n"
        "上线前必须先向我确认文案"
    )
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    orchestrator.config = {"user_gate_history_poll_seconds": 0.01}
    orchestrator.api_client = _PollingHistoryAPI([{
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "request_id": "",
        "question_digest": digest,
        "answer": "yes",
        "state": "approved",
    }])

    gate = await asyncio.wait_for(
        orchestrator._await_round_preflight(), timeout=0.2,
    )

    request_id = orchestrator.api_client.calls[0][1]["request_id"]
    assert gate["request_id"] == request_id
    assert gate["answer"] == "yes"
    assert len(orchestrator.api_client.calls) == 1
    assert orchestrator.sse.requests[0][3] == request_id


@pytest.mark.asyncio
async def test_cancelling_preflight_cancels_shared_result_without_exception():
    """An aborted round must not leave an unobserved future exception."""
    orchestrator = _orchestrator()
    pending = asyncio.create_task(orchestrator._await_round_preflight())
    await asyncio.sleep(0)

    pending.cancel()
    with pytest.raises(asyncio.CancelledError):
        await pending

    assert orchestrator._round_preflight_result.cancelled()


@pytest.mark.asyncio
async def test_cancelling_task_graph_stops_preflight_watcher(tmp_path):
    """Cancelling before a user reply must close the central subscription."""
    from hivecore_core.ones.task_board import ProjectTaskBoard

    orchestrator = _orchestrator()
    emitted = asyncio.Event()
    watcher_stopped = asyncio.Event()

    class _GateSSE(_SSE):
        def on_user_gate_request(self, *args):
            super().on_user_gate_request(*args)
            emitted.set()

    async def _watcher():
        try:
            await asyncio.Event().wait()
        finally:
            watcher_stopped.set()

    orchestrator.sse = _GateSSE()
    orchestrator.config = {}
    orchestrator._shared_dir = str(tmp_path)
    orchestrator.task_board = ProjectTaskBoard(project_id="project-a")
    orchestrator._user_gate_watcher = _watcher
    running = asyncio.create_task(
        orchestrator._execute_task_graph(
            {"nodes": [], "node_dependencies": {}}, [], {},
        ),
    )
    await asyncio.wait_for(emitted.wait(), timeout=0.2)
    running.cancel()
    with pytest.raises(asyncio.CancelledError):
        await running
    await asyncio.wait_for(watcher_stopped.wait(), timeout=0.2)


class _TaskGraphSSE(_SSE):
    """Minimal real task-graph SSE surface for watcher lifetime tests."""

    def _resolve_name(self, role):
        return role

    def on_topology_init(self, *_args, **_kwargs):
        return None

    def on_progress(self, *_args, **_kwargs):
        return None


def _approved_task_graph_orchestrator(tmp_path):
    """Build a task-graph harness whose central gate is already approved."""
    from hivecore_core.ones.task_board import ProjectTaskBoard

    orchestrator = _orchestrator()
    orchestrator.sse = _TaskGraphSSE()
    orchestrator.config = {
        "enable_planning": False,
    }
    orchestrator._shared_dir = str(tmp_path / "shared")
    orchestrator._current_round = 1
    orchestrator.max_rounds = 3
    orchestrator._use_delivery_repo = False
    orchestrator._sidecar_mode = False
    orchestrator._agent_instances = {}
    orchestrator._task_dispatch_cache = {}
    orchestrator._subtask_to_reqs = {}
    orchestrator._req_to_subtasks = {}
    orchestrator.task_board = ProjectTaskBoard(project_id="project-a")
    orchestrator._round_preflight_gate = {
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "state": "approved",
        "answer": "yes",
        "request_id": "approved-request",
        "question_digest": "approved-digest",
    }

    async def _skip_consensus(*_args, **_kwargs):
        return None, None

    orchestrator._run_consensus = _skip_consensus
    return orchestrator


@pytest.mark.asyncio
async def test_approved_dispatch_error_does_not_create_runtime_gate_watcher(
    tmp_path,
):
    """A dispatch failure propagates before any runtime watcher is needed."""
    from types import SimpleNamespace

    orchestrator = _approved_task_graph_orchestrator(tmp_path)
    watcher_tasks = []

    async def _watcher():
        watcher_tasks.append(asyncio.current_task())
        await asyncio.Event().wait()

    class _Launcher:
        _next_port = 9900

        async def start_agent(self, **_kwargs):
            return SimpleNamespace(
                agent_id="agent-a", url="http://agent-a", role="frontend",
            )

        async def wait_for_agents(self, instances):
            return instances

    class _Workspace:
        def create_worktree(self, _agent_id):
            return str(tmp_path / "worktree")

    class _Executor:
        async def push_tasks_to_agent(self, _url, _tasks):
            raise RuntimeError("dispatch failed")

    orchestrator._user_gate_watcher = _watcher
    orchestrator.launcher = _Launcher()
    orchestrator.workspace = _Workspace()
    orchestrator.executor = _Executor()
    orchestrator._build_agent_mcp_config = lambda *_args, **_kwargs: "{}"
    orchestrator._build_identity_prompt = lambda *_args, **_kwargs: ""

    graph = {
        "nodes": [{
            "node_id": "work-a",
            "requirement": "实现公告条",
            "assigned_agent_ids": ["agent-a"],
            "metadata": {},
        }],
        "node_dependencies": {},
    }
    with pytest.raises(RuntimeError, match="dispatch failed"):
        await orchestrator._execute_task_graph(
            graph, [{"agent_id": "agent-a", "role": "frontend"}], {},
        )

    # Dispatch happens before a runtime watcher is needed.  A failed push
    # must leave only the short-lived entry watcher, and it must be closed.
    assert len(watcher_tasks) == 1
    assert all(task.done() or task.cancelled() for task in watcher_tasks)


@pytest.mark.asyncio
async def test_approved_zero_board_path_does_not_create_runtime_gate_watcher(
    tmp_path,
):
    """An approved graph with no executable board must not leak a watcher."""
    orchestrator = _approved_task_graph_orchestrator(tmp_path)
    watcher_tasks = []

    async def _watcher():
        watcher_tasks.append(asyncio.current_task())
        await asyncio.Event().wait()

    class _Launcher:
        _next_port = 9900

        async def wait_for_agents(self, instances):
            return instances

    orchestrator._user_gate_watcher = _watcher
    orchestrator.launcher = _Launcher()
    orchestrator.executor = object()

    assert await orchestrator._execute_task_graph(
        {"nodes": [], "node_dependencies": {}}, [], {},
    ) == []

    # No executable board means no runtime reply watcher is necessary.
    assert len(watcher_tasks) == 1
    assert all(task.done() or task.cancelled() for task in watcher_tasks)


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


@pytest.mark.asyncio
async def test_gated_task_graph_waits_before_consensus_or_scaffold_start(
    tmp_path,
):
    """A pending round gate is a barrier before every potentially writing phase.

    This deliberately enters ``_execute_task_graph`` rather than exercising
    the later dispatch helper: consensus can create skills, while scaffold
    starts a worker that can write and publish before boards even exist.
    """
    from hivecore_core.ones.task_board import ProjectTaskBoard
    from orchestration.container_orchestrator import ContainerOrchestrator

    class _GraphSSE(_SSE):
        def __init__(self):
            super().__init__()
            self.gate_emitted = asyncio.Event()

        def on_user_gate_request(self, *args):
            super().on_user_gate_request(*args)
            self.gate_emitted.set()

        def on_topology_init(self, *_args, **_kwargs):
            return None

        def on_progress(self, *_args, **_kwargs):
            return None

        def _resolve_name(self, role):
            return role

    orchestrator = _orchestrator()
    orchestrator.sse = _GraphSSE()
    orchestrator._shared_dir = str(tmp_path / "shared")
    orchestrator.config = {}
    orchestrator.task_board = ProjectTaskBoard(project_id="project-a")
    orchestrator._current_round = 1
    orchestrator.max_rounds = 3
    orchestrator._use_delivery_repo = True
    orchestrator._sidecar_mode = False
    orchestrator._agent_instances = {}
    orchestrator._task_dispatch_cache = {}
    orchestrator._subtask_to_reqs = {}
    orchestrator._req_to_subtasks = {}
    calls = {"consensus": 0, "start_agent": 0, "execute_node": 0}
    reached_consensus = asyncio.Event()

    async def _consensus(*_args, **_kwargs):
        calls["consensus"] += 1
        reached_consensus.set()
        await asyncio.Event().wait()

    class _Launcher:
        async def start_agent(self, *_args, **_kwargs):
            calls["start_agent"] += 1
            raise AssertionError("scaffold must not start before approval")

    class _Executor:
        async def execute_node(self, *_args, **_kwargs):
            calls["execute_node"] += 1
            raise AssertionError("scaffold must not execute before approval")

    async def _watcher():
        await asyncio.Event().wait()

    orchestrator._run_consensus = _consensus
    orchestrator.launcher = _Launcher()
    orchestrator.executor = _Executor()
    orchestrator._user_gate_watcher = _watcher
    graph = {
        "nodes": [
            {
                "node_id": "scaffold",
                "requirement": "建立首页",
                "assigned_agent_ids": ["agent-a"],
                "metadata": {"is_scaffold": True},
            },
            {
                "node_id": "work-a",
                "requirement": "实现公告条",
                "assigned_agent_ids": ["agent-b"],
                "metadata": {},
            },
            {
                "node_id": "work-b",
                "requirement": "实现验收页",
                "assigned_agent_ids": ["agent-c"],
                "metadata": {},
            },
        ],
        "node_dependencies": {},
    }
    agent_configs = [
        {"agent_id": "agent-a", "role": "scaffold"},
        {"agent_id": "agent-b", "role": "frontend"},
        {"agent_id": "agent-c", "role": "backend"},
    ]

    running = asyncio.create_task(
        orchestrator._execute_task_graph(graph, agent_configs, {}),
    )
    gate_wait = asyncio.create_task(orchestrator.sse.gate_emitted.wait())
    consensus_wait = asyncio.create_task(reached_consensus.wait())
    try:
        await asyncio.wait(
            {gate_wait, consensus_wait},
            timeout=0.1,
            return_when=asyncio.FIRST_COMPLETED,
        )
        assert not running.done(), (
            running.exception() if running.done() else None
        )
        assert calls == {
            "consensus": 0, "start_agent": 0, "execute_node": 0,
        }
        assert reached_consensus.is_set() is False
        assert len(orchestrator.sse.requests) == 1
        request_id = orchestrator.sse.requests[0][3]
        assert orchestrator._resolve_round_preflight_reply({
            "request_id": request_id,
            "answer": "no",
            "execution_round_id": "round-a",
            "question_digest": orchestrator._round_preflight_gate[
                "question_digest"
            ],
        }) is True
        assert await running == []
        assert calls == {
            "consensus": 0, "start_agent": 0, "execute_node": 0,
        }
    finally:
        for wait_task in (gate_wait, consensus_wait, running):
            if not wait_task.done():
                wait_task.cancel()
        await asyncio.gather(
            gate_wait, consensus_wait, running, return_exceptions=True,
        )


@pytest.mark.asyncio
async def test_rejected_task_graph_stops_single_round_before_merge_or_upload():
    """The outer round must treat a rejected graph as no execution, not success."""
    orchestrator = _orchestrator()
    orchestrator.config = {}
    orchestrator._current_round = 1
    orchestrator._use_delivery_repo = True
    orchestrator.skip_acceptance = False
    calls = {"merge": 0, "clone": 0, "accept": 0, "upload": 0}

    async def _rejected_graph(*_args, **_kwargs):
        return []

    class _Workspace:
        repo_dir = "/workspace/repo"

        def ensure_all_pushed(self):
            calls["merge"] += 1

        def clone_for_acceptance(self, _path):
            calls["clone"] += 1
            return _path

    async def _accept(*_args, **_kwargs):
        calls["accept"] += 1

    async def _upload(*_args, **_kwargs):
        calls["upload"] += 1

    orchestrator._execute_task_graph = _rejected_graph
    orchestrator.workspace = _Workspace()
    orchestrator._run_acceptance = _accept
    orchestrator._upload_to_s3 = _upload
    orchestrator._build_skill_install_report = lambda: {}
    orchestrator.executor = type("_Executor", (), {"_agent_usage": []})()
    orchestrator.sse = type(
        "_SSE", (), {"on_progress": lambda *_args, **_kwargs: None}
    )()

    result = await orchestrator._execute_single_round(
        {"nodes": []}, [], {}, None, 1,
    )

    assert result["outputs"] == []
    assert result["execution_ok"] is False
    assert result["success"] is False
    assert calls == {"merge": 0, "clone": 0, "accept": 0, "upload": 0}


@pytest.mark.asyncio
async def test_gated_fix_round_reuses_complete_central_approval_token(
    tmp_path,
):
    """Fix tasks carry the first round's exact request/digest identity."""
    from types import SimpleNamespace

    from hivecore_core.ones.task_board import ProjectTaskBoard
    from orchestration.container_orchestrator import ContainerOrchestrator

    orchestrator = _orchestrator()
    question = (
        "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n"
        "上线前必须先向我确认文案"
    )
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    gate = {
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "request_id": "first-approval",
        "question_digest": digest,
        "answer": "yes",
        "state": "approved",
    }
    orchestrator._round_preflight_gate = gate
    orchestrator.config = {}
    orchestrator._shared_dir = str(tmp_path)
    orchestrator._use_delivery_repo = False
    orchestrator._agent_instances = {
        "agent-a": SimpleNamespace(url="http://agent", role="frontend"),
    }
    orchestrator.task_board = ProjectTaskBoard(project_id="project-a")
    orchestrator._subtask_to_reqs = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._capture_fix_snapshots = lambda: None
    orchestrator._apply_plan_critique_batch = (
        lambda *_args, **_kwargs: asyncio.sleep(0)
    )
    orchestrator._build_skill_install_report = lambda: {}
    orchestrator.sse = type(
        "_SSE", (), {"on_progress": lambda *_args, **_kwargs: None}
    )()
    pushed = []

    class _Executor:
        _agent_usage = []

        async def clear_agent_board(self, _url):
            return None

        async def push_tasks_to_agent(self, _url, tasks):
            pushed.extend(tasks)
            raise RuntimeError("stop after capture")

    orchestrator.executor = _Executor()

    result = await orchestrator._execute_fix_round(
        {
            "nodes": [{
                "node_id": "fix-banner",
                "requirement": "修复公告条",
                "assigned_agent_ids": ["agent-a"],
                "metadata": {},
            }],
        },
        [{"agent_id": "agent-a", "role": "frontend"}],
        {},
        [],
        2,
    )

    assert result["execution_ok"] is False
    assert pushed
    for task in pushed:
        metadata = task["metadata"]
        assert metadata["execution_round_id"] == "round-a"
        assert metadata["user_gate_preflight_request_id"] == "first-approval"
        assert metadata["user_gate_preflight_question_digest"] == digest
        assert metadata["user_gate_preflight_approved"] == "true"


@pytest.mark.asyncio
async def test_ungated_fix_round_never_requires_preflight_token(tmp_path):
    """Ordinary fixes retain the previous dispatch contract."""
    from types import SimpleNamespace

    from hivecore_core.ones.task_board import ProjectTaskBoard
    from orchestration.container_orchestrator import ContainerOrchestrator

    orchestrator = ContainerOrchestrator.__new__(ContainerOrchestrator)
    orchestrator.execution_round_id = "round-plain"
    orchestrator.requirement = "修复普通布局问题"
    orchestrator.config = {}
    orchestrator._shared_dir = str(tmp_path)
    orchestrator._use_delivery_repo = False
    orchestrator._agent_instances = {
        "agent-a": SimpleNamespace(url="http://agent", role="frontend"),
    }
    orchestrator.task_board = ProjectTaskBoard(project_id="project-a")
    orchestrator._subtask_to_reqs = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._capture_fix_snapshots = lambda: None
    orchestrator._apply_plan_critique_batch = (
        lambda *_args, **_kwargs: asyncio.sleep(0)
    )
    orchestrator._build_skill_install_report = lambda: {}
    orchestrator.sse = type(
        "_SSE", (), {"on_progress": lambda *_args, **_kwargs: None}
    )()
    pushed = []

    async def _unexpected_gate():
        raise AssertionError("ungated fix must not query preflight")

    class _Executor:
        _agent_usage = []

        async def clear_agent_board(self, _url):
            return None

        async def push_tasks_to_agent(self, _url, tasks):
            pushed.extend(tasks)
            raise RuntimeError("stop after capture")

    orchestrator._await_round_preflight = _unexpected_gate
    orchestrator.executor = _Executor()

    await orchestrator._execute_fix_round(
        {
            "nodes": [{
                "node_id": "fix-layout",
                "requirement": "修复边距",
                "assigned_agent_ids": ["agent-a"],
                "metadata": {},
            }],
        },
        [{"agent_id": "agent-a", "role": "frontend"}],
        {}, [], 2,
    )

    assert pushed
    assert all(
        "user_gate_preflight_approved" not in (task.get("metadata") or {})
        for task in pushed
    )
