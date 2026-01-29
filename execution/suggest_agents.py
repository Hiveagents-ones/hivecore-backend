# -*- coding: utf-8 -*-
"""Agent suggestion service - Holistic team planning based on all requirements.

This module analyzes ALL requirements together and suggests a unified team structure,
rather than suggesting agents per-requirement. The AA (Assistant Agent) reviews
the complete requirement list and delivery standards to determine optimal team composition.

Uses Tool Use (function calling) for reliable structured output.
"""

import json
import logging
import uuid
from typing import Any

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# MCP Discovery - Built-in + Smithery
# ---------------------------------------------------------------------------

# Built-in stdio MCP servers that can be run locally with npx
# These are reliable and don't require Smithery's websocket proxy
BUILTIN_STDIO_MCP: dict[str, dict[str, Any]] = {
    # Browser/Testing
    "playwright": {
        "name": "Playwright",
        "command": "npx",
        "args": ["-y", "@playwright/mcp@latest"],
        "transport": "stdio",
        "description": "Browser automation and testing",
        "roles": ["前端", "frontend", "测试", "qa", "test"],
    },
    # Filesystem
    "filesystem": {
        "name": "Filesystem",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-filesystem", "/workspace"],
        "transport": "stdio",
        "description": "Local filesystem access",
        "roles": ["后端", "backend", "全栈", "fullstack"],
    },
    # Git
    "git": {
        "name": "Git",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-git"],
        "transport": "stdio",
        "description": "Git repository operations",
        "roles": ["后端", "backend", "前端", "frontend", "全栈", "fullstack"],
    },
    # GitHub
    "github": {
        "name": "GitHub",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-github"],
        "transport": "stdio",
        "description": "GitHub API access",
        "roles": ["后端", "backend", "全栈", "fullstack"],
    },
    # PostgreSQL
    "postgres": {
        "name": "PostgreSQL",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-postgres"],
        "transport": "stdio",
        "description": "PostgreSQL database access",
        "roles": ["后端", "backend", "数据", "database", "dba"],
    },
    # SQLite
    "sqlite": {
        "name": "SQLite",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-sqlite"],
        "transport": "stdio",
        "description": "SQLite database access",
        "roles": ["后端", "backend", "数据", "database"],
    },
    # Fetch (HTTP requests)
    "fetch": {
        "name": "Fetch",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-fetch"],
        "transport": "stdio",
        "description": "HTTP requests and web fetching",
        "roles": ["后端", "backend", "全栈", "fullstack", "api"],
    },
    # Memory (knowledge graph)
    "memory": {
        "name": "Memory",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-memory"],
        "transport": "stdio",
        "description": "Persistent memory and knowledge graph",
        "roles": ["后端", "backend", "ai", "agent"],
    },
    # Puppeteer
    "puppeteer": {
        "name": "Puppeteer",
        "command": "npx",
        "args": ["-y", "@anthropic/mcp-server-puppeteer"],
        "transport": "stdio",
        "description": "Headless browser automation",
        "roles": ["前端", "frontend", "测试", "qa", "test"],
    },
}

# Role to MCP search query mapping (for Smithery fallback)
ROLE_MCP_QUERIES: dict[str, list[str]] = {
    "前端": ["browser automation", "web testing"],
    "frontend": ["browser automation", "web testing"],
    "后端": ["database", "api"],
    "backend": ["database", "api"],
    "测试": ["browser automation", "testing"],
    "qa": ["browser automation", "testing"],
    "设计": ["figma", "design"],
    "design": ["figma", "design"],
    "数据": ["database", "sql"],
    "database": ["database", "sql"],
}


def _get_builtin_mcp_for_role(role: str, skills: list[str]) -> list[dict[str, Any]]:
    """Get built-in stdio MCP configs matching a role.

    Args:
        role: The role name (e.g., "前端开发", "backend").
        skills: List of skills for this role.

    Returns:
        List of matching built-in MCP configs.
    """
    role_lower = role.lower()
    skills_lower = [s.lower() for s in skills]

    matches = []
    for mcp_key, mcp_config in BUILTIN_STDIO_MCP.items():
        mcp_roles = mcp_config.get("roles", [])

        # Check if role matches
        role_match = any(r in role_lower for r in mcp_roles)

        # Check if any skill matches the MCP key or description
        skill_match = any(
            mcp_key in skill or skill in mcp_config.get("description", "").lower()
            for skill in skills_lower
        )

        if role_match or skill_match:
            # Return clean config without internal fields
            matches.append({
                "name": mcp_config["name"],
                "command": mcp_config["command"],
                "args": mcp_config["args"],
                "transport": "stdio",
            })

    return matches


