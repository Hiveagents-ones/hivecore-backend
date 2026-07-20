# -*- coding: utf-8 -*-
"""Unit tests for the plan-granularity framework check (task 2).

Covers ``orchestration.container_orchestrator._plan_granularity_check``
(domain-agnostic density band + per-template ceilings) and the template
parameter registry ``agent_templates.get_plan_granularity``.
"""
from __future__ import annotations

from orchestration.agent_templates import get_plan_granularity
from orchestration.container_orchestrator import _plan_granularity_check


def _plan(n_sub, *, reqs_per=1, files_per=1):
    return {
        "subtasks": [
            {
                "id": f"s{i}",
                "parent_requirements": [f"req-{i}-{j}" for j in range(reqs_per)],
                "files": [f"f{i}_{j}.py" for j in range(files_per)],
            }
            for i in range(n_sub)
        ]
    }


# ── template registry ───────────────────────────────────────────────


def test_registry_returns_code_params():
    assert get_plan_granularity("code-backend") == {
        "max_reqs_per_subtask": 2,
        "max_files_per_subtask": 4,
    }
    assert get_plan_granularity("code-frontend")["max_files_per_subtask"] == 5


def test_registry_skips_non_code_templates():
    assert get_plan_granularity("design") is None
    assert get_plan_granularity("research") is None
    assert get_plan_granularity("unknown") is None


# ── density band ────────────────────────────────────────────────────


def test_density_too_coarse():
    # 10 leaves, band [2.5, 8.0]; 2 subtasks is below → coarse warning
    plans = {"a": _plan(2)}
    reqs = {"a": list(range(10))}
    cfg = {"a": {"role": "dev", "template": "design"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert "a" in out
    assert any("过粗" in w for w in out["a"])


def test_density_too_fine():
    # 10 leaves, band [2.5, 8.0]; 9 subtasks is above → fine warning
    plans = {"a": _plan(9)}
    reqs = {"a": list(range(10))}
    cfg = {"a": {"role": "dev", "template": "design"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert any("过细" in w for w in out.get("a", []))


def test_density_in_band_no_warning():
    plans = {"a": _plan(5)}
    reqs = {"a": list(range(10))}
    cfg = {"a": {"role": "dev", "template": "design"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert "a" not in out


def test_density_skipped_for_tiny_scope():
    # 2 leaves < min_leaves_for_density (3) → density check skipped
    plans = {"a": _plan(1)}
    reqs = {"a": [1, 2]}
    cfg = {"a": {"role": "dev", "template": "design"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert "a" not in out


# ── template ceilings ───────────────────────────────────────────────


def test_ceiling_reqs_per_subtask():
    # code-backend max_reqs_per_subtask=2; subtask has 3 → warn
    plans = {"a": _plan(4, reqs_per=3, files_per=1)}
    reqs = {"a": list(range(6))}  # band [1.5, 4.8]; 4 in band
    cfg = {"a": {"role": "backend", "template": "code-backend"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert any("关联" in w for w in out["a"])
    # annotation rides on the subtask
    assert plans["a"]["subtasks"][0]["_granularity_warnings"]


def test_ceiling_files_per_subtask():
    # code-backend max_files_per_subtask=4; subtask has 5 → warn
    plans = {"a": _plan(4, reqs_per=1, files_per=5)}
    reqs = {"a": list(range(6))}
    cfg = {"a": {"role": "backend", "template": "code-backend"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert any("文件" in w for w in out["a"])


def test_ceilings_skipped_when_template_undeclared():
    # design declares no PLAN_GRANULARITY → no per-subtask ceiling warns
    plans = {"a": _plan(4, reqs_per=9, files_per=9)}
    reqs = {"a": list(range(6))}  # 4 subtasks in band → no density warn
    cfg = {"a": {"role": "designer", "template": "design"}}
    out = _plan_granularity_check(plans, reqs, cfg)
    assert "a" not in out


def test_density_annotation_on_first_subtask():
    plans = {"a": _plan(2)}
    reqs = {"a": list(range(10))}
    cfg = {"a": {"role": "dev", "template": "design"}}
    _plan_granularity_check(plans, reqs, cfg)
    first = plans["a"]["subtasks"][0]
    assert any("过粗" in w for w in first.get("_granularity_warnings", []))


def test_empty_plans_returns_empty():
    assert _plan_granularity_check({}, {}, {}) == {}
