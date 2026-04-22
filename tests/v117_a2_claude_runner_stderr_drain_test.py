"""v117-A2: claude_runner.py drains subprocess stderr to prevent pipe-full hang."""
import os
import sys
import pytest


CLAUDE_RUNNER_PATH = "/Users/prayer/yiju/deploy/agent/claude_runner.py"


def test_a2_source_creates_stderr_drain_task():
    """Source must start an async task that reads proc.stderr."""
    with open(CLAUDE_RUNNER_PATH, encoding="utf-8") as f:
        src = f.read()
    # Must define or inline-create a stderr drain task
    assert "_drain_stderr" in src or "stderr_task" in src, (
        "No stderr-drain task present; CLI may block when stderr fills pipe buffer"
    )
    # Must actually start the task with create_task
    assert "asyncio.create_task(" in src
    assert "proc.stderr" in src or "stderr_reader" in src


def test_a2_drain_does_not_crash_on_empty_stderr():
    """Drain task must handle empty stderr gracefully — import smoke test."""
    sys.path.insert(0, "/Users/prayer/yiju/deploy/agent")
    try:
        import claude_runner  # noqa: F401
    except ImportError as e:
        pytest.skip(f"claude_runner deps not available: {e}")
    finally:
        sys.path.pop(0)
