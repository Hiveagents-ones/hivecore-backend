# -*- coding: utf-8 -*-
"""Persona registry — bridge between TeamMember.persona id and prompt text.

P-G aspect 装配阶段 2 真接通:
    Primary source: ``execution.models.PersonaProfile`` table (created
    by ``0035_personaprofile`` + seeded by ``0037_seed_personas``).
    Fallback: ``_LEGACY_PERSONAS`` hardcoded dict (kept for 30 days
    after migration to cover staging/prod cutover windows; delete in
    a follow-up commit).
"""
from __future__ import annotations

import logging

logger = logging.getLogger(__name__)


# ---------------------------------------------------------------------------
# Legacy persona dict (P-G.1 era, hardcoded). Kept ONLY as 30-day fallback.
# After PersonaProfile table is seeded everywhere, delete this dict.
# ---------------------------------------------------------------------------

_LEGACY_PERSONAS: dict[str, str] = {
    # P-G.1 boot personas (frozen — do not edit; for back-compat of old
    # TeamMember rows whose persona_id was written before the
    # PersonaProfile table existed).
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


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------


def resolve_persona(persona_id: str | None) -> str:
    """Convert persona id to full markdown body.

    Lookup order:
        1. ``PersonaProfile`` DB row (any tier, includes ``is_active=False``
           for back-compat with old TeamMember rows).
        2. ``_LEGACY_PERSONAS`` hardcoded dict (transition fallback).
        3. Empty string (caller treats as "no persona" → Claude uses
           default system prompt).

    Args:
        persona_id: Identifier stored in ``TeamMember.persona``. Empty
            string or ``None`` returns ``""`` immediately.

    Returns:
        Markdown body suitable for Claude CLI subagent ``prompt`` field
        (do NOT include subagent frontmatter — the sidecar entrypoint
        adds that). Empty string when id is unknown anywhere.
    """
    if not persona_id:
        return ''
    # 1. PersonaProfile table (primary source)
    try:
        from execution.models import PersonaProfile  # noqa: PLC0415 — lazy
        try:
            p = PersonaProfile.objects.get(persona_id=persona_id)
            return p.body_markdown
        except PersonaProfile.DoesNotExist:
            pass
    except Exception as exc:  # noqa: BLE001 — Django not ready / DB unavailable
        logger.debug(
            'resolve_persona: PersonaProfile lookup failed for %s: %s',
            persona_id, exc,
        )
    # 2. Legacy hardcoded fallback
    return _LEGACY_PERSONAS.get(persona_id, '')


def personas_for_template(template: str) -> list[str]:
    """Backwards-compat shim.

    P-G.1 used ``_TEMPLATE_TO_CANDIDATES[template]`` to pick persona
    candidates. After 装配阶段 2 真接通 (this commit), candidate
    selection moves into ``api.team_estimator`` which queries
    ``PersonaProfile`` directly and lets the LLM choose by need-fit.

    This function is preserved as a stub that returns an empty list so
    any legacy import site doesn't crash. Old tests can still import
    the name; they should be retired.
    """
    return []
