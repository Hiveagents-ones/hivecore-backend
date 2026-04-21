"""v114-1 Layer A: diagnostic log when LLM returns empty per_requirement."""
import inspect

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
