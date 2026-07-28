"""Regression tests for agent-scoped Round 5 fine dependencies."""

import json

import pytest

from hivecore_core.ones.task_board import AgentTaskBoard, TaskItem
from orchestration.container_orchestrator import ContainerOrchestrator


def _task(task_id: str, requirement_id: str) -> TaskItem:
    return TaskItem(
        task_id=task_id,
        description=f"Implement {task_id}",
        metadata={"parent_requirements": requirement_id},
    )


@pytest.mark.parametrize("reverse_board_order", [False, True])
def test_fine_dep_keeps_explicit_target_agent_when_task_ids_overlap(
    reverse_board_order: bool,
):
    """A lowercase explicit backend target must not resolve to frontend."""
    backend_id = "Agent-800-1-631b4e"
    frontend_id = "Agent-800-2-91453e"
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}

    backend_board = AgentTaskBoard(
        agent_id=backend_id,
        agent_name="Backend",
        tasks={
            "task-3": _task("task-3", "req-backend"),
            "task-4": _task("task-4", "req-backend"),
        },
    )
    frontend_board = AgentTaskBoard(
        agent_id=frontend_id,
        agent_name="Frontend",
        tasks={
            "task-3": _task("task-3", "req-frontend"),
            "task-4": _task("task-4", "req-frontend"),
            "task-5-data-loading": _task(
                "task-5-data-loading",
                "req-frontend",
            ),
            "_meta": TaskItem(
                task_id="_meta",
                description="Dependency metadata",
                metadata={
                    "fine_deps": json.dumps([
                        {
                            "my_task": "task-3",
                            "depends_on": (
                                "agent-800-1-631b4e/task-4"
                            ),
                            "reason": "frontend needs backend contract",
                        },
                        {
                            "my_task": "task-5-data-loading",
                            "depends_on": (
                                "agent-800-1-631b4e/task-4"
                            ),
                            "reason": "loading needs backend endpoint",
                        },
                    ]),
                },
            ),
        },
    )
    graph = {
        "nodes": [
            {
                "node_id": "req-backend",
                "requirement": "Backend API",
                "assigned_agent_ids": [backend_id],
                "metadata": {},
            },
            {
                "node_id": "req-frontend",
                "requirement": "Frontend UI",
                "assigned_agent_ids": [frontend_id],
                "metadata": {},
            },
        ],
        "node_dependencies": {},
    }

    boards = [
        (backend_id, backend_board),
        (frontend_id, frontend_board),
    ]
    if reverse_board_order:
        boards.reverse()

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        dict(boards),
        {
            backend_id: {"role": "Backend"},
            frontend_id: {"role": "Frontend"},
        },
    )

    dependencies = expanded["node_dependencies"]
    expected_target = f"{backend_id}/task-4"
    assert dependencies[f"{frontend_id}/task-3"] == [expected_target]
    assert dependencies[f"{frontend_id}/task-5-data-loading"] == [
        expected_target,
    ]


def _expand_collision_case(
    agent_order: list[str],
    target_reference: str,
) -> dict[str, list[str]]:
    source_id = "Source-Agent"
    boards = {
        source_id: AgentTaskBoard(
            agent_id=source_id,
            agent_name="Source",
            tasks={
                "consume": _task("consume", "req-source"),
                "_meta": TaskItem(
                    task_id="_meta",
                    description="Dependency metadata",
                    metadata={
                        "fine_deps": json.dumps([{
                            "my_task": "consume",
                            "depends_on": target_reference,
                        }]),
                    },
                ),
            },
        ),
        "Agent-X-1": AgentTaskBoard(
            agent_id="Agent-X-1",
            agent_name="Target 1",
            tasks={"target": _task("target", "req-x1")},
        ),
        "Agent-X-2": AgentTaskBoard(
            agent_id="Agent-X-2",
            agent_name="Target 2",
            tasks={"target": _task("target", "req-x2")},
        ),
    }
    requirement_ids = {
        source_id: "req-source",
        "Agent-X-1": "req-x1",
        "Agent-X-2": "req-x2",
    }
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}
    graph = {
        "nodes": [
            {
                "node_id": requirement_ids[agent_id],
                "requirement": requirement_ids[agent_id],
                "assigned_agent_ids": [agent_id],
                "metadata": {},
            }
            for agent_id in agent_order
        ],
        "node_dependencies": {},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        {agent_id: boards[agent_id] for agent_id in agent_order},
        {agent_id: {"role": agent_id} for agent_id in agent_order},
    )
    return expanded["node_dependencies"]


