# -*- coding: utf-8 -*-
"""Regression tests for asset-fallback rules in the frontend template.

An accepted delivery rendered item-view thumbnails whose ``src`` pointed
at a placeholder file path that never existed: when the record's image
field was missing, the component silently fell back to a hard-coded path,
producing broken images that UX acceptance did not catch. These tests pin
the guarantee that the code-frontend template teaches the hard
asset-fallback rules (render the record's real resource field, fall back
only to placeholders that actually exist, never drop resource fields
along the API -> state -> component chain).
"""
from orchestration.agent_templates import code_frontend, get_template


def _rendered() -> str:
    return get_template("code-frontend", role="测试角色")


def test_fallback_section_present_in_template_source():
    # The rule must live in the template text itself (what the composer
    # splits byte-equivalently), not only in some rendered variant.
    assert "资源回退健壮性" in code_frontend.CLAUDE_MD
    assert "不存在的文件路径" in code_frontend.CLAUDE_MD


def test_real_resource_field_rule_present():
    md = _rendered()
    assert "资源回退健壮性" in md
    assert "条目视图" in md
    assert "资源字段" in md
    assert "静默回退" in md
    assert "不存在的文件路径" in md


def test_placeholder_must_exist_rule_present():
    md = _rendered()
    assert "回退占位资源必须真实存在" in md
    assert "内联 SVG" in md
    assert "确认存在于 `public/` 的静态文件" in md


def test_data_chain_preserves_resource_fields():
    md = _rendered()
    assert "数据链中资源字段不得丢失" in md
    assert "API 响应 → 状态管理 → 组件 props" in md
    assert "逐层透传" in md


def test_self_check_covers_fallback_paths():
    md = _rendered()
    assert "回退占位路径" in md
    assert "严禁带着裂图交付" in md


def test_delivery_checklist_mentions_asset_loadability():
    md = _rendered()
    assert "页面引用的资源路径（含回退占位）全部可加载" in md
