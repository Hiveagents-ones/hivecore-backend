# -*- coding: utf-8 -*-
"""Execution 服务模块"""
from .agent_sync import AgentSyncService
from .agent_registry import AgentRegistryService

__all__ = [
    "AgentSyncService",
    "AgentRegistryService",
]

# agent_embedding is imported lazily to avoid import-time side effects
# Usage: from execution.services.agent_embedding import trigger_embed_agent
