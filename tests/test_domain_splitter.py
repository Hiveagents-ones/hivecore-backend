# -*- coding: utf-8 -*-
"""Pure unit tests for orchestration.domain_splitter.

No Django, no LLM, no database — all tests are synchronous or use
asyncio.run().
"""
from __future__ import annotations

import json
import sys
import os

import pytest

# Ensure backend root is on sys.path so imports resolve without Django setup
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from orchestration.domain_splitter import (
    _assign_members_to_departments,
    _build_split_prompt,
    _parse_split_result,
)


# ---------------------------------------------------------------------------
# Fixtures / helpers
# ---------------------------------------------------------------------------

_VALID_RESULT = {
    "departments": [
        {
            "name": "代码部",
            "description": "负责前后端开发",
            "requirement_ids": [1, 2],
            "member_roles": ["前端工程师", "后端工程师"],
        },
        {
            "name": "内容部",
            "description": "负责文案与运营",
            "requirement_ids": [3],
            "member_roles": ["内容策划"],
        },
    ],
    "cross_domain_deps": [
        {
            "from_dept": "内容部",
            "to_dept": "代码部",
            "description": "内容部提供文案素材供代码部渲染",
        }
    ],
}

_SINGLE_DEPT_RESULT = {
    "departments": [
        {
            "name": "代码部",
            "description": "全栈开发",
            "requirement_ids": [1, 2, 3],
            "member_roles": ["前端工程师", "后端工程师"],
        }
    ],
    "cross_domain_deps": [],
}


# ---------------------------------------------------------------------------
# test_parse_split_result_valid
# ---------------------------------------------------------------------------


def test_parse_split_result_valid():
    """parse well-formed JSON string → returns dict with departments key."""
    raw = json.dumps(_VALID_RESULT)
    result = _parse_split_result(raw)
    assert result is not None
    assert "departments" in result
    assert len(result["departments"]) == 2
    assert result["departments"][0]["name"] == "代码部"


# ---------------------------------------------------------------------------
# test_parse_split_result_single_domain
# ---------------------------------------------------------------------------


def test_parse_split_result_single_domain():
    """parse single-department JSON → returns dict with one department."""
    raw = json.dumps(_SINGLE_DEPT_RESULT)
    result = _parse_split_result(raw)
    assert result is not None
    assert len(result["departments"]) == 1
    assert result["departments"][0]["name"] == "代码部"


# ---------------------------------------------------------------------------
# test_parse_split_result_malformed_json
# ---------------------------------------------------------------------------


def test_parse_split_result_malformed_json():
    """Malformed / non-JSON input → returns None gracefully."""
    result = _parse_split_result("this is not json at all {broken")
    assert result is None


# ---------------------------------------------------------------------------
# test_parse_split_result_json_in_markdown
# ---------------------------------------------------------------------------


def test_parse_split_result_json_in_markdown():
    """JSON wrapped in ```json ... ``` markdown block → extracts correctly."""
    markdown_wrapped = f"```json\n{json.dumps(_VALID_RESULT)}\n```"
    result = _parse_split_result(markdown_wrapped)
    assert result is not None
    assert "departments" in result
    assert len(result["departments"]) == 2


# ---------------------------------------------------------------------------
# test_build_split_prompt
# ---------------------------------------------------------------------------


def test_build_split_prompt():
    """Prompt contains requirements, team member roles, and format instructions."""
    requirements = [
        {"id": 1, "content": "构建用户登录页面", "type": "feature"},
        {"id": 2, "content": "撰写产品介绍文案", "type": "content"},
    ]
    team_members = [
        {"role": "前端工程师", "name": "Alice", "agent_id": "agt-001"},
        {"role": "内容策划", "name": "Bob", "agent_id": "agt-002"},
    ]
    prompt = _build_split_prompt(requirements, team_members)

    # Prompt must be a non-empty string
    assert isinstance(prompt, str)
    assert len(prompt) > 0

    # Must include requirement content
    assert "构建用户登录页面" in prompt
    assert "撰写产品介绍文案" in prompt

    # Must include team member roles
    assert "前端工程师" in prompt
    assert "内容策划" in prompt

    # Must reference the output format keys
    assert "departments" in prompt
    assert "requirement_ids" in prompt
    assert "member_roles" in prompt


# ---------------------------------------------------------------------------
# test_assign_members_to_departments
# ---------------------------------------------------------------------------


def test_assign_members_to_departments():
    """Members matched to departments by exact or substring role match."""
    departments = [
        {"name": "代码部", "member_roles": ["前端工程师", "后端工程师"]},
        {"name": "内容部", "member_roles": ["内容策划"]},
    ]
    team_members = [
        {"agent_id": "agt-001", "role": "前端工程师"},
        {"agent_id": "agt-002", "role": "后端工程师"},
        {"agent_id": "agt-003", "role": "内容策划"},
    ]
    mapping = _assign_members_to_departments(departments, team_members)

    assert "代码部" in mapping
    assert "内容部" in mapping
    assert "agt-001" in mapping["代码部"]
    assert "agt-002" in mapping["代码部"]
    assert "agt-003" in mapping["内容部"]


# ---------------------------------------------------------------------------
# test_assign_members_unmatched_fallback
# ---------------------------------------------------------------------------


def test_assign_members_unmatched_fallback():
    """Members with no matching role fall back to the first department."""
    departments = [
        {"name": "代码部", "member_roles": ["前端工程师"]},
        {"name": "内容部", "member_roles": ["内容策划"]},
    ]
    team_members = [
        {"agent_id": "agt-001", "role": "前端工程师"},
        {"agent_id": "agt-999", "role": "不存在的角色"},  # unmatched
    ]
    mapping = _assign_members_to_departments(departments, team_members)

    # Unmatched member must land in the first department
    assert "agt-999" in mapping["代码部"]
    # Matched member stays in correct department
    assert "agt-001" in mapping["代码部"]
