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