def _search_mcp_for_role(
    role: str,
    skills: list[str],
    max_results: int = 2,
) -> list[dict[str, Any]]:
    """Get MCP servers relevant to a role.

    First checks built-in stdio MCPs, then searches Smithery for additional ones.

    Args:
        role: The role name (e.g., "前端开发", "backend").
        skills: List of skills for this role.
        max_results: Maximum number of MCP configs to return.

    Returns:
        List of MCP configuration dicts ready for use.
    """
    configs: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    # 1. First, get matching built-in stdio MCPs (most reliable)
    builtin_configs = _get_builtin_mcp_for_role(role, skills)
    for config in builtin_configs:
        name = config.get("name", "")
        if name and name not in seen_names:
            seen_names.add(name)
            configs.append(config)
            if len(configs) >= max_results:
                break

    # 2. If we need more, search Smithery
    if len(configs) < max_results:
        try:
            from agentscope.ones import search_and_get_mcp_configs
        except ImportError:
            logger.warning("[MCP] agentscope.ones not available")
            return configs

        # Build search queries based on role and skills
        queries: list[str] = []
        role_lower = role.lower()
        for key, role_queries in ROLE_MCP_QUERIES.items():
            if key in role_lower:
                queries.extend(role_queries)
                break

        # Add skill-based queries
        for skill in skills[:3]:
            skill_lower = skill.lower()
            if skill_lower not in ("python", "javascript", "typescript", "java", "go"):
                queries.append(skill_lower)

        # Search Smithery
        for query in queries[:2]:
            if len(configs) >= max_results:
                break
            try:
                results = search_and_get_mcp_configs(
                    query, max_results=2, stdio_only=True
                )
                for config in results:
                    name = config.get("name", "")
                    if name and name not in seen_names:
                        seen_names.add(name)
                        configs.append(config)
                        if len(configs) >= max_results:
                            break
            except Exception as e:
                logger.warning(f"[MCP] Smithery search failed for '{query}': {e}")

    logger.info(f"[MCP] Found {len(configs)} MCP configs for role '{role}'")
    return configs

# Team planning tool definition for structured output
TEAM_PLANNING_TOOL = {
    "name": "save_team_plan",
    "description": """保存项目团队规划结果。分析需求后必须调用此工具保存团队结构。
    即使需求简单，也要调用此工具返回至少一个角色。""",
    "input_schema": {
        "type": "object",
        "properties": {
            "project_analysis": {
                "type": "string",
                "description": "项目整体分析（1-2句话概述项目范围和目标）",
            },
            "complexity": {
                "type": "string",
                "enum": ["low", "medium", "high"],
                "description": "项目复杂度评估",
            },
            "team_size_recommendation": {
                "type": "integer",
                "description": "建议的团队规模（人数）",
            },
            "roles": {
                "type": "array",
                "description": "团队角色列表",
                "items": {
                    "type": "object",
                    "properties": {
                        "role": {
                            "type": "string",
                            "description": "角色名称（如：前端开发、后端开发、UI设计师）",
                        },
                        "name": {
                            "type": "string",
                            "description": "角色的中文名称",
                        },
                        "description": {
                            "type": "string",
                            "description": "该角色在本项目中的具体职责",
                        },
                        "skills": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该角色需要的技能列表",
                        },
                        "domains": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该角色涉及的领域",
                        },
                        "assigned_requirements": {
                            "type": "array",
                            "items": {"type": "integer"},
                            "description": "分配给该角色的需求序号（1-based），如 [1, 2] 表示负责第1和第2条需求",
                        },
                        "priority": {
                            "type": "string",
                            "enum": ["high", "medium", "low"],
                            "description": "角色优先级",
                        },
                        "search_query": {
                            "type": "string",
                            "description": "用于构建该角色知识库的搜索查询",
                        },
                    },
                    "required": ["role", "name", "description", "skills", "assigned_requirements", "priority"],
                },
            },
            "reasoning": {
                "type": "string",
                "description": "团队结构设计的理由",
            },
        },
        "required": ["project_analysis", "complexity", "roles", "reasoning"],
    },
}