@pytest.mark.parametrize(
    "agent_order",
    [
        ["Source-Agent", "Agent-X-1", "Agent-X-2"],
        ["Source-Agent", "Agent-X-2", "Agent-X-1"],
    ],
)
@pytest.mark.parametrize(
    "target_reference",
    ["Agent-X-1/target", "agent-x-1/target"],
)
def test_exact_agent_id_wins_when_canonical_ids_collide(
    agent_order: list[str],
    target_reference: str,
):
    """Exact IDs must not be overwritten by a colliding canonical key."""
    dependencies = _expand_collision_case(agent_order, target_reference)

    assert dependencies["Source-Agent/consume"] == ["Agent-X-1/target"]


def test_unique_short_agent_id_remains_compatible():
    """A uniquely matching truncated agent ID should still canonicalize."""
    source_id = "Source-Agent"
    target_id = "Agent-335-1-e0e4f9"
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}
    source_board = AgentTaskBoard(
        agent_id=source_id,
        agent_name="Source",
        tasks={
            "consume": _task("consume", "req-source"),
            "_meta": TaskItem(
                task_id="_meta",
                description="Dependency metadata",
                metadata={
                    "fine_deps": json.dumps([{
                        "my_task": "consume",
                        "depends_on": "agent-335-1-e0e4f/target",
                    }]),
                },
            ),
        },
    )
    target_board = AgentTaskBoard(
        agent_id=target_id,
        agent_name="Target",
        tasks={"target": _task("target", "req-target")},
    )
    graph = {
        "nodes": [
            {
                "node_id": "req-source",
                "requirement": "source",
                "assigned_agent_ids": [source_id],
                "metadata": {},
            },
            {
                "node_id": "req-target",
                "requirement": "target",
                "assigned_agent_ids": [target_id],
                "metadata": {},
            },
        ],
        "node_dependencies": {},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        {source_id: source_board, target_id: target_board},
        {source_id: {"role": "Source"}, target_id: {"role": "Target"}},
    )

    assert expanded["node_dependencies"][f"{source_id}/consume"] == [
        f"{target_id}/target",
    ]


def test_ambiguous_short_agent_id_is_dropped():
    """A short ID matching multiple agents must fail closed."""
    dependencies = _expand_collision_case(
        ["Source-Agent", "Agent-X-1", "Agent-X-2"],
        "agent-x-/target",
    )

    assert "Source-Agent/consume" not in dependencies


def test_unresolved_fine_dep_preserves_original_cross_agent_fallback():
    """A bad fine edge must not erase the original requirement edge."""
    producer_id = "Agent-Producer"
    consumer_id = "Agent-Consumer"
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}
    producer_board = AgentTaskBoard(
        agent_id=producer_id,
        agent_name="Producer",
        tasks={"produce": _task("produce", "req-producer")},
    )
    consumer_board = AgentTaskBoard(
        agent_id=consumer_id,
        agent_name="Consumer",
        tasks={
            "consume": _task("consume", "req-consumer"),
            "_meta": TaskItem(
                task_id="_meta",
                description="Dependency metadata",
                metadata={
                    "fine_deps": json.dumps([{
                        "my_task": "consume",
                        "depends_on": "missing-agent/missing-task",
                    }]),
                },
            ),
        },
    )
    graph = {
        "nodes": [
            {
                "node_id": "req-producer",
                "requirement": "produce",
                "assigned_agent_ids": [producer_id],
                "metadata": {},
            },
            {
                "node_id": "req-consumer",
                "requirement": "consume",
                "assigned_agent_ids": [consumer_id],
                "metadata": {},
            },
        ],
        "node_dependencies": {"req-consumer": ["req-producer"]},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        {
            producer_id: producer_board,
            consumer_id: consumer_board,
        },
        {
            producer_id: {"role": "Producer"},
            consumer_id: {"role": "Consumer"},
        },
    )

    assert expanded["node_dependencies"][f"{consumer_id}/consume"] == [
        f"{producer_id}/produce",
    ]


