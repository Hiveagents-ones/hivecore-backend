# -*- coding: utf-8 -*-
"""Unit tests for orchestration._coupling_estimator.

Validates:
1. Empty input raises ValueError.
2. LLM mock returns shape: archetype + tier + tcc + reasoning.
3. expected_convergence is auto-filled from tier.
4. Missing env vars raises RuntimeError.

These tests do NOT make real LLM calls — the Anthropic client is
mocked. For real integration, run /tmp/coupling_poc/run_v4.py.
"""
import os
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from orchestration import _coupling_estimator as est


def _make_mock_response(
    *,
    archetype: str = "spa_simple",
    tier: str = "S",
    tcc: list | None = None,
    req_count: int = 5,
    reasoning: str = "todo CRUD, no central conflicts",
    in_tokens: int = 800,
    out_tokens: int = 300,
):
    """Build a fake Anthropic response mimicking tool_use shape."""
    tool_block = SimpleNamespace(
        type="tool_use",
        input={
            "project_archetype": archetype,
            "tier": tier,
            "true_conflict_centrals": tcc or [],
            "req_count": req_count,
            "requirements": [],
            "reasoning": reasoning,
            "split_recommendations": [],
        },
    )
    return SimpleNamespace(
        content=[tool_block],
        usage=SimpleNamespace(
            input_tokens=in_tokens,
            output_tokens=out_tokens,
        ),
    )


@pytest.fixture(autouse=True)
def _set_env(monkeypatch):
    """Default to AGENT_LLM_* env vars (same as chat_service)."""
    for k in (
        "AGENT_LLM_PROVIDER", "AGENT_LLM_API_KEY",
        "AGENT_LLM_BASE_URL", "AGENT_LLM_MODEL",
    ):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AGENT_LLM_PROVIDER", "minimax")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "test-key")
    monkeypatch.setenv(
        "AGENT_LLM_BASE_URL", "https://example.test/anthropic",
    )
    monkeypatch.setenv("AGENT_LLM_MODEL", "qwen3.5-plus")


def test_estimate_empty_text_raises_value_error():
    with pytest.raises(ValueError):
        est.estimate_sync("")
    with pytest.raises(ValueError):
        est.estimate_sync("   ")


def test_estimate_returns_full_shape():
    fake = _make_mock_response(
        archetype="spa_simple", tier="S",
        tcc=[], req_count=5,
    )
    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake

    with patch.object(
        est, "_llm_client_and_model",
        return_value=(fake_client, "qwen3.5-plus"),
    ):
        result = est.estimate_sync("任务列表 增删改查")

    assert result["project_archetype"] == "spa_simple"
    assert result["tier"] == "S"
    assert result["expected_convergence"] == "≥90%"
    assert result["true_conflict_centrals"] == []
    assert result["req_count"] == 5
    assert "reasoning" in result
    assert "elapsed_s" in result
    assert result["usage"]["input_tokens"] == 800
    assert result["usage"]["output_tokens"] == 300


def test_estimate_auto_fills_expected_convergence():
    """expected_convergence missing from LLM output → auto-filled by tier."""
    fake = _make_mock_response(tier="B")
    # Strip expected_convergence to simulate LLM omitting it
    fake.content[0].input.pop("expected_convergence", None)

    fake_client = MagicMock()
    fake_client.messages.create.return_value = fake

    with patch.object(est, "_llm_client_and_model", return_value=(fake_client, "qwen3.5-plus")):
        result = est.estimate_sync("some text")

    assert result["expected_convergence"] == "50-69%"


def test_estimate_passes_user_text_into_prompt():
    """The user requirement text must reach the LLM messages."""
    fake_client = MagicMock()
    fake_client.messages.create.return_value = _make_mock_response()

    text = "用户管理后台 + 数据看板 + 权限分级"
    with patch.object(est, "_llm_client_and_model", return_value=(fake_client, "qwen3.5-plus")):
        est.estimate_sync(text)

    args, kwargs = fake_client.messages.create.call_args
    user_msg = kwargs["messages"][0]["content"]
    assert text in user_msg
    # Verify tool_choice forces emit_estimate
    assert kwargs["tool_choice"]["name"] == "emit_estimate"


def test_estimate_no_tool_use_block_raises():
    fake_client = MagicMock()
    fake_client.messages.create.return_value = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="LLM refused")],
        usage=SimpleNamespace(input_tokens=10, output_tokens=5),
    )
    with patch.object(est, "_llm_client_and_model", return_value=(fake_client, "qwen3.5-plus")):
        with pytest.raises(RuntimeError, match="tool_use"):
            est.estimate_sync("anything")


