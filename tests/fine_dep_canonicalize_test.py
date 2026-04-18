"""Unit tests for _canonicalize_agent_id (C1 fine-dep resolver helper)."""

from orchestration.container_orchestrator import _canonicalize_agent_id


def test_short_and_long_match():
    """LLM-written short id should canonicalize to the long form."""
    assert (
        _canonicalize_agent_id("Agent-335-1-e0e4f9")
        == _canonicalize_agent_id("agent-335-1-e0e4f")
    )


def test_different_agents_dont_collide():
    """Two distinct agents must not share a canonical id."""
    assert (
        _canonicalize_agent_id("Agent-335-1-e0e4f9")
        != _canonicalize_agent_id("Agent-335-2-6cda2e")
    )


def test_empty_and_none_safe():
    """Handle falsy inputs without crashing."""
    assert _canonicalize_agent_id("") == ""
    assert _canonicalize_agent_id(None) == ""  # type: ignore[arg-type]


def test_trailing_digits_stripped():
    """Only trailing digits are stripped; embedded digits stay."""
    c_stripped = _canonicalize_agent_id("Agent-335-1-e0e4f9")
    c_intact = _canonicalize_agent_id("agent-335-1-e0e4f")
    # Both should produce 'agent-335-1-e0e4f' (lowercase)
    assert c_stripped == c_intact == "agent-335-1-e0e4f"
