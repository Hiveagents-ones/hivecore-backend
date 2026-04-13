# -*- coding: utf-8 -*-
"""Manager MCP server for department managers.

Provides tools for department managers to coordinate subordinate agents,
trigger QA, and communicate with the orchestrator and peer departments.

Environment variables:
    AGENT_URLS:       JSON dict mapping agent_id to base URL.
    QA_AGENT_URL:     Base URL of the QA agent.
    ORCHESTRATOR_URL: Base URL of the central orchestrator.
    DEPT_NAME:        This department's name (used in peer messages).
"""
from __future__ import annotations

import json
import os

# ---------------------------------------------------------------------------
# FastMCP: lazy-import with stub fallback for environments without mcp package
# ---------------------------------------------------------------------------

try:
    from mcp.server.fastmcp import FastMCP
    mcp = FastMCP("manager-mcp")
except ImportError:
    class _StubMCP:  # type: ignore[no-redef]
        """Minimal stub so tool functions are still importable in tests."""

        def tool(self):
            return lambda f: f

        def run(self, **kw):
            pass

    mcp = _StubMCP()  # type: ignore[assignment]


# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------

def _load_agent_urls() -> dict[str, str]:
    """Parse AGENT_URLS env var into a dict.

    Returns:
        `dict[str, str]`:
            Mapping of agent_id to base URL.  Returns empty dict on error.
    """
    raw = os.environ.get("AGENT_URLS", "")
    if not raw:
        return {}
    try:
        return json.loads(raw)
    except (json.JSONDecodeError, TypeError):
        return {}


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool()
async def assign_task(
    agent_id: str,
    task_description: str,
    brief: str = "",
    metadata: str = "{}",
) -> str:
    """Push a task to a subordinate agent via A2A.

    Args:
        agent_id (`str`):
            Target agent identifier (must be present in AGENT_URLS).
        task_description (`str`):
            Human-readable description of the task to assign.
        brief (`str`, optional):
            Additional context or requirements brief.
        metadata (`str`, optional):
            JSON string of structured metadata to attach to the task.

    Returns:
        `str`:
            JSON-serialised result from the agent's taskboard endpoint.
    """
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    try:
        meta_dict = json.loads(metadata)
    except (json.JSONDecodeError, TypeError):
        meta_dict = {}

    if brief:
        meta_dict["brief"] = brief

    agent_urls = _load_agent_urls()
    client = ManagerA2AClient(agent_urls)
    try:
        result = await client.push_task(
            agent_id=agent_id,
            description=task_description,
            metadata=meta_dict,
        )
        return json.dumps(result)
    except KeyError as exc:
        return json.dumps({"error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"assign_task failed: {exc}"})


@mcp.tool()
async def get_agent_status(agent_id: str) -> str:
    """Retrieve a subordinate agent's current task board.

    Args:
        agent_id (`str`):
            Target agent identifier.

    Returns:
        `str`:
            JSON-serialised task board state.
    """
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    agent_urls = _load_agent_urls()
    client = ManagerA2AClient(agent_urls)
    try:
        result = await client.get_board(agent_id=agent_id)
        return json.dumps(result)
    except KeyError as exc:
        return json.dumps({"error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"get_agent_status failed: {exc}"})


@mcp.tool()
async def collect_deliverables(agent_id: str) -> str:
    """List the workspace files produced by a subordinate agent.

    Args:
        agent_id (`str`):
            Target agent identifier.

    Returns:
        `str`:
            JSON-serialised list of file paths.
    """
    from orchestration.manager_mcp.a2a_client import ManagerA2AClient

    agent_urls = _load_agent_urls()
    client = ManagerA2AClient(agent_urls)
    try:
        files = await client.collect_files(agent_id=agent_id)
        return json.dumps({"files": files})
    except KeyError as exc:
        return json.dumps({"error": str(exc)})
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"collect_deliverables failed: {exc}"})


@mcp.tool()
async def trigger_qa(
    acceptance_criteria: str,
    deliverables_summary: str = "",
) -> str:
    """Push a QA validation task to the QA agent.

    Args:
        acceptance_criteria (`str`):
            Criteria that must be satisfied for acceptance.
        deliverables_summary (`str`, optional):
            Summary of deliverables for context.

    Returns:
        `str`:
            JSON-serialised result from the QA agent's taskboard endpoint.
    """
    import httpx

    qa_url = os.environ.get("QA_AGENT_URL", "")
    if not qa_url:
        return json.dumps({"error": "QA_AGENT_URL not configured"})

    qa_url = qa_url.rstrip("/")
    payload = {
        "tasks": [
            {
                "description": acceptance_criteria,
                "metadata": {
                    "type": "qa_validation",
                    "deliverables_summary": deliverables_summary,
                },
            }
        ]
    }
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(f"{qa_url}/taskboard/tasks", json=payload)
            response.raise_for_status()
            return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"trigger_qa failed: {exc}"})


