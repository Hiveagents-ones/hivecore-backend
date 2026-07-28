"""v117-B1: AgentTaskBoard persists to/restores from JSON on disk."""
import json
import os
from datetime import datetime, timezone

import pytest

from hivecore_core.ones.task_board import (
    AgentTaskBoard,
    TaskItem,
    TaskItemStatus,
)


def test_b1_board_persists_on_add_task(tmp_path):
    persist = tmp_path / "agent_boards" / "后端开发.json"
    board = AgentTaskBoard(
        agent_id="agent-335-2",
        agent_name="HiveCore-后端开发",
        role="后端开发",
        persist_path=str(persist),
    )
    board.add_task(TaskItem(task_id="t1", description="test task"))

    assert persist.exists()
    data = json.loads(persist.read_text(encoding="utf-8"))
    assert data["agent_id"] == "agent-335-2"
    assert data["role"] == "后端开发"
    assert "t1" in data["tasks"]
    assert data["tasks"]["t1"]["description"] == "test task"


def test_b1_board_requeues_interrupted_task_after_process_restart(tmp_path):
    persist = tmp_path / "agent_boards" / "前端开发.json"
    persist.parent.mkdir(parents=True)
    persist.write_text(json.dumps({
        "agent_id": "agent-335-1",
        "agent_name": "HiveCore-前端开发",
        "role": "前端开发",
        "current_task_id": "t7",
        "status": "working",
        "tasks": {
            "t7": {
                "task_id": "t7",
                "description": "resumed task",
                "status": "in_progress",
                "assigned_to": "agent-335-1",
                "parent_task_id": None,
                "output": None,
                "error": None,
                "created_at": "2026-04-22T00:00:00+00:00",
                "updated_at": "2026-04-22T00:05:00+00:00",
                "metadata": {},
            },
        },
    }, ensure_ascii=False), encoding="utf-8")

    board = AgentTaskBoard(
        agent_id="agent-335-1",
        agent_name="HiveCore-前端开发",
        role="前端开发",
        persist_path=str(persist),
    )
    assert "t7" in board.tasks
    assert board.tasks["t7"].description == "resumed task"
    assert board.tasks["t7"].status == TaskItemStatus.PENDING
    assert board.current_task_id is None
    assert board.status == "idle"


def test_b1_no_persist_path_keeps_in_memory(tmp_path):
    """Backward-compat: no persist_path = no file I/O."""
    board = AgentTaskBoard(
        agent_id="x",
        agent_name="x",
        role="x",
    )
    board.add_task(TaskItem(task_id="t1", description="d"))
    assert "t1" in board.tasks
    # No crash, no persist_path set
    assert board.persist_path is None


def test_b1_persist_is_atomic(tmp_path):
    """Persist uses temp-file + rename; no leftover .tmp."""
    persist = tmp_path / "board.json"
    board = AgentTaskBoard(
        agent_id="x",
        agent_name="x",
        role="x",
        persist_path=str(persist),
    )
    board.add_task(TaskItem(task_id="t1", description="d"))
    data = json.loads(persist.read_text(encoding="utf-8"))
    assert data["tasks"]["t1"]["task_id"] == "t1"
    leftovers = list(persist.parent.glob("*.tmp"))
    assert not leftovers, f"Temp file not cleaned: {leftovers}"


def test_b1_status_updates_persist(tmp_path):
    """Mutations via start_task/complete_task/fail_task all persist."""
    persist = tmp_path / "board.json"
    board = AgentTaskBoard(
        agent_id="x",
        agent_name="x",
        role="x",
        persist_path=str(persist),
    )
    board.add_task(TaskItem(task_id="t1", description="d"))
    board.start_task("t1")
    board.complete_task("t1", output="done")

    data = json.loads(persist.read_text(encoding="utf-8"))
    assert data["tasks"]["t1"]["status"] == "completed"
    assert data["tasks"]["t1"]["output"] == "done"
