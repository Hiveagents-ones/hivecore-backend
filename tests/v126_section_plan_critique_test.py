"""v126 T4: SECTION_PLAN_CRITIQUE presence + wiring tests."""
from orchestration.agent_templates import _base


def test_section_plan_critique_exists():
    assert hasattr(_base, "SECTION_PLAN_CRITIQUE")
    s = _base.SECTION_PLAN_CRITIQUE
    # Core required output contract keywords
    for needle in (
        "brainstorm",
        "spec",
        "plan",
        "mitigations",
        "self_score",
        "completeness",
        "break_risk",
        "complexity",
        "test_coverage",
    ):
        assert needle in s, f"SECTION_PLAN_CRITIQUE missing key: {needle}"


def test_section_plan_critique_explains_when_triggered():
    s = _base.SECTION_PLAN_CRITIQUE
    # Must clarify: only on R2+ fix rounds
    assert "fix" in s.lower() or "修复" in s or "修订" in s


def test_section_plan_critique_explains_passed_reqs_protection():
    s = _base.SECTION_PLAN_CRITIQUE
    assert "passed" in s.lower() or "已通过" in s or "不破坏" in s


def test_code_backend_template_injects_section():
    from orchestration.agent_templates import code_backend
    # CLAUDE_MD has been .replace()'d at import time, so the SECTION text
    # should appear in the final string
    assert "plan_critique" not in code_backend.CLAUDE_MD or \
        "self_score" in code_backend.CLAUDE_MD, \
        "SECTION_PLAN_CRITIQUE not substituted into code_backend.CLAUDE_MD"
    assert "brainstorm" in code_backend.CLAUDE_MD
    assert "mitigations" in code_backend.CLAUDE_MD


def test_code_frontend_template_injects_section():
    from orchestration.agent_templates import code_frontend
    assert "brainstorm" in code_frontend.CLAUDE_MD
    assert "mitigations" in code_frontend.CLAUDE_MD


def test_design_template_injects_section():
    from orchestration.agent_templates import design
    assert "brainstorm" in design.CLAUDE_MD
    assert "mitigations" in design.CLAUDE_MD


def test_research_template_injects_section():
    from orchestration.agent_templates import research
    assert "brainstorm" in research.CLAUDE_MD
    assert "mitigations" in research.CLAUDE_MD