@mcp.tool()
async def report_to_orchestrator(
    event_type: str,
    payload: str = "{}",
) -> str:
    """POST an event to the orchestrator's event bus.

    Args:
        event_type (`str`):
            The event type identifier (e.g. ``"dept_complete"``).
        payload (`str`, optional):
            JSON string of event payload data.

    Returns:
        `str`:
            JSON-serialised response from the orchestrator.
    """
    import httpx

    orchestrator_url = os.environ.get("ORCHESTRATOR_URL", "")
    if not orchestrator_url:
        return json.dumps({"error": "ORCHESTRATOR_URL not configured"})

    try:
        payload_dict = json.loads(payload)
    except (json.JSONDecodeError, TypeError):
        payload_dict = {}

    dept_name = os.environ.get("DEPT_NAME", "")
    event_body = {
        "event_type": event_type,
        "dept": dept_name,
        "payload": payload_dict,
    }
    url = f"{orchestrator_url.rstrip('/')}/events"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, json=event_body)
            response.raise_for_status()
            return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"report_to_orchestrator failed: {exc}"})


@mcp.tool()
async def listen_cross_domain_events() -> str:
    """Poll the orchestrator for cross-domain events addressed to this dept.

    Returns:
        `str`:
            JSON-serialised list of pending events.
    """
    import httpx

    orchestrator_url = os.environ.get("ORCHESTRATOR_URL", "")
    if not orchestrator_url:
        return json.dumps({"error": "ORCHESTRATOR_URL not configured"})

    dept_name = os.environ.get("DEPT_NAME", "")
    url = f"{orchestrator_url.rstrip('/')}/events/subscribe"
    params = {}
    if dept_name:
        params["dept"] = dept_name

    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.get(url, params=params)
            response.raise_for_status()
            return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"listen_cross_domain_events failed: {exc}"})


@mcp.tool()
async def send_peer_message(target_dept: str, message: str) -> str:
    """Send a message to a peer department via the orchestrator's event bus.

    Args:
        target_dept (`str`):
            The target department name.
        message (`str`):
            The message content to deliver.

    Returns:
        `str`:
            JSON-serialised response from the orchestrator.
    """
    import httpx

    orchestrator_url = os.environ.get("ORCHESTRATOR_URL", "")
    if not orchestrator_url:
        return json.dumps({"error": "ORCHESTRATOR_URL not configured"})

    dept_name = os.environ.get("DEPT_NAME", "")
    event_body = {
        "event_type": "peer_message",
        "dept": dept_name,
        "payload": {
            "target_dept": target_dept,
            "message": message,
        },
    }
    url = f"{orchestrator_url.rstrip('/')}/events"
    try:
        async with httpx.AsyncClient(timeout=30) as client:
            response = await client.post(url, json=event_body)
            response.raise_for_status()
            return json.dumps(response.json())
    except Exception as exc:  # noqa: BLE001
        return json.dumps({"error": f"send_peer_message failed: {exc}"})
