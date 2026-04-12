"""Tests for _blueprint_types dataclasses."""
import pytest
from hivecore_core.ones._blueprint_types import (
    Blueprint,
    CrossDomainEdge,
    DomainDispatch,
    Fragment,
    FragmentAssignment,
    ReviewCheck,
    ReviewResult,
)


def test_fragment_creation() -> None:
    """Fragment can be created with required fields and defaults are correct."""
    f = Fragment(
        fragment_id="f1",
        title="Setup DB",
        description="Create database schema",
        required_role="backend",
        acceptance="Schema deployed",
    )
    assert f.fragment_id == "f1"
    assert f.title == "Setup DB"
    assert f.domain == ""
    assert f.files_touched == []
    assert f.word_count == 0
    assert f.extra == {}


def test_blueprint_creation() -> None:
    """Blueprint can be created with defaults and fields are correct."""
    frag = Fragment(
        fragment_id="f1",
        title="API design",
        description="Design REST API",
        required_role="backend",
        acceptance="Swagger doc generated",
        domain="backend",
    )
    bp = Blueprint(domain="backend", fragments=[frag], integration="Merge via PR")
    assert bp.domain == "backend"
    assert len(bp.fragments) == 1
    assert bp.fragments[0].fragment_id == "f1"
    assert bp.integration == "Merge via PR"
    assert bp.dependencies == []
    assert bp.cross_domain_inputs == []
    assert bp.cross_domain_outputs == []


def test_blueprint_from_dict() -> None:
    """Blueprint.from_dict correctly parses a raw LLM dict."""
    data = {
        "domain": "frontend",
        "fragments": [
            {
                "fragment_id": "f2",
                "title": "Login page",
                "description": "Build login UI",
                "required_role": "frontend",
                "acceptance": "Login works",
                "domain": "frontend",
                "files_touched": ["src/Login.tsx"],
            }
        ],
        "integration": "npm build",
        "dependencies": [["f1", "f2"]],
        "cross_domain_inputs": ["auth token schema"],
        "cross_domain_outputs": ["login page URL"],
        "something_extra": "ignored in extra",
    }
    bp = Blueprint.from_dict(data)
    assert bp.domain == "frontend"
    assert len(bp.fragments) == 1
    assert bp.fragments[0].fragment_id == "f2"
    assert bp.fragments[0].files_touched == ["src/Login.tsx"]
    assert bp.dependencies == [("f1", "f2")]
    assert bp.cross_domain_inputs == ["auth token schema"]
    assert bp.cross_domain_outputs == ["login page URL"]
    assert bp.extra.get("something_extra") == "ignored in extra"


def test_review_result_has_fails() -> None:
    """ReviewResult.has_fails returns True when any check is 'fail'."""
    rr = ReviewResult(
        approved=False,
        checks={
            "completeness": ReviewCheck(status="pass"),
            "consistency": ReviewCheck(status="fail", note="Missing endpoint"),
        },
        feedback="Fix consistency issues",
    )
    assert rr.has_fails() is True
    assert rr.has_only_warnings() is False


def test_review_result_has_only_warnings() -> None:
    """ReviewResult.has_only_warnings returns True for warn-only checks."""
    rr = ReviewResult(
        approved=True,
        checks={
            "completeness": ReviewCheck(status="pass"),
            "style": ReviewCheck(status="warn", note="Missing docstring"),
        },
    )
    assert rr.has_fails() is False
    assert rr.has_only_warnings() is True


def test_review_result_from_dict() -> None:
    """ReviewResult.from_dict correctly parses checks dict."""
    data = {
        "approved": True,
        "checks": {
            "completeness": {"status": "pass", "note": "All good"},
            "edge_cases": {"status": "warn", "note": "Consider null input"},
        },
        "feedback": "Minor warnings only",
    }
    rr = ReviewResult.from_dict(data)
    assert rr.approved is True
    assert rr.checks["completeness"].status == "pass"
    assert rr.checks["edge_cases"].status == "warn"
    assert rr.feedback == "Minor warnings only"
    assert rr.has_only_warnings() is True


def test_cross_domain_edge() -> None:
    """CrossDomainEdge stores from/to domain and descriptions."""
    edge = CrossDomainEdge(
        from_domain="backend",
        to_domain="frontend",
        output_description="JWT auth token",
        input_description="Authorization header value",
    )
    assert edge.from_domain == "backend"
    assert edge.to_domain == "frontend"
    assert edge.output_description == "JWT auth token"
    assert edge.input_description == "Authorization header value"


def test_blueprint_from_dict_parses_dependencies() -> None:
    """Blueprint.from_dict handles both list-of-lists and list-of-dicts for dependencies."""
    data_list = {
        "domain": "backend",
        "dependencies": [["f1", "f2"], ["f2", "f3"]],
    }
    bp_list = Blueprint.from_dict(data_list)
    assert bp_list.dependencies == [("f1", "f2"), ("f2", "f3")]

    data_dict = {
        "domain": "backend",
        "dependencies": [
            {"from": "fA", "to": "fB"},
            {"from": "fB", "to": "fC"},
        ],
    }
    bp_dict = Blueprint.from_dict(data_dict)
    assert bp_dict.dependencies == [("fA", "fB"), ("fB", "fC")]


def test_blueprint_from_dict_dependency_with_extra_keys() -> None:
    """Regression: dependency dict with 'reason' key must use from/to, not positional."""
    data = {
        "domain": "code",
        "fragments": [],
        "integration": "",
        "dependencies": [
            {"reason": "needs database", "from": "c-1", "to": "c-2"},
            {"from": "c-2", "to": "c-3", "reason": "API before UI", "priority": "high"},
        ],
    }
    bp = Blueprint.from_dict(data)
    assert bp.dependencies == [("c-1", "c-2"), ("c-2", "c-3")]


def test_domain_dispatch_from_dict() -> None:
    """DomainDispatch.from_dict correctly parses assignments and dag_edges."""
    data = {
        "assignments": [
            {"fragment_id": "f1", "agent_id": "agent-001", "role": "backend", "notes": "focus on DB"},
            {"fragment_id": "f2", "agent_id": "agent-002", "role": "backend"},
        ],
        "integrator_agent_id": "agent-003",
        "dag_edges": [["f1", "f2"], {"from": "f2", "to": "f3"}],
    }
    dispatch = DomainDispatch.from_dict(data, domain="backend")
    assert dispatch.domain == "backend"
    assert len(dispatch.assignments) == 2
    assert dispatch.assignments[0].fragment_id == "f1"
    assert dispatch.assignments[0].agent_id == "agent-001"
    assert dispatch.assignments[1].notes == ""
    assert dispatch.integrator_agent_id == "agent-003"
    assert dispatch.dag_edges == [("f1", "f2"), ("f2", "f3")]
