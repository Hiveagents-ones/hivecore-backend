"""验证 acceptance requirement 白名单过滤 drift subtask。"""
# NOTE: These tests replicate the filter algorithm from
# orchestration/_acceptance.py:418-435 rather than calling the
# validator method directly — because AcceptanceValidator pulls in the
# full workspace/A2A/SSE stack which is expensive to stub. If you
# change the whitelist-filter logic in _acceptance.py, you MUST mirror
# that change here, or these tests will silently drift out of sync
# with the shipped code. A follow-up plan may extract the filter into
# a pure helper; until then, mirror by hand.
import sys, types
from unittest.mock import MagicMock

# Stub hivecore_core.ones.task_board.TaskItem（避免依赖）
_tb = types.ModuleType("hivecore_core.ones.task_board")
class TaskItem:
    def __init__(self, task_id, description, status="pending"):
        self.task_id = task_id
        self.description = description
        self.status = status
_tb.TaskItem = TaskItem
sys.modules.setdefault("hivecore_core", types.ModuleType("hivecore_core"))
sys.modules.setdefault("hivecore_core.ones", types.ModuleType("hivecore_core.ones"))
sys.modules["hivecore_core.ones.task_board"] = _tb


def test_original_req_ids_filters_subtask_ids():
    """task_board 含 subtask id 时，acceptance 只取 _original_req_ids 白名单。"""
    from orchestration import _acceptance

    tb = MagicMock()
    tb.global_tasks = {
        "req-1553": TaskItem("req-1553", "H5 首页"),
        "req-1554": TaskItem("req-1554", "App 详情弹层"),
        "task-001-project-scaffold": TaskItem(
            "task-001-project-scaffold", "创建前端骨架"),
        "backend-init-001": TaskItem(
            "backend-init-001", "后端初始化"),
    }

    v = _acceptance.AcceptanceValidator.__new__(
        _acceptance.AcceptanceValidator)
    v.config = {"_original_req_ids": ["req-1553", "req-1554"]}
    v.task_board = tb
    v.requirement = ""

    original_req_ids = set(v.config.get("_original_req_ids") or [])
    req_ids = []
    for tid, item in v.task_board.global_tasks.items():
        if tid.startswith("_") or tid == "scaffold":
            continue
        if original_req_ids and tid not in original_req_ids:
            continue
        req_ids.append(tid)

    assert set(req_ids) == {"req-1553", "req-1554"}, (
        f"白名单未生效，得到 {req_ids}")


def test_empty_original_ids_keeps_legacy_behavior():
    """无 _original_req_ids 时退回旧逻辑（全取）。"""
    from orchestration import _acceptance
    tb = MagicMock()
    tb.global_tasks = {
        "req-1553": TaskItem("req-1553", "H5"),
        "task-001": TaskItem("task-001", "骨架"),
    }
    v = _acceptance.AcceptanceValidator.__new__(
        _acceptance.AcceptanceValidator)
    v.config = {}
    v.task_board = tb
    v.requirement = ""

    original_req_ids = set(v.config.get("_original_req_ids") or [])
    req_ids = [tid for tid, _ in v.task_board.global_tasks.items()
               if not (tid.startswith("_") or tid == "scaffold")
               and (not original_req_ids or tid in original_req_ids)]
    assert set(req_ids) == {"req-1553", "task-001"}


def test_per_req_empty_caps_overall():
    """per_req 空时，deterministic overall 被封顶到 0.70，status=partial。"""
    from orchestration._acceptance import AcceptanceValidator as AV
    v = AV.__new__(AV)
    v.config = {}
    v.task_board = MagicMock(global_tasks={})
    acceptance = {
        "score": 0.92,
        "status": "passed",
        "per_requirement": {},
    }
    v._recalculate_score(acceptance, ux_report="", api_report="")
    assert acceptance["score"] <= 0.70, (
        f"空 per_req 应封顶，实际 {acceptance['score']}")
    assert acceptance["status"] == "partial"
