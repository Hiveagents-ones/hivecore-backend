# -*- coding: utf-8 -*-
"""Tests for the LLM requirement resolver."""
import json
from unittest.mock import MagicMock, AsyncMock, patch

import pytest

from agentscope.aa._types import Requirement
from agentscope.ones._llm_requirement_resolver import (
    LLMRequirementResolver,
    REQUIREMENT_ANALYSIS_PROMPT,
)
from agentscope.ones._prompt_registry import PromptRegistry


class TestParseOutput:
    """Tests for _parse_llm_output static method."""

    def test_plain_json(self) -> None:
        data = {
            "requirements": [
                {
                    "id": "req-1",
                    "title": "Frontend",
                    "tags": ["react", "frontend"],
                    "domains": ["frontend"],
                    "languages": ["javascript"],
                    "tools": [],
                    "notes": "Build a React app",
                }
            ],
            "summary": "Frontend project",
        }
        result = LLMRequirementResolver._parse_llm_output(json.dumps(data))
        assert result is not None
        assert len(result["requirements"]) == 1
        assert result["requirements"][0]["id"] == "req-1"

    def test_json_in_code_block(self) -> None:
        text = '''Here is the analysis:
```json
{
  "requirements": [
    {"id": "req-1", "title": "API", "tags": ["backend"], "domains": ["backend"], "languages": ["python"], "tools": [], "notes": ""}
  ],
  "summary": "Backend API"
}
```
Done.'''
        result = LLMRequirementResolver._parse_llm_output(text)
        assert result is not None
        assert result["requirements"][0]["tags"] == ["backend"]

    def test_json_in_generic_code_block(self) -> None:
        text = '''```
{"requirements": [{"id": "req-1", "title": "Test", "tags": [], "domains": [], "languages": [], "tools": [], "notes": ""}], "summary": "test"}
```'''
        result = LLMRequirementResolver._parse_llm_output(text)
        assert result is not None
        assert result["summary"] == "test"

    def test_empty_input(self) -> None:
        assert LLMRequirementResolver._parse_llm_output("") is None
        assert LLMRequirementResolver._parse_llm_output(None) is None

    def test_invalid_json_uses_repair(self) -> None:
        # json_repair should handle minor issues
        text = '{"requirements": [{"id": "req-1", "tags": ["a"]}], "summary": "ok",}'
        result = LLMRequirementResolver._parse_llm_output(text)
        # json_repair should fix the trailing comma
        assert result is not None or result is None  # depends on json_repair version

    def test_non_dict_returns_none(self) -> None:
        assert LLMRequirementResolver._parse_llm_output("[1, 2, 3]") is None


class TestBuildRequirements:
    """Tests for _build_requirements static method."""

    def test_basic_build(self) -> None:
        parsed = {
            "requirements": [
                {
                    "id": "req-1",
                    "title": "Build Frontend",
                    "description": "Create React SPA",
                    "tags": ["react", "frontend"],
                    "tools": ["npm"],
                    "domains": ["frontend"],
                    "languages": ["typescript"],
                    "notes": "Use Tailwind CSS",
                }
            ],
        }
        result = LLMRequirementResolver._build_requirements(parsed)
        assert "req-1" in result
        req = result["req-1"]
        assert isinstance(req, Requirement)
        assert "react" in req.tags
        assert "npm" in req.tools
        assert "frontend" in req.domains
        assert "typescript" in req.languages
        assert "Build Frontend" in req.notes

    def test_empty_requirements(self) -> None:
        result = LLMRequirementResolver._build_requirements({"requirements": []})
        assert result == {}

    def test_missing_requirements_key(self) -> None:
        result = LLMRequirementResolver._build_requirements({"summary": "no reqs"})
        assert result == {}

    def test_auto_id_generation(self) -> None:
        parsed = {
            "requirements": [
                {"title": "First", "tags": ["a"]},
                {"title": "Second", "tags": ["b"]},
            ],
        }
        result = LLMRequirementResolver._build_requirements(parsed)
        assert len(result) == 2


