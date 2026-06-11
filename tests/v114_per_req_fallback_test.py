"""v114-1 Layer A: diagnostic log when LLM returns empty per_requirement."""
import inspect

import pytest

from orchestration import _acceptance


def test_diagnostic_log_on_empty_per_req():
    src = inspect.getsource(_acceptance)
    # Must log raw response preview when results empty after retries exhausted
    assert "per_requirement_empty_dump" in src or \
           "LLM returned empty per_requirement" in src, (
        "v114-1A: must log diagnostic on empty per_requirement"
    )
    # Must include raw response preview
    assert "[:2000]" in src or "[:1500]" in src or "raw_response_preview" in src, (
        "v114-1A: diagnostic must include raw response preview"
    )


@pytest.mark.skip(
    reason="needs source change: the field-retry loop (for _field_attempt "
    "in range(...)) this test anchors on was deliberately removed in "
    "v117-D — orchestration._acceptance now accepts partial/empty per_req "
    "data via the per_req_empty_cap threshold instead of re-triggering a "
    "retry (see comment 'No field-retry loop in v117-D'). The test asserts "
    "a design that source no longer implements."
)
def test_empty_results_triggers_retry():
    """Layer B: retry loop must re-trigger when results is empty (not just missing fields)."""
    src = inspect.getsource(_acceptance)
    # Find retry loop body
    pos = src.find("for _field_attempt in range(")
    assert pos > 0
    chunk = src[pos:pos + 6000]
    # Must check `not results` as retry condition
    assert "not results" in chunk, (
        "v114-1B: retry loop must treat empty results as retryable"
    )
    # Must include specific prompt directive for empty case
    assert "empty" in chunk.lower() or "did not call" in chunk or "你必须" in chunk, (
        "v114-1B: retry prompt must instruct LLM to actually call submit_requirements"
    )


def test_synthesize_per_req_fallback_helper_exists():
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.7, "fatal_files": []},
        requirements=[{"id": "req-1"}, {"id": "req-2"}],
    )
    assert isinstance(result, dict)


def test_synthesize_per_req_defaults_to_overall_passed():
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.8, "fatal_files": []},
        requirements=[{"id": "req-1"}, {"id": "req-2"}],
    )
    assert "req-1" in result and "req-2" in result
    assert result["req-1"]["passed"] is True


def test_synthesize_per_req_marks_fatal_files_failed():
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.8, "fatal_files": ["frontend/req-2/HomePage.tsx"]},
        requirements=[{"id": "req-1"}, {"id": "req-2"}],
    )
    assert result["req-1"]["passed"] is True
    assert result["req-2"]["passed"] is False


def test_synthesize_per_req_low_overall_scores_failed():
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.3, "fatal_files": []},
        requirements=[{"id": "req-1"}],
    )
    assert result["req-1"]["passed"] is False


def test_run_scoring_calls_fallback_when_results_empty():
    import inspect
    src = inspect.getsource(_acceptance)
    assert "_synthesize_per_req_fallback" in src, (
        "v114-1C: _synthesize_per_req_fallback must be called"
    )
    pos_helper = src.find("_synthesize_per_req_fallback(")
    pos_dump = src.find("per_requirement_empty_dump")
    assert pos_helper > 0 and pos_dump > 0
    assert abs(pos_helper - pos_dump) < 3000, (
        "v114-1C: fallback synthesize must happen near empty-dump log"
    )


def test_synthesize_per_req_no_substring_false_positive():
    """v114-1C: rid='req-2' should not be marked failed by fatal path containing 'req-22'."""
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.8, "fatal_files": ["frontend/req-22/X.tsx"]},
        requirements=[{"id": "req-2"}, {"id": "req-22"}],
    )
    # req-2 should pass (substring should not match)
    assert result["req-2"]["passed"] is True
    # req-22 should fail (exact token match)
    assert result["req-22"]["passed"] is False
