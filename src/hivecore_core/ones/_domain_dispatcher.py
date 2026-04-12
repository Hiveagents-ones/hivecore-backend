"""Domain Dispatcher (尚书) — assigns agents from domain pool to blueprint fragments."""
from __future__ import annotations

import json
import re
from typing import Any

from .._logging import logger
from ._blueprint_types import Blueprint, DomainDispatch

# ---------------------------------------------------------------------------
# Domain labels
# ---------------------------------------------------------------------------

_DOMAIN_LABELS: dict[str, str] = {
    "code": "代码",
    "media": "内容/媒体",
    "design": "视觉设计",
    "data": "数据分析",
}

# ---------------------------------------------------------------------------
# Prompt template
# ---------------------------------------------------------------------------

_DISPATCH_PROMPT = """你是一位专业的任务调度官（尚书），负责将{domain_label}领域的工作蓝图分配给合适的 Agent。

蓝图片段（fragments）如下：
```json
{fragments_json}
```

可用 Agent 池：
{agent_pool_list}

请根据以下规则进行分配：
1. 每个 fragment 必须分配且只分配一个 Agent，Agent 的能力（tags/domains）需与 fragment 的 required_role 匹配
2. 一个 Agent 可以服务多个 fragments
3. 必须指定一个整合者（integrator），负责协调各 fragment 的交付并完成最终整合
4. 输出 dag_edges 描述 fragments 之间的执行依赖关系（先完成的 from → 依赖它的 to）

输出严格 JSON 对象（不含 markdown 围栏）：
{{
  "assignments": [
    {{"fragment_id": "xxx", "agent_id": "yyy", "role": "required_role_value", "notes": "说明（可空）"}}
  ],
  "integrator": {{
    "agent_id": "整合者的 agent_id",
    "reason": "为什么选此 Agent 作为整合者"
  }},
  "dag_edges": [
    {{"from": "fragment_id_a", "to": "fragment_id_b"}}
  ]
}}"""


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _extract_json(text: str) -> dict[str, Any]:
    """Parse JSON from LLM output, handling markdown fences.

    Args:
        text (`str`):
            Raw LLM response text, possibly containing markdown code fences.

    Returns:
        `dict[str, Any]`:
            Parsed JSON dict, or empty dict on failure.
    """
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", text, re.DOTALL)
    if m:
        payload = m.group(1)
    else:
        start = text.find("{")
        end = text.rfind("}")
        if start < 0 or end <= start:
            return {}
        payload = text[start : end + 1]

    try:
        return json.loads(payload)
    except json.JSONDecodeError:
        logger.warning("[DomainDispatcher] JSON parse failed, returning empty dict")
        return {}


def _serialize_fragments(blueprint: Blueprint) -> str:
    """Serialize blueprint fragments to compact JSON for prompt injection.

    Args:
        blueprint (`Blueprint`):
            The Blueprint whose fragments are serialized.

    Returns:
        `str`:
            Compact JSON string of fragment list.
    """
    fragments_data = [
        {
            "fragment_id": f.fragment_id,
            "title": f.title,
            "description": f.description,
            "required_role": f.required_role,
            "acceptance": f.acceptance,
            **({"files_touched": f.files_touched} if f.files_touched else {}),
        }
        for f in blueprint.fragments
    ]
    return json.dumps(fragments_data, ensure_ascii=False, indent=2)


def _render_agent_pool(agent_pool: list[dict[str, Any]]) -> str:
    """Render agent pool as a bullet list for prompt injection.

    Args:
        agent_pool (`list[dict[str, Any]]`):
            List of agent dicts with agent_id, name, tags, domains fields.

    Returns:
        `str`:
            Formatted bullet list string, or '(empty pool)' if pool is empty.
    """
    if not agent_pool:
        return "(empty pool)"

    lines = []
    for agent in agent_pool:
        agent_id = agent.get("agent_id", "")
        name = agent.get("name", "")
        tags = agent.get("tags", [])
        domains = agent.get("domains", [])
        tags_str = ", ".join(tags) if tags else "-"
        domains_str = ", ".join(domains) if domains else "-"
        lines.append(f"- {agent_id}: {name} (tags: {tags_str}, domains: {domains_str})")

    return "\n".join(lines)


# ---------------------------------------------------------------------------
# DomainDispatcher
# ---------------------------------------------------------------------------


class DomainDispatcher:
    """Domain-scoped agent dispatcher (尚书).

    Assigns agents from an agent pool to each fragment in a Blueprint,
    selects an integrator, and produces execution DAG edges.
    """

    def __init__(self, model: Any = None) -> None:
        """Initialise the dispatcher.

        Args:
            model (`Any`, optional):
                Callable LLM model. Accepts a list of message dicts and
                returns an object with a `.text` attribute. If None, an
                empty DomainDispatch is returned on every call.
        """
        self._model = model

    def dispatch(
        self,
        domain: str,
        blueprint: Blueprint,
        agent_pool: list[dict[str, Any]],
    ) -> DomainDispatch:
        """Assign agents to blueprint fragments for the given domain.

        Args:
            domain (`str`):
                Target domain: one of ``code``, ``media``, ``design``, ``data``.
            blueprint (`Blueprint`):
                The Blueprint produced by the domain Planner.
            agent_pool (`list[dict[str, Any]]`):
                Available agents, each a dict with keys: agent_id, name,
                tags, domains.

        Returns:
            `DomainDispatch`:
                Structured dispatch result with fragment assignments,
                integrator selection, and DAG edges.
        """
        if self._model is None:
            logger.warning("[DomainDispatcher] No model configured, returning empty DomainDispatch")
            return DomainDispatch(domain=domain)

        domain_label = _DOMAIN_LABELS.get(domain, domain)
        fragments_json = _serialize_fragments(blueprint)
        agent_pool_list = _render_agent_pool(agent_pool)

        prompt = _DISPATCH_PROMPT.format(
            domain_label=domain_label,
            fragments_json=fragments_json,
            agent_pool_list=agent_pool_list,
        )

        messages = [{"role": "user", "content": prompt}]
        response = self._model(messages)
        text = response.text if hasattr(response, "text") else str(response)

        raw = _extract_json(text)
        if not raw:
            logger.warning(
                "[DomainDispatcher] Empty parse result for domain '%s', returning empty dispatch",
                domain,
            )
            return DomainDispatch(domain=domain)

        # Map integrator object → integrator_agent_id for DomainDispatch.from_dict
        if "integrator" in raw and "integrator_agent_id" not in raw:
            integrator = raw["integrator"]
            if isinstance(integrator, dict):
                raw["integrator_agent_id"] = integrator.get("agent_id", "")
            elif isinstance(integrator, str):
                raw["integrator_agent_id"] = integrator

        result = DomainDispatch.from_dict(raw, domain=domain)

        logger.debug(
            "[DomainDispatcher] domain=%s assignments=%d integrator=%s",
            domain,
            len(result.assignments),
            result.integrator_agent_id,
        )
        return result
