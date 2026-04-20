"""v112 #2: Mock 实现在 scoring 中扣半分。"""
import inspect

from orchestration import _acceptance


def test_submit_requirements_schema_has_is_mock_fallback():
    """submit_requirements schema 必须包含 is_mock_fallback: boolean。"""
    src = inspect.getsource(_acceptance)
    pos = src.find('"name": "submit_requirements"')
    assert pos > 0, "submit_requirements tool not found"
    chunk = src[pos:pos + 6000]
    assert '"is_mock_fallback"' in chunk, (
        "v112: submit_requirements schema must add is_mock_fallback property"
    )
    assert '"type": "boolean"' in chunk, (
        "v112: is_mock_fallback must be boolean type"
    )


def test_scoring_prompt_contains_mock_identification_rules():
    """scoring_prompt 必须指导 LLM 识别 Mock 的判定规则。"""
    src = inspect.getsource(_acceptance)
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 5000]
    assert "is_mock_fallback" in chunk, (
        "v112: scoring_prompt must mention is_mock_fallback"
    )
    # Must include at least 2 of the Mock signals
    signals = ["apiMock", "硬编码", "TODO", "mockData", "mock"]
    hits = sum(1 for s in signals if s in chunk)
    assert hits >= 2, (
        f"v112: scoring_prompt must list Mock identification signals "
        f"(got {hits} of {signals})"
    )


def test_post_process_halves_mock_score():
    """_post_process_per_requirement 里 Mock 分数 × 0.5。"""
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert "is_mock_fallback" in chunk, (
        "v112: post_process must read is_mock_fallback field"
    )
    assert ("* 0.5" in chunk or "0.5" in chunk), (
        "v112: post_process must apply 0.5 penalty to mock scores"
    )
    assert "mock_penalty_applied" in chunk, (
        "v112: post_process must set mock_penalty_applied audit flag"
    )
