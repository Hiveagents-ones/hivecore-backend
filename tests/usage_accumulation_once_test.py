import ast
import inspect
import textwrap

from orchestration.container_orchestrator import ContainerOrchestrator


def test_board_callbacks_accumulate_each_usage_payload_once() -> None:
    source = textwrap.dedent(
        inspect.getsource(ContainerOrchestrator._execute_task_graph),
    )
    tree = ast.parse(source)
    callbacks = {
        node.name: node
        for node in ast.walk(tree)
        if isinstance(node, ast.AsyncFunctionDef)
        and node.name in {
            "_on_board_task_complete",
            "_on_board_task_failed",
        }
    }

    assert set(callbacks) == {
        "_on_board_task_complete",
        "_on_board_task_failed",
    }
    for name, callback in callbacks.items():
        accumulation_calls = [
            node
            for node in ast.walk(callback)
            if isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "_accumulate_usage"
        ]
        assert len(accumulation_calls) == 1, (
            f"{name} must account for one callback payload exactly once"
        )
