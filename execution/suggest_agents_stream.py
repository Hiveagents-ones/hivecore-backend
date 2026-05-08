# -*- coding: utf-8 -*-
"""Streaming agent suggestion service - Real-time team planning with SSE events.

This module provides a streaming version of the agent suggestion service,
delivering incremental results via Server-Sent Events (SSE) as the LLM
generates role planning and agent matching progresses.

Uses Tool Use (function calling) for reliable structured output.

SSE Event Types:
- planning_start: LLM planning begins
- planning_progress: Incremental JSON content during tool_use streaming
- role_parsed: A role has been parsed from tool_use input
- matching_start: Agent matching phase begins
- agent_matched: A role has been matched with an agent
- done: All processing complete
- error: An error occurred
"""

import json
import logging
import threading
import time
import uuid
from typing import Any, Generator

from .suggest_agents import (
    TEAM_PLANNING_PROMPT,
    TEAM_PLANNING_TOOL,
    _find_best_library_agent_for_role,
    _compute_metaso_estimated_score,
    _format_requirements_for_prompt,
)

logger = logging.getLogger(__name__)

# Heartbeat interval in seconds — must be well under ALB idle timeout (60s)
_HEARTBEAT_INTERVAL = 15


def _format_sse_event(event_type: str, data: dict[str, Any]) -> str:
    """Format a single SSE event string."""
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _heartbeat_event() -> str:
    """Generate an SSE heartbeat event to keep the connection alive."""
    return _format_sse_event("heartbeat", {"time": time.time()})


def _run_with_heartbeat(func, *args):
    """Run a blocking function in a background thread.

    Yields heartbeat SSE events every ``_HEARTBEAT_INTERVAL`` seconds while
    waiting for the function to complete, preventing ALB idle-timeout
    disconnections.

    After the function completes, yields a final sentinel tuple
    ``("__result__", return_value)`` so the caller can retrieve the result.
    """
    result_box: dict[str, Any] = {}
    error_box: dict[str, BaseException] = {}
    done = threading.Event()

    def _worker():
        try:
            result_box["v"] = func(*args)
        except Exception as exc:
            error_box["e"] = exc
        finally:
            done.set()

    t = threading.Thread(target=_worker, daemon=True)
    t.start()

    while not done.wait(timeout=_HEARTBEAT_INTERVAL):
        yield _heartbeat_event()

    if "e" in error_box:
        raise error_box["e"]
    yield ("__result__", result_box.get("v"))


