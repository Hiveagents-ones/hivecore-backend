import json

from hivecore_core.ones.task_board import AgentTaskBoard, TaskItem
from orchestration.container_orchestrator import ContainerOrchestrator


def test_shared_repo_initializer_blocks_secondary_agent_with_fine_deps() -> None:
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {
        "_original_consensus": {
            "repos": [{
                "name": "frontend",
                "agents": ["frontend-agent", "ui-agent"],
                "scaffold_agent": "frontend-agent",
            }],
        },
    }
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}

    frontend_board = AgentTaskBoard(
        agent_id="frontend-agent",
        agent_name="前端工程师",
        tasks={
            "init": TaskItem(
                task_id="init",
                description="初始化前端工程",
                metadata={"parent_requirements": "req-frontend"},
            ),
        },
    )
    ui_board = AgentTaskBoard(
        agent_id="ui-agent",
        agent_name="UI 设计师",
        tasks={
            "design": TaskItem(
                task_id="design",
                description="实现视觉样式",
                metadata={"parent_requirements": "req-ui"},
            ),
            "_meta": TaskItem(
                task_id="_meta",
                description="依赖元数据",
                metadata={
                    "fine_deps": json.dumps([{
                        "my_task": "design",
                        "depends_on": "ui-agent/design",
                        "reason": "invalid self dependency",
                    }]),
                },
            ),
        },
    )
    graph = {
        "nodes": [
            {
                "node_id": "req-frontend",
                "requirement": "前端骨架",
                "assigned_agent_ids": ["frontend-agent"],
                "metadata": {},
            },
            {
                "node_id": "req-ui",
                "requirement": "视觉样式",
                "assigned_agent_ids": ["ui-agent"],
                "metadata": {},
            },
        ],
        "node_dependencies": {},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        {
            "frontend-agent": frontend_board,
            "ui-agent": ui_board,
        },
        {
            "frontend-agent": {"role": "前端工程师"},
            "ui-agent": {"role": "UI 设计师"},
        },
    )

    assert expanded["node_dependencies"]["ui-agent/design"] == [
        "frontend-agent/init",
    ]


def test_initializer_barrier_never_creates_dependency_cycle() -> None:
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {
        "_original_consensus": {
            "repos": [{
                "name": "frontend",
                "agents": ["frontend-agent", "ui-agent"],
                "scaffold_agent": "frontend-agent",
            }],
        },
    }
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}

    frontend_board = AgentTaskBoard(
        agent_id="frontend-agent",
        agent_name="前端工程师",
        tasks={
            "implement": TaskItem(
                task_id="implement",
                description="实现前端",
                metadata={"parent_requirements": "req-frontend"},
            ),
            "_meta": TaskItem(
                task_id="_meta",
                description="依赖元数据",
                metadata={
                    "fine_deps": json.dumps([{
                        "my_task": "implement",
                        "depends_on": "ui-agent/design",
                        "reason": "先完成设计",
                    }]),
                },
            ),
        },
    )
    ui_board = AgentTaskBoard(
        agent_id="ui-agent",
        agent_name="UI 设计师",
        tasks={
            "design": TaskItem(
                task_id="design",
                description="完成设计",
                metadata={"parent_requirements": "req-ui"},
            ),
        },
    )
    graph = {
        "nodes": [
            {
                "node_id": "req-frontend",
                "requirement": "前端实现",
                "assigned_agent_ids": ["frontend-agent"],
                "metadata": {},
            },
            {
                "node_id": "req-ui",
                "requirement": "视觉设计",
                "assigned_agent_ids": ["ui-agent"],
                "metadata": {},
            },
        ],
        "node_dependencies": {},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        {
            "frontend-agent": frontend_board,
            "ui-agent": ui_board,
        },
        {
            "frontend-agent": {"role": "前端工程师"},
            "ui-agent": {"role": "UI 设计师"},
        },
    )

    deps = expanded["node_dependencies"]
    assert deps["frontend-agent/implement"] == ["ui-agent/design"]
    assert "frontend-agent/implement" not in deps.get(
        "ui-agent/design",
        [],
    )
