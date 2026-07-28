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


class _AnsweredDuringPostAPI(_API):
    """Model a reply committed after GET but before POST obtains its lock."""

    def __init__(self, answered_gate):
        super().__init__()
        self.answered_gate = answered_gate

    async def get_execution_round(self, _round_id):
        return {}

    async def mark_round_waiting_user(self, round_id, **gate):
        self.calls.append((round_id, gate))
        return {
            "status": "running",
            "note": "already_answered",
            "gate": self.answered_gate,
        }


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


def _run_entry_orchestrator(
    *,
    initial_requirement="上线前必须先向我确认文案",
    fetched_requirement=None,
    legacy=False,
):
    """Build a run() probe whose pre-write phases only record entry."""
    orchestrator = _orchestrator()
    orchestrator.requirement = initial_requirement
    calls = []

    class _RunSSE(_SSE):
        def __init__(self):
            super().__init__()
            self.gate_emitted = asyncio.Event()

        def on_user_gate_request(
            self,
            question,
            agent_id,
            task_id,
            request_id,
        ):
            super().on_user_gate_request(
                question, agent_id, task_id, request_id,
            )
            self.gate_emitted.set()

        def on_progress(self, phase, **kwargs):
            return None

        def on_execution_started(self):
            return None

        def on_round_completed(
            self,
            round_number,
            max_rounds,
            acceptance,
            success,
        ):
            return None

        def on_execution_completed(self):
            return None

        def on_execution_failed(self, error=""):
            return None

    async def _fetch_and_plan():
        calls.append("fetch")
        if fetched_requirement is not None:
            orchestrator.requirement = fetched_requirement
        return {"nodes": [], "node_dependencies": {}}, [], {}

    async def _generate_contract(requirements, agent_configs):
        calls.append("contract")

    def _prepare_references():
        calls.append("references")

    async def _build_skills(agent_configs):
        calls.append("skills")

    async def _execute_single_round(
        graph_data,
        agent_configs,
        llm_config,
        acceptance_feedback,
        round_num,
    ):
        calls.append("taskgraph")
        return {
            "outputs": [],
            "execution_ok": False,
            "success": False,
            "acceptance": {"status": "failed", "score": 0},
        }

    async def _watcher():
        await asyncio.Event().wait()

    async def _cleanup(*, keep_services=False):
        return None

    orchestrator.config = (
        {
            "graph_data": {"nodes": [], "node_dependencies": {}},
            "agent_configs": [],
        }
        if legacy
        else {}
    )
    orchestrator.max_rounds = 1
    orchestrator._sidecar_mode = False
    orchestrator._agent_instances = {}
    orchestrator._cumulative_usage = {}
    orchestrator._round_skill_assignments = {}
    orchestrator._skill_install_reports = {}
    orchestrator.sse = _RunSSE()
    orchestrator._fetch_and_plan = _fetch_and_plan
    orchestrator._generate_and_persist_contract = _generate_contract
    orchestrator._prepare_reference_materials = _prepare_references
    orchestrator._build_agent_skills = _build_skills
    orchestrator._execute_single_round = _execute_single_round
    orchestrator._user_gate_watcher = _watcher
    orchestrator._start_live_patch_collector = lambda: None
    orchestrator._stop_live_patch_collector = lambda: None
    orchestrator._build_skill_install_report = lambda: {}
    orchestrator._cleanup = _cleanup
    return orchestrator, calls


@pytest.mark.asyncio
async def test_new_mode_fetches_real_requirement_before_prewrite_gate():
    orchestrator, calls = _run_entry_orchestrator(
        initial_requirement="",
        fetched_requirement="上线前必须先向我确认文案",
    )

    running = asyncio.create_task(orchestrator.run())
    await asyncio.wait_for(orchestrator.sse.gate_emitted.wait(), timeout=0.1)

    assert calls == ["fetch"]
    assert running.done() is False
    assert len(orchestrator.sse.requests) == 1
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id,
        "answer": "yes",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate[
            "question_digest"
        ],
    }) is True

    result = await running

    assert calls == [
        "fetch", "contract", "references", "skills", "taskgraph",
    ]
    assert result["total_rounds"] == 1


@pytest.mark.asyncio
async def test_new_mode_rejected_gate_stops_after_readonly_fetch():
    orchestrator, calls = _run_entry_orchestrator(
        initial_requirement="",
        fetched_requirement="上线前必须先向我确认文案",
    )

    running = asyncio.create_task(orchestrator.run())
    await asyncio.wait_for(orchestrator.sse.gate_emitted.wait(), timeout=0.1)

    assert calls == ["fetch"]
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id,
        "answer": "no",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate[
            "question_digest"
        ],
    }) is True

    result = await running

    assert calls == ["fetch"]
    assert result["success"] is False
    assert result["total_rounds"] == 0


