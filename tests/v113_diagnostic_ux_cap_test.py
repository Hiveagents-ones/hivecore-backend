"""v113-B: diagnostic UX cap schema + scoring_prompt + helpers."""
import inspect

from orchestration import _acceptance


def test_submit_score_schema_has_ux_failure_reason():
    src = inspect.getsource(_acceptance)
    pos = src.find('"name": "submit_score"')
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert '"ux_failure_reason"' in chunk, (
        "v113-B: submit_score schema must add ux_failure_reason"
    )
    # enum members
    for member in ("verifier_incomplete", "backend_drift",
                   "frontend_mock", "frontend_fatal", "mixed", "none"):
        assert f'"{member}"' in chunk, f"enum missing: {member}"


def test_scoring_prompt_contains_ux_diagnostic():
    src = inspect.getsource(_acceptance)
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 8000]
    assert "UX 根因分类" in chunk or "ux_failure_reason" in chunk, (
        "v113-B: scoring_prompt must explain ux_failure_reason"
    )
    # must list categories
    for member in ("verifier_incomplete", "backend_drift", "frontend_mock", "frontend_fatal"):
        assert member in chunk, f"scoring prompt missing category: {member}"


def test_parse_tool_history_counts_correctly():
    from orchestration._acceptance import _parse_tool_history
    history = [
        {"name": "mcp__playwright__browser_click", "desc": "click .card"},
        {"name": "mcp__playwright__browser_click", "desc": "click button"},
        {"name": "mcp__playwright__browser_network_requests", "desc": "network"},
        {"name": "mcp__playwright__browser_fill_form", "desc": "form"},
        {"name": "mcp__playwright__browser_take_screenshot", "desc": "shot"},
        {"name": "mcp__playwright__browser_console_messages", "desc": "console"},
        {"name": "Bash", "desc": "unrelated"},
    ]
    counts = _parse_tool_history(history)
    assert counts["click"] == 2
    assert counts["network"] == 1
    assert counts["fill"] == 1
    assert counts["snapshot"] == 1
    assert counts["console"] == 1


def test_parse_tool_history_empty():
    from orchestration._acceptance import _parse_tool_history
    assert _parse_tool_history([])["click"] == 0
    assert _parse_tool_history(None)["network"] == 0


def test_classify_ux_failure_llm_verifier_incomplete_override():
    """LLM 标 verifier_incomplete 但 transcript 显示充分交互 → 覆盖。"""
    from orchestration._acceptance import _classify_ux_failure
    acceptance = {"ux_failure_reason": "verifier_incomplete"}
    history = [{"name": "mcp__playwright__browser_click"}] * 6 + \
              [{"name": "mcp__playwright__browser_network_requests"}] * 4 + \
              [{"name": "mcp__playwright__browser_fill_form"}] * 4
    reason, verified = _classify_ux_failure(
        acceptance, history, {"total": 10, "errors_404_500": 1},
    )
    # transcript 证明充分 → LLM 撒谎 → 以程序为准
    assert reason != "verifier_incomplete"
    assert verified is False


def test_classify_ux_failure_accepts_llm_when_transcript_agrees():
    """LLM 标 verifier_incomplete 且 transcript 显示交互不足 → 接受。"""
    from orchestration._acceptance import _classify_ux_failure
    acceptance = {"ux_failure_reason": "verifier_incomplete"}
    history = [{"name": "mcp__playwright__browser_click"}] * 2  # too few
    reason, verified = _classify_ux_failure(
        acceptance, history, {"total": 10, "errors_404_500": 1},
    )
    assert reason == "verifier_incomplete"
    assert verified is True


def test_apply_diagnostic_cap_verifier_incomplete_no_cap():
    from orchestration._acceptance import _apply_diagnostic_cap
    score, cap_log = _apply_diagnostic_cap({}, 0.82, "verifier_incomplete")
    assert score == 0.82  # no cap
    assert "verifier_incomplete" in cap_log


def test_apply_diagnostic_cap_backend_drift_07():
    from orchestration._acceptance import _apply_diagnostic_cap
    score, _ = _apply_diagnostic_cap({}, 0.80, "backend_drift")
    assert abs(score - 0.56) < 0.01


def test_apply_diagnostic_cap_frontend_fatal_05_with_floor():
    from orchestration._acceptance import _apply_diagnostic_cap
    score, _ = _apply_diagnostic_cap({}, 0.80, "frontend_fatal")
    assert abs(score - 0.40) < 0.01
    # floor 0.20
    low, _ = _apply_diagnostic_cap({}, 0.10, "frontend_fatal")
    assert low == 0.20  # hard floor


def test_ux_runner_stashes_tool_history():
    """_run_ux_validation 必须 stash result.tool_history 到 self。"""
    import inspect
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    pos = src.find('phase="ux-validation"')
    assert pos > 0
    chunk = src[pos:pos + 800]
    assert "_ux_tool_history" in chunk or "tool_history" in chunk, (
        "v113-B: _run_ux_validation must stash tool_history for downstream cap"
    )


def test_post_process_calls_diagnostic_cap():
    import inspect
    from orchestration import _acceptance
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    chunk = src[pos:pos + 8000]
    assert "_classify_ux_failure" in chunk, (
        "v113-B: _post_process vicinity must call _classify_ux_failure"
    )
    assert "_apply_diagnostic_cap" in chunk, (
        "v113-B: _post_process vicinity must call _apply_diagnostic_cap"
    )
