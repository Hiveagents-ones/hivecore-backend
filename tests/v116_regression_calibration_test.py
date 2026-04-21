"""v116-5a: regression threshold context-aware."""
import inspect


def test_regression_context_aware():
    """_check_regression must use cap_reason-aware threshold."""
    try:
        from orchestration import _acceptance
        src_a = inspect.getsource(_acceptance)
        if "def _check_regression" in src_a:
            src = src_a
        else:
            raise ImportError
    except Exception:
        from orchestration import container_orchestrator as co
        src = inspect.getsource(co)
    pos = src.find("def _check_regression")
    assert pos > 0, "_check_regression not found"
    chunk = src[pos:pos + 2500]
    assert "v116-5a" in chunk, "tag v116-5a not found in _check_regression"
    # Context-aware: cap_reason / reason comparison
    assert ("cap_reason" in chunk or "ux_network_cap_reason" in chunk
            or "recalc_note" in chunk), (
        "v116-5a: must compare cap reason"
    )
    # Relaxed threshold when reason changed
    assert "0.05" in chunk or "5pp" in chunk or "5 percentage" in chunk.lower(), (
        "v116-5a: must have 0.05 relaxed threshold"
    )
    # Strict threshold for same reason
    assert "0.02" in chunk or "2pp" in chunk, (
        "v116-5a: must have 0.02 strict threshold"
    )
