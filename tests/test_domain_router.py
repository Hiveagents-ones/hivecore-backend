# backend/tests/test_domain_router.py
"""Domain Router unit tests."""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import pytest

from hivecore_core.aa._types import Requirement
from hivecore_core.ones._domain_router import DomainRouter, VALID_DOMAINS


def _make_requirements(specs: list[tuple[str, str]]) -> dict[str, Requirement]:
    return {
        rid: Requirement(tags=set(), domains=set(), notes=notes)
        for rid, notes in specs
    }


def _mock_model_response(domain_map: dict[str, str]) -> MagicMock:
    items = [{"id": k, "domain": v} for k, v in domain_map.items()]
    mock_response = MagicMock()
    mock_response.text = json.dumps(items)
    return MagicMock(return_value=mock_response)


def test_router_tags_mixed_requirements():
    domain_map = {"req-1": "code", "req-2": "media", "req-3": "design"}
    mock_model = _mock_model_response(domain_map)
    router = DomainRouter(model=mock_model)
    reqs = _make_requirements([("req-1", "Build REST API"), ("req-2", "Write blog"), ("req-3", "Design logo")])
    result = router.tag(utterance="Build a platform", requirements=reqs)
    assert result == {"req-1": "code", "req-2": "media", "req-3": "design"}


def test_router_falls_back_to_code_on_invalid_domain():
    domain_map = {"req-1": "invalid_domain", "req-2": "code"}
    mock_model = _mock_model_response(domain_map)
    router = DomainRouter(model=mock_model)
    reqs = _make_requirements([("req-1", "something"), ("req-2", "API")])
    result = router.tag(utterance="do stuff", requirements=reqs)
    assert result["req-1"] == "code"
    assert result["req-2"] == "code"


def test_router_always_calls_llm():
    """Router always uses LLM, no heuristic bypass."""
    domain_map = {"req-1": "code", "req-2": "code"}
    mock_model = _mock_model_response(domain_map)
    router = DomainRouter(model=mock_model)
    reqs = _make_requirements([("req-1", "Build frontend"), ("req-2", "Build API")])
    result = router.tag(utterance="build a web app", requirements=reqs)
    assert all(v == "code" for v in result.values())
    mock_model.assert_called_once()  # LLM was called, not skipped


def test_router_no_model_defaults_code():
    router = DomainRouter(model=None)
    reqs = _make_requirements([("req-1", "something")])
    result = router.tag(utterance="do something", requirements=reqs)
    assert result == {"req-1": "code"}