@pytest.mark.asyncio
async def test_legacy_mode_keeps_gate_before_graph_entry():
    orchestrator, calls = _run_entry_orchestrator(legacy=True)

    running = asyncio.create_task(orchestrator.run())
    await asyncio.wait_for(orchestrator.sse.gate_emitted.wait(), timeout=0.1)

    assert calls == []
    request_id = orchestrator.sse.requests[0][3]
    assert orchestrator._resolve_round_preflight_reply({
        "request_id": request_id,
        "answer": "no",
        "execution_round_id": "round-a",
        "question_digest": orchestrator._round_preflight_gate[
            "question_digest"
        ],
    }) is True

    result = await running
    assert calls == []
    assert result["success"] is False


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
async def test_round_preflight_does_not_join_pending_gate_with_stale_digest():
    orchestrator = _orchestrator()
    loop = asyncio.get_running_loop()
    stale_result = loop.create_future()
    orchestrator._round_preflight_gate = {
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "state": "pending",
        "question_digest": "stale-digest",
        "request_id": "stale-request",
    }
    orchestrator._round_preflight_result = stale_result

    pending = asyncio.create_task(orchestrator._await_round_preflight())
    try:
        await asyncio.sleep(0)
        assert len(orchestrator.api_client.calls) == 1
        new_request_id = orchestrator.api_client.calls[0][1]["request_id"]
        assert new_request_id != "stale-request"
        assert orchestrator.sse.requests[0][3] == new_request_id
        assert orchestrator._resolve_round_preflight_reply({
            "request_id": new_request_id,
            "answer": "yes",
            "execution_round_id": "round-a",
            "question_digest": orchestrator._round_preflight_gate[
                "question_digest"
            ],
        }) is True
        assert (await pending)["request_id"] == new_request_id
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)
        if not stale_result.done():
            stale_result.cancel()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("identity_field", "stale_value"),
    [
        ("execution_round_id", "round-old"),
        ("scope", "task_runtime"),
        ("question_digest", "stale-digest"),
    ],
)
async def test_round_preflight_does_not_reuse_mismatched_approved_yes(
    identity_field,
    stale_value,
):
    orchestrator = _orchestrator()
    question = (
        "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n"
        "上线前必须先向我确认文案"
    )
    current_digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    stale_gate = {
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "state": "approved",
        "answer": "yes",
        "question_digest": current_digest,
        "request_id": "stale-approved-request",
    }
    stale_gate[identity_field] = stale_value
    orchestrator._round_preflight_gate = stale_gate

    pending = asyncio.create_task(orchestrator._await_round_preflight())
    try:
        await asyncio.sleep(0)
        assert len(orchestrator.api_client.calls) == 1
        new_request_id = orchestrator.api_client.calls[0][1]["request_id"]
        assert new_request_id != "stale-approved-request"
        assert orchestrator.sse.requests[0][3] == new_request_id
        assert orchestrator._resolve_round_preflight_reply({
            "request_id": new_request_id,
            "answer": "yes",
            "execution_round_id": "round-a",
            "question_digest": orchestrator._round_preflight_gate[
                "question_digest"
            ],
        }) is True
        assert (await pending)["request_id"] == new_request_id
    finally:
        if not pending.done():
            pending.cancel()
            await asyncio.gather(pending, return_exceptions=True)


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
async def test_round_preflight_post_race_reuses_committed_yes_without_waiting():
    orchestrator = _orchestrator()
    question = (
        "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n"
        "上线前必须先向我确认文案"
    )
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    orchestrator.api_client = _AnsweredDuringPostAPI({
        "execution_round_id": "round-a",
        "scope": "round_preflight",
        "request_id": "persisted-yes",
        "question_digest": digest,
        "answer": "yes",
        "state": "approved",
    })

    gate = await asyncio.wait_for(
        orchestrator._await_round_preflight(), timeout=0.2,
    )

    assert gate["request_id"] == "persisted-yes"
    assert gate["answer"] == "yes"
    assert len(orchestrator.api_client.calls) == 1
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
async def test_cancelling_run_stops_preflight_watcher(tmp_path):
    """Cancelling before a user reply must close the central subscription."""
    orchestrator, calls = _run_entry_orchestrator()
    watcher_stopped = asyncio.Event()

    async def _watcher():
        try:
            await asyncio.Event().wait()
        finally:
            watcher_stopped.set()

    orchestrator._shared_dir = str(tmp_path)
    orchestrator._user_gate_watcher = _watcher
    running = asyncio.create_task(orchestrator.run())
    await asyncio.wait_for(
        orchestrator.sse.gate_emitted.wait(), timeout=0.2,
    )
    assert calls == ["fetch"]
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

    def on_topology_update(self, node_id, status, **kwargs):
        return None

    def on_progress(self, *_args, **_kwargs):
        return None


