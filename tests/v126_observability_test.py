"""v126 T8: observability — Redis events + OSS paths."""
from unittest.mock import MagicMock

from orchestration._plan_critique import (
    build_iter_event,
    build_oss_key,
)


def test_build_iter_event_shape():
    ev = build_iter_event(
        round_id="abc-123",
        subtask_id="task-1",
        iter_idx=2,
        verdict="loop",
        ce_count=3,
    )
    assert ev["phase"] == "plan-critique"
    assert ev["round_id"] == "abc-123"
    assert ev["subtask_id"] == "task-1"
    assert ev["iter"] == 2
    assert ev["verdict"] == "loop"
    assert ev["ce_count"] == 3


def test_build_oss_key_for_planner_output():
    key = build_oss_key(
        tenant="t1",
        project="p1",
        round_id="r1",
        subtask_id="task-1",
        iter_idx=2,
        artifact="planner",
    )
    assert key == "deliveries/t1/p1/r1/plan-critique/task-1/r2_planner.json"


def test_build_oss_key_for_root_cause():
    key = build_oss_key(
        tenant="t1", project="p1", round_id="r1",
        subtask_id="task-1", iter_idx=5, artifact="root_cause",
    )
    assert key == "deliveries/t1/p1/r1/plan-critique/task-1/root_cause.json"
