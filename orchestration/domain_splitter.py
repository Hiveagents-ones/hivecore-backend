# -*- coding: utf-8 -*-
"""Domain Splitter — pure logic, no Django / DB dependencies.

Analyses a project's requirements and team composition, then uses an LLM to
group requirements into departments (最多 4 个) and assign team members.

Public API
----------
split_into_departments(requirements, team_members, *, llm_client, model) -> dict
    Async entry point; calls the LLM with up to 3 retries.

Internal helpers (also exported for unit testing)
--------------------------------------------------
_build_split_prompt(requirements, team_members) -> str
_parse_split_result(raw: str) -> dict | None
_assign_members_to_departments(departments, team_members) -> dict[str, set[str]]
"""
from __future__ import annotations

import json
import logging
import re
from typing import Any

logger = logging.getLogger(__name__)

__all__ = [
    "split_into_departments",
    "persist_departments",
    "_build_split_prompt",
    "_parse_split_result",
    "_assign_members_to_departments",
]

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_MAX_DEPARTMENTS = 4
_MAX_RETRIES = 3

# ---------------------------------------------------------------------------
# _build_split_prompt
# ---------------------------------------------------------------------------


def _build_split_prompt(
    requirements: list[dict[str, Any]],
    team_members: list[dict[str, Any]],
) -> str:
    """Build the LLM prompt for department splitting.

    Args:
        requirements (`list[dict[str, Any]]`):
            Each entry has keys ``id`` (int), ``content`` (str), ``type`` (str).
        team_members (`list[dict[str, Any]]`):
            Each entry has keys ``role`` (str), ``name`` (str), ``agent_id`` (str).

    Returns:
        `str`:
            The prompt string to send to the LLM.
    """
    req_lines = "\n".join(
        f"  - id={r['id']} [{r.get('type', 'unknown')}] {r['content']}"
        for r in requirements
    )
    member_lines = "\n".join(
        f"  - role={m['role']} name={m['name']} agent_id={m['agent_id']}"
        for m in team_members
    )
    available_roles = sorted({m["role"] for m in team_members})
    roles_str = "、".join(available_roles) if available_roles else "（无）"

    prompt = f"""你是项目管理专家。请根据以下需求列表和团队成员信息，将需求分组到不同的业务部门。

## 需求列表
{req_lines}

## 团队成员
{member_lines}

## 分组规则
1. 按工作领域（代码开发、内容创作、数据分析、运营等）分组。
2. 一个需求可以属于多个部门（M2M）。
3. 每个团队成员只能属于一个部门。
4. 如果所有需求都属于同一领域，只创建一个部门。
5. 最多创建 {_MAX_DEPARTMENTS} 个部门。
6. member_roles 字段只能使用以下角色名称（必须与团队成员的 role 字段匹配）：
   {roles_str}

## 输出格式
请严格输出以下 JSON，不要包含任何其他内容：

{{
  "departments": [
    {{
      "name": "部门名称（如：代码部、内容部、数据部）",
      "description": "该部门的职责描述",
      "requirement_ids": [需求id列表，如 1, 2, 3],
      "member_roles": ["属于该部门的角色名称列表"]
    }}
  ],
  "cross_domain_deps": [
    {{
      "from_dept": "依赖方部门名称",
      "to_dept": "被依赖方部门名称",
      "description": "跨部门依赖说明"
    }}
  ]
}}

注意：
- departments 数组中的每个 member_roles 列表只包含角色名，不包含 agent_id。
- requirement_ids 必须是整数列表。
- 如无跨部门依赖，cross_domain_deps 为空数组 []。
"""
    return prompt


# ---------------------------------------------------------------------------
# _parse_split_result
# ---------------------------------------------------------------------------