def test_partially_unresolved_fine_deps_keep_valid_edge_and_coarse_fallback():
    """One bad edge from a source must not suppress its coarse safety net."""
    producer_a = "Agent-Producer-A"
    producer_b = "Agent-Producer-B"
    consumer_id = "Agent-Consumer"
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}
    boards = {
        producer_a: AgentTaskBoard(
            agent_id=producer_a,
            agent_name="Producer A",
            tasks={"produce": _task("produce", "req-producer-a")},
        ),
        producer_b: AgentTaskBoard(
            agent_id=producer_b,
            agent_name="Producer B",
            tasks={"produce": _task("produce", "req-producer-b")},
        ),
        consumer_id: AgentTaskBoard(
            agent_id=consumer_id,
            agent_name="Consumer",
            tasks={
                "consume": _task("consume", "req-consumer"),
                "_meta": TaskItem(
                    task_id="_meta",
                    description="Dependency metadata",
                    metadata={
                        "fine_deps": json.dumps([
                            {
                                "my_task": "consume",
                                "depends_on": f"{producer_a}/produce",
                            },
                            {
                                "my_task": "consume",
                                "depends_on": "missing-agent/produce",
                            },
                        ]),
                    },
                ),
            },
        ),
    }
    graph = {
        "nodes": [
            {
                "node_id": "req-producer-a",
                "requirement": "produce A",
                "assigned_agent_ids": [producer_a],
                "metadata": {},
            },
            {
                "node_id": "req-producer-b",
                "requirement": "produce B",
                "assigned_agent_ids": [producer_b],
                "metadata": {},
            },
            {
                "node_id": "req-consumer",
                "requirement": "consume",
                "assigned_agent_ids": [consumer_id],
                "metadata": {},
            },
        ],
        "node_dependencies": {
            "req-consumer": ["req-producer-a", "req-producer-b"],
        },
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        boards,
        {agent_id: {"role": agent_id} for agent_id in boards},
    )

    assert expanded["node_dependencies"][f"{consumer_id}/consume"] == [
        f"{producer_a}/produce",
        f"{producer_b}/produce",
    ]


