# tests/test_hierarchical_flow.py
import asyncio
import json
import os
import tempfile
import pytest


def test_run_hierarchical_exists():
    from orchestration.container_orchestrator import ContainerOrchestrator
    assert hasattr(ContainerOrchestrator, "run_hierarchical")


def test_prepare_dept_workspaces():
    """_prepare_dept_workspaces creates directories and config files."""
    from orchestration.container_orchestrator import ContainerOrchestrator

    with tempfile.TemporaryDirectory() as workspace:
        orch = object.__new__(ContainerOrchestrator)
        orch.config = {
            "departments": {
                "departments": [
                    {
                        "name": "代码部", "description": "开发",
                        "requirement_ids": [1], "agent_ids": ["a1"],
                        "dept_manager_id": "dept-mgr-code", "qa_agent_id": "qa-code",
                    },
                    {
                        "name": "内容部", "description": "视频",
                        "requirement_ids": [2], "agent_ids": ["a2"],
                        "dept_manager_id": "dept-mgr-content", "qa_agent_id": "qa-content",
                    },
                ],
                "cross_domain_deps": [
                    {"from_dept": "内容部", "to_dept": "代码部", "description": "需要API"}
                ],
            },
        }
        orch._workspace_dir = workspace

        dept_dirs = orch._prepare_dept_workspaces()

        assert len(dept_dirs) == 2
        for d in dept_dirs:
            assert os.path.isdir(d)
            config_path = os.path.join(d, "dept-config.json")
            assert os.path.isfile(config_path)

        # Verify cross_domain_deps filtered correctly
        with open(os.path.join(dept_dirs[1], "dept-config.json")) as f:
            content_config = json.load(f)
        assert len(content_config["cross_domain_deps"]) == 1
