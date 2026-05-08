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
# MCP Discovery - Official Registry (fast) + Smithery (fallback)
# ---------------------------------------------------------------------------


def _search_mcp_official_registry(
    query: str,
    max_results: int = 3,
) -> list[dict[str, Any]]:
    """Search official MCP Registry and return configs.

    Uses registry.modelcontextprotocol.io which returns complete
    package info in a single request (no N+1 problem, ~0.5s/query).

    Args:
        query (`str`):
            Search keyword (e.g. ``"playwright"``).
        max_results (`int`, optional):
            Maximum configs to return. Defaults to 3.

    Returns:
        `list[dict[str, Any]]`:
            MCP configuration dicts ready for downstream consumption.
    """
    import requests

    url = "https://registry.modelcontextprotocol.io/v0.1/servers"
    params = {"search": query, "limit": str(max_results), "version": "latest"}

    resp = requests.get(url, params=params, timeout=10)
    resp.raise_for_status()
    data = resp.json()

    configs: list[dict[str, Any]] = []
    for entry in data.get("servers", []):
        server = entry.get("server", {})
        qualified_name = server.get("name", "")
        display_name = (
            qualified_name.split("/")[-1]
            if "/" in qualified_name
            else qualified_name
        )

        # Prefer stdio (npm packages)
        found_stdio = False
        for pkg in server.get("packages", []):
            if (
                pkg.get("registryType") == "npm"
                and pkg.get("transport", {}).get("type") == "stdio"
            ):
                configs.append({
                    "name": display_name,
                    "command": "npx",
                    "args": ["-y", pkg["identifier"]],
                    "env": {},
                    "transport": "stdio",
                    "source": "official-registry",
                    "qualified_name": qualified_name,
                })
                found_stdio = True
                break  # One package per server

        if not found_stdio:
            # Fall back to remotes
            for remote in server.get("remotes", []):
                remote_url = remote.get("url", "")
                if remote_url:
                    configs.append({
                        "name": display_name,
                        "transport": "websocket",
                        "url": remote_url,
                        "source": "official-registry",
                        "qualified_name": qualified_name,
                    })
                    break

    return configs[:max_results]


def _search_mcp_by_queries(
    queries: list[str],
    max_results: int = 3,
) -> list[dict[str, Any]]:
    """Search MCP servers using dual-source strategy.

    For each query, tries the official MCP Registry first (~0.5s, no N+1),
    then falls back to Smithery if official registry returns no results.

    Args:
        queries (`list[str]`):
            Search queries (e.g. ``["playwright", "postgresql", "notion"]``).
        max_results (`int`, optional):
            Maximum MCP configs to return. Defaults to 3.

    Returns:
        `list[dict[str, Any]]`:
            MCP configuration dicts ready for use.
    """
    if not queries:
        logger.info("[MCP] No search queries provided, skipping MCP search")
        return []

    configs: list[dict[str, Any]] = []
    seen_names: set[str] = set()

    for query in queries:
        if len(configs) >= max_results:
            break

        query = query.strip()
        if not query:
            continue

        # 1) Try official MCP Registry first (fast, ~0.5s)
        try:
            results = _search_mcp_official_registry(query, max_results=2)
            for config in results:
                name = config.get("name", "")
                if name and name not in seen_names:
                    seen_names.add(name)
                    configs.append(config)
                    logger.info(
                        f"[MCP] Found '{name}' for query '{query}' "
                        f"[official-registry, {config.get('transport', 'unknown')}]"
                    )
                    if len(configs) >= max_results:
                        break
            if results:
                continue  # Official registry had results, skip Smithery
        except Exception as e:
            logger.warning(
                f"[MCP] Official registry failed for '{query}': {e}"
            )

        # 2) Fallback to Smithery (slower but broader coverage)
        try:
            from agentscope.ones import search_and_get_mcp_configs

            results = search_and_get_mcp_configs(
                query,
                max_results=2,
                stdio_only=False,
                prefer_stdio=True,
            )
            for config in results:
                name = config.get("name", "")
                if name and name not in seen_names:
                    seen_names.add(name)
                    configs.append(config)
                    logger.info(
                        f"[MCP] Found '{name}' for query '{query}' "
                        f"[smithery, {config.get('transport', 'unknown')}]"
                    )
                    if len(configs) >= max_results:
                        break
        except Exception as e:
            logger.warning(f"[MCP] Smithery search failed for '{query}': {e}")

    logger.info(f"[MCP] Total {len(configs)} MCP configs found")
    return configs