def test_unresolved_non_root_source_triggers_agent_root_coarse_fallback():
    """A bad fine edge on a child must restore coarse deps at its root."""
    producer_a = "Agent-Producer-A"
    producer_b = "Agent-Producer-B"
    consumer_id = "Agent-Consumer"
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}
    boards = {
        producer_a: AgentTaskBoard(
            agent_id=producer_a,
            agent_name="Producer A",
            tasks={"produce": _task("produce", "req-a")},
        ),
        producer_b: AgentTaskBoard(
            agent_id=producer_b,
            agent_name="Producer B",
            tasks={"produce": _task("produce", "req-b")},
        ),
        consumer_id: AgentTaskBoard(
            agent_id=consumer_id,
            agent_name="Consumer",
            tasks={
                "root": _task("root", "req-c"),
                "consume": TaskItem(
                    task_id="consume",
                    description="Consume both producer outputs",
                    metadata={
                        "parent_requirements": "req-c",
                        "depends_on": "root",
                    },
                ),
                "_meta": TaskItem(
                    task_id="_meta",
                    description="Dependency metadata",
                    metadata={
                        "fine_deps": json.dumps([
                            {
                                "my_task": "root",
                                "depends_on": f"{producer_a}/produce",
                            },
                            {
                                "my_task": "consume",
                                "depends_on": "missing-agent/produce",
                            },
                        ]),
                    },
                ),
            },
        ),
    }
    graph = {
        "nodes": [
            {
                "node_id": "req-a",
                "requirement": "produce A",
                "assigned_agent_ids": [producer_a],
                "metadata": {},
            },
            {
                "node_id": "req-b",
                "requirement": "produce B",
                "assigned_agent_ids": [producer_b],
                "metadata": {},
            },
            {
                "node_id": "req-c",
                "requirement": "consume",
                "assigned_agent_ids": [consumer_id],
                "metadata": {},
            },
        ],
        "node_dependencies": {"req-c": ["req-a", "req-b"]},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        boards,
        {agent_id: {"role": agent_id} for agent_id in boards},
    )

    dependencies = expanded["node_dependencies"]
    root_dependencies = dependencies[f"{consumer_id}/root"]
    assert len(root_dependencies) == 2
    assert set(root_dependencies) == {
        f"{producer_a}/produce",
        f"{producer_b}/produce",
    }
    assert dependencies[f"{consumer_id}/consume"] == [
        f"{consumer_id}/root",
    ]
    assert all(
        "missing-agent" not in dependency
        for source_dependencies in dependencies.values()
        for dependency in source_dependencies
    )


def test_fine_dep_fallback_is_scoped_to_each_source_subtask():
    """Ambiguous edges fall back without broadening a valid fine edge."""
    producer_id = "Agent-Producer"
    consumer_id = "Agent-Consumer"
    alternate_id = "Agent-Alternate"
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator.config = {}
    orchestrator._req_to_subtasks = {}
    orchestrator._subtask_to_reqs = {}
    producer_board = AgentTaskBoard(
        agent_id=producer_id,
        agent_name="Producer",
        tasks={"shared": _task("shared", "req-producer")},
    )
    alternate_board = AgentTaskBoard(
        agent_id=alternate_id,
        agent_name="Alternate",
        tasks={"shared": _task("shared", "req-alternate")},
    )
    consumer_board = AgentTaskBoard(
        agent_id=consumer_id,
        agent_name="Consumer",
        tasks={
            "ambiguous": _task("ambiguous", "req-consumer"),
            "precise": _task("precise", "req-consumer"),
            "_meta": TaskItem(
                task_id="_meta",
                description="Dependency metadata",
                metadata={
                    "fine_deps": json.dumps([
                        {
                            "my_task": "ambiguous",
                            "depends_on": "shared",
                        },
                        {
                            "my_task": "precise",
                            "depends_on": f"{alternate_id}/shared",
                        },
                    ]),
                },
            ),
        },
    )
    graph = {
        "nodes": [
            {
                "node_id": "req-producer",
                "requirement": "produce",
                "assigned_agent_ids": [producer_id],
                "metadata": {},
            },
            {
                "node_id": "req-consumer",
                "requirement": "consume",
                "assigned_agent_ids": [consumer_id],
                "metadata": {},
            },
            {
                "node_id": "req-alternate",
                "requirement": "alternate",
                "assigned_agent_ids": [alternate_id],
                "metadata": {},
            },
        ],
        "node_dependencies": {"req-consumer": ["req-producer"]},
    }

    expanded, _ = orchestrator._expand_graph_with_subtasks(
        graph,
        graph["nodes"],
        {
            producer_id: producer_board,
            consumer_id: consumer_board,
            alternate_id: alternate_board,
        },
        {
            producer_id: {"role": "Producer"},
            consumer_id: {"role": "Consumer"},
            alternate_id: {"role": "Alternate"},
        },
    )

    dependencies = expanded["node_dependencies"]
    assert dependencies[f"{consumer_id}/ambiguous"] == [
        f"{producer_id}/shared",
    ]
    assert dependencies[f"{consumer_id}/precise"] == [
        f"{alternate_id}/shared",
    ]
