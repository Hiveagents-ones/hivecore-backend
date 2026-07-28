"""Locked post-board verification must prove the runner fragment exists."""

import json
from types import SimpleNamespace

import pytest

from orchestration.container_orchestrator import (
    ContainerOrchestrator,
    _finalize_node_execution_result,
    _merge_artifact_success,
)


def test_explicit_failed_artifact_cannot_be_promoted_by_artifact_presence():
    output = {
        "success": False,
        "error": "",
        "output_text": "",
        "artifacts": [{"data": {"success": False}}],
    }

    _finalize_node_execution_result(
        output,
        artifact_success=False,
        terminal_state="completed",
    )

    assert output["success"] is False
    assert "reported failure" in output["error"]


def test_node_result_without_explicit_outcome_keeps_legacy_text_success():
    output = {
        "success": False,
        "error": "",
        "output_text": "done",
        "artifacts": [],
    }

    _finalize_node_execution_result(
        output,
        artifact_success=None,
        terminal_state="",
    )

    assert output["success"] is True


def test_explicit_artifact_failure_is_sticky_across_later_success():
    state = _merge_artifact_success(None, False)
    state = _merge_artifact_success(state, True)

    assert state is False


@pytest.mark.asyncio
async def test_locked_fallback_rejects_rpc_success_without_runner_manifest(
    tmp_path,
):
    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._use_delivery_repo = True
    orchestrator._shared_dir = str(tmp_path / "shared")
    (tmp_path / "shared").mkdir()
    orchestrator._repo_layout = {"main": ["frontend"]}
    orchestrator.config = {
        "_locked_services_snapshot": {
            "services": {
                "frontend": {
                    "port": 5173,
                    "service_runners": ["frontend-agent"],
                },
            },
        },
    }
    orchestrator._agent_instances = {
        "frontend-agent": SimpleNamespace(
            url="http://frontend-agent",
            role="frontend",
        ),
    }
    orchestrator.sse = SimpleNamespace(on_progress=lambda **kwargs: None)
    orchestrator.executor = SimpleNamespace(
        execute_node=_rpc_success_without_artifact,
    )

    with pytest.raises(RuntimeError, match="did not produce"):
        await orchestrator._post_board_verify_fallback(
            ["frontend-agent"],
            {"frontend-agent": {"role": "frontend"}},
        )


async def _rpc_success_without_artifact(*args, **kwargs):
    return {"success": True, "output_text": "claimed success"}


@pytest.mark.asyncio
async def test_locked_fallback_accepts_valid_runner_manifest(tmp_path):
    shared = tmp_path / "shared"
    shared.mkdir()
    services = {
        "services": {
            "frontend": {
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    (shared / "services.json").write_text(
        json.dumps(services),
        encoding="utf-8",
    )

    async def _rpc_writes_manifest(*args, **kwargs):
        (shared / "startup_frontend-agent.json").write_text(
            json.dumps({
                "services": [{
                    "name": "frontend",
                    "port": 5173,
                    "cwd": ".",
                    "start": "npm run preview",
                }],
            }),
            encoding="utf-8",
        )
        return {"success": True}

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._use_delivery_repo = True
    orchestrator._shared_dir = str(shared)
    orchestrator._repo_layout = {"main": ["frontend"]}
    orchestrator._sidecar_mode = False
    orchestrator.config = {"_locked_services_snapshot": services}
    orchestrator.workspace = SimpleNamespace(repo_dir="", _clones={})
    orchestrator._agent_instances = {
        "frontend-agent": SimpleNamespace(
            url="http://frontend-agent",
            role="frontend",
        ),
    }
    orchestrator.sse = SimpleNamespace(on_progress=lambda **kwargs: None)
    orchestrator.executor = SimpleNamespace(execute_node=_rpc_writes_manifest)

    await orchestrator._post_board_verify_fallback(
        ["frontend-agent"],
        {"frontend-agent": {"role": "frontend"}},
    )


@pytest.mark.asyncio
async def test_locked_existing_manifest_is_validated_before_early_return(
    tmp_path,
):
    shared = tmp_path / "shared"
    shared.mkdir()
    services = {
        "services": {
            "frontend": {
                "port": 5173,
                "service_runners": ["frontend-agent"],
            },
        },
    }
    (shared / "services.json").write_text(
        json.dumps(services), encoding="utf-8",
    )
    (shared / "startup_frontend-agent.json").write_text(
        "not-json", encoding="utf-8",
    )

    orchestrator = object.__new__(ContainerOrchestrator)
    orchestrator._use_delivery_repo = True
    orchestrator._shared_dir = str(shared)
    orchestrator._repo_layout = {"main": ["frontend"]}
    orchestrator._sidecar_mode = False
    orchestrator.config = {"_locked_services_snapshot": services}
    orchestrator.workspace = SimpleNamespace(repo_dir="", _clones={})
    orchestrator._agent_instances = {}

    with pytest.raises(RuntimeError, match="invalid JSON"):
        await orchestrator._post_board_verify_fallback(
            ["frontend-agent"],
            {"frontend-agent": {"role": "frontend"}},
        )
