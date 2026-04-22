"""v117-A1: _make_workspace_readonly must not block event loop."""
import asyncio
import os
import tempfile
import pytest


@pytest.mark.asyncio
async def test_a1_workspace_readonly_call_site_uses_to_thread():
    """Source code at _acceptance.py call site uses asyncio.to_thread wrapper."""
    path = "/Users/prayer/yiju/backend/orchestration/_acceptance.py"
    with open(path, encoding="utf-8") as f:
        src = f.read()
    # The call site must await asyncio.to_thread wrapping the sync method
    assert "await asyncio.to_thread(self._make_workspace_readonly" in src, (
        "call site not wrapped with asyncio.to_thread; v117-A1 not applied"
    )
    # The old sync call must be gone
    lines = src.splitlines()
    bare_calls = [
        (i + 1, line) for i, line in enumerate(lines)
        if "self._make_workspace_readonly()" in line
        and "to_thread" not in line
    ]
    assert not bare_calls, (
        f"Found bare sync call(s) not wrapped by to_thread: {bare_calls}"
    )


@pytest.mark.asyncio
async def test_a1_heartbeat_still_dispatched_during_walk(tmp_path):
    """Event loop stays schedulable while readonly walk runs in a thread."""
    # Build a modest tree: 300 files in 30 dirs
    for d in range(30):
        sub = tmp_path / f"dir_{d}"
        sub.mkdir()
        for f in range(10):
            (sub / f"file_{f}.txt").write_text("x")

    # Define a sync walker similar to _make_workspace_readonly's os.walk/os.chmod
    def _sync_walk(root: str) -> int:
        count = 0
        for dirpath, _dirnames, filenames in os.walk(root):
            for fn in filenames:
                p = os.path.join(dirpath, fn)
                os.chmod(p, 0o444)
                count += 1
        return count

    ticks = []

    async def heartbeat():
        for _ in range(5):
            await asyncio.sleep(0.01)
            ticks.append(asyncio.get_event_loop().time())

    walk_task = asyncio.create_task(
        asyncio.to_thread(_sync_walk, str(tmp_path))
    )
    hb_task = asyncio.create_task(heartbeat())
    count, _ = await asyncio.gather(walk_task, hb_task)

    assert count == 300
    assert len(ticks) == 5, (
        "Heartbeat starved — event loop was blocked. "
        "This is the v115 R3 hang signature."
    )
