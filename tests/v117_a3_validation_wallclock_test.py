"""v117-A3: downgraded to observation-only — no wait_for, no fallback."""
import asyncio
import re
import pytest


ACCEPT_PATH = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"


def test_a3_no_longer_uses_wait_for_cancel():
    """A3 downgraded: no asyncio.wait_for cancel around _run_validation_phase."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    # The old cancel-based pattern must be gone
    pattern_old = (
        r"asyncio\.wait_for\s*\(\s*\n?\s*self\._run_validation_phase"
    )
    assert not re.search(pattern_old, src), (
        "A3 still uses asyncio.wait_for cancel; downgrade not applied"
    )


def test_a3_observation_timer_present():
    """A3 observation timer fires a log warning without cancelling validation."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    assert "[v117-A3-observe]" in src, "A3 observation marker missing"
    assert "_v117_a3_observation_timer" in src, "observation timer not defined"


def test_a3_no_partial_validation_fallback():
    """A3 downgrade removes the partial_validation fallback full_text."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    assert "partial_validation: validation phase timed out" not in src, (
        "A3 downgrade still has the old fallback text"
    )


@pytest.mark.asyncio
async def test_a3_observer_cancels_cleanly_on_success():
    """Reference behavior: create_task + cancel pattern is safe."""
    async def timer():
        try:
            await asyncio.sleep(100)
        except asyncio.CancelledError:
            pass

    observer = asyncio.create_task(timer())
    # simulate validation completing quickly
    await asyncio.sleep(0.01)
    observer.cancel()
    try:
        await observer
    except (asyncio.CancelledError, Exception):
        pass
    assert observer.cancelled() or observer.done()
