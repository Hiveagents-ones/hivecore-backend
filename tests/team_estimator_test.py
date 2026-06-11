# -*- coding: utf-8 -*-
"""Tests for the lightweight in-stream team estimator."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest


def _sample_requirements():
    return [
        {"id": "req-1", "content": "Build login page"},
        {"id": "req-2", "content": "Build dashboard"},
        {"id": "req-3", "content": "Implement REST API"},
    ]


def test_estimate_team_returns_roles_on_success():
    """Normal LLM tool_use output -> structured roles dict."""
    from api.team_estimator import estimate_team

    fake_tool_input = {
        "roles": [
            {
                "name": "前端工程师",
                "brief": "搭建页面与交互",
                "assigned_requirement_ids": ["req-1", "req-2"],
            },
            {
                "name": "后端工程师",
                "brief": "实现接口与数据",
                "assigned_requirement_ids": ["req-3"],
            },
        ]
    }

    fake_msg = MagicMock()
    fake_block = MagicMock()
    fake_block.type = "tool_use"
    fake_block.name = "estimate_team_roles"
    fake_block.input = fake_tool_input
    fake_msg.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_msg

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team(_sample_requirements())

    assert result["roles"] == fake_tool_input["roles"]
    assert result.get("error", "") == ""


def test_estimate_team_returns_empty_on_no_tool_use():
    """LLM returned text only (no tool_use block) -> empty roles + error string."""
    from api.team_estimator import estimate_team

    fake_block = MagicMock()
    fake_block.type = "text"
    fake_msg = MagicMock()
    fake_msg.content = [fake_block]

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake_msg

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team(_sample_requirements())

    assert result["roles"] == []
    assert "no tool_use" in result["error"].lower()


def test_estimate_team_returns_empty_on_llm_exception():
    """LLM call raises -> empty roles + exception message in error."""
    from api.team_estimator import estimate_team

    fake_client = MagicMock()
    fake_client.messages.create.side_effect = RuntimeError("network down")

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team(_sample_requirements())

    assert result["roles"] == []
    assert "network down" in result["error"]


def test_estimate_team_returns_empty_on_empty_input():
    """Empty requirements list -> empty roles, no LLM call."""
    from api.team_estimator import estimate_team

    fake_client = MagicMock()

    with patch("api.team_estimator._build_client", return_value=(fake_client, "qwen3.5-plus")):
        result = estimate_team([])

    assert result["roles"] == []
    assert "empty" in result["error"].lower()
    fake_client.messages.create.assert_not_called()
