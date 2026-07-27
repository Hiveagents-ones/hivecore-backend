# -*- coding: utf-8 -*-
"""Tests for ``_build_agent_base_env`` (orchestration/tasks.py).

Regression anchor for the round-797 finding: agent sidecar containers
never received ``MCP_CONFIG``, so ``mcp__multimodal__*`` tools were
invisible to agents and image tasks fell back to placeholder assets.
The orchestrator container got MCP_CONFIG via ``env_dict`` while
``agent_base_env`` silently omitted it.
"""
import pytest

from orchestration.tasks import _build_agent_base_env


@pytest.fixture
def clean_env(monkeypatch):
    """Strip worker-process env vars that would leak into the result."""
    for key in (
        "ANTHROPIC_API_KEY",
        "ANTHROPIC_BASE_URL",
        "ANTHROPIC_AUTH_TOKEN",
        "SANDBOX_CLAUDE_CODE_MODEL",
        "CLAUDE_CODE_TASK_TIMEOUT",
    ):
        monkeypatch.delenv(key, raising=False)


class TestMcpConfigPropagation:
    def test_mcp_config_propagates_to_agents(self, clean_env):
        env = _build_agent_base_env(
            {"MCP_CONFIG": '{"mcpServers": {"multimodal": {}}}'}, {},
        )
        assert env["MCP_CONFIG"] == '{"mcpServers": {"multimodal": {}}}'

    def test_mcp_config_absent_when_unset(self, clean_env):
        env = _build_agent_base_env({}, {})
        assert "MCP_CONFIG" not in env

    def test_mcp_config_absent_when_empty(self, clean_env):
        env = _build_agent_base_env({"MCP_CONFIG": ""}, {})
        assert "MCP_CONFIG" not in env


class TestCodeBundlePropagation:
    def test_code_bundle_url_propagates(self, clean_env):
        env = _build_agent_base_env(
            {"CODE_BUNDLE_URL": "https://oss/bundle.tar.gz"}, {},
        )
        assert env["CODE_BUNDLE_URL"] == "https://oss/bundle.tar.gz"

    def test_code_bundle_url_absent_when_unset(self, clean_env):
        env = _build_agent_base_env({}, {})
        assert "CODE_BUNDLE_URL" not in env

    def test_execution_round_id_propagates_to_sidecars(self, clean_env):
        env = _build_agent_base_env(
            {"EXECUTION_ROUND_ID": "round-bound-token"}, {},
        )
        assert env["EXECUTION_ROUND_ID"] == "round-bound-token"


class TestLlmOverridePrecedence:
    def test_project_llm_config_wins_over_env_dict(self, clean_env):
        env = _build_agent_base_env(
            {"ANTHROPIC_API_KEY": "env-key", "ANTHROPIC_BASE_URL": "env-url"},
            {
                "anthropic_api_key": "proj-key",
                "anthropic_base_url": "proj-url",
                "model": "proj-model",
            },
        )
        assert env["ANTHROPIC_API_KEY"] == "proj-key"
        assert env["ANTHROPIC_BASE_URL"] == "proj-url"
        assert env["CLAUDE_CODE_MODEL"] == "proj-model"

    def test_env_dict_used_when_no_project_override(self, clean_env):
        env = _build_agent_base_env(
            {"ANTHROPIC_API_KEY": "env-key"}, {},
        )
        assert env["ANTHROPIC_API_KEY"] == "env-key"

    def test_sandbox_model_fallback(self, clean_env, monkeypatch):
        monkeypatch.setenv("SANDBOX_CLAUDE_CODE_MODEL", "qwen3.5-plus")
        env = _build_agent_base_env({}, {})
        assert env["CLAUDE_CODE_MODEL"] == "qwen3.5-plus"


class TestFixedDefaults:
    def test_fixed_defaults(self, clean_env):
        env = _build_agent_base_env({}, {})
        assert env["CLAUDE_CODE_MAX_TURNS"] == "0"
        assert env["CLAUDE_CODE_DISABLE_NONESSENTIAL_TRAFFIC"] == "1"
        assert env["NODE_OPTIONS"] == "--max-old-space-size=4096"
