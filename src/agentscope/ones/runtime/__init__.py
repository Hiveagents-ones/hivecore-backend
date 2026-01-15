# -*- coding: utf-8 -*-
"""Runtime workspace module for HiveCore execution isolation.

This module provides workspace abstractions for running agent code in
isolated environments, supporting Docker containers, local directories,
and cloud compute (ECS Fargate).

The runtime workspace is the foundation for:
- Multi-agent collaboration with git worktree isolation
- Safe code execution with containerization
- Cloud-native execution scaling

Usage:
    from agentscope.ones.runtime import DockerRuntimeWorkspace

    workspace = DockerRuntimeWorkspace(
        base_workspace_dir="/workspace",
        enable_pr_mode=True,
    )
    await workspace.start()

    # Use workspace for agent execution
    agent_dir = await workspace.get_agent_working_dir("frontend-agent")
    # ... agent works in agent_dir ...
"""
from __future__ import annotations

from .base_runtime import (
    BaseRuntimeWorkspace,
    RuntimeConfig,
    RuntimeMode,
    WorkspaceStats,
)
from .docker_runtime import (
    DockerRuntimeWorkspace,
    DockerRuntimeConfig,
)
from .ecs_runtime import (
    ECSRuntimeWorkspace,
    ECSRuntimeConfig,
)

__all__ = [
    # Base types
    "BaseRuntimeWorkspace",
    "RuntimeConfig",
    "RuntimeMode",
    "WorkspaceStats",
    # Docker runtime
    "DockerRuntimeWorkspace",
    "DockerRuntimeConfig",
    # ECS runtime
    "ECSRuntimeWorkspace",
    "ECSRuntimeConfig",
]
