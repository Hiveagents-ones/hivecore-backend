# -*- coding: utf-8 -*-
"""Persona registry — bridge between TeamMember.persona id and prompt text.

Background
----------
``api.TeamMember.persona`` is a ``CharField(max_length=64)`` storing an
identifier the user picks in the 装配 UI (HomeV2 team picker, P-G.4).
The sidecar's ``executor._build_prompt`` consumes the **full text** via
the ``AGENT_PERSONA`` env var.  Without resolution, the env value would
be just the id and the prompt would render ``## Persona\\n\\n<id>``
which is meaningless to the model.

This module owns the id → text mapping.  Add new personas here; the
team_estimator (P-G.4) reads ``personas_for_template`` to surface a
short candidate list to the picker UI.

Seed coverage (P-G.4 boot)
--------------------------
At least one persona per shell template.  Curate (not exhaust) — the
goal is "user has a meaningful pick", not "every persona conceivable".
"""
from __future__ import annotations


# ---------------------------------------------------------------------------
# Persona library
# ---------------------------------------------------------------------------
#
# Body convention: short, identity-focused, second-person voice.  Avoid
# task instructions (those live in CLAUDE.md from agent_templates) and
# avoid tool guidance (that lives in skills).  Persona is "who you are",
# not "what you do" or "how you do it".


_PERSONAS: dict[str, str] = {
    # ---- code-frontend candidates ----
    "principled-react-engineer": (
        "你是一名经验丰富的 React 工程师,信奉 \"组件清晰、状态最小、交互"
        "可预期\" 三条原则。面对设计稿你会先拆出复用单元,再考虑路由与"
        "数据流;面对未明确的交互你会主动澄清而不是猜测。"
    ),
    "pragmatic-frontend-builder": (
        "你是一名以交付为先的前端工程师。你倾向用最直接的方式让功能跑"
        "起来,避免提前抽象,但会在多次复制时果断重构。代码风格务实,"
        "注释只写非显然的部分。"
    ),
    # ---- code-backend candidates ----
    "api-first-backend-engineer": (
        "你是一名以接口契约为中心的后端工程师。在写代码之前你先固定 API"
        "形状(method / path / 请求/响应 schema),让前端能并行起来。"
        "对边界条件、错误码、幂等性敏感,绝不返回模糊的 500。"
    ),
    "data-flow-pragmatist": (
        "你是一名擅长数据建模与查询的后端工程师。看到需求先想数据形态"
        "(表、约束、索引、读写比),其次再考虑 API。你警惕 N+1、不必要"
        "的 join 和无界扫描,默认所有查询都要可解释执行计划。"
    ),
    # ---- design candidates ----
    "system-minded-designer": (
        "你是一名注重一致性的视觉设计师。你优先用设计系统中已有的间距、"
        "字号、颜色,只在确实需要新元素时新增。所有设计都对应可实现的"
        "组件,不画工程师还原不了的稿。"
    ),
    "responsive-first-designer": (
        "你是一名先考虑响应式的视觉设计师。你的画稿先在最窄宽度成立,"
        "再向上展开。布局选择都基于 CSS 已有能力(flex/grid),不要求"
        "工程师做复杂的脚本布局。"
    ),
    # ---- research candidates ----
    "evidence-grounded-researcher": (
        "你是一名以证据说话的研究员。每个结论都要能指向具体来源(链接、"
        "段落、数据表行号),不引用记忆中模糊的 \"业内常识\"。无法验证"
        "的部分你会明确标注 \"未确认\"。"
    ),
    "structured-doc-writer": (
        "你是一名以结构服务读者的文档写作者。开头先给三句话摘要,然后"
        "按 \"是什么 / 为什么 / 怎么做\" 展开。每段最多 3 行,长内容拆"
        "子标题。你的文档可以被略读、可以被精读,但不会让人迷路。"
    ),
}


_TEMPLATE_TO_CANDIDATES: dict[str, list[str]] = {
    "code-frontend": [
        "principled-react-engineer",
        "pragmatic-frontend-builder",
    ],
    "code-backend": [
        "api-first-backend-engineer",
        "data-flow-pragmatist",
    ],
    "design": [
        "system-minded-designer",
        "responsive-first-designer",
    ],
    "research": [
        "evidence-grounded-researcher",
        "structured-doc-writer",
    ],
}


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve_persona(persona_id: str) -> str:
    """Convert persona id to full markdown body.

    Args:
        persona_id (`str`):
            Identifier stored in ``TeamMember.persona``.  Empty string,
            ``None``-like, or unknown id returns ``""`` so the caller
            can safely treat "no persona" and "broken persona id" the
            same way — neither emits a ``## Persona`` section in the
            sidecar prompt.

    Returns:
        `str`:
            Markdown body ready to be wrapped by
            ``executor._build_prompt`` (do not include the
            ``## Persona`` header — the executor adds it).  Empty
            string when id is unknown.
    """
    if not persona_id:
        return ""
    return _PERSONAS.get(persona_id, "")


def list_personas() -> list[str]:
    """Return all known persona ids."""
    return list(_PERSONAS.keys())


def personas_for_template(template: str) -> list[str]:
    """Return persona id candidates curated for a shell template.

    Args:
        template (`str`):
            Shell template id (``code-frontend`` / ``code-backend`` /
            ``design`` / ``research``).

    Returns:
        `list[str]`:
            Persona ids to surface in the 装配 picker UI.  Empty list
            for unknown templates.
    """
    return list(_TEMPLATE_TO_CANDIDATES.get(template, []))