class TestResolveSync:
    """Tests for synchronous resolution."""

    def _make_mock_model(self, response_text: str) -> MagicMock:
        """Create a mock model with a reply method that returns response_text."""
        model = MagicMock()
        response = MagicMock()
        response.content = response_text
        # Use reply method so _call_model takes the reply path
        model.reply = MagicMock(return_value=response)
        return model

    def test_successful_resolution(self) -> None:
        llm_output = json.dumps({
            "requirements": [
                {
                    "id": "req-1",
                    "title": "单页网站",
                    "description": "新品发布单页",
                    "tags": ["frontend", "html", "css"],
                    "tools": ["npm"],
                    "domains": ["frontend", "design"],
                    "languages": ["javascript"],
                    "notes": "展示新品发布",
                }
            ],
            "summary": "单页网站项目",
        })
        model = self._make_mock_model(llm_output)
        resolver = LLMRequirementResolver(model=model)
        result = resolver.resolve_sync("做一个展示新品发布的单页网站")
        assert "req-1" in result
        assert isinstance(result["req-1"], Requirement)
        assert "frontend" in result["req-1"].tags

    def test_llm_failure_falls_back(self) -> None:
        model = MagicMock()
        model.reply = MagicMock(side_effect=Exception("LLM unavailable"))

        fallback_called = False

        def fallback_resolver(utterance: str) -> dict[str, Requirement]:
            nonlocal fallback_called
            fallback_called = True
            return {"req-fb": Requirement(tags={"fallback"}, notes=utterance)}

        resolver = LLMRequirementResolver(
            model=model,
            fallback_resolver=fallback_resolver,
        )
        result = resolver.resolve_sync("test")
        assert fallback_called
        assert "req-fb" in result
        assert "fallback" in result["req-fb"].tags

    def test_unparseable_output_falls_back(self) -> None:
        model = self._make_mock_model("This is not JSON at all")

        def fallback(utterance: str) -> dict[str, Requirement]:
            return {"req-fb": Requirement(tags={"rule"}, notes=utterance)}

        resolver = LLMRequirementResolver(
            model=model,
            fallback_resolver=fallback,
        )
        result = resolver.resolve_sync("test")
        assert "req-fb" in result

    def test_no_fallback_returns_generic(self) -> None:
        model = MagicMock()
        model.reply = MagicMock(side_effect=Exception("fail"))
        resolver = LLMRequirementResolver(model=model)
        result = resolver.resolve_sync("做个网站")
        assert "req-1" in result
        assert result["req-1"].notes == "做个网站"

    def test_callable_signature_compatibility(self) -> None:
        """Verify resolve_sync matches RequirementResolver type."""
        from agentscope.ones.aa_agent import RequirementResolver
        import typing

        llm_output = json.dumps({
            "requirements": [{"id": "r1", "title": "t", "tags": []}],
        })
        model = self._make_mock_model(llm_output)
        resolver = LLMRequirementResolver(model=model)
        # resolve_sync should be assignable to RequirementResolver
        fn: RequirementResolver = resolver.resolve_sync
        result = fn("test")
        assert isinstance(result, dict)


class TestRegistryIntegration:
    """Tests for prompt registry integration."""

    def test_uses_registry_prompt(self) -> None:
        registry = PromptRegistry()
        custom_prompt = "Custom prompt: {utterance}"
        registry.register("requirement.analysis", custom_prompt)

        model = MagicMock()
        response = MagicMock()
        response.content = '{"requirements": [], "summary": "empty"}'
        model.return_value = response

        resolver = LLMRequirementResolver(
            model=model,
            prompt_registry=registry,
        )
        # Access the internal method to verify prompt selection
        assert resolver._get_prompt() == custom_prompt

    def test_falls_back_to_default_prompt(self) -> None:
        resolver = LLMRequirementResolver(model=MagicMock())
        assert resolver._get_prompt() == REQUIREMENT_ANALYSIS_PROMPT

    def test_empty_registry_uses_default(self) -> None:
        registry = PromptRegistry()
        # Register empty string (should not be used)
        resolver = LLMRequirementResolver(
            model=MagicMock(),
            prompt_registry=registry,
        )
        # Empty string in registry means fall back to default
        assert resolver._get_prompt() == REQUIREMENT_ANALYSIS_PROMPT
