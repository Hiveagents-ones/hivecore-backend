# -*- coding: utf-8 -*-
"""A2A HTTP client wrapper for department managers.

Wraps the agent A2A endpoints so that the Manager MCP Server can provide
tools that let department managers push tasks to and inspect subordinate
agents.

Endpoints used (defined in container_orchestrator.py):
    POST /taskboard/tasks  — push one or more tasks
    GET  /taskboard        — retrieve the current board state
    GET  /health           — liveness probe
    GET  /workspace/files  — list workspace file paths
"""
from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)


class ManagerA2AClient:
    """HTTP client that speaks the agent A2A protocol on behalf of a manager.

    Args:
        base_urls (`dict[str, str]`):
            Mapping from agent_id to base URL, e.g.
            ``{"builder-1": "http://localhost:8100"}``.
    """

    def __init__(self, base_urls: dict[str, str]) -> None:
        self._base_urls = base_urls

    # ------------------------------------------------------------------
    # Internal helpers
    # ------------------------------------------------------------------

    def _url(self, agent_id: str) -> str:
        """Return the base URL for *agent_id*, or raise KeyError.

        Args:
            agent_id (`str`):
                The agent identifier to look up.

        Returns:
            `str`:
                The base URL registered for that agent.

        Raises:
            `KeyError`:
                If *agent_id* is not found in *base_urls*.
        """
        if agent_id not in self._base_urls:
            raise KeyError(f"Unknown agent_id: {agent_id!r}")
        return self._base_urls[agent_id].rstrip("/")

    # ------------------------------------------------------------------
    # Public API
    # ------------------------------------------------------------------

    async def push_task(
        self,
        agent_id: str,
        description: str,
        metadata: dict[str, Any] | None = None,
    ) -> dict:
        """POST a task to the agent's taskboard.

        Args:
            agent_id (`str`):
                Target agent identifier.
            description (`str`):
                Human-readable task description.
            metadata (`dict | None`, optional):
                Optional structured metadata attached to the task.

        Returns:
            `dict`:
                Parsed JSON response from the agent.
        """
        import httpx

        url = f"{self._url(agent_id)}/taskboard/tasks"
        payload: dict[str, Any] = {
            "tasks": [
                {
                    "description": description,
                    "metadata": metadata or {},
                }
            ]
        }
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, json=payload)
            response.raise_for_status()
            return response.json()

    async def get_board(self, agent_id: str) -> dict:
        """GET the current taskboard state from the agent.

        Args:
            agent_id (`str`):
                Target agent identifier.

        Returns:
            `dict`:
                Parsed JSON response representing the board state.
        """
        import httpx

        url = f"{self._url(agent_id)}/taskboard"
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url)
            response.raise_for_status()
            return response.json()

    async def health_check(self, agent_id: str) -> bool:
        """GET /health and return True if the agent responds with 200.

        Args:
            agent_id (`str`):
                Target agent identifier.

        Returns:
            `bool`:
                ``True`` if the agent is healthy, ``False`` otherwise.
        """
        import httpx

        url = f"{self._url(agent_id)}/health"
        try:
            async with httpx.AsyncClient(timeout=5) as client:
                response = await client.get(url)
                return response.status_code == 200
        except Exception:
            logger.debug("health_check failed for agent %r", agent_id, exc_info=True)
            return False

    async def collect_files(
        self,
        agent_id: str,
        pattern: str = "**/*",
    ) -> list[str]:
        """GET the list of workspace file paths matching *pattern*.

        Args:
            agent_id (`str`):
                Target agent identifier.
            pattern (`str`, optional):
                Glob pattern forwarded as the ``pattern`` query parameter.
                Defaults to ``"**/*"``.

        Returns:
            `list[str]`:
                List of file paths reported by the agent.  Returns an empty
                list on any error so callers can handle unavailable agents
                gracefully.
        """
        import httpx

        url = f"{self._url(agent_id)}/workspace/files"
        try:
            async with httpx.AsyncClient(timeout=30) as client:
                response = await client.get(url, params={"pattern": pattern})
                response.raise_for_status()
                data = response.json()
                return data if isinstance(data, list) else data.get("files", [])
        except Exception:
            logger.debug(
                "collect_files failed for agent %r (pattern=%r)",
                agent_id,
                pattern,
                exc_info=True,
            )
            return []
