# -*- coding: utf-8 -*-
"""Regression tests for routing-robustness rules in the frontend template.

An accepted delivery rendered a blank screen when acceptance UX validation
visited a sub-area's conventional login path: the SPA had no catch-all 404
route. These tests pin the guarantee that the code-frontend template teaches
the hard routing rules (catch-all 404, auth redirect for protected routes,
reachable sub-area login paths).
"""
from orchestration.agent_templates import get_plan_guidance, get_template


def _rendered() -> str:
    return get_template("code-frontend", role="测试角色")


def test_catch_all_404_rule_present():
    md = _rendered()
    assert "路由健壮性" in md
    assert "catch-all" in md
    assert 'path="*"' in md
    assert "404" in md
    assert "严禁白屏" in md


def test_protected_route_redirect_rule_present():
    md = _rendered()
    assert "未认证" in md
    assert "重定向到登录页" in md


def test_subarea_login_path_rule_present():
    md = _rendered()
    assert "子区域" in md
    assert "`/login`" in md
    assert "重定向到实际登录页" in md


def test_self_check_covers_unmatched_and_login_paths():
    md = _rendered()
    assert "随机不存在的路径" in md
    assert "惯例登录路径" in md


def test_plan_guidance_mentions_catch_all():
    plan = get_plan_guidance("code-frontend")
    assert "catch-all(404)" in plan
    assert "重定向到登录页" in plan