def suggest_agents_stream(
    requirements: list[dict[str, Any]],
) -> Generator[str, None, None]:
    """Stream agent suggestions using SSE format with Tool Use.

    Phase 1: LLM streams tool_use for team planning
    Phase 2: Match each role with library agents (agent_matched)

    Args:
        requirements: List of requirement dicts with 'id', 'content', and optional 'tags'.

    Yields:
        SSE-formatted event strings.

    Note:
        Each agent_matched event includes `parentRequirementIndices` which contains
        the indices of parent requirement nodes (0-based). This allows the frontend
        to directly construct edges without text matching.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config

    if not requirements:
        yield _format_sse_event("error", {"error": "Requirements list cannot be empty", "phase": "init"})
        return

    # --- Phase 1: LLM Streaming Role Planning with Tool Use ---
    yield _format_sse_event("planning_start", {
        "totalRequirements": len(requirements),
        "message": "AI is analyzing requirements and planning team structure...",
    })

    # Initialize LLM client
    try:
        cfg = get_agent_llm_config(purpose="suggest_agents")
        provider = cfg["provider"]
        api_key = cfg["api_key"]
        base_url = cfg["base_url"]
        model = cfg["model"]

        if not api_key or not provider:
            raise ValueError("AGENT_LLM_PROVIDER or AGENT_LLM_API_KEY not configured")

        logger.info("[suggest_agents_stream] Using provider=%s, model=%s", provider, model)
    except Exception as e:
        logger.error("Failed to initialize LLM: %s", e)
        yield _format_sse_event("error", {"error": f"LLM initialization failed: {str(e)}", "phase": "init"})
        return

    requirements_text = _format_requirements_for_prompt(requirements)
    prompt = TEAM_PLANNING_PROMPT.format(requirements_text=requirements_text)
    messages = [{"role": "user", "content": prompt}]

    parsed_plan = None

    # Max retry attempts for LLM tool_use — MiniMax-M2.5 has ~40% success rate
    _LLM_MAX_ATTEMPTS = 3

    # Use Tool Use for Anthropic-compatible providers
    if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow"):
        from anthropic import Anthropic

        extra_kwargs = {}
        if provider == "zhipu-anthropic":
            extra_kwargs["default_headers"] = {"Authorization": f"Bearer {api_key}"}

        if provider == "minimax":
            client = Anthropic(auth_token=api_key, base_url=base_url, **extra_kwargs)
        else:
            client = Anthropic(api_key=api_key, base_url=base_url, **extra_kwargs)

        last_error = None

        for attempt in range(1, _LLM_MAX_ATTEMPTS + 1):
            parsed_plan = None

            try:
                stream = client.messages.create(
                    model=model,
                    system="你是一个专业的项目团队规划专家。",
                    messages=messages,
                    max_tokens=4000,
                    tools=[TEAM_PLANNING_TOOL],
                    tool_choice={"type": "any"},  # Force model to use tool
                    stream=True,
                )
            except Exception as e:
                last_error = str(e)
                logger.warning("[suggest_agents_stream] Attempt %d/%d: stream creation failed: %s", attempt, _LLM_MAX_ATTEMPTS, e)
                if attempt < _LLM_MAX_ATTEMPTS:
                    yield _format_sse_event("planning_progress", {
                        "message": f"Retrying LLM call ({attempt}/{_LLM_MAX_ATTEMPTS})...",
                    })
                    yield _heartbeat_event()
                continue

            # Process streaming tool_use events
            tool_use_started = False
            tool_use_json = ""
            last_yield_time = time.time()

            try:
                for event in stream:
                    # Heartbeat: keep connection alive during non-tool text blocks
                    now = time.time()
                    if now - last_yield_time > _HEARTBEAT_INTERVAL:
                        yield _heartbeat_event()
                        last_yield_time = now

                    event_type = getattr(event, 'type', None)

                    if event_type == 'content_block_start':
                        block = getattr(event, 'content_block', None)
                        if block and getattr(block, 'type', None) == 'tool_use':
                            tool_name = getattr(block, 'name', None)
                            if tool_name == 'save_team_plan':
                                tool_use_started = True
                                tool_use_json = ""
                                yield _format_sse_event("planning_progress", {
                                    "message": "Generating team structure...",
                                })
                                last_yield_time = time.time()

                    elif event_type == 'content_block_delta':
                        delta = getattr(event, 'delta', None)
                        if delta and tool_use_started:
                            # input_json_delta contains incremental JSON
                            json_delta = getattr(delta, 'partial_json', None)
                            if json_delta:
                                tool_use_json += json_delta
                                # Send progress event periodically
                                if len(tool_use_json) % 200 == 0:
                                    yield _format_sse_event("planning_progress", {
                                        "bytesReceived": len(tool_use_json),
                                    })
                                    last_yield_time = time.time()

                    elif event_type == 'content_block_stop':
                        if tool_use_started:
                            # Parse the complete tool_use JSON
                            try:
                                parsed_plan = json.loads(tool_use_json)
                                logger.info("[suggest_agents_stream] Parsed tool_use: %d roles", len(parsed_plan.get('roles', [])))
                            except json.JSONDecodeError as e:
                                logger.error("Failed to parse tool_use JSON: %s", e)

                            tool_use_started = False

            except Exception as e:
                last_error = str(e)
                logger.warning("[suggest_agents_stream] Attempt %d/%d: streaming error: %s", attempt, _LLM_MAX_ATTEMPTS, e)
                if attempt < _LLM_MAX_ATTEMPTS:
                    yield _format_sse_event("planning_progress", {
                        "message": f"Retrying LLM call ({attempt}/{_LLM_MAX_ATTEMPTS})...",
                    })
                    yield _heartbeat_event()
                continue

            # Check if we got valid roles from this attempt
            if parsed_plan and parsed_plan.get('roles'):
                if attempt > 1:
                    logger.info("[suggest_agents_stream] Succeeded on attempt %d/%d", attempt, _LLM_MAX_ATTEMPTS)
                break

            # No valid tool_use — retry
            logger.warning(
                "[suggest_agents_stream] Attempt %d/%d: no valid tool_use (json_len=%d)",
                attempt, _LLM_MAX_ATTEMPTS, len(tool_use_json),
            )
            last_error = "LLM did not produce valid tool_use output"
            if attempt < _LLM_MAX_ATTEMPTS:
                yield _format_sse_event("planning_progress", {
                    "message": f"LLM did not return structured output, retrying ({attempt}/{_LLM_MAX_ATTEMPTS})...",
                })
                yield _heartbeat_event()

        # All attempts exhausted — check if we still failed
        if not parsed_plan or not parsed_plan.get('roles'):
            error_msg = last_error or "Failed to parse team plan from LLM response"
            logger.error("[suggest_agents_stream] All %d attempts failed: %s", _LLM_MAX_ATTEMPTS, error_msg)
            yield _format_sse_event("error", {
                "error": f"Failed after {_LLM_MAX_ATTEMPTS} attempts: {error_msg}",
                "phase": "planning",
            })
            return

    elif provider in ("openai",):
        # OpenAI-compatible API with function calling
        from openai import OpenAI

        client = OpenAI(api_key=api_key, base_url=base_url)

        # Convert Anthropic tool format to OpenAI function format
        openai_tools = [{
            "type": "function",
            "function": {
                "name": TEAM_PLANNING_TOOL["name"],
                "description": TEAM_PLANNING_TOOL["description"],
                "parameters": TEAM_PLANNING_TOOL["input_schema"],
            }
        }]

        try:
            stream = client.chat.completions.create(
                model=model,
                messages=messages,
                max_tokens=4000,
                tools=openai_tools,
                stream=True,
            )
        except Exception as e:
            logger.error("Failed to create LLM stream: %s", e)
            yield _format_sse_event("error", {"error": f"LLM stream creation failed: {str(e)}", "phase": "planning"})
            return

        # Process streaming function call events
        function_call_json = ""
        last_yield_time = time.time()

        try:
            for event in stream:
                # Heartbeat: keep connection alive during non-tool chunks
                now = time.time()
                if now - last_yield_time > _HEARTBEAT_INTERVAL:
                    yield _heartbeat_event()
                    last_yield_time = now

                if hasattr(event, 'choices') and event.choices:
                    delta = event.choices[0].delta
                    if hasattr(delta, 'tool_calls') and delta.tool_calls:
                        tool_call = delta.tool_calls[0]
                        if hasattr(tool_call, 'function') and tool_call.function:
                            args_delta = getattr(tool_call.function, 'arguments', '')
                            if args_delta:
                                function_call_json += args_delta
                                if len(function_call_json) % 200 == 0:
                                    yield _format_sse_event("planning_progress", {
                                        "bytesReceived": len(function_call_json),
                                    })
                                    last_yield_time = time.time()

            # Parse the complete function call JSON
            if function_call_json:
                try:
                    parsed_plan = json.loads(function_call_json)
                    logger.info("[suggest_agents_stream] Parsed function call: %d roles", len(parsed_plan.get('roles', [])))
                except json.JSONDecodeError as e:
                    logger.error("Failed to parse function call JSON: %s", e)

        except Exception as e:
            logger.error("Error during LLM streaming: %s", e)
            yield _format_sse_event("error", {"error": f"LLM streaming error: {str(e)}", "phase": "planning"})
            return

    else:
        yield _format_sse_event("error", {"error": f"Unknown provider: {provider}", "phase": "init"})
        return

    # Check if we got valid roles
    if not parsed_plan or not parsed_plan.get('roles'):
        yield _format_sse_event("error", {"error": "Failed to parse team plan from LLM response", "phase": "planning"})
        return

    roles_to_match = parsed_plan.get('roles', [])

    # Send role_parsed events for each role
    for i, role in enumerate(roles_to_match):
        yield _format_sse_event("role_parsed", {
            "index": i,
            "role": role,
        })

    # --- Phase 2: Agent Matching ---
    total_roles = len(roles_to_match)

    yield _format_sse_event("matching_start", {
        "totalRoles": total_roles,
        "message": "Matching agents from library...",
    })

    suggestions = []
    for i, role_spec in enumerate(roles_to_match):
        role_name = role_spec.get("role", "Unknown")
        name = role_spec.get("name", role_name)
        description = role_spec.get("description", "")
        tags = role_spec.get("tags", role_spec.get("skills", []))
        # Fallback: if LLM returned empty skills, infer from skills_search_queries
        if not tags:
            tags = role_spec.get("skills_search_queries", [])
        domains = role_spec.get("domains", [])
        assigned_requirements = role_spec.get("assigned_requirements", [])
        priority = role_spec.get("priority", "medium")
        search_query = role_spec.get("search_query", "")

        if not search_query:
            search_query = f"{role_name} {' '.join(tags[:3])} best practices"

        # Generate Metaso agent spec
        metaso_agent_id = f"metaso_{role_name.replace(' ', '_')}_{uuid.uuid4().hex[:8]}"
        metaso_score = _compute_metaso_estimated_score({"tags": tags, "domains": domains})

        # Collect LLM-generated search queries (deferred to execution phase)
        mcp_search_queries = role_spec.get("mcp_search_queries", [])
        skills_search_queries = role_spec.get("skills_search_queries", [])
        mcp_configs = []
        skill_ids = []

        metaso_agent = {
            "agent_id": metaso_agent_id,
            "name": name,
            "description": description,
            "tags": tags,
            "domains": domains,
            "parent_domain": None,
            "system_prompt": f"You are {name}, responsible for {description}",
            "estimated_score": metaso_score,
            "assigned_requirements": assigned_requirements,
            "priority": priority,
            "search_query": search_query,
            "mcp_search_queries": mcp_search_queries,
            "mcp_configs": mcp_configs,
            "skills_search_queries": skills_search_queries,
            "skill_ids": skill_ids,
        }

        # Find best library agent
        library_agent = _find_best_library_agent_for_role(
            role=role_name,
            skills=tags,
            domains=domains,
        )

        library_score = library_agent["score"] if library_agent else 0.0
        default_is_metaso = metaso_score >= library_score
        default_agent_id = (
            metaso_agent_id if default_is_metaso
            else (library_agent["agent_id"] if library_agent else metaso_agent_id)
        )

        # Compute parent requirement indices
        parent_indices = _compute_parent_requirement_indices(
            assigned_requirements,
            requirements,
        )

        suggestion = {
            "role": role_name,
            "metaso_agent": metaso_agent,
            "library_agent": library_agent,
            "default_is_metaso": default_is_metaso,
            "default_agent_id": default_agent_id,
            "parent_requirement_indices": parent_indices,
        }
        suggestions.append(suggestion)

        yield _format_sse_event("agent_matched", {
            "index": i,
            "role": role_name,
            "metasoAgent": metaso_agent,
            "libraryAgent": library_agent,
            "defaultIsMetaso": default_is_metaso,
            "defaultAgentId": default_agent_id,
            "parentRequirementIndices": parent_indices,
        })

    # --- Done ---
    # Extract reasoning and complexity from parsed_plan
    reasoning = parsed_plan.get("reasoning", "") if parsed_plan else ""
    complexity = parsed_plan.get("complexity", "medium") if parsed_plan else "medium"
    project_analysis = parsed_plan.get("project_analysis", "") if parsed_plan else ""

    yield _format_sse_event("done", {
        "suggestions": suggestions,
        "reasoning": reasoning,
        "complexity": complexity,
        "projectAnalysis": project_analysis,
    })


def _compute_parent_requirement_indices(
    assigned_requirements: list[str | int],
    requirements: list[dict[str, Any]],
) -> list[int]:
    """Compute parent requirement node indices for a role.

    Supports multiple formats for assigned_requirements:
    - Integer indices (1-based, as returned by LLM): [1, 2, 3]
    - String indices: ["1", "2", "3"]
    - ID strings: ["req-123", "req-456"]
    - Content text: ["需求内容"]

    Args:
        assigned_requirements: LLM-returned assigned requirements.
        requirements: Original requirement list.

    Returns:
        List of requirement indices (0-based).
    """
    if not assigned_requirements:
        # No assignment info, return all requirement indices
        return list(range(len(requirements)))

    total_reqs = len(requirements)
    indices = []

    for item in assigned_requirements:
        matched_idx = None

        # Try 1: Direct integer (1-based index from LLM)
        if isinstance(item, int):
            # Convert 1-based to 0-based
            zero_based = item - 1
            if 0 <= zero_based < total_reqs:
                matched_idx = zero_based

        # Try 2: String that looks like a number (1-based)
        elif isinstance(item, str):
            item_str = item.strip()

            # Check if it's a pure number string
            if item_str.isdigit():
                one_based = int(item_str)
                zero_based = one_based - 1
                if 0 <= zero_based < total_reqs:
                    matched_idx = zero_based

            # Try ID match or content match
            if matched_idx is None:
                for idx, req in enumerate(requirements):
                    # ID match
                    if str(req.get("id", "")) == item_str:
                        matched_idx = idx
                        break
                    # Exact content match
                    content = req.get("content", "")
                    if content == item_str:
                        matched_idx = idx
                        break
                    # Contains match (only if item is long enough to be meaningful)
                    if len(item_str) >= 4 and (item_str in content or content in item_str):
                        matched_idx = idx
                        break

        if matched_idx is not None:
            indices.append(matched_idx)

    # Deduplicate and sort; fallback to all indices if no matches
    return sorted(set(indices)) if indices else list(range(len(requirements)))


