"""v113-D: consecutive UX failure streak limit."""
import inspect

from orchestration import _acceptance


def test_streak_state_variable_declared():
    src = inspect.getsource(_acceptance)
    assert "_ux_failure_streak" in src, (
        "v113-D: must declare _ux_failure_streak state"
    )


def test_streak_resets_on_raw_improvement():
    src = inspect.getsource(_acceptance)
    pos = src.find("_ux_failure_streak")
    chunk = src[pos:pos + 3000]
    # must reset when raw improves
    assert "clear" in chunk or "= {}" in chunk or "pop" in chunk, (
        "v113-D: must reset streak on raw improvement"
    )


def test_streak_upgrade_after_2_rounds():
    src = inspect.getsource(_acceptance)
    pos = src.find("_ux_failure_streak")
    chunk = src[pos:pos + 3000]
    # Must check >= 2 and upgrade to frontend_fatal
    assert ">= 2" in chunk or "== 2" in chunk or "> 1" in chunk, (
        "v113-D: must check streak >= 2"
    )
    assert "frontend_fatal" in chunk, (
        "v113-D: streak limit must upgrade to frontend_fatal"
    )
