"""Domain Dispatcher (尚书) unit tests."""
from __future__ import annotations
import json
from unittest.mock import MagicMock
import pytest
from hivecore_core.ones._blueprint_types import Blueprint, Fragment, DomainDispatch
from hivecore_core.ones._domain_dispatcher import DomainDispatcher

def _mock_model(dispatch_dict):
    mock_response = MagicMock()
    mock_response.text = json.dumps(dispatch_dict, ensure_ascii=False)
    return MagicMock(return_value=mock_response)

SAMPLE_DISPATCH = {
    "assignments": [{"fragment_id": "code-1", "agent_id": "frontend-react", "role": "frontend_dev", "notes": ""}],
    "integrator": {"agent_id": "fullstack-nextjs", "reason": "oversees merge"},
    "dag_edges": [{"from": "code-1", "to": "code-2"}],
}
SAMPLE_AGENTS = [
    {"agent_id": "frontend-react", "name": "React Dev", "tags": ["react"], "domains": ["frontend"]},
    {"agent_id": "fullstack-nextjs", "name": "Next.js", "tags": ["nextjs"], "domains": ["fullstack"]},
]

def _bp():
    return Blueprint(domain="code", fragments=[Fragment(fragment_id="code-1", title="UI",
        description="build", required_role="frontend_dev", acceptance="renders")], integration="git")

def test_dispatcher_assigns_agents():
    result = DomainDispatcher(model=_mock_model(SAMPLE_DISPATCH)).dispatch(
        domain="code", blueprint=_bp(), agent_pool=SAMPLE_AGENTS)
    assert isinstance(result, DomainDispatch)
    assert result.domain == "code"
    assert len(result.assignments) == 1
    assert result.assignments[0].agent_id == "frontend-react"
    assert result.integrator_agent_id == "fullstack-nextjs"

def test_dispatcher_handles_empty_pool():
    model = _mock_model(SAMPLE_DISPATCH)
    DomainDispatcher(model=model).dispatch(domain="code", blueprint=_bp(), agent_pool=[])
    prompt = str(model.call_args)
    assert "empty pool" in prompt.lower() or "(empty" in prompt

def test_dispatcher_handles_parse_failure():
    mock_response = MagicMock()
    mock_response.text = "bad json"
    model = MagicMock(return_value=mock_response)
    result = DomainDispatcher(model=model).dispatch(domain="code", blueprint=_bp(), agent_pool=SAMPLE_AGENTS)
    assert isinstance(result, DomainDispatch)
    assert result.assignments == []