# Simplified prompt - Tool Use handles the structure
TEAM_PLANNING_PROMPT = """你是一个专业的项目团队规划专家。请分析以下项目需求列表，规划一个最优的团队结构。

## 项目需求列表
{requirements_text}

## 你的任务
1. 纵览所有需求，理解项目的整体范围和复杂度
2. 确定完成这些需求需要哪些专业角色（不是每个需求一个角色，而是整个项目需要的角色）
3. 为每个角色定义职责、技能要求和工作范围
4. 为每个角色生成一个用于构建知识库的搜索查询

## 注意事项
- 角色数量应该合理（通常3-8个），不要为每个需求创建一个角色
- 相关的需求应该分配给同一个角色
- 考虑角色之间的协作关系
- search_query 应该包含角色的技术栈和具体职责，用于搜索相关技术文档
- assigned_requirements 必须使用需求的序号（整数），如 [1, 2] 表示负责第1和第2条需求

请调用 save_team_plan 工具保存你的团队规划结果。"""


def _compute_metaso_estimated_score(spec: dict[str, Any]) -> float:
    """Compute estimated score for a Metaso-generated agent spec."""
    return 0.50  # Base score for Metaso agent with cold start bonus


def _find_best_library_agent_for_role(
    role: str,
    skills: list[str],
    domains: list[str],
) -> dict[str, Any] | None:
    """Find the best matching agent from the library for a given role."""
    from api.models import Agent

    agents = Agent.objects.all()
    best_agent = None
    best_score = 0.0

    for agent in agents:
        score = _compute_library_agent_score(agent, role, skills, domains)
        if score > best_score:
            best_score = score
            best_agent = agent

    if best_agent and best_score >= 0.10:
        return {
            "agent_id": best_agent.id,
            "name": best_agent.name,
            "avatar": best_agent.avatar or "",
            "duty": best_agent.duty,
            "detail": best_agent.detail,
            "cost_per_min": float(best_agent.cost_per_min),
            "score": best_score,
        }
    return None


def _compute_library_agent_score(
    agent,
    role: str,
    skills: list[str],
    domains: list[str],
) -> float:
    """Compute score for a library agent based on role/skills/domains match.

    Scoring uses three dimensions:
    1. Role match (30%): Compare requested role with agent.duty
    2. Skills match (40%): Compare requested skills with agent.skills (structured)
       and fallback to agent.detail (text)
    3. Domains match (30%): Compare requested domains with agent.domains (structured)
       and fallback to agent.detail (text)

    Args:
        agent: Agent model instance with duty, detail, skills, domains fields.
        role (`str`): The requested role name.
        skills (`list[str]`): The requested skill keywords.
        domains (`list[str]`): The requested domain keywords.

    Returns:
        `float`: Score between 0.0 and 1.0.
    """
    score = 0.0
    agent_duty = (agent.duty or "").lower()
    role_lower = role.lower()

    # --- 1. Role matching (30% weight) ---
    if role_lower and agent_duty:
        if role_lower == agent_duty:
            # Exact match
            score += 0.3
        elif role_lower in agent_duty or agent_duty in role_lower:
            # Substring containment (e.g., "前端开发" in "Web前端开发")
            score += 0.25
        else:
            # Character-level overlap for Chinese text
            # (split() doesn't work for Chinese, so use character n-gram overlap)
            overlap = _text_overlap_ratio(role_lower, agent_duty)
            if overlap >= 0.5:
                score += 0.2
            elif overlap >= 0.3:
                score += 0.1

    # --- 2. Skills matching (40% weight) ---
    if skills:
        # Primary: match against agent.skills (structured JSON field)
        agent_skills = [s.lower() for s in (agent.skills or [])]
        # Secondary: match against agent.detail (text fallback)
        agent_detail = (agent.detail or "").lower()

        matched_count = 0
        for s in skills:
            s_lower = s.lower()
            if any(_skill_match(s_lower, as_) for as_ in agent_skills):
                matched_count += 1
            elif s_lower in agent_detail:
                matched_count += 0.5  # Half credit for text-only match

        score += 0.4 * (matched_count / len(skills))

    # --- 3. Domains matching (30% weight) ---
    if domains:
        # Primary: match against agent.domains (structured JSON field)
        agent_domains = [d.lower() for d in (agent.domains or [])]
        # Secondary: match against agent.detail (text fallback)
        agent_detail = (agent.detail or "").lower()

        matched_count = 0
        for d in domains:
            d_lower = d.lower()
            if any(_skill_match(d_lower, ad) for ad in agent_domains):
                matched_count += 1
            elif d_lower in agent_detail:
                matched_count += 0.5

        score += 0.3 * (matched_count / len(domains))

    return min(1.0, score)


