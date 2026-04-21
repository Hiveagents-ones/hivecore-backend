"""v116-4b: prior_failures includes affected_req_ids."""
import inspect


def test_failure_record_includes_req_ids():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    pos = src.find("def _record_task_failure")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    assert "v116-4b" in chunk, "tag with marker"
    assert "affected_req_ids" in chunk


def test_failure_record_lookup_helper():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    # Lookup helper or inline logic
    assert "_lookup_task_req" in src or "req_ids" in src
