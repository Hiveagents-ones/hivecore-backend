"""v115-2: Task retry backoff + prior_failures field."""
import inspect

from orchestration import container_orchestrator as co


def test_v115_retry_constants_defined():
    assert hasattr(co, "_V115_RETRY_BACKOFF")
    assert co._V115_RETRY_BACKOFF == [60, 120]
    assert hasattr(co, "_V115_MAX_RETRIES")
    assert co._V115_MAX_RETRIES == 2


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
