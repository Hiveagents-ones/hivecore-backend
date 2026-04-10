# -*- coding: utf-8 -*-
"""Agent template registry.

Each template defines a CLAUDE.md that shapes the agent's work mode.
Templates are selected during team formation (not during consensus).
Skills are injected dynamically per project.

Usage::

    from orchestration.agent_templates import get_template

    claude_md = get_template("design", role="UI设计师")
"""
from __future__ import annotations

from . import code_backend, code_frontend, design, research

_TEMPLATES: dict[str, str] = {
    "code-backend": code_backend.CLAUDE_MD,
    "code-frontend": code_frontend.CLAUDE_MD,
    "design": design.CLAUDE_MD,
    "research": research.CLAUDE_MD,
}

_PLAN_GUIDANCE: dict[str, str] = {
    "code-backend": code_backend.PLAN_GUIDANCE,
    "code-frontend": code_frontend.PLAN_GUIDANCE,
    "design": design.PLAN_GUIDANCE,
    "research": research.PLAN_GUIDANCE,
}

_REPO_GUIDANCE: dict[str, str] = {
    "code-backend": code_backend.REPO_GUIDANCE,
    "code-frontend": code_frontend.REPO_GUIDANCE,
    "design": design.REPO_GUIDANCE,
    "research": research.REPO_GUIDANCE,
}

# Fallback: the original generic work agent template
_FALLBACK = """\
# 工作规范

你是 **{role}** 角色。

请根据分配的需求完成开发工作。
"""


def get_template(template_name: str, *, role: str = "") -> str:
    """Get CLAUDE.md content for a template.

    Args:
        template_name: Template identifier (e.g. "code-frontend").
        role: Agent role name, substituted into ``{role}`` placeholder.

    Returns:
        Formatted CLAUDE.md string.
    """
    raw = _TEMPLATES.get(template_name, _FALLBACK)
    return raw.replace("{role}", role)


def get_plan_guidance(template_name: str) -> str:
    """Get Round 4 plan guidance for a template.

    Injected into the agent's submit_plan prompt to shape how it
    declares dependencies and scopes its subtasks.

    Args:
        template_name: Template identifier.

    Returns:
        Plan guidance string (may be empty for unknown templates).
    """
    return _PLAN_GUIDANCE.get(template_name, "")


def get_repo_guidance(template_name: str) -> str:
    """Get repo preference guidance for a template.

    Injected into Round 1 discussion prompt so the agent can
    communicate its repo needs to the Manager.

    Args:
        template_name: Template identifier.

    Returns:
        Repo guidance string (may be empty for unknown templates).
    """
    return _REPO_GUIDANCE.get(template_name, "")


def list_templates() -> list[str]:
    """Return available template names."""
    return list(_TEMPLATES.keys())