def _skill_match(query: str, target: str) -> bool:
    """Check if two skill/domain strings match.

    Handles cases like:
    - Exact: "react" == "react"
    - Containment: "前端开发" in "Web前端开发"
    - English case-insensitive + partial: "typescript" vs "ts"

    Args:
        query (`str`): The requested skill (lowercase).
        target (`str`): The agent's skill (lowercase).

    Returns:
        `bool`: True if they match.
    """
    if query == target:
        return True
    if query in target or target in query:
        return True
    # Handle underscore/hyphen/space normalization
    q_normalized = query.replace("_", " ").replace("-", " ")
    t_normalized = target.replace("_", " ").replace("-", " ")
    if q_normalized == t_normalized:
        return True
    if q_normalized in t_normalized or t_normalized in q_normalized:
        return True
    return False


def _text_overlap_ratio(text_a: str, text_b: str) -> float:
    """Compute character-level overlap ratio between two strings.

    Useful for Chinese text where word splitting is unreliable.

    Args:
        text_a (`str`): First string.
        text_b (`str`): Second string.

    Returns:
        `float`: Overlap ratio between 0.0 and 1.0.
    """
    if not text_a or not text_b:
        return 0.0
    set_a = set(text_a)
    set_b = set(text_b)
    intersection = set_a & set_b
    # Use the smaller set as denominator to be more lenient
    min_len = min(len(set_a), len(set_b))
    if min_len == 0:
        return 0.0
    return len(intersection) / min_len


def _format_requirements_for_prompt(requirements: list[dict[str, Any]]) -> str:
    """Format requirements list into readable text for LLM prompt.

    Uses simple 1-based indices for easy reference in assigned_requirements.
    """
    lines = []
    for i, req in enumerate(requirements, 1):
        content = req.get("content", "")
        skills = req.get("skills", [])

        # Use simple index format: "1. content" for easier LLM reference
        line = f"{i}. {content}"
        if skills:
            line += f" (技能要求: {', '.join(skills)})"
        lines.append(line)

    return "\n".join(lines)


def _parse_llm_response(response_text: str) -> dict[str, Any] | None:
    """Parse LLM response to extract JSON (fallback for non-tool-use responses)."""
    # Try to extract JSON from response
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
        logger.warning("Failed to parse LLM response as JSON: %s", text[:200])
        return None


def _parse_tool_use_response(response) -> dict[str, Any] | None:
    """Parse tool_use response from Anthropic API.

    Args:
        response: Anthropic API response object.

    Returns:
        Parsed team plan dict or None if no tool_use found.
    """
    content = getattr(response, 'content', None)
    if not content:
        return None

    for block in content:
        if getattr(block, 'type', None) == 'tool_use':
            if getattr(block, 'name', None) == 'save_team_plan':
                return getattr(block, 'input', None)

    return None


