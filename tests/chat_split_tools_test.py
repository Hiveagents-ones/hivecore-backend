# -*- coding: utf-8 -*-
"""Unit tests for chat_service split tools (Plan B + Plan 1)."""
import pytest


def test_save_reqs_and_decisions_tool_exists_and_has_required_fields():
    from api.chat_service import SAVE_REQS_AND_DECISIONS_TOOL

    assert SAVE_REQS_AND_DECISIONS_TOOL["name"] == "save_requirements_and_decisions"
    schema = SAVE_REQS_AND_DECISIONS_TOOL["input_schema"]
    assert set(schema["required"]) == {"requirement_operations", "decisions"}
    # 字段定义复用自 FEATURE_DECISIONS_TOOL
    assert "requirement_operations" in schema["properties"]
    assert "decisions" in schema["properties"]


def test_infer_blueprint_tool_exists_and_has_required_fields():
    from api.chat_service import INFER_BLUEPRINT_TOOL

    assert INFER_BLUEPRINT_TOOL["name"] == "infer_blueprint"
    schema = INFER_BLUEPRINT_TOOL["input_schema"]
    assert set(schema["required"]) == {
        "project_name", "artifact_type",
        "deployment_topology", "deliverables",
    }
    assert "project_name" in schema["properties"]
    assert "artifact_type" in schema["properties"]
    assert "deployment_topology" in schema["properties"]
    assert "deliverables" in schema["properties"]


def test_requirement_rule_and_blueprint_rule_class_attributes():
    from api.chat_service import AAChatService

    assert hasattr(AAChatService, "REQUIREMENT_RULE")
    assert hasattr(AAChatService, "BLUEPRINT_RULE")
    assert "save_requirements_and_decisions" in AAChatService.REQUIREMENT_RULE
    assert "infer_blueprint" in AAChatService.BLUEPRINT_RULE
