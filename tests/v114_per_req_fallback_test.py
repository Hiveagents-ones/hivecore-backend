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
