"""v112 #9: consensus prompt 加包名 ASCII 约束。"""
import inspect

from orchestration import container_orchestrator as co


def test_consensus_prompt_mentions_ascii_constraint():
    src = inspect.getsource(co)
    # At least one occurrence of the v112 ASCII rule text
    assert "ASCII" in src or "ascii" in src, (
        "v112: consensus prompt must mention ASCII package name rule"
    )
    # Must call out Java + Node package name constraints
    assert "Java" in src or "java" in src
    assert "Node" in src or "npm" in src or "package.json" in src


def test_consensus_prompt_specifies_allowed_charset():
    src = inspect.getsource(co)
    allowed_patterns = [
        "[a-z0-9_-]",
        "[a-z0-9_.]",
        "lowercase",
        "小写",
    ]
    found = any(p in src for p in allowed_patterns)
    assert found, (
        f"v112: consensus prompt must specify allowed charset "
        f"(one of {allowed_patterns})"
    )


def test_ascii_rule_marked_v112():
    src = inspect.getsource(co)
    for marker in ("v112", "[v112]"):
        pos = src.find(marker)
        if pos > 0:
            chunk = src[pos:pos + 500]
            if "ASCII" in chunk or "ascii" in chunk:
                return
    raise AssertionError(
        "v112: ASCII rule text must be tagged with v112 marker"
    )
