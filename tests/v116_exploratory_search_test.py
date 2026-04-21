"""v116-3b: exploratory search required."""
import inspect


def test_system_prompt_has_phase1_search():
    from orchestration import container_orchestrator as co
    src = inspect.getsource(co)
    assert "v116-3b" in src
    # PHASE 1 信息搜集
    assert ("PHASE 1" in src and ("搜" in src or "search" in src.lower())) or "exploratory" in src.lower(), (
        "v116-3b: system prompt must enforce exploratory PHASE 1"
    )
    # WebSearch or metaso
    assert "WebSearch" in src or "metaso" in src