def _approved_task_graph_orchestrator(tmp_path):
    """Build a task-graph harness whose central gate is already approved."""
    from hivecore_core.ones.task_board import ProjectTaskBoard

    orchestrator = _orchestrator()
    question = (
        "请确认是否允许团队按以下要求实施；确认前不会修改代码：\n"
        "上线前必须先向我确认文案"
    )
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
        "question_digest": hashlib.sha256(
            question.encode("utf-8"),
        ).hexdigest(),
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

    # The round-entry watcher belongs to run(), not this private graph seam.
    assert watcher_tasks == []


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

    # The round-entry watcher belongs to run(), not this private graph seam.
    assert watcher_tasks == []


@pytest.mark.asyncio
async def test_successful_board_push_starts_independent_runtime_reply_watcher(
    tmp_path,
    monkeypatch,
):
    """A non-empty board starts its own watcher after entry approval."""
    from types import SimpleNamespace

    from orchestration import container_orchestrator as co

    orchestrator = _approved_task_graph_orchestrator(tmp_path)
    watcher_started = asyncio.Event()
    watcher_stopped = asyncio.Event()

    async def _runtime_watcher():
        watcher_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            watcher_stopped.set()

    async def _noop_scan():
        return None

    async def _noop_hint(_orchestrator):
        return None

    async def _noop_supervisor(_orchestrator):
        return None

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
            return {"success": True}

        async def execute_board(
            self,
            agent_url,
            agent_role,
            context,
            on_task_complete=None,
            on_task_failed=None,
            agent_id=None,
        ):
            return {"success": True}

    orchestrator._user_gate_watcher = _runtime_watcher
    orchestrator._user_gate_scan_loop = _noop_scan
    orchestrator.launcher = _Launcher()
    orchestrator.workspace = _Workspace()
    orchestrator.executor = _Executor()
    orchestrator._build_agent_mcp_config = lambda *_args, **_kwargs: "{}"
    orchestrator._build_identity_prompt = lambda *_args, **_kwargs: ""
    monkeypatch.setattr(co, "_agent_hint_relay", _noop_hint)
    monkeypatch.setattr(co, "_supervisor_loop", _noop_supervisor)

    result = await orchestrator._execute_task_graph(
        {
            "nodes": [{
                "node_id": "work-a",
                "requirement": "实现公告条",
                "assigned_agent_ids": ["agent-a"],
                "metadata": {},
            }],
            "node_dependencies": {},
        },
        [{"agent_id": "agent-a", "role": "frontend"}],
        {},
    )

    assert result == []
    assert watcher_started.is_set() is True
    assert watcher_stopped.is_set() is True


