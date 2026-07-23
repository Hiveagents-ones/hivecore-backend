# -*- coding: utf-8 -*-
"""Regression tests for multimodal guidance in agent templates.

Round 797 RCA: the scene-image task was planned onto the backend agent,
whose template had no SECTION_MULTIMODAL — it hand-rolled an external
image downloader and invented replacement products. These tests pin the
guarantee that every code template teaches the multimodal MCP and the
user-materials hard rules.
"""
from orchestration.agent_templates import get_template


def _rendered(name: str) -> str:
    return get_template(name, role="测试角色")


def test_code_backend_includes_multimodal_section():
    md = _rendered("code-backend")
    assert "mcp__multimodal__text_to_image" in md
    assert "mcp__multimodal__image_edit" in md


def test_code_frontend_includes_multimodal_section():
    md = _rendered("code-frontend")
    assert "mcp__multimodal__image_edit" in md


def test_hard_rules_present_in_code_templates():
    for name in ("code-backend", "code-frontend"):
        md = _rendered(name)
        assert "唯一事实源" in md, name
        assert "references" in md, name
        assert "禁止虚构不存在的替代产品" in md, name
        # external image CDNs forbidden
        assert "Unsplash" in md, name


def test_no_unreplaced_placeholders():
    for name in ("code-backend", "code-frontend", "design", "research"):
        md = _rendered(name)
        for ph in ("{multimodal}", "{network}", "{git}", "{peer_comm}",
                   "{service_mgmt}", "{reflection}", "{workflow}",
                   "{plan_critique}"):
            assert ph not in md, f"{name} left placeholder {ph}"


def test_role_substituted():
    md = _rendered("code-backend")
    assert "测试角色" in md
    assert "{role}" not in md
