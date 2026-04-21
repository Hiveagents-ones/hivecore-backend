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