def _parse_split_result(raw: str) -> dict | None:
    """Parse LLM output into a structured dict.

    Handles:
    - Clean JSON strings.
    - JSON wrapped in markdown code fences (```json ... ```).
    - Malformed / non-JSON → returns ``None``.
    - Valid JSON missing the ``departments`` key → returns ``None``.

    Args:
        raw (`str`):
            Raw string returned by the LLM.

    Returns:
        `dict | None`:
            Parsed result dict or ``None`` on failure.
    """
    if not raw or not isinstance(raw, str):
        return None

    text = raw.strip()

    # Strip markdown code fence if present
    fence_match = re.search(r"```(?:json)?\s*([\s\S]*?)```", text)
    if fence_match:
        text = fence_match.group(1).strip()

    try:
        data = json.loads(text)
    except (json.JSONDecodeError, ValueError):
        logger.warning("_parse_split_result: JSON decode failed for raw=%r", raw[:200])
        return None

    if not isinstance(data, dict):
        return None

    if "departments" not in data:
        logger.warning("_parse_split_result: missing 'departments' key in result")
        return None

    data.setdefault("cross_domain_deps", [])
    return data


# ---------------------------------------------------------------------------
# _assign_members_to_departments
# ---------------------------------------------------------------------------


def _assign_members_to_departments(
    departments: list[dict[str, Any]],
    team_members: list[dict[str, Any]],
) -> dict[str, set[str]]:
    """Match team members to departments by role name.

    Matching logic: exact match OR substring match (member role contains a
    dept role string, or dept role string contains the member role string).
    Unmatched members fall back to the first department.

    Args:
        departments (`list[dict[str, Any]]`):
            Each entry has keys ``name`` (str) and ``member_roles`` (list[str])
            as returned by the LLM.
        team_members (`list[dict[str, Any]]`):
            Each entry has keys ``agent_id`` (str) and ``role`` (str).

    Returns:
        `dict[str, set[str]]`:
            Mapping from department name → set of agent_ids assigned to it.
    """
    if not departments:
        return {}

    # Build mapping: dept_name → set of agent_ids
    mapping: dict[str, set[str]] = {dept["name"]: set() for dept in departments}
    first_dept_name = departments[0]["name"]

    for member in team_members:
        agent_id = member["agent_id"]
        member_role = member.get("role", "")
        assigned = False

        for dept in departments:
            dept_roles: list[str] = dept.get("member_roles", [])
            for dept_role in dept_roles:
                # Exact match or substring match
                if (
                    member_role == dept_role
                    or member_role in dept_role
                    or dept_role in member_role
                ):
                    mapping[dept["name"]].add(agent_id)
                    assigned = True
                    break
            if assigned:
                break

        if not assigned:
            # Fallback: assign to first department
            logger.debug(
                "_assign_members_to_departments: member role=%r unmatched, "
                "falling back to '%s'",
                member_role,
                first_dept_name,
            )
            mapping[first_dept_name].add(agent_id)

    return mapping


# ---------------------------------------------------------------------------
# split_into_departments  (async, main entry point)
# ---------------------------------------------------------------------------