def suggest_agents_for_requirements(
    requirements: list[dict[str, Any]],
) -> dict[str, Any]:
    """Suggest agents by analyzing ALL requirements holistically.

    Uses Tool Use (function calling) for reliable structured output.

    Args:
        requirements: List of requirement dicts with 'id', 'content', and optional 'skills'.

    Returns:
        Dict with 'suggestions' (team roles), 'reasoning', 'complexity'.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config

    if not requirements:
        raise ValueError("Requirements list cannot be empty")

    # Initialize LLM client
    cfg = get_agent_llm_config()
    provider = cfg["provider"]
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    model = cfg["model"]

    if not api_key or not provider:
        raise ValueError("AGENT_LLM_PROVIDER or AGENT_LLM_API_KEY not configured")

    logger.info("LLM initialized for holistic team planning: provider=%s, model=%s", provider, model)

    # Format all requirements into a single prompt
    requirements_text = _format_requirements_for_prompt(requirements)
    prompt = TEAM_PLANNING_PROMPT.format(requirements_text=requirements_text)
    messages = [{"role": "user", "content": prompt}]

    logger.info("Calling LLM for holistic team planning with %d requirements", len(requirements))

    parsed = None

    # Use Tool Use for Anthropic-compatible providers
    if provider in ("zhipu-anthropic", "minimax", "anthropic"):
        from anthropic import Anthropic

        extra_kwargs = {}
        if provider == "zhipu-anthropic":
            extra_kwargs["default_headers"] = {"Authorization": f"Bearer {api_key}"}

        client = Anthropic(api_key=api_key, base_url=base_url, **extra_kwargs)

        response = client.messages.create(
            model=model,
            system="你是一个专业的项目团队规划专家。",
            messages=messages,
            max_tokens=4000,
            tools=[TEAM_PLANNING_TOOL],
        )

        # Parse tool_use response
        parsed = _parse_tool_use_response(response)

        # Fallback to text parsing if no tool_use
        if not parsed:
            response_text = ""
            for block in getattr(response, 'content', []):
                if getattr(block, 'type', None) == 'text':
                    response_text += getattr(block, 'text', '')
            if response_text:
                parsed = _parse_llm_response(response_text)

    elif provider in ("siliconflow", "openai"):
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

        response = client.chat.completions.create(
            model=model,
            messages=messages,
            max_tokens=4000,
            tools=openai_tools,
        )

        # Parse function call response
        choice = response.choices[0] if response.choices else None
        if choice and choice.message.tool_calls:
            tool_call = choice.message.tool_calls[0]
            if tool_call.function.name == "save_team_plan":
                try:
                    parsed = json.loads(tool_call.function.arguments)
                except json.JSONDecodeError:
                    logger.warning("Failed to parse OpenAI function arguments")

        # Fallback to text parsing
        if not parsed and choice and choice.message.content:
            parsed = _parse_llm_response(choice.message.content)

    else:
        raise ValueError(f"Unknown provider: {provider}")

    if not parsed:
        logger.error("Failed to parse LLM response, returning empty suggestions")
        return {
            "suggestions": [],
            "reasoning": "LLM response parsing failed",
            "complexity": "unknown",
        }

    # Convert parsed response to suggestion format
    suggestions = []
    roles = parsed.get("roles", [])

    for role_spec in roles:
        role_name = role_spec.get("role", "未知角色")
        name = role_spec.get("name", role_name)
        description = role_spec.get("description", "")
        skills = role_spec.get("skills", [])
        domains = role_spec.get("domains", [])

        # Generate temporary ID for Metaso agent
        metaso_agent_id = f"metaso_{role_name.replace(' ', '_')}_{uuid.uuid4().hex[:8]}"

        # Compute estimated score
        metaso_score = _compute_metaso_estimated_score({
            "skills": skills,
            "domains": domains,
        })

        # Find best library agent for this role
        library_agent = _find_best_library_agent_for_role(
            role=role_name,
            skills=skills,
            domains=domains,
        )

        # Determine default selection
        library_score = library_agent["score"] if library_agent else 0.0
        default_is_metaso = metaso_score >= library_score

        # Generate search_query - use LLM's suggestion or create default
        search_query = role_spec.get("search_query", "")
        if not search_query:
            # Create default search query from skills and role
            search_query = f"{role_name} {' '.join(skills[:3])} 最佳实践"

        # Search for relevant MCP servers via Smithery
        mcp_configs = _search_mcp_for_role(role_name, skills, max_results=2)

        suggestion = {
            "role": role_name,
            "metaso_agent": {
                "agent_id": metaso_agent_id,
                "name": name,
                "description": description,
                "skills": skills,
                "domains": domains,
                "tags": [],
                "parent_domain": None,
                "system_prompt": f"你是{name}，负责{description}",
                "estimated_score": metaso_score,
                "assigned_requirements": role_spec.get("assigned_requirements", []),
                "priority": role_spec.get("priority", "medium"),
                "search_query": search_query,
                "mcp_configs": mcp_configs,  # MCP servers for this role
            },
            "library_agent": library_agent,
            "default_is_metaso": default_is_metaso,
            "default_agent_id": (
                metaso_agent_id if default_is_metaso
                else (library_agent["agent_id"] if library_agent else metaso_agent_id)
            ),
        }
        suggestions.append(suggestion)

    return {
        "suggestions": suggestions,
        "reasoning": parsed.get("reasoning", ""),
        "complexity": parsed.get("complexity", "medium"),
        "project_analysis": parsed.get("project_analysis", ""),
        "team_size_recommendation": parsed.get("team_size_recommendation", len(suggestions)),
    }
