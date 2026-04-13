# -*- coding: utf-8 -*-
"""Unit tests for orchestration.manager_mcp.a2a_client.ManagerA2AClient.

All HTTP calls are mocked via unittest.mock.patch so no real network
activity occurs.
"""
from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from orchestration.manager_mcp.a2a_client import ManagerA2AClient


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_mock_response(status_code: int = 200, json_data=None):
    """Return a mock httpx.Response-like object."""
    mock = MagicMock()
    mock.status_code = status_code
    mock.json.return_value = json_data if json_data is not None else {}
    mock.raise_for_status = MagicMock()
    return mock


def _make_async_client_mock(response):
    """Return a mock that works as ``async with httpx.AsyncClient() as c``."""
    client_mock = AsyncMock()
    client_mock.__aenter__ = AsyncMock(return_value=client_mock)
    client_mock.__aexit__ = AsyncMock(return_value=False)
    client_mock.post = AsyncMock(return_value=response)
    client_mock.get = AsyncMock(return_value=response)
    return client_mock


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


class TestManagerA2AClient:
    """Unit tests for ManagerA2AClient."""

    BASE_URLS = {
        "builder-1": "http://localhost:8101",
        "reviewer-1": "http://localhost:8102",
    }

    def setup_method(self):
        self.client = ManagerA2AClient(self.BASE_URLS)

    # ------------------------------------------------------------------
    # test 1: push_task_to_agent
    # ------------------------------------------------------------------

    def test_push_task_to_agent(self):
        """POST /taskboard/tasks sends correct payload and returns response."""
        expected_response = {"status": "queued", "task_id": "abc-123"}
        mock_response = _make_mock_response(200, expected_response)
        async_client = _make_async_client_mock(mock_response)

        with patch("httpx.AsyncClient", return_value=async_client):
            result = asyncio.get_event_loop().run_until_complete(
                self.client.push_task(
                    agent_id="builder-1",
                    description="Implement login page",
                    metadata={"priority": "high"},
                )
            )

        # Verify the correct URL was called
        async_client.post.assert_called_once()
        call_args = async_client.post.call_args
        assert call_args[0][0] == "http://localhost:8101/taskboard/tasks"

        # Verify payload structure
        payload = call_args[1]["json"]
        assert "tasks" in payload
        assert len(payload["tasks"]) == 1
        task = payload["tasks"][0]
        assert task["description"] == "Implement login page"
        assert task["metadata"] == {"priority": "high"}

        # Verify return value
        assert result == expected_response

    # ------------------------------------------------------------------
    # test 2: get_agent_status
    # ------------------------------------------------------------------

    def test_get_agent_status(self):
        """GET /taskboard returns the board state dict."""
        board_data = {
            "tasks": [
                {"id": "t1", "status": "in_progress", "description": "Build API"},
            ]
        }
        mock_response = _make_mock_response(200, board_data)
        async_client = _make_async_client_mock(mock_response)

        with patch("httpx.AsyncClient", return_value=async_client):
            result = asyncio.get_event_loop().run_until_complete(
                self.client.get_board(agent_id="reviewer-1")
            )

        async_client.get.assert_called_once_with(
            "http://localhost:8102/taskboard"
        )
        assert result == board_data

    # ------------------------------------------------------------------
    # test 3: push_task_unknown_agent
    # ------------------------------------------------------------------

    def test_push_task_unknown_agent(self):
        """push_task raises KeyError for an unregistered agent_id."""
        with pytest.raises(KeyError, match="unknown-agent"):
            asyncio.get_event_loop().run_until_complete(
                self.client.push_task(
                    agent_id="unknown-agent",
                    description="This should fail",
                )
            )

    # ------------------------------------------------------------------
    # test 4: health_check
    # ------------------------------------------------------------------

    def test_health_check(self):
        """GET /health returns True when the agent responds with 200."""
        mock_response = _make_mock_response(200, {"status": "ok"})
        async_client = _make_async_client_mock(mock_response)

        with patch("httpx.AsyncClient", return_value=async_client):
            result = asyncio.get_event_loop().run_until_complete(
                self.client.health_check(agent_id="builder-1")
            )

        async_client.get.assert_called_once_with(
            "http://localhost:8101/health"
        )
        assert result is True


# ---------------------------------------------------------------------------
# Server tool registration
# ---------------------------------------------------------------------------


def test_server_tools_are_callable():
    """All 7 tool functions exist and are callable."""
    from orchestration.manager_mcp import server
    tool_funcs = [
        server.assign_task,
        server.get_agent_status,
        server.collect_deliverables,
        server.trigger_qa,
        server.report_to_orchestrator,
        server.listen_cross_domain_events,
        server.send_peer_message,
    ]
    for func in tool_funcs:
        assert callable(func), f"{func.__name__} is not callable"