def test_missing_agent_llm_config_raises_runtime_error(monkeypatch):
    """Empty AGENT_LLM_API_KEY must raise."""
    monkeypatch.delenv("AGENT_LLM_API_KEY", raising=False)
    monkeypatch.delenv("AGENT_LLM_BASE_URL", raising=False)
    # Patch _load_secret in agentscope to return empty too.
    with patch(
        "agentscope.scripts._llm_config._load_secret",
        return_value={},
    ):
        with pytest.raises(RuntimeError, match="AGENT_LLM_API_KEY"):
            est.estimate_sync("text")


def test_default_model_follows_chat_config():
    """Default model = whatever AGENT_LLM_MODEL says (same as chat)."""
    fake_client = MagicMock()
    fake_client.messages.create.return_value = _make_mock_response()
    # Mock returns model "qwen3.5-plus" matching production AGENT_LLM_MODEL.
    with patch.object(
        est, "_llm_client_and_model",
        return_value=(fake_client, "qwen3.5-plus"),
    ):
        est.estimate_sync("anything")
    args, kwargs = fake_client.messages.create.call_args
    assert kwargs["model"] == "qwen3.5-plus"


def test_explicit_model_override():
    """Caller can pass model= to override the configured one."""
    fake_client = MagicMock()
    fake_client.messages.create.return_value = _make_mock_response()
    with patch.object(
        est, "_llm_client_and_model",
        return_value=(fake_client, "qwen3.5-plus"),
    ):
        est.estimate_sync("anything", model="qwen3.5-flash")
    args, kwargs = fake_client.messages.create.call_args
    assert kwargs["model"] == "qwen3.5-flash"


def test_minimax_provider_uses_auth_token(monkeypatch):
    """provider=minimax must use auth_token=, not api_key=."""
    monkeypatch.setenv("AGENT_LLM_PROVIDER", "minimax")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "https://example.test")
    monkeypatch.setenv("AGENT_LLM_MODEL", "qwen3.5-plus")
    captured = {}

    def fake_anthropic(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    with patch(
        "anthropic.Anthropic", side_effect=fake_anthropic,
    ), patch(
        "agentscope.scripts._llm_config._load_secret",
        return_value={},
    ):
        client, model = est._llm_client_and_model()

    assert "auth_token" in captured
    assert "api_key" not in captured
    assert captured["auth_token"] == "sk-test"
    assert model == "qwen3.5-plus"


def test_anthropic_provider_uses_api_key(monkeypatch):
    """provider=anthropic must use api_key=."""
    monkeypatch.setenv("AGENT_LLM_PROVIDER", "anthropic")
    monkeypatch.setenv("AGENT_LLM_API_KEY", "sk-test")
    monkeypatch.setenv("AGENT_LLM_BASE_URL", "https://example.test")
    monkeypatch.setenv("AGENT_LLM_MODEL", "claude-sonnet-4-5")
    captured = {}

    def fake_anthropic(**kwargs):
        captured.update(kwargs)
        return MagicMock()

    with patch(
        "anthropic.Anthropic", side_effect=fake_anthropic,
    ), patch(
        "agentscope.scripts._llm_config._load_secret",
        return_value={},
    ):
        est._llm_client_and_model()

    assert "api_key" in captured
    assert "auth_token" not in captured


def test_thinking_disabled_top_level():
    """Verify thinking param is set at top level (matches chat_service)."""
    fake_client = MagicMock()
    fake_client.messages.create.return_value = _make_mock_response()
    with patch.object(est, "_llm_client_and_model", return_value=(fake_client, "qwen3.5-plus")):
        est.estimate_sync("anything")
    args, kwargs = fake_client.messages.create.call_args
    # Must be top-level (matches api/chat_service.py:1414), not extra_body.
    assert kwargs.get("thinking") == {"type": "disabled"}


def test_tier_to_convergence_map_covers_all_tiers():
    """All tier values map to a convergence string."""
    assert set(est._EXPECTED_CONVERGENCE.keys()) == {"S", "A", "B", "C"}
    for tier, expected in [
        ("S", "≥90%"),
        ("A", "70-89%"),
        ("B", "50-69%"),
        ("C", "<50%"),
    ]:
        assert est._EXPECTED_CONVERGENCE[tier] == expected


def test_prompt_contains_split_recommendations_step():
    """estimator prompt 必须包含 STEP 5 解耦引导规则."""
    from orchestration import _coupling_estimator as est

    # _PROMPT contains {{B, C}} (literal double-brace) which becomes {B, C}
    # after .format(). Test against the formatted version.
    formatted = est._PROMPT.format(requirement_text="dummy")
    assert "STEP 5" in formatted
    assert "split_recommendations" in formatted
    # 必填条件(B/C 级) — verify after format()
    assert "tier ∈ {B, C}" in formatted
    # 可空条件(S/A 级)
    assert "tier ∈ {S, A}" in formatted
