"""Shared pytest fixtures + module stubs.

Many orchestration tests import `orchestration._acceptance` or
`orchestration.container_orchestrator` which transitively imports
`hivecore_core.ones.task_board.TaskItem`.  The real package isn't
installed in the bare pytest environment so we provide a minimal
stub at collection time.  Individual test files don't need to
re-register this.
"""
import sys
import types
from pathlib import Path

# Ensure the worktree's own src/ shadows the installed (editable) backend/src.
# The agentscope .pth file adds /Users/prayer/yiju/backend/src unconditionally;
# inserting the worktree src at position 0 lets tests import the branch-under-test.
_WORKTREE_SRC = str(Path(__file__).parent.parent / "src")
if _WORKTREE_SRC not in sys.path:
    sys.path.insert(0, _WORKTREE_SRC)
# Invalidate any already-imported hivecore_core modules so the next import
# picks up the worktree version.
for _key in list(sys.modules):
    if _key.startswith("hivecore_core"):
        del sys.modules[_key]


def _install_task_board_stub() -> None:
    if "hivecore_core.ones.task_board" in sys.modules:
        return

    # If the real package is importable, skip the stub entirely.
    try:
        import importlib.util
        spec = importlib.util.find_spec("hivecore_core.ones.task_board")
        if spec is not None and spec.origin is not None:
            return
    except (ModuleNotFoundError, ValueError):
        pass

    class TaskItem:
        def __init__(self, task_id, description, status="pending"):
            self.task_id = task_id
            self.description = description
            self.status = status

    tb = types.ModuleType("hivecore_core.ones.task_board")
    tb.TaskItem = TaskItem
    sys.modules.setdefault(
        "hivecore_core", types.ModuleType("hivecore_core"))
    sys.modules.setdefault(
        "hivecore_core.ones", types.ModuleType("hivecore_core.ones"))
    sys.modules["hivecore_core.ones.task_board"] = tb


_install_task_board_stub()
