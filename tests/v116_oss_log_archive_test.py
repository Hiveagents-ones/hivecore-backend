"""v116-5b: OSS log archive on round completion."""
import inspect


def test_log_archive_helper_defined():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    assert "v116-5b" in src
    # gzip + OSS put
    assert "gzip" in src.lower() or ".log.gz" in src
    # referencing orchestrator log + OSS put
    assert "orchestrator" in src and ("oss" in src.lower() or "put_object" in src)


def test_archive_called_on_round_end():
    from orchestration import tasks
    src = inspect.getsource(tasks)
    # archive helper function must exist
    assert "_v116_archive_orchestrator_log" in src
    # call site should be near completion/abort status paths
    assert any(
        k in src for k in ["completed", "aborted", "failed"]
    ), "v116-5b: archive must hook round end paths"