# ---------------------------------------------------------------------------
# Skills Discovery - Search skills.sh registry
# ---------------------------------------------------------------------------


def _search_skills_by_queries(
    queries: list[str],
    max_results: int = 5,
) -> list[str]:
    """Search skills.sh registry and return skill IDs.

    Runs all queries in parallel using ThreadPoolExecutor to avoid
    serial subprocess overhead (~20s/query → ~20s total).

    Args:
        queries (`list[str]`):
            Search keywords (e.g. ``["react", "nextjs"]``).
        max_results (`int`, optional):
            Max skill IDs to return. Defaults to 5.

    Returns:
        `list[str]`:
            Deduplicated skill IDs (format ``"owner/repo@skill-name"``).
    """
    if not queries:
        logger.info("[Skills] No search queries provided, skipping skills search")
        return []

    from concurrent.futures import ThreadPoolExecutor, as_completed

    from execution.services.skill_loader import search_skills

    # Clean queries
    clean_queries = [q.strip() for q in queries if q.strip()]
    if not clean_queries:
        return []

    def _do_search(query: str) -> tuple[str, list[dict]]:
        """Run a single skills search (for use in thread pool)."""
        try:
            return query, search_skills(query, limit=3)
        except Exception as e:
            logger.warning(f"[Skills] Search failed for '{query}': {e}")
            return query, []

    # Run all queries in parallel
    all_ids: list[str] = []
    seen: set[str] = set()

    with ThreadPoolExecutor(max_workers=min(len(clean_queries), 4)) as pool:
        futures = {pool.submit(_do_search, q): q for q in clean_queries}
        for future in as_completed(futures):
            query, results = future.result()
            for r in results:
                sid = r["id"]
                if sid not in seen:
                    seen.add(sid)
                    all_ids.append(sid)
                    logger.info(f"[Skills] Found '{sid}' for query '{query}'")
                    if len(all_ids) >= max_results:
                        break
            if len(all_ids) >= max_results:
                break

    logger.info(f"[Skills] Total {len(all_ids)} skill IDs found")
    return all_ids[:max_results]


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
                            "description": "角色名称，可以是任意角色（如：前端开发、后端开发、活动策划师、旅行顾问、内容创作者）",
                        },
                        "name": {
                            "type": "string",
                            "description": "角色的职能名称，必须与 role 字段语义一致。例如：role='前端开发' 则 name='前端开发工程师'，role='后端开发' 则 name='后端开发工程师'。禁止使用人名，禁止用'全栈'代替明确的前端或后端角色",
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
                        "mcp_search_queries": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": """用于搜索 MCP 服务器的关键词列表。根据该角色需要的具体技术能力生成。
示例：
- 前端开发可能需要: ["playwright", "puppeteer", "browser"]
- 后端开发可能需要: ["postgresql", "mysql", "redis", "github"]
- 数据分析可能需要: ["bigquery", "pandas", "jupyter"]
- 项目管理可能需要: ["notion", "jira", "linear", "slack"]
- 设计师可能需要: ["figma", "sketch"]
关键词应该是具体的工具或服务名称，而不是泛泛的技术领域。""",
                        },
                        "skills_search_queries": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": """用于搜索 skills.sh 外部 Agent Skills 的关键词列表。
Skills 是 Claude Code 可发现的知识目录（SKILL.md），提供最佳实践指南。
根据该角色需要的具体技术栈生成关键词。
示例：
- 前端开发: ["react", "nextjs", "typescript", "tailwind"]
- 后端开发: ["django", "fastapi", "postgresql", "docker"]
- 全栈开发: ["nextjs", "prisma", "vercel"]
关键词应该是具体的框架或技术名称。""",
                        },
                    },
                    "required": ["role", "name", "description", "skills", "assigned_requirements", "priority", "mcp_search_queries", "skills_search_queries"],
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
5. 为每个角色生成 MCP 搜索关键词（基于需求中涉及的具体工具和服务）
6. 为每个角色生成 Skills 搜索关键词（基于需求中涉及的具体框架和技术栈）

## 注意事项
- 角色数量应该合理（通常3-8个），不要为每个需求创建一个角色
- 相关的需求应该分配给同一个角色
- 考虑角色之间的协作关系
- search_query 应该包含角色的专业领域和具体职责，用于搜索相关知识和文档
- assigned_requirements 必须使用需求的序号（整数），如 [1, 2] 表示负责第1和第2条需求
- **你可以创建任意类型的角色**，不局限于软件开发（如活动策划师、旅行顾问、内容创作者等）
- **约束与偏好不分配角色**：需求列表中标注为[约束]或[偏好]的条目（如产品形态、技术栈、数据源等）是项目限制条件，不是可执行任务，不要为它们创建角色或分配 assigned_requirements
- **role 与 name 必须语义一致**：name 是 role 的职能名称形式。如果 role 是"后端开发"，name 必须是"后端开发工程师"，不能写成"全栈开发工程师"。前端和后端是不同角色，不要用"全栈"混淆

## MCP 搜索关键词说明
mcp_search_queries 用于搜索 MCP (Model Context Protocol) 服务器，帮助 Agent 获得特定工具能力。
请根据需求中提到的**具体工具、数据库、服务、平台**生成关键词：

### 技术类示例
- 数据库操作 → ["postgresql", "mysql", "mongodb"]
- 浏览器自动化 → ["playwright", "puppeteer"]
- 代码托管 → ["github", "gitlab"]
- 云服务 → ["aws", "gcp", "azure"]
- 设计工具 → ["figma", "sketch"]

### 非技术类示例（活动、旅行、日程等）
- 日程管理 → ["google-calendar", "outlook", "calendly"]
- 地图/导航 → ["google-maps", "mapbox", "baidu-maps"]
- 天气查询 → ["weather", "openweathermap"]
- 活动管理 → ["eventbrite", "meetup"]
- 协作办公 → ["notion", "slack", "trello", "asana"]
- 旅行相关 → ["tripadvisor", "booking", "flight"]
- 邮件/通讯 → ["gmail", "sendgrid", "twilio"]

关键词应该是具体的工具/服务名称，而不是泛泛的 "database" 或 "frontend"

## Skills 搜索关键词说明
skills_search_queries 用于搜索 skills.sh 外部 Agent Skills，帮助 Agent 获得特定技术栈的最佳实践知识。
请根据需求中涉及的**具体框架、库、技术栈**生成关键词：
- 前端开发 → ["react", "nextjs", "typescript", "tailwind", "vue"]
- 后端开发 → ["django", "fastapi", "express", "postgresql", "docker"]
- 移动开发 → ["react-native", "flutter", "swift", "kotlin"]
- DevOps → ["kubernetes", "terraform", "github-actions", "docker"]
关键词应该是具体的框架或技术名称

请调用 save_team_plan 工具保存你的团队规划结果。"""


# ---------------------------------------------------------------------------
# Scoring Constants - Tuned to favor library agent reuse
# ---------------------------------------------------------------------------

# New agent base score (dynamic, see _compute_metaso_estimated_score)
METASO_BASE_SCORE = 0.25

# Bonus for reusing an existing agent (if match score >= threshold)
REUSE_BONUS = 0.10
REUSE_THRESHOLD = 0.30  # Minimum match score to get reuse bonus


def _experience_bonus(agent) -> float:
    """Compute experience bonus based on how many projects an agent has served.

    Args:
        agent: Agent model instance.

    Returns:
        `float`: Bonus between 0.0 and 0.10.
    """
    try:
        from api.models import TeamMember
        usage_count = TeamMember.objects.filter(agent_id=agent.id).count()
        return min(0.10, usage_count * 0.02)
    except Exception:
        return 0.0


def _compute_metaso_estimated_score(spec: dict[str, Any]) -> float:
    """Compute estimated score for a Metaso-generated agent spec.

    Scores dynamically based on spec richness instead of a flat constant.

    Args:
        spec (`dict[str, Any]`): Metaso agent specification.

    Returns:
        `float`: Score between 0.20 and 0.40.
    """
    score = 0.20
    if spec.get("tags") or spec.get("skills"):
        score += 0.05
    if spec.get("domains"):
        score += 0.05
    if spec.get("system_prompt"):
        score += 0.05
    if spec.get("search_query"):
        score += 0.05
    return score


def _find_best_library_agent_for_role(
    role: str,
    skills: list[str],
    domains: list[str],
    exclude_agent_ids: set[int] | None = None,
) -> dict[str, Any] | None:
    """Find the best matching agent from the library for a given role.

    Uses vector similarity search when available, with fallback to
    text-based matching. Applies a reuse bonus to encourage using
    existing agents over creating new ones.

    Args:
        role (`str`): The requested role name.
        skills (`list[str]`): The requested skill keywords.
        domains (`list[str]`): The requested domain keywords.
        exclude_agent_ids (`set[int] | None`): Agent IDs already assigned
            to other roles in this project; skip them to avoid duplicates.

    Returns:
        `dict[str, Any] | None`: Best matching agent dict or None.
    """
    # Try vector search first
    vector_result = _find_best_library_agent_vector(
        role, skills, domains, exclude_agent_ids=exclude_agent_ids,
    )
    if vector_result:
        return vector_result

    # Fallback to text-based matching
    return _find_best_library_agent_text(
        role, skills, domains, exclude_agent_ids=exclude_agent_ids,
    )


_VECTOR_SEARCH_DISABLED = False  # Set True on first failure to avoid repeated hangs


def _find_best_library_agent_vector(
    role: str,
    skills: list[str],
    domains: list[str],
    exclude_agent_ids: set[int] | None = None,
) -> dict[str, Any] | None:
    """Find best matching agent using vector similarity search.

    Includes a 5-second timeout to avoid blocking the SSE stream.
    Auto-disables after first failure to avoid repeated slow failures.

    Args:
        role (`str`): The requested role name.
        skills (`list[str]`): The requested skill keywords.
        domains (`list[str]`): The requested domain keywords.

    Returns:
        `dict[str, Any] | None`: Best matching agent dict or None.
    """
    global _VECTOR_SEARCH_DISABLED
    if _VECTOR_SEARCH_DISABLED:
        return None

    try:
        import asyncio
        import concurrent.futures
        from execution.services.agent_embedding import search_similar_agents

        # Build query text mirroring build_agent_profile_text() structure
        query_parts = [f"名称: {role}", f"职责: {role}"]
        if skills:
            query_parts.append(f"技能: {', '.join(skills)}")
        if domains:
            query_parts.append(f"领域: {', '.join(domains)}")
        query_text = "\n".join(query_parts)

        # Run async search with a strict 5-second timeout
        def _run_search():
            return asyncio.run(
                search_similar_agents(query_text, limit=5)
            )

        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            future = executor.submit(_run_search)
            results = future.result(timeout=5)

        if not results:
            logger.debug("[Agent Vector] No vector search results")
            return None

        # Find the best result that maps to a valid Agent
        from api.models import Agent
        from django.db.models import Q

        for result in results:
            raw_score = result["score"]
            if raw_score < 0.10:
                continue

            agent_id = result["agent_id"]
            try:
                agent = Agent.objects.get(
                    Q(runtime_agent_id=agent_id) | Q(agent_no=agent_id)
                )
            except Agent.DoesNotExist:
                continue

            # Skip agents already assigned to another role
            if exclude_agent_ids and agent.id in exclude_agent_ids:
                continue

            # Apply reuse bonus + experience bonus
            final_score = raw_score
            if raw_score >= REUSE_THRESHOLD:
                final_score += REUSE_BONUS

            final_score += _experience_bonus(agent)

            logger.info(
                f"[Agent Vector] Best match for '{role}': "
                f"'{agent.name}' (score={final_score:.3f}, raw={raw_score:.3f})"
            )
            return {
                "agent_id": agent.id,
                "name": agent.name,
                "avatar": agent.avatar or "",
                "duty": agent.duty,
                "detail": agent.detail,
                "cost_per_min": float(agent.cost_per_min),
                "score": final_score,
                "raw_score": raw_score,
            }

        return None

    except concurrent.futures.TimeoutError:
        _VECTOR_SEARCH_DISABLED = True
        logger.warning(
            "[Agent Vector] Vector search timed out (5s), disabling for this process"
        )
        return None
    except Exception as e:
        _VECTOR_SEARCH_DISABLED = True
        logger.warning(
            f"[Agent Vector] Vector search failed, disabling for this process: "
            f"{type(e).__name__}: {e}"
        )
        return None


def _find_best_library_agent_text(
    role: str,
    skills: list[str],
    domains: list[str],
    exclude_agent_ids: set[int] | None = None,
) -> dict[str, Any] | None:
    """Find best matching agent using text-based scoring (fallback).

    Args:
        role (`str`): The requested role name.
        skills (`list[str]`): The requested skill keywords.
        domains (`list[str]`): The requested domain keywords.

    Returns:
        `dict[str, Any] | None`: Best matching agent dict or None.
    """
    from api.models import Agent

    agents = Agent.objects.all()
    if exclude_agent_ids:
        agents = agents.exclude(id__in=exclude_agent_ids)
    best_agent = None
    best_raw_score = 0.0

    for agent in agents:
        score = _compute_library_agent_score(agent, role, skills, domains)
        if score > best_raw_score:
            best_raw_score = score
            best_agent = agent

    if best_agent and best_raw_score >= 0.10:
        # Apply reuse bonus + experience bonus
        final_score = best_raw_score
        if best_raw_score >= REUSE_THRESHOLD:
            final_score += REUSE_BONUS
        final_score += _experience_bonus(best_agent)

        return {
            "agent_id": best_agent.id,
            "name": best_agent.name,
            "avatar": best_agent.avatar or "",
            "duty": best_agent.duty,
            "detail": best_agent.detail,
            "cost_per_min": float(best_agent.cost_per_min),
            "score": final_score,
            "raw_score": best_raw_score,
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
    2. Skills match (40%): Compare requested skills with agent.tags (structured)
       and fallback to agent.detail (text)
    3. Domains match (30%): Compare requested domains with agent.domains (structured)
       and fallback to agent.detail (text)

    Args:
        agent: Agent model instance with duty, detail, tags, domains fields.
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
        # Primary: match against agent.tags (structured JSON field)
        agent_tags = [s.lower() for s in (agent.tags or [])]
        # Secondary: match against agent.detail (text fallback)
        agent_detail = (agent.detail or "").lower()

        matched_count = 0
        for s in skills:
            s_lower = s.lower()
            if any(_skill_match(s_lower, as_) for as_ in agent_tags):
                matched_count += 1
            elif s_lower in agent_detail:
                matched_count += 0.5  # Half credit for text-only match

        score += 0.4 * (matched_count / len(skills))

    # --- 3. Domains matching (30% weight) ---
    domain_matched_count = 0
    if domains:
        # Primary: match against agent.domains (structured JSON field)
        agent_domains = [d.lower() for d in (agent.domains or [])]
        # Secondary: match against agent.detail (text fallback)
        agent_detail = (agent.detail or "").lower()

        for d in domains:
            d_lower = d.lower()
            if any(_skill_match(d_lower, ad) for ad in agent_domains):
                domain_matched_count += 1
            elif d_lower in agent_detail:
                domain_matched_count += 0.5

        score += 0.3 * (domain_matched_count / len(domains))

    # --- 4. Domain mismatch penalty ---
    # When the request specifies domains and the agent also has domains,
    # but there is zero overlap, the agent is likely from a completely
    # different field (e.g. travel agent matched to automotive request
    # via generic skills like "数据收集"). Halve the score to let the
    # freshly generated Metaso agent win instead.
    if domains and (agent.domains or []) and domain_matched_count == 0:
        score *= 0.5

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
    """Compute overlap ratio between two strings.

    Uses jieba token-level overlap when available, falls back to
    character-level overlap for environments without jieba.

    Args:
        text_a (`str`): First string.
        text_b (`str`): Second string.

    Returns:
        `float`: Overlap ratio between 0.0 and 1.0.
    """
    if not text_a or not text_b:
        return 0.0

    # Try token-level overlap first (better for Chinese)
    try:
        import jieba
        set_a = set(jieba.lcut(text_a))
        set_b = set(jieba.lcut(text_b))
    except ImportError:
        # Fallback to character-level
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
    Separates actionable requirements from constraints/preferences.
    """
    req_lines = []
    constraint_lines = []
    req_index = 0

    for req in requirements:
        content = req.get("content", "")
        tags = req.get("tags", req.get("skills", []))
        req_type = req.get("type", "requirement")

        if req_type in ("constraint", "preference"):
            label = "约束" if req_type == "constraint" else "偏好"
            constraint_lines.append(f"- [{label}] {content}")
        else:
            req_index += 1
            line = f"{req_index}. {content}"
            if tags:
                line += f" (技能要求: {', '.join(tags)})"
            req_lines.append(line)

    result = "\n".join(req_lines)
    if constraint_lines:
        result += "\n\n### 项目约束与偏好（不需要分配角色，仅作参考）\n"
        result += "\n".join(constraint_lines)

    return result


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
        requirements: List of requirement dicts with 'id', 'content', and optional 'tags'.

    Returns:
        Dict with 'suggestions' (team roles), 'reasoning', 'complexity'.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config

    if not requirements:
        raise ValueError("Requirements list cannot be empty")

    # Initialize LLM client
    cfg = get_agent_llm_config(purpose="suggest_agents")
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
    if provider in ("zhipu-anthropic", "minimax", "anthropic", "siliconflow"):
        from anthropic import Anthropic

        extra_kwargs = {}
        if provider == "zhipu-anthropic":
            extra_kwargs["default_headers"] = {"Authorization": f"Bearer {api_key}"}

        if provider == "minimax":
            client = Anthropic(auth_token=api_key, base_url=base_url, **extra_kwargs)
        else:
            client = Anthropic(api_key=api_key, base_url=base_url, **extra_kwargs)

        response = client.messages.create(
            model=model,
            system="你是一个专业的项目团队规划专家。",
            messages=messages,
            max_tokens=4000,
            tools=[TEAM_PLANNING_TOOL],
            tool_choice={"type": "any"},  # Force model to use tool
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
    used_library_agent_ids: set[int] = set()

    for role_spec in roles:
        role_name = role_spec.get("role", "未知角色")
        name = role_spec.get("name", role_name)
        description = role_spec.get("description", "")
        tags = role_spec.get("tags", role_spec.get("skills", []))
        # Fallback: if LLM returned empty skills, infer from skills_search_queries
        if not tags:
            tags = role_spec.get("skills_search_queries", [])
        domains = role_spec.get("domains", [])

        # Generate temporary ID for Metaso agent
        metaso_agent_id = f"metaso_{role_name.replace(' ', '_')}_{uuid.uuid4().hex[:8]}"

        # Compute estimated score
        metaso_score = _compute_metaso_estimated_score({
            "tags": tags,
            "domains": domains,
        })

        # Find best library agent for this role (excluding already-assigned ones)
        library_agent = _find_best_library_agent_for_role(
            role=role_name,
            skills=tags,
            domains=domains,
            exclude_agent_ids=used_library_agent_ids,
        )

        # Determine default selection
        library_score = library_agent["score"] if library_agent else 0.0
        default_is_metaso = metaso_score >= library_score

        # Track assigned library agent to prevent duplicate assignment
        if library_agent and not default_is_metaso:
            used_library_agent_ids.add(library_agent["agent_id"])

        # Generate search_query - use LLM's suggestion or create default
        search_query = role_spec.get("search_query", "")
        if not search_query:
            # Create default search query from tags and role
            search_query = f"{role_name} {' '.join(tags[:3])} 最佳实践"

        # Collect LLM-generated search queries (deferred to execution phase)
        mcp_search_queries = role_spec.get("mcp_search_queries", [])
        skills_search_queries = role_spec.get("skills_search_queries", [])
        logger.info(
            "[Deferred] Role '%s' search queries saved for execution phase: "
            "mcp=%s, skills=%s",
            role_name, mcp_search_queries, skills_search_queries,
        )
        mcp_configs = []
        skill_ids = []

        suggestion = {
            "role": role_name,
            "metaso_agent": {
                "agent_id": metaso_agent_id,
                "name": name,
                "description": description,
                "tags": tags,
                "domains": domains,
                "parent_domain": None,
                "system_prompt": f"你是{name}，负责{description}",
                "estimated_score": metaso_score,
                "assigned_requirements": role_spec.get("assigned_requirements", []),
                "priority": role_spec.get("priority", "medium"),
                "search_query": search_query,
                "mcp_search_queries": mcp_search_queries,  # LLM-generated MCP search keywords
                "mcp_configs": mcp_configs,  # MCP servers for this role
                "skills_search_queries": skills_search_queries,  # LLM-generated skills keywords
                "skill_ids": skill_ids,  # External Agent Skills for this role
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
