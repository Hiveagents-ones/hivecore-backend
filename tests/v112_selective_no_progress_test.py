"""v112 #4: selective revert 无进展保护。"""
import inspect

from orchestration import container_orchestrator as co


def test_selective_no_progress_counter_declared():
    """_selective_no_progress 计数器必须初始化。"""
    src = inspect.getsource(co)
    assert "_selective_no_progress" in src, (
        "v112: _selective_no_progress counter must be declared"
    )


def test_selective_branch_increments_counter():
    """selective revert 分支必须递增 _selective_no_progress。"""
    src = inspect.getsource(co)
    pos = src.find("0 < len(fatal_files) <= 10")
    assert pos > 0
    chunk = src[pos:pos + 3500]
    assert "_selective_no_progress += 1" in chunk, (
        "v112: selective branch must increment _selective_no_progress"
    )


def test_selective_escalates_after_3_rounds():
    """selective 连续 3 轮无进展 → 升级 global revert。"""
    src = inspect.getsource(co)
    pos = src.find("_selective_no_progress >= 3")
    assert pos > 0, (
        "v112: missing threshold check '_selective_no_progress >= 3'"
    )
    chunk = src[pos:pos + 2000]
    assert "[v112]" in chunk, (
        "v112: escalation must log with [v112] marker"
    )
    assert "escalat" in chunk.lower(), (
        "v112: escalation must mention 'escalate' in message"
    )


def test_best_update_resets_counter():
    """best 更新时必须重置 _selective_no_progress。"""
    src = inspect.getsource(co)
    pos = src.find("_best_score = score")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    assert "_selective_no_progress = 0" in chunk, (
        "v112: best-update path must reset _selective_no_progress"
    )


def test_escalation_block_triggers_early_stop_at_3_regressions():
    """Escalation 块内必须有 early-stop 触发 (_consecutive_regressions >= 3)。"""
    src = inspect.getsource(co)
    pos = src.find("_selective_no_progress >= 3")
    assert pos > 0
    # Within 4500 chars after the threshold check, must contain a
    # _consecutive_regressions >= 3 check that mirrors v111 fallback's
    # early-stop pattern (Delivering best + break). Window widened post
    # v112 delivery push fix which adds ~1000 chars before early-stop.
    chunk = src[pos:pos + 4500]
    assert "_consecutive_regressions >= 3" in chunk, (
        "v112: escalation must check _consecutive_regressions >= 3 "
        "for early-stop"
    )
    assert "Delivering best" in chunk, (
        "v112: escalation early-stop must log 'Delivering best ...'"
    )
    assert "break" in chunk, (
        "v112: escalation early-stop must break round loop"
    )
