# -*- coding: utf-8 -*-
"""Lightweight in-stream team-role estimator.

Replaces the heavy ``execution/suggest_agents.py`` library-matching pipeline.
Called from ``api/tasks/chat_tasks.py`` right after ``requirements_final``
to surface a "team preview" inside the requirement-confirmation SSE stream.

Output schema (deliberately minimal - only role + one-line brief +
which requirement_ids the role owns; no skills, no system_prompt,
no library matching). The downstream R5 round-table phase
(see ``2026-04-29-skills-on-demand-flow-design.md``) is responsible
for filling in skill packs.
"""

from __future__ import annotations

import logging
from typing import Any

logger = logging.getLogger(__name__)

TEAM_ESTIMATE_TOOL = {
    "name": "estimate_team_roles",
    "description": "根据需求列表预估完成项目所需的角色构成。每个角色一句话职责。",
    "input_schema": {
        "type": "object",
        "properties": {
            "roles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "角色名称(中文,如 前端工程师 / 后端工程师 / UI 设计师)",
                        },
                        "brief": {
                            "type": "string",
                            "description": "一句话职责描述,不超过 30 字",
                        },
                        "assigned_requirement_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该角色负责的需求 ID 列表(从输入的 requirements 中选)",
                        },
                        "persona_candidates": {
                            "type": "array",
                            "description": (
                                "本角色推荐的 3 个 persona 候选,按相关度降序。"
                                "persona_id 必须来自用户消息中提供的 \"候选 Persona 库\"。"
                            ),
                            "items": {
                                "type": "object",
                                "properties": {
                                    "persona_id": {"type": "string"},
                                    "brief": {"type": "string"},
                                    "why_relevant": {
                                        "type": "string",
                                        "description": "一句话:为什么这个 persona 适合此角色 + 当前需求语境。",
                                    },
                                },
                                "required": ["persona_id", "brief", "why_relevant"],
                            },
                            "minItems": 3,
                            "maxItems": 3,
                        },
                    },
                    "required": ["name", "brief", "assigned_requirement_ids", "persona_candidates"],
                },
            },
        },
        "required": ["roles"],
    },
}

TEAM_ESTIMATE_PROMPT_TEMPLATE = """你是项目经理。根据以下需求列表,预估完成项目所需的最小**实现者**角色构成。

# 需求列表
{requirements_text}

# 角色边界(重要)
**只产出实现者角色** —— 直接产出代码 / 设计稿 / 文档 / 数据 等可交付产物的人。

**禁止产出以下"框架已经在做"的角色**(产生这类角色 = 与框架职责重叠 + 空闲 TeamMember):
- 协调员 / 集成工程师 / 接口对齐者 —— Manager + R1-R5 共识机制已经在做跨 agent 协调
- 项目经理 / PM / Scrum Master —— 框架本身就是 PM
- 架构师 / 技术 Lead(纯指挥不动手的)—— R1-R5 共识就是集体架构决策
- 代码审查员 / QA(纯审不写的)—— Reviewer agent + 验收阶段已覆盖
- 文档撰写员(只写不实现的)—— 如果文档是交付物,合并到对应实现者的职责

如果你想到的角色"主要工作是开会 / 审议 / 对齐 / 协调",那它不该存在 —— 把它的职责合并进负责具体产物的角色。

# 规则
- 角色数量控制在 2-5 个之间,简单项目用 2 个就够(前端+后端 / 单一通用工程师 等)
- 每个角色至少负责 1 条需求,且至少独占 1 条(不允许"协助/参与"型零产出角色)
- 每条需求**只被 1 个角色独占负责**(不允许 overlap —— agent 之间的协作通过 R1-R5 共识进行,不通过需求重叠)
- 每条需求至少被 1 个角色负责(不要遗漏需求)
- 不要输出 skill / 工具 / system prompt 等细节,只输出角色名 + 职责

调用 estimate_team_roles 工具返回结构化结果。
"""

# Per-call LLM timeout (seconds). Estimator failures should not block the
# main requirement-confirmation flow, so timeout aggressively.
_LLM_TIMEOUT = 60


def _persona_catalog_for_prompt() -> list[dict[str, Any]]:
    """Return active PersonaProfile rows as [{persona_id, name, brief, tags}] for LLM input."""
    try:
        from execution.models import PersonaProfile
        return [
            {
                "persona_id": p.persona_id,
                "name": p.name,
                "brief": p.description_short,
                "tags": p.tags or [],
            }
            for p in PersonaProfile.objects.filter(is_active=True).order_by("persona_id")
        ]
    except Exception as exc:
        logger.warning("[team_estimator] _persona_catalog_for_prompt failed: %s", exc)
        return []


def _valid_persona_ids() -> set[str]:
    """Set of persona_id strings the LLM is allowed to emit."""
    try:
        from execution.models import PersonaProfile
        return set(
            PersonaProfile.objects.filter(is_active=True).values_list(
                "persona_id", flat=True,
            )
        )
    except Exception as exc:
        logger.warning("[team_estimator] _valid_persona_ids failed: %s", exc)
        return set()