async def split_into_departments(
    requirements: list[dict[str, Any]],
    team_members: list[dict[str, Any]],
    *,
    llm_client: Any,
    model: str,
) -> dict:
    """Analyse requirements and team members, returning a department structure.

    Calls the LLM up to ``_MAX_RETRIES`` (3) times.  On each attempt the raw
    response is parsed; if parsing succeeds the result is enriched with
    ``agent_ids`` sets and returned immediately.

    Args:
        requirements (`list[dict[str, Any]]`):
            List of ``{"id": int, "content": str, "type": str}`` dicts.
        team_members (`list[dict[str, Any]]`):
            List of ``{"role": str, "name": str, "agent_id": str}`` dicts.
        llm_client:
            Anthropic-compatible async client.  Must expose a
            ``messages.create`` method (DashScope / Anthropic SDK style).
            The caller is responsible for passing the right client.
        model (`str`):
            Model identifier string passed through to the LLM client.

    Returns:
        `dict`:
            Parsed LLM result augmented with ``agent_ids`` on each department::

                {
                    "departments": [
                        {
                            "name": "代码部",
                            "description": "...",
                            "requirement_ids": [1, 2],
                            "member_roles": ["前端工程师"],
                            "agent_ids": ["agt-001"],
                        }
                    ],
                    "cross_domain_deps": [...],
                }

    Raises:
        ValueError: If all 3 LLM attempts fail to produce a valid response.
    """
    prompt = _build_split_prompt(requirements, team_members)

    last_error: Exception | None = None
    for attempt in range(1, _MAX_RETRIES + 1):
        try:
            # Anthropic-compatible async client (DashScope endpoint)
            # thinking=disabled avoids ThinkingBlock from Qwen models
            response = await llm_client.messages.create(
                model=model,
                max_tokens=2000,
                system="你是项目管理专家，根据需求和团队成员进行部门划分。输出纯 JSON。",
                messages=[{"role": "user", "content": prompt}],
                thinking={"type": "disabled"},
            )
            # Extract text from response (skip ThinkingBlock if present)
            raw = ""
            for block in response.content:
                if getattr(block, "text", None):
                    raw = block.text
                    break
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "split_into_departments: LLM call failed on attempt %d/%d: %s",
                attempt,
                _MAX_RETRIES,
                exc,
            )
            last_error = exc
            continue

        parsed = _parse_split_result(raw)
        if parsed is None:
            logger.warning(
                "split_into_departments: parse failed on attempt %d/%d, raw=%r",
                attempt,
                _MAX_RETRIES,
                raw[:300],
            )
            last_error = ValueError(f"LLM returned unparseable output on attempt {attempt}")
            continue

        # Enrich each department with agent_ids
        agent_id_map = _assign_members_to_departments(
            parsed["departments"], team_members
        )
        for dept in parsed["departments"]:
            dept["agent_ids"] = list(agent_id_map.get(dept["name"], set()))

        logger.info(
            "split_into_departments: succeeded on attempt %d/%d, departments=%s",
            attempt,
            _MAX_RETRIES,
            [d["name"] for d in parsed["departments"]],
        )
        return parsed

    raise ValueError(
        f"split_into_departments: all {_MAX_RETRIES} LLM attempts failed. "
        f"Last error: {last_error}"
    )


# ---------------------------------------------------------------------------
# persist_departments  (DB integration)
# ---------------------------------------------------------------------------


def persist_departments(project: Any, split_result: dict) -> list:
    """Persist department split result to database.

    Clears existing departments, creates new ones from split_result.

    Args:
        project:
            Django Project model instance.
        split_result (`dict`):
            Dict from split_into_departments() with ``'departments'`` and
            ``'cross_domain_deps'`` keys.  Each department has: name,
            description, requirement_ids, member_roles, agent_ids.

    Returns:
        `list`:
            List of created Department model instances.
    """
    from api.models import Department, Requirement, TeamMember

    # 1. Clear existing departments for this project
    Department.objects.filter(project=project).delete()

    created = []
    for dept_data in split_result.get("departments", []):
        # 2. Create department
        dept = Department.objects.create(
            project=project,
            name=dept_data["name"],
            description=dept_data.get("description", ""),
        )

        # 3. Link requirements (M2M) by ID
        req_ids = dept_data.get("requirement_ids", [])
        if req_ids:
            reqs = Requirement.objects.filter(id__in=req_ids)
            dept.requirements.set(reqs)

        # 4. Link team members by matching agent_id to agent.agent_no or str(agent.id)
        agent_ids = dept_data.get("agent_ids", [])
        if agent_ids:
            for tm in TeamMember.objects.filter(project=project).select_related("agent"):
                agent_no = tm.agent.agent_no or str(tm.agent.id)
                if agent_no in agent_ids or str(tm.agent.id) in agent_ids:
                    tm.department = dept
                    tm.save(update_fields=["department"])

        created.append(dept)

    return created
