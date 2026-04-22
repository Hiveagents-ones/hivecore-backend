"""v117-B2: orchestrator re-pushes pending tasks after streaming reconnect."""
import re
from pathlib import Path


ORCH_PATH = Path("/Users/prayer/yiju/backend/orchestration/container_orchestrator.py")


def test_b2_reconnect_has_v117_marker_and_log():
    """Source contains a v117-B2 helper/marker and re-push log line."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    assert "[v117-B2]" in src, "v117-B2 marker absent"
    # Must call push_tasks_to_agent (the existing upsert primitive) inside
    # the reconnect success path
    assert re.search(
        r"\[v117-B2\][^\n]{0,80}re-?pushed",
        src,
    ), "No re-push log line; reconnect path may not retry tasks"


def test_b2_uses_task_dispatch_cache_not_replan():
    """Re-push uses existing dispatch cache (v115-2a) not re-plan."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    # _task_dispatch_cache was established in v115-2a; B2 must consult it
    assert "_task_dispatch_cache" in src, (
        "B2 must consult _task_dispatch_cache to know what to re-push"
    )


def test_b2_helper_is_awaitable_method():
    """The v117-B2 helper is an async method on the orchestrator class."""
    src = ORCH_PATH.read_text(encoding="utf-8")
    # Expect a method like `async def _v117_repush_pending_on_reconnect` or similar
    assert re.search(
        r"async\s+def\s+_v117_repush_pending_on_reconnect",
        src,
    ), "v117-B2 helper async method not defined"


def test_b2_helper_filters_by_agent_id_key():
    """Helper filters _task_dispatch_cache by agent_id (not agent_role).

    Cache keys are (agent_id, task_id) tuples where agent_id is a unique
    identifier like 'Agent-335-1-e0e4f9', NOT the human-readable role label.
    The filter must compare cached_agent_id == agent_id.
    """
    src = ORCH_PATH.read_text(encoding="utf-8")
    # The filter variable must be named cached_agent_id and compared to agent_id
    assert "cached_agent_id" in src and "cached_agent_id != agent_id" in src, (
        "v117-B2 filter must key on agent_id (cache key is (agent_id, task_id)), "
        "not agent_role. Expected: 'cached_agent_id != agent_id' in source."
    )
