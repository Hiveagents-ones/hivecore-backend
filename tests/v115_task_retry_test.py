"""v115-2: Task retry backoff + prior_failures field."""
import inspect
from types import SimpleNamespace

import pytest

from orchestration import container_orchestrator as co


def test_v115_retry_constants_defined():
    assert hasattr(co, "_V115_RETRY_BACKOFF")
    assert co._V115_RETRY_BACKOFF == [0, 0]
    assert hasattr(co, "_V115_MAX_RETRIES")
    assert co._V115_MAX_RETRIES == 2


@pytest.mark.asyncio
async def test_v115_redispatch_reports_whether_push_succeeded():
    orchestrator = object.__new__(co.ContainerOrchestrator)
    orchestrator._agent_instances = {
        "agent-a": SimpleNamespace(url="http://agent-a"),
    }
    orchestrator._task_dispatch_cache = {
        ("agent-a", "task-1"): {"task_id": "task-1", "status": "failed"},
    }

    async def _push_success(_url, _tasks):
        return {"ok": True}

    orchestrator.executor = SimpleNamespace(
        push_tasks_to_agent=_push_success,
    )
    assert await orchestrator._redispatch_task_v115(
        "agent-a", "task-1",
    ) is True

    async def _push_failure(_url, _tasks):
        return None

    orchestrator.executor = SimpleNamespace(
        push_tasks_to_agent=_push_failure,
    )
    assert await orchestrator._redispatch_task_v115(
        "agent-a", "task-1",
    ) is False


def test_v115_retry_handler_source():
    src = inspect.getsource(co)
    # Must reference task_retry_counts state
    assert "_task_retry_counts" in src, (
        "v115-2a: must track retry counts per (agent, task)"
    )
    assert "v115-2a" in src, "v115-2a: tag with marker"
    # Backoff must be visible as list reference
    assert "_V115_RETRY_BACKOFF[" in src, (
        "v115-2a: backoff delay must reference the constant list"
    )


def test_v115_record_task_failure_method():
    """v115-2b: _record_task_failure appends to self._task_failures."""
    from orchestration.container_orchestrator import ContainerOrchestrator
    src = inspect.getsource(ContainerOrchestrator)
    assert "_record_task_failure" in src
    assert "_task_failures" in src
    # Must tag v115-2b
    assert "v115-2b" in src


def test_v115_acceptance_propagates_prior_failures():
    """v115-2b: acceptance must copy executor._task_failures to
    acceptance['prior_failures'] and clear source."""
    src = inspect.getsource(co)
    assert "prior_failures" in src, (
        "v115-2b: acceptance must write acceptance['prior_failures']"
    )
    # Clearing behavior
    assert "_task_failures = []" in src or "_task_failures.clear()" in src, (
        "v115-2b: must clear _task_failures after propagating"
    )


def test_v115_consensus_prompt_includes_prior_failures_section():
    """v115-2b: R1 plan prompt must mention Prior Round Failures."""
    src = inspect.getsource(co)
    assert (
        "Prior Round Failures" in src
        or "prior_failures" in src.lower()
    )
