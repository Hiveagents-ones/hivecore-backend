"""SanshengOrchestrator integration test (mocked LLM)."""
from __future__ import annotations
import json
from unittest.mock import MagicMock
import pytest
from hivecore_core.aa._types import Requirement
from hivecore_core.ones._sansheng import SanshengOrchestrator, SanshengResult


def _mock_model(responses: list):
    """Model mock that yields responses in sequence."""
    side_effects = []
    for r in responses:
        mock_resp = MagicMock()
        mock_resp.text = json.dumps(r, ensure_ascii=False) if isinstance(r, (dict, list)) else r
        side_effects.append(mock_resp)
    return MagicMock(side_effect=side_effects)


AGENT_POOL = [
    {"agent_id": "backend-django", "name": "Django", "tags": ["django"], "domains": ["backend"]},
    {"agent_id": "frontend-react", "name": "React", "tags": ["react"], "domains": ["frontend"]},
    {"agent_id": "graphic-designer", "name": "Designer", "tags": ["logo"], "domains": ["design"]},
]


def test_single_domain_code_flow():
    """All-code: router uses LLM, one 三省 cycle."""
    model = _mock_model([
        # Router
        [{"id": "r1", "domain": "code"}],
        # Planner
        {"domain": "code", "fragments": [{"fragment_id": "code-1", "title": "API",
            "description": "REST", "required_role": "backend_dev", "acceptance": "200 OK"}],
         "integration": "docker", "dependencies": [], "cross_domain_inputs": [], "cross_domain_outputs": []},
        # Reviewer (approved)
        {"approved": True, "checks": {"completeness": {"status": "pass", "note": "ok"}},
         "feedback_to_zhongshu": None},
        # Dispatcher
        {"assignments": [{"fragment_id": "code-1", "agent_id": "backend-django",
                          "role": "backend_dev", "notes": ""}],
         "integrator": {"agent_id": "backend-django", "reason": "solo"}, "dag_edges": []},
    ])
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)
    reqs = {"r1": Requirement(tags=set(), domains={"backend"}, notes="Build REST API")}
    result = orch.plan(utterance="build api", requirements=reqs)
    assert isinstance(result, SanshengResult)
    assert len(result.domain_blueprints) == 1
    assert "code" in result.domain_blueprints
    assert result.cross_domain_edges == []


def test_mixed_domain_flow():
    """Mixed: router uses LLM, two 三省 cycles."""
    model = _mock_model([
        # Router (returns list)
        [{"id": "r1", "domain": "code"}, {"id": "r2", "domain": "design"}],
        # Code Planner
        {"domain": "code", "fragments": [{"fragment_id": "c-1", "title": "web",
         "description": "site", "required_role": "frontend_dev", "acceptance": "runs"}],
         "integration": "git", "dependencies": [],
         "cross_domain_inputs": ["品牌色值"], "cross_domain_outputs": []},
        # Code Reviewer (approved)
        {"approved": True, "checks": {}, "feedback_to_zhongshu": None},
        # Code Dispatcher
        {"assignments": [{"fragment_id": "c-1", "agent_id": "frontend-react",
                          "role": "dev", "notes": ""}],
         "integrator": {"agent_id": "frontend-react"}, "dag_edges": []},
        # Design Planner
        {"domain": "design", "fragments": [{"fragment_id": "d-1", "title": "logo",
         "description": "brand", "required_role": "graphic_designer", "acceptance": "SVG"}],
         "integration": "export", "dependencies": [],
         "cross_domain_inputs": [], "cross_domain_outputs": ["品牌规范（色值）"]},
        # Design Reviewer (approved)
        {"approved": True, "checks": {}, "feedback_to_zhongshu": None},
        # Design Dispatcher
        {"assignments": [{"fragment_id": "d-1", "agent_id": "graphic-designer",
                          "role": "designer", "notes": ""}],
         "integrator": {"agent_id": "graphic-designer"}, "dag_edges": []},
    ])
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)
    reqs = {
        "r1": Requirement(tags=set(), domains=set(), notes="Build website"),
        "r2": Requirement(tags=set(), domains=set(), notes="Design logo"),
    }
    result = orch.plan(utterance="platform with website and logo", requirements=reqs)
    assert len(result.domain_blueprints) == 2
    assert "code" in result.domain_blueprints
    assert "design" in result.domain_blueprints
    assert len(result.cross_domain_edges) >= 1


def test_rejection_triggers_resubmit():
    """Reviewer rejects v1 → planner resubmits → reviewer v2 approves."""
    model = _mock_model([
        # Router
        [{"id": "r1", "domain": "code"}],
        # Planner v1
        {"domain": "code", "fragments": [{"fragment_id": "c-1", "title": "api",
            "description": "build", "required_role": "dev", "acceptance": "ok"}],
         "integration": "git", "dependencies": [], "cross_domain_inputs": [], "cross_domain_outputs": []},
        # Reviewer v1 (rejected)
        {"approved": False, "checks": {"completeness": {"status": "fail", "note": "missing"}},
         "feedback_to_zhongshu": "add tests"},
        # Planner v2 (resubmit)
        {"domain": "code", "fragments": [
            {"fragment_id": "c-1", "title": "api", "description": "build", "required_role": "dev", "acceptance": "ok"},
            {"fragment_id": "c-2", "title": "tests", "description": "test", "required_role": "qa", "acceptance": "pass"},
         ], "integration": "git", "dependencies": [], "cross_domain_inputs": [], "cross_domain_outputs": []},
        # Reviewer v2 (approved)
        {"approved": True, "checks": {}, "feedback_to_zhongshu": None},
        # Dispatcher
        {"assignments": [
            {"fragment_id": "c-1", "agent_id": "backend-django", "role": "dev", "notes": ""},
            {"fragment_id": "c-2", "agent_id": "backend-django", "role": "qa", "notes": ""},
        ], "integrator": {"agent_id": "backend-django"}, "dag_edges": []},
    ])
    orch = SanshengOrchestrator(model=model, agent_pool=AGENT_POOL)
    reqs = {"r1": Requirement(tags=set(), domains={"backend"}, notes="API")}
    result = orch.plan(utterance="api", requirements=reqs)
    assert len(result.domain_blueprints["code"].fragments) == 2  # v2 has 2 fragments