@pytest.mark.asyncio
async def test_cancelling_board_gather_cancels_and_awaits_all_runtime_tasks(
    tmp_path,
    monkeypatch,
):
    """Outer cancellation cannot orphan any board watcher or watchdog task."""
    from types import SimpleNamespace

    from orchestration import container_orchestrator as co

    orchestrator = _approved_task_graph_orchestrator(tmp_path)
    orchestrator.config["conversation_id"] = "conversation-round13"
    expected = {
        "board",
        "requirement",
        "scan",
        "reply",
        "aa",
        "hint",
        "supervisor",
    }
    started = set()
    stopped = set()
    all_started = asyncio.Event()

    async def _tracked(name):
        started.add(name)
        if expected.issubset(started):
            all_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.add(name)

    async def _requirement_watcher(_ctx):
        await _tracked("requirement")

    async def _scan():
        await _tracked("scan")

    async def _reply():
        await _tracked("reply")

    async def _aa(_llm_config):
        await _tracked("aa")

    async def _hint(_orchestrator):
        await _tracked("hint")

    async def _supervisor(_orchestrator):
        await _tracked("supervisor")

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
            return {"success": True}

        async def execute_board(
            self,
            agent_url,
            agent_role,
            context,
            on_task_complete=None,
            on_task_failed=None,
            agent_id=None,
        ):
            await _tracked("board")

    orchestrator._requirement_watcher = _requirement_watcher
    orchestrator._user_gate_scan_loop = _scan
    orchestrator._user_gate_watcher = _reply
    orchestrator._aa_chat_loop = _aa
    orchestrator.launcher = _Launcher()
    orchestrator.workspace = _Workspace()
    orchestrator.executor = _Executor()
    orchestrator._build_agent_mcp_config = lambda *_args, **_kwargs: "{}"
    orchestrator._build_identity_prompt = lambda *_args, **_kwargs: ""
    monkeypatch.setattr(co, "_agent_hint_relay", _hint)
    monkeypatch.setattr(co, "_supervisor_loop", _supervisor)

    baseline_tasks = asyncio.all_tasks()
    running = asyncio.create_task(orchestrator._execute_task_graph(
        {
            "nodes": [{
                "node_id": "work-a",
                "requirement": "实现公告条",
                "assigned_agent_ids": ["agent-a"],
                "metadata": {},
            }],
            "node_dependencies": {},
        },
        [{"agent_id": "agent-a", "role": "frontend"}],
        {},
    ))
    try:
        await asyncio.wait_for(all_started.wait(), timeout=0.2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await asyncio.sleep(0)

        assert stopped == expected
        pending = [
            task for task in asyncio.all_tasks() - baseline_tasks
            if not task.done()
        ]
        assert pending == []
    finally:
        leaked = [
            task for task in asyncio.all_tasks() - baseline_tasks
            if not task.done()
        ]
        for task in leaked:
            task.cancel()
        if leaked:
            await asyncio.gather(*leaked, return_exceptions=True)


@pytest.mark.asyncio
async def test_cancelling_requirement_grace_propagates_and_stops_runtime_tasks(
    tmp_path,
    monkeypatch,
):
    """Cancellation during post-board grace must reach the caller."""
    from types import SimpleNamespace

    from orchestration import container_orchestrator as co

    orchestrator = _approved_task_graph_orchestrator(tmp_path)
    orchestrator.config["conversation_id"] = "conversation-round13"
    expected_runtime = {
        "requirement",
        "scan",
        "reply",
        "aa",
        "hint",
        "supervisor",
    }
    started = set()
    stopped = set()
    all_runtime_started = asyncio.Event()
    grace_started = asyncio.Event()
    original_wait_for = asyncio.wait_for

    async def _observed_wait_for(fut, timeout):
        if timeout == 5:
            grace_started.set()
        return await original_wait_for(fut, timeout)

    async def _tracked(name):
        started.add(name)
        if expected_runtime.issubset(started):
            all_runtime_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.add(name)

    async def _requirement_watcher(_ctx):
        await _tracked("requirement")

    async def _scan():
        await _tracked("scan")

    async def _reply():
        await _tracked("reply")

    async def _aa(_llm_config):
        await _tracked("aa")

    async def _hint(_orchestrator):
        await _tracked("hint")

    async def _supervisor(_orchestrator):
        await _tracked("supervisor")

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
            return {"success": True}

        async def execute_board(
            self,
            agent_url,
            agent_role,
            context,
            on_task_complete=None,
            on_task_failed=None,
            agent_id=None,
        ):
            return {"success": True}

    orchestrator._requirement_watcher = _requirement_watcher
    orchestrator._user_gate_scan_loop = _scan
    orchestrator._user_gate_watcher = _reply
    orchestrator._aa_chat_loop = _aa
    orchestrator.launcher = _Launcher()
    orchestrator.workspace = _Workspace()
    orchestrator.executor = _Executor()
    orchestrator._build_agent_mcp_config = lambda *_args, **_kwargs: "{}"
    orchestrator._build_identity_prompt = lambda *_args, **_kwargs: ""
    monkeypatch.setattr(co.asyncio, "wait_for", _observed_wait_for)
    monkeypatch.setattr(co, "_agent_hint_relay", _hint)
    monkeypatch.setattr(co, "_supervisor_loop", _supervisor)

    baseline_tasks = asyncio.all_tasks()
    running = asyncio.create_task(orchestrator._execute_task_graph(
        {
            "nodes": [{
                "node_id": "work-a",
                "requirement": "实现公告条",
                "assigned_agent_ids": ["agent-a"],
                "metadata": {},
            }],
            "node_dependencies": {},
        },
        [{"agent_id": "agent-a", "role": "frontend"}],
        {},
    ))
    try:
        await original_wait_for(grace_started.wait(), timeout=0.2)
        await original_wait_for(all_runtime_started.wait(), timeout=0.2)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await asyncio.sleep(0)

        assert stopped == expected_runtime
        pending = [
            task for task in asyncio.all_tasks() - baseline_tasks
            if not task.done()
        ]
        assert pending == []
    finally:
        leaked = [
            task for task in asyncio.all_tasks() - baseline_tasks
            if not task.done()
        ]
        for task in leaked:
            task.cancel()
        if leaked:
            await asyncio.gather(*leaked, return_exceptions=True)


def test_round_preflight_approval_token_binds_every_board_task():
    orchestrator = _orchestrator()
    gate = {
        "request_id": "req-a", "question_digest": "digest-a",
        "answer": "yes", "state": "approved",
        "execution_round_id": "round-a",
    }
    executor = type("_Executor", (), {"confirmation_approval": {}})()
    orchestrator.executor = executor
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
            assert "本轮平台预检已由用户统一批准" in item["description"]
            assert "不得再次调用" in item["description"]
    assert executor.confirmation_approval == gate


@pytest.mark.parametrize(
    "approval",
    [
        {},
        {
            "execution_round_id": "round-a",
            "request_id": "req-a",
            "question_digest": "wrong",
            "answer": "yes",
            "state": "approved",
        },
        {
            "execution_round_id": "round-a",
            "request_id": "req-a",
            "question_digest": "unused",
            "answer": "no",
            "state": "rejected",
        },
        {
            "execution_round_id": "round-a",
            "question_digest": "unused",
            "answer": "yes",
            "state": "approved",
        },
    ],
)
def test_runtime_task_does_not_inherit_invalid_preflight_token(approval):
    from orchestration import container_orchestrator as co

    question = "请确认是否允许团队按以下要求实施；确认前不会修改代码"
    task = co._append_rules_recap(
        {"task_id": "runtime-task", "description": "verify port"},
        "用户确认要求（平台强制）",
        question,
        approval,
    )

    metadata = task["metadata"]
    assert metadata["user_gate_preflight_required"] == "true"
    assert "user_gate_preflight_approved" not in metadata
    assert "user_gate_preflight_request_id" not in metadata


@pytest.mark.asyncio
async def test_runtime_insert_after_round_approval_inherits_preflight_token():
    """Supervisor/runtime tasks inserted after approval stay executable."""
    from orchestration import container_orchestrator as co

    question = "请确认是否允许团队按以下要求实施；确认前不会修改代码"
    digest = hashlib.sha256(question.encode("utf-8")).hexdigest()
    executor = co._A2AExecutor(_SSE(), execution_round_id="round-a")
    executor.confirmation_notice = "用户确认要求（平台强制）"
    executor.confirmation_question = question
    gate = {
        "execution_round_id": "round-a",
        "request_id": "req-a",
        "question_digest": digest,
        "answer": "yes",
        "state": "approved",
    }
    orchestrator = _orchestrator()
    orchestrator.executor = executor
    orchestrator._attach_round_preflight_approval(
        {"agent-a": [{"task_id": "initial-task"}]},
        gate,
    )
    posted = {}

    class _Response:
        def raise_for_status(self):
            return None

        def json(self):
            return {"inserted": 1}

    class _Client:
        async def post(self, url, json):
            posted["url"] = url
            posted["json"] = json
            return _Response()

    async def _client(_agent_url):
        return _Client()

    executor._get_http_client = _client
    result = await executor.insert_tasks_to_agent(
        "http://agent-a",
        [{
            "task_id": "supervisor-port_5173",
            "description": "verify the frontend port",
            "status": "pending",
        }],
        after_task_id="frontend-task",
    )

    assert result == {"inserted": 1}
    task = posted["json"]["tasks"][0]
    metadata = task["metadata"]
    assert metadata["user_gate_preflight_required"] == "true"
    assert metadata["user_gate_preflight_approved"] == "true"
    assert metadata["execution_round_id"] == "round-a"
    assert metadata["user_gate_preflight_request_id"] == "req-a"
    assert metadata["user_gate_preflight_question_digest"] == digest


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
async def test_task_graph_does_not_create_a_second_round_entry_gate(
    tmp_path,
):
    """The private graph seam relies on run()'s already-completed barrier."""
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
    try:
        await asyncio.wait_for(
            reached_consensus.wait(), timeout=0.1,
        )
        assert not running.done(), (
            running.exception() if running.done() else None
        )
        assert calls == {
            "consensus": 1, "start_agent": 0, "execute_node": 0,
        }
        assert orchestrator.sse.requests == []
    finally:
        if not running.done():
            running.cancel()
        await asyncio.gather(
            running, return_exceptions=True,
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
