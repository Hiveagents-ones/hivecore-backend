# -*- coding: utf-8 -*-
"""Streaming agent suggestion service - Real-time team planning with SSE events.

This module provides a streaming version of the agent suggestion service,
delivering incremental results via Server-Sent Events (SSE) as the LLM
generates role planning and agent matching progresses.

SSE Event Types:
- planning_start: LLM planning begins
- role_start: A new role begins streaming
- role_token: Incremental content for a role
- role_end: A role is fully parsed
- matching_start: Agent matching phase begins
- agent_matched: A role has been matched with an agent
- done: All processing complete
- error: An error occurred
"""

import json
import logging
import uuid
from typing import Any, Generator

from .suggest_agents import (
    TEAM_PLANNING_PROMPT,
    _find_best_library_agent_for_role,
    _compute_metaso_estimated_score,
    _format_requirements_for_prompt,
)

logger = logging.getLogger(__name__)


def _format_sse_event(event_type: str, data: dict[str, Any]) -> str:
    """Format a single SSE event string."""
    return f"event: {event_type}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def suggest_agents_stream(
    requirements: list[dict[str, Any]],
) -> Generator[str, None, None]:
    """Stream agent suggestions using SSE format.

    Phase 1: LLM streams role planning (role_start/role_token/role_end)
    Phase 2: Match each role with library agents (agent_matched)

    Args:
        requirements: List of requirement dicts with 'id', 'content', and optional 'skills'.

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

    # --- Phase 1: LLM Streaming Role Planning ---
    yield _format_sse_event("planning_start", {
        "totalRequirements": len(requirements),
        "message": "AI is analyzing requirements and planning team structure...",
    })

    # Initialize sync LLM client directly (like chat_service.py)
    try:
        cfg = get_agent_llm_config()
        provider = cfg["provider"]
        api_key = cfg["api_key"]
        base_url = cfg["base_url"]
        model = cfg["model"]

        if not api_key or not provider:
            raise ValueError("AGENT_LLM_PROVIDER or AGENT_LLM_API_KEY not configured")

        if provider in ("zhipu-anthropic", "minimax", "anthropic"):
            from anthropic import Anthropic
            extra_kwargs = {}
            if provider == "zhipu-anthropic":
                # Zhipu uses Bearer token auth instead of standard x-api-key
                extra_kwargs["default_headers"] = {"Authorization": f"Bearer {api_key}"}
            client = Anthropic(api_key=api_key, base_url=base_url, **extra_kwargs)
        elif provider in ("siliconflow", "openai"):
            from openai import OpenAI
            client = OpenAI(api_key=api_key, base_url=base_url)
        else:
            raise ValueError(f"Unknown provider: {provider}")

        logger.info("[suggest_agents_stream] Using provider=%s, model=%s", provider, model)
    except Exception as e:
        logger.error("Failed to initialize LLM: %s", e)
        yield _format_sse_event("error", {"error": f"LLM initialization failed: {str(e)}", "phase": "init"})
        return

    requirements_text = _format_requirements_for_prompt(requirements)
    prompt = TEAM_PLANNING_PROMPT.format(requirements_text=requirements_text)
    messages = [{"role": "user", "content": prompt}]

    try:
        # Create streaming LLM call
        if provider in ("zhipu-anthropic", "minimax", "anthropic"):
            system_message = ""
            api_messages = messages
            stream = client.messages.create(
                model=model,
                system=system_message,
                messages=api_messages,
                max_tokens=4000,
                stream=True,
            )
        else:
            # OpenAI-compatible API
            stream = client.chat.completions.create(
                model=model,
                messages=messages,
                temperature=0.7,
                max_tokens=4000,
                stream=True,
            )
    except Exception as e:
        logger.error("Failed to create LLM stream: %s", e)
        yield _format_sse_event("error", {"error": f"LLM stream creation failed: {str(e)}", "phase": "planning"})
        return

    # Character-level JSON incremental parsing state
    full_response = ""
    json_block_started = False
    roles_array_started = False
    brace_count = 0
    bracket_count = 0
    in_string = False
    escape_next = False
    current_role_started = False
    current_role_buffer = ""
    sent_role_count = 0

    def process_char(char: str) -> list[dict[str, Any]]:
        """Process a single character and generate streaming events."""
        nonlocal brace_count, bracket_count, in_string, escape_next
        nonlocal current_role_started, current_role_buffer, sent_role_count

        events = []

        if escape_next:
            escape_next = False
            if current_role_started and brace_count >= 1:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
            return events

        if char == '\\' and in_string:
            escape_next = True
            if current_role_started and brace_count >= 1:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
            return events

        if char == '"' and not escape_next:
            in_string = not in_string
            if current_role_started and brace_count >= 1:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
            return events

        if in_string:
            if current_role_started and brace_count >= 1:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
            return events

        # Outside string - track structure
        if char == '{':
            prev_brace = brace_count
            brace_count += 1
            if prev_brace == 0 and brace_count == 1:
                # New role object starts
                current_role_started = True
                current_role_buffer = "{"
                events.append({"type": "role_start", "data": {"index": sent_role_count}})
            elif current_role_started:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
        elif char == '}':
            brace_count -= 1
            if brace_count == 0 and current_role_started:
                # Role object complete
                current_role_buffer += "}"
                # Try to parse the complete role JSON
                role_data = None
                try:
                    role_data = json.loads(current_role_buffer)
                except json.JSONDecodeError:
                    logger.warning("Failed to parse role JSON: %s", current_role_buffer[:100])

                events.append({"type": "role_end", "data": {
                    "index": sent_role_count,
                    "role": role_data,
                }})
                sent_role_count += 1
                current_role_started = False
                current_role_buffer = ""
            elif current_role_started:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
        elif char == '[':
            bracket_count += 1
            if current_role_started:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
        elif char == ']':
            bracket_count -= 1
            if current_role_started:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})
        else:
            if current_role_started and brace_count >= 1:
                current_role_buffer += char
                events.append({"type": "role_token", "data": {"index": sent_role_count, "content": char}})

        return events

    try:
        for event in stream:
            token = None
            if provider in ('zhipu-anthropic', 'minimax', 'anthropic'):
                if hasattr(event, 'type'):
                    if event.type == 'content_block_delta' and hasattr(event.delta, 'text'):
                        token = event.delta.text
            else:
                if hasattr(event, 'choices') and event.choices:
                    delta = event.choices[0].delta
                    if hasattr(delta, 'content') and delta.content:
                        token = delta.content

            if not token:
                continue

            full_response += token

            # Detect JSON block start
            if not json_block_started:
                if '```json' in full_response or ('{' in full_response and '"roles"' in full_response):
                    json_block_started = True

            # Detect roles array start
            if json_block_started and not roles_array_started:
                if '"roles"' in full_response:
                    # Find the '[' after "roles"
                    roles_pos = full_response.find('"roles"')
                    array_start = full_response.find('[', roles_pos)
                    if array_start != -1:
                        roles_array_started = True
                        # Process already buffered content after '['
                        initial_content = full_response[array_start + 1:]
                        for char in initial_content:
                            for evt in process_char(char):
                                yield _format_sse_event(evt["type"], evt["data"])
                        continue

            # Stream characters from current token
            if roles_array_started:
                for char in token:
                    for evt in process_char(char):
                        yield _format_sse_event(evt["type"], evt["data"])

    except Exception as e:
        logger.error("Error during LLM streaming: %s", e)
        yield _format_sse_event("error", {"error": f"LLM streaming error: {str(e)}", "phase": "planning"})
        return

    # --- Parse full response as fallback ---
    parsed_roles = _parse_roles_from_response(full_response)
    if not parsed_roles and sent_role_count == 0:
        yield _format_sse_event("error", {"error": "Failed to parse any roles from LLM response", "phase": "planning"})
        return

    # --- Phase 2: Agent Matching ---
    roles_to_match = parsed_roles if parsed_roles else []
    total_roles = len(roles_to_match) if roles_to_match else sent_role_count

    yield _format_sse_event("matching_start", {
        "totalRoles": total_roles,
        "message": "Matching agents from library...",
    })

    suggestions = []
    for i, role_spec in enumerate(roles_to_match):
        role_name = role_spec.get("role", "Unknown")
        name = role_spec.get("name", role_name)
        description = role_spec.get("description", "")
        skills = role_spec.get("skills", [])
        domains = role_spec.get("domains", [])
        assigned_requirements = role_spec.get("assigned_requirements", [])
        priority = role_spec.get("priority", "medium")
        search_query = role_spec.get("search_query", "")

        if not search_query:
            search_query = f"{role_name} {' '.join(skills[:3])} best practices"

        # Generate Metaso agent spec
        metaso_agent_id = f"metaso_{role_name.replace(' ', '_')}_{uuid.uuid4().hex[:8]}"
        metaso_score = _compute_metaso_estimated_score({"skills": skills, "domains": domains})

        metaso_agent = {
            "agent_id": metaso_agent_id,
            "name": name,
            "description": description,
            "skills": skills,
            "domains": domains,
            "tags": [],
            "parent_domain": None,
            "system_prompt": f"You are {name}, responsible for {description}",
            "estimated_score": metaso_score,
            "assigned_requirements": assigned_requirements,
            "priority": priority,
            "search_query": search_query,
        }

        # Find best library agent
        library_agent = _find_best_library_agent_for_role(
            role=role_name,
            skills=skills,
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
    # Extract reasoning and complexity from full response
    parsed_full = _parse_full_response(full_response)
    reasoning = parsed_full.get("reasoning", "") if parsed_full else ""
    complexity = parsed_full.get("complexity", "medium") if parsed_full else "medium"

    yield _format_sse_event("done", {
        "suggestions": suggestions,
        "reasoning": reasoning,
        "complexity": complexity,
    })


def _parse_roles_from_response(response_text: str) -> list[dict[str, Any]]:
    """Parse roles array from LLM response text."""
    parsed = _parse_full_response(response_text)
    if parsed:
        return parsed.get("roles", [])
    return []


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


def _parse_full_response(response_text: str) -> dict[str, Any] | None:
    """Parse the full JSON response from LLM output."""
    text = response_text.strip()

    # Remove markdown code blocks if present
    if "```json" in text:
        start = text.find("```json") + 7
        end = text.find("```", start)
        if end > start:
            text = text[start:end].strip()
    elif "```" in text:
        start = text.find("```") + 3
        end = text.find("```", start)
        if end > start:
            text = text[start:end].strip()

    try:
        return json.loads(text)
    except json.JSONDecodeError:
        # Try to find JSON object in text
        brace_start = text.find('{')
        if brace_start != -1:
            # Find matching closing brace
            depth = 0
            for i in range(brace_start, len(text)):
                if text[i] == '{':
                    depth += 1
                elif text[i] == '}':
                    depth -= 1
                    if depth == 0:
                        try:
                            return json.loads(text[brace_start:i + 1])
                        except json.JSONDecodeError:
                            break
        logger.warning("Failed to parse full LLM response as JSON")
        return None
