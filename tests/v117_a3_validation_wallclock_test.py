"""v117-A3: _run_validation_phase capped by 20min wall-clock."""
import asyncio
import re
import pytest


ACCEPT_PATH = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"
TIMEOUT_SEC_EXPECTED = 1200  # 20 minutes


def test_a3_call_site_wraps_in_wait_for():
    """Call site wraps _run_validation_phase in asyncio.wait_for."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    # Look for wait_for wrapping _run_validation_phase with 1200s timeout
    pattern = (
        r"asyncio\.wait_for\s*\(\s*\n?\s*self\._run_validation_phase"
        r"[\s\S]{0,400}?timeout\s*=\s*1200"
    )
    assert re.search(pattern, src), (
        "v117-A3: _run_validation_phase not wrapped in asyncio.wait_for(..., timeout=1200)"
    )


def test_a3_timeout_error_handled_with_partial_flag():
    """On timeout, code produces a partial_validation marker."""
    with open(ACCEPT_PATH, encoding="utf-8") as f:
        src = f.read()
    # Must handle TimeoutError + produce partial_validation signal
    assert "asyncio.TimeoutError" in src
    assert "[v117-A3]" in src
    assert "partial_validation" in src


@pytest.mark.asyncio
async def test_a3_wait_for_actually_fires():
    """Reference behavior: asyncio.wait_for correctly fires TimeoutError."""
    async def slow():
        await asyncio.sleep(10)
    with pytest.raises(asyncio.TimeoutError):
        await asyncio.wait_for(slow(), timeout=0.1)
