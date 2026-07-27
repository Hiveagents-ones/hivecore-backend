# -*- coding: utf-8 -*-
"""Tests for team_estimator role passthrough and coverage fixup."""


def test_format_requirements_includes_role():
    from api.team_estimator import _format_requirements_text

    text = _format_requirements_text([
        {"id": "1", "content": "Hero 大图设计", "role": "UI设计师"},
        {"id": "2", "content": "页面布局", "role": "前端开发"},
        {"id": "3", "content": "无角色需求"},
    ])
    assert "〔角色: UI设计师〕" in text
    assert "〔角色: 前端开发〕" in text
    assert "[3] 无角色需求" in text


def test_fixup_noop_when_fully_covered():
    from api.team_estimator import _fixup_coverage

    roles = [{"name": "前端工程师", "assigned_requirement_ids": ["1", "2"]}]
    reqs = [
        {"id": "1", "content": "a", "role": "前端开发"},
        {"id": "2", "content": "b", "role": "前端开发"},
    ]
    out, fixed = _fixup_coverage(roles, reqs)
    assert fixed == []
    assert out[0]["assigned_requirement_ids"] == ["1", "2"]


def test_fixup_attaches_to_matching_role():
    from api.team_estimator import _fixup_coverage

    # 796 场景:LLM 只覆盖 1/7,其余需求按 role 标注归位
    roles = [{"name": "前端资源工程师", "assigned_requirement_ids": ["5755"]}]
    reqs = [
        {"id": "5749", "content": "整体结构", "role": "前端开发"},
        {"id": "5755", "content": "图片说明", "role": ""},
        {"id": "5750", "content": "Hero 大图", "role": "UI设计师"},
    ]
    out, fixed = _fixup_coverage(roles, reqs)
    assert set(fixed) == {"5749", "5750"}
    # "前端开发" ⊂ "前端资源工程师" 不成立、"前端资源工程师" ⊄ "前端开发",
    # 但 "前端" 不是全名匹配 —— 按实现是子串双向判:"前端开发" in
    # "前端资源工程师" 为 False,反向也 False → 应新建角色
    names = [r["name"] for r in out]
    assert "前端开发" in names
    assert "UI设计师" in names
    ui_role = next(r for r in out if r["name"] == "UI设计师")
    assert ui_role["assigned_requirement_ids"] == ["5750"]


def test_fixup_substring_match_reuses_role():
    from api.team_estimator import _fixup_coverage

    roles = [{"name": "全栈UI设计师", "assigned_requirement_ids": []}]
    reqs = [{"id": "9", "content": "配图", "role": "UI设计师"}]
    out, fixed = _fixup_coverage(roles, reqs)
    assert fixed == ["9"]
    assert len(out) == 1
    assert out[0]["assigned_requirement_ids"] == ["9"]


def test_fixup_roleless_requirement_goes_to_least_loaded():
    from api.team_estimator import _fixup_coverage

    roles = [
        {"name": "A", "assigned_requirement_ids": ["1", "2"]},
        {"name": "B", "assigned_requirement_ids": ["3"]},
    ]
    reqs = [
        {"id": "1", "content": "x", "role": ""},
        {"id": "2", "content": "x", "role": ""},
        {"id": "3", "content": "x", "role": ""},
        {"id": "4", "content": "x", "role": ""},
    ]
    out, fixed = _fixup_coverage(roles, reqs)
    assert fixed == ["4"]
    assert "4" in out[1]["assigned_requirement_ids"]


def test_fixup_normalizes_int_ids():
    from api.team_estimator import _fixup_coverage

    roles = [{"name": "工程师", "assigned_requirement_ids": [101]}]
    reqs = [{"id": 101, "content": "x", "role": ""}]
    out, fixed = _fixup_coverage(roles, reqs)
    assert fixed == []
    assert out[0]["assigned_requirement_ids"] == ["101"]


def test_fixup_removes_incompatible_owners_without_duplicating_assignment():
    from api.team_estimator import _fixup_coverage

    roles = [
        {
            "name": "前端工程师",
            "assigned_requirement_ids": ["1", "2"],
        },
        {
            "name": "后端工程师",
            "assigned_requirement_ids": ["2"],
        },
    ]
    reqs = [
        {"id": "1", "content": "登录接口", "role": "后端工程师"},
        {"id": "2", "content": "订单接口", "role": "后端工程师"},
    ]

    out, fixed = _fixup_coverage(roles, reqs)

    assert set(fixed) == {"1", "2"}
    assert out[0]["assigned_requirement_ids"] == []
    assert out[1]["assigned_requirement_ids"] == ["2", "1"]
