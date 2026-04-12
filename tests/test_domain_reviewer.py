"""Domain Reviewer (门下) unit tests."""
from __future__ import annotations
import json
from unittest.mock import MagicMock
import pytest
from hivecore_core.aa._types import Requirement
from hivecore_core.ones._blueprint_types import Blueprint, Fragment, ReviewResult
from hivecore_core.ones._domain_reviewer import DomainReviewer

def _mock_model(review_dict):
    mock_response = MagicMock()
    mock_response.text = json.dumps(review_dict, ensure_ascii=False)
    return MagicMock(return_value=mock_response)

APPROVED = {"approved": True, "checks": {"completeness": {"status": "pass", "note": "ok"}}, "feedback_to_zhongshu": None}
REJECTED = {"approved": False, "checks": {"completeness": {"status": "fail", "note": "missing X"}}, "feedback_to_zhongshu": "Add X"}

def _bp():
    return Blueprint(domain="code", fragments=[Fragment(fragment_id="c-1", title="API",
        description="build", required_role="backend_dev", acceptance="tests pass")], integration="git")

def test_reviewer_approves():
    result = DomainReviewer(model=_mock_model(APPROVED)).review(
        domain="code", utterance="app", requirements={"r1": Requirement(tags=set(), domains=set(), notes="API")},
        blueprint=_bp())
    assert isinstance(result, ReviewResult)
    assert result.approved

def test_reviewer_rejects():
    result = DomainReviewer(model=_mock_model(REJECTED)).review(
        domain="code", utterance="app", requirements={"r1": Requirement(tags=set(), domains=set(), notes="API")},
        blueprint=_bp())
    assert not result.approved
    assert result.feedback == "Add X"

def test_reviewer_v2_includes_round_context():
    model = _mock_model(APPROVED)
    DomainReviewer(model=model).review(
        domain="code", utterance="app", requirements={"r1": Requirement(tags=set(), domains=set(), notes="API")},
        blueprint=_bp(), v1_feedback="Add feature X")
    prompt_text = str(model.call_args)
    assert "第 2 轮" in prompt_text or "修订稿" in prompt_text

def test_reviewer_handles_parse_failure():
    mock_response = MagicMock()
    mock_response.text = "garbage"
    model = MagicMock(return_value=mock_response)
    result = DomainReviewer(model=model).review(
        domain="code", utterance="app", requirements={"r1": Requirement(tags=set(), domains=set(), notes="API")},
        blueprint=_bp())
    assert result.approved  # default on parse failure