def _build_client(purpose: str = "suggest_agents") -> tuple[Any, str]:
    """Build an Anthropic-compatible client + model name.

    Imported lazily and isolated as a single function so tests can patch it
    without monkeypatching the entire anthropic SDK.

    Args:
        purpose (`str`):
            LLM purpose key recognised by ``get_agent_llm_config``.
            Reuses ``suggest_agents`` until a dedicated purpose is seeded.

    Returns:
        `tuple[Any, str]`:
            ``(client, model)`` where ``client`` is an ``anthropic.Anthropic``
            instance configured with the project's auth + base_url, and
            ``model`` is the configured model name.
    """
    from agentscope.scripts._llm_config import get_agent_llm_config
    from anthropic import Anthropic

    cfg = get_agent_llm_config(purpose=purpose)
    api_key = cfg["api_key"]
    base_url = cfg["base_url"]
    model = cfg["model"]
    if not api_key:
        raise ValueError(
            f"No api_key configured for purpose={purpose}; "
            f"check LLMConfig admin or env"
        )

    client = Anthropic(
        api_key=api_key,
        base_url=base_url or None,
        timeout=_LLM_TIMEOUT,
    )
    return client, model


def _format_requirements_text(requirements: list[dict[str, Any]]) -> str:
    """Render requirement list as a numbered Markdown block for the prompt."""
    lines: list[str] = []
    for idx, req in enumerate(requirements, start=1):
        rid = req.get("id", f"req-{idx}")
        content = req.get("content", "").strip()
        lines.append(f"{idx}. [{rid}] {content}")
    return "\n".join(lines)


def estimate_team(requirements: list[dict[str, Any]]) -> dict[str, Any]:
    """Run a single LLM call to estimate team roles for the given requirements.

    The output is intentionally narrow: just role name, one-line brief,
    and which requirement_ids the role owns. Skill packs and system_prompt
    are *not* part of this stage; they are decided at R5 round-table.

    Failure is silent: any exception, parse failure, or empty output yields
    ``{"roles": [], "error": "<reason>"}``. Callers (``chat_stream_task``,
    ``confirm_team`` view) treat empty roles as a fallback signal and use
    a single "通用工程师" role as a safety net.

    Args:
        requirements (`list[dict[str, Any]]`):
            List of dicts with keys ``id`` and ``content``.

    Returns:
        `dict[str, Any]`:
            ``{"roles": [...], "error": str}``. ``error`` is an empty
            string on success.
    """
    if not requirements:
        return {"roles": [], "error": "empty requirements list"}

    try:
        client, model = _build_client()
    except Exception as exc:
        logger.warning("[team_estimator] _build_client failed: %s", exc)
        return {"roles": [], "error": str(exc)}

    prompt = TEAM_ESTIMATE_PROMPT_TEMPLATE.format(
        requirements_text=_format_requirements_text(requirements),
    )
    catalog = _persona_catalog_for_prompt()
    if catalog:
        prompt += "\n\n## 候选 Persona 库\n\n"
        prompt += (
            "以下是当前可选的 persona (跨领域行为风格,与具体职业正交)。"
            "为每个角色挑 3 个最适合当前需求语境的 persona,把 persona_id "
            "原样填回 persona_candidates。**不要发明新的 persona_id**。\n\n"
        )
        for entry in catalog:
            tag_str = ", ".join(entry["tags"]) if entry["tags"] else "-"
            prompt += (
                f"- `{entry['persona_id']}` ({entry['name']}): "
                f"{entry['brief']}  [tags: {tag_str}]\n"
            )

    try:
        msg = client.messages.create(
            model=model,
            max_tokens=2048,
            messages=[{"role": "user", "content": prompt}],
            tools=[TEAM_ESTIMATE_TOOL],
            tool_choice={"type": "tool", "name": "estimate_team_roles"},
            extra_body={"thinking": {"type": "disabled"}},
        )
    except Exception as exc:
        logger.warning("[team_estimator] LLM call failed: %s", exc)
        return {"roles": [], "error": str(exc)}

    for block in (getattr(msg, "content", None) or []):
        if getattr(block, "type", None) == "tool_use" and getattr(block, "name", None) == "estimate_team_roles":
            tool_input = getattr(block, "input", {}) or {}
            roles = tool_input.get("roles", [])
            if isinstance(roles, list):
                logger.info("[team_estimator] returned %d role(s)", len(roles))
                valid_ids = _valid_persona_ids()
                if not valid_ids:
                    logger.warning(
                        "[team_estimator] persona DB empty/unavailable; "
                        "persona_candidates will be empty lists"
                    )
                fallback = "pragmatic-shipper"
                for role in roles:
                    raw = role.get("persona_candidates") or []
                    filtered = [
                        c for c in raw
                        if isinstance(c, dict) and c.get("persona_id") in valid_ids
                    ]
                    if fallback in valid_ids:
                        while len(filtered) < 3:
                            filtered.append({
                                "persona_id": fallback,
                                "brief": "务实交付 (fallback)",
                                "why_relevant": "保底候选 — LLM 推的 persona 中有无效 id",
                            })
                    role["persona_candidates"] = filtered
                return {"roles": roles, "error": ""}
            return {"roles": [], "error": "tool_use input.roles not a list"}

    return {"roles": [], "error": "LLM returned no tool_use block"}
