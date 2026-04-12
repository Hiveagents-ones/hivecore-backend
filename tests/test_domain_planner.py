"""Domain Planner (中书) unit tests."""
from __future__ import annotations
import json
from unittest.mock import MagicMock
import pytest
from hivecore_core.aa._types import Requirement
from hivecore_core.ones._blueprint_types import Blueprint
from hivecore_core.ones._domain_planner import DomainPlanner

def _mock_model(response_dict):
    mock_response = MagicMock()
    mock_response.text = json.dumps(response_dict, ensure_ascii=False)
    return MagicMock(return_value=mock_response)

SAMPLE_CODE_BP = {
    "domain": "code", "tech_stack": {"frontend": "React"},
    "fragments": [{"fragment_id": "code-1", "title": "API", "description": "REST endpoints",
                    "required_role": "backend_dev", "acceptance": "tested", "files_touched": ["api.py"]}],
    "integration": "Docker", "dependencies": [{"from": "code-1", "to": "code-2", "reason": "x"}],
    "cross_domain_inputs": [], "cross_domain_outputs": ["website URL"],
}

def test_planner_generates_blueprint():
    model = _mock_model(SAMPLE_CODE_BP)
    planner = DomainPlanner(model=model)
    reqs = {"req-1": Requirement(tags=set(), domains=set(), notes="Build API")}
    bp = planner.plan(domain="code", utterance="web app", requirements=reqs)
    assert isinstance(bp, Blueprint)
    assert bp.domain == "code"
    assert len(bp.fragments) == 1
    assert bp.fragments[0].domain == "code"
    model.assert_called_once()

def test_planner_includes_feedback():
    model = _mock_model(SAMPLE_CODE_BP)
    planner = DomainPlanner(model=model)
    reqs = {"req-1": Requirement(tags=set(), domains=set(), notes="API")}
    planner.plan(domain="code", utterance="app", requirements=reqs, feedback="add editing")
    prompt = str(model.call_args)
    assert "add editing" in prompt

def test_planner_media_uses_media_prompt():
    model = _mock_model({"domain": "media", "fragments": [{"fragment_id": "m-1", "title": "article",
        "description": "write", "required_role": "content_writer", "acceptance": "1000 words"}],
        "integration": "editor merges", "dependencies": [], "cross_domain_inputs": [], "cross_domain_outputs": []})
    planner = DomainPlanner(model=model)
    reqs = {"req-1": Requirement(tags=set(), domains=set(), notes="Write article")}
    bp = planner.plan(domain="media", utterance="write report", requirements=reqs)
    assert bp.domain == "media"

def test_planner_handles_parse_failure():
    mock_response = MagicMock()
    mock_response.text = "invalid json garbage"
    model = MagicMock(return_value=mock_response)
    planner = DomainPlanner(model=model)
    reqs = {"req-1": Requirement(tags=set(), domains=set(), notes="test")}
    bp = planner.plan(domain="code", utterance="test", requirements=reqs)
    assert isinstance(bp, Blueprint)
    assert bp.fragments == []
