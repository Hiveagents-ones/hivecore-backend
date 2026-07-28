"""P0: structured, evidence-anchored UX blocker verdict.

Replaces the deleted ``_ux_has_blocking_issues`` substring scanner, which
false-positived on negated statements ("无 console error" contained the
substring "console error") and crushed healthy deliveries to ux=0.40 —
observed in production round 48e49a2c where the UX agent explicitly
reported "无 console error、首页加载成功" yet 4 phantom blockers clamped
the score.

Covers:
- _anchor_ux_verdict drops issues whose evidence is not in the report.
- _recalculate_score reads acceptance["ux_verdict"]:
    * all-positive report (no issues)        → no clamp
    * anchored product blocker               → clamp ux to 0.40
    * validator-only issue                   → annotate, no clamp
- _extract_ux_verdict (LLM call mocked):
    * returns anchored verdict on success
    * returns None (→ ux_verdict_unavailable) on persistent failure
"""
import sys
import types

import pytest

from orchestration._acceptance import AcceptanceValidator


# ── Fixtures ────────────────────────────────────────────────────────

_ALL_POSITIVE_REPORT = (
    "## UX 验收报告\n"
    "首页加载成功，无 console error。\n"
    "登录流程测试通过，跳转正常。\n"
    "所有 5 个页面均正常渲染。\n"
)

_PRODUCT_BLOCKER_REPORT = (
    "## UX 验收报告\n"
    "访问 /dashboard 时页面白屏，控制台报 Uncaught TypeError: "
    "cannot read property 'map' of undefined。\n"
    "首页加载成功。\n"
)

_VALIDATOR_ERROR_REPORT = (
    "## UX 验收报告\n"
    "browser has been closed，无法继续截图。\n"
    "首页在崩溃前加载成功。\n"
)


def _bare_validator():
    v = object.__new__(AcceptanceValidator)
    v._shared_dir = None
    v._last_api_validation_stats = {}
    return v


def _passing_acceptance():
    """A delivery that would pass if UX is not clamped."""
    return {
        "score": 0.95,
        "api_score": 90,
        "ux_score": 90,
        "per_requirement": {
            "req-1": {"score": 1.0, "passed": True, "owner": "frontend"},
            "req-2": {"score": 1.0, "passed": True, "owner": "backend"},
        },
    }


# ── _anchor_ux_verdict ──────────────────────────────────────────────


import pytest as _pytest

@_pytest.fixture
def _acceptance_logs(caplog):
    """caplog helper immune to dictConfig pollution from earlier tests.

    A prior test may load logging config that flips propagate=False on
    orchestration._acceptance, starving caplog's root handler. Force
    propagation back on for the duration of the test.
    """
    import logging as _logging
    lg = _logging.getLogger("orchestration._acceptance")
    old_prop, old_lvl, old_dis = lg.propagate, lg.level, lg.disabled
    lg.propagate, lg.disabled = True, False
    lg.setLevel(_logging.WARNING)
    yield caplog
    lg.propagate, lg.disabled = old_prop, old_dis
    lg.setLevel(old_lvl)


def test_anchor_drops_unanchored_issue():
    report = _PRODUCT_BLOCKER_REPORT
    raw = {
        "blocking": True,
        "issues": [
            {
                "page": "/dashboard",
                "symptom": "白屏",
                "kind": "product",
                "evidence": "页面白屏",  # present in report
            },
            {
                "page": "/settings",
                "symptom": "hallucinated",
                "kind": "product",
                "evidence": "设置页 500 错误",  # NOT in report → drop
            },
        ],
        "pages_verified": 3,
        "flows_passed": 1,
    }
    out = AcceptanceValidator._anchor_ux_verdict(raw, report)
    assert len(out["issues"]) == 1
    assert out["issues"][0]["page"] == "/dashboard"
    assert out["unanchored_dropped"] == 1
    assert out["blocking"] is True
    assert out["pages_verified"] == 3


def test_anchor_defaults_bad_kind_to_product():
    report = "首页白屏"
    raw = {
        "blocking": True,
        "issues": [
            {"page": "/", "symptom": "x", "kind": "weird", "evidence": "白屏"},
        ],
    }
    out = AcceptanceValidator._anchor_ux_verdict(raw, report)
    assert out["issues"][0]["kind"] == "product"


# ── _recalculate_score verdict consumption ──────────────────────────

def test_all_positive_report_not_clamped():
    v = _bare_validator()
    acc = _passing_acceptance()
    # verdict extracted from an all-positive report: no issues.
    acc["ux_verdict"] = {
        "blocking": False, "issues": [],
        "pages_verified": 5, "flows_passed": 2, "unanchored_dropped": 0,
    }
    v._recalculate_score(acc, ux_report=_ALL_POSITIVE_REPORT)
    assert "ux_blocking_issues" not in acc
    # ux was NOT clamped to 0.40 → weighted score stays high.
    assert acc["score"] > 0.80
    assert acc["status"] == "passed"


def test_product_blocker_clamps_ux():
    v = _bare_validator()
    acc = _passing_acceptance()
    acc["ux_verdict"] = {
        "blocking": True,
        "issues": [
            {
                "page": "/dashboard", "symptom": "白屏",
                "kind": "product", "evidence": "页面白屏",
            },
        ],
        "pages_verified": 3, "flows_passed": 1, "unanchored_dropped": 0,
    }
    v._recalculate_score(acc, ux_report=_PRODUCT_BLOCKER_REPORT)
    assert acc["ux_blocking_issues"]
    assert acc["status"] != "passed"
    # ux clamped to 0.40 pulls the weighted score well below 0.90.
    assert acc["score"] < 0.90


def test_validator_only_issue_does_not_clamp():
    v = _bare_validator()
    acc = _passing_acceptance()
    acc["ux_verdict"] = {
        "blocking": False,
        "issues": [
            {
                "page": "/", "symptom": "browser crashed",
                "kind": "validator", "evidence": "browser has been closed",
            },
        ],
        "pages_verified": 1, "flows_passed": 0, "unanchored_dropped": 0,
    }
    v._recalculate_score(acc, ux_report=_VALIDATOR_ERROR_REPORT)
    assert "ux_blocking_issues" not in acc
    assert acc["ux_validator_tool_errors"]
    assert acc["score"] > 0.80


def test_blocking_flag_without_product_issue_does_not_clamp():
    # Defensive: blocking=True but only validator issues → no clamp.
    v = _bare_validator()
    acc = _passing_acceptance()
    acc["ux_verdict"] = {
        "blocking": True,
        "issues": [
            {
                "page": "/", "symptom": "timeout",
                "kind": "validator", "evidence": "browser has been closed",
            },
        ],
        "pages_verified": 1, "flows_passed": 0, "unanchored_dropped": 0,
    }
    v._recalculate_score(acc, ux_report=_VALIDATOR_ERROR_REPORT)
    assert "ux_blocking_issues" not in acc


# ── _extract_ux_verdict (LLM mocked) ────────────────────────────────

class _FakeBlock:
    def __init__(self, name, inp):
        self.type = "tool_use"
        self.name = name
        self.input = inp


class _FakeResp:
    def __init__(self, content):
        self.content = content


def _install_fake_anthropic(create_impl):
    mod = types.ModuleType("anthropic")

    class _AsyncAnthropic:
        def __init__(self, *a, **kw):
            self.messages = types.SimpleNamespace(create=create_impl)

    mod.AsyncAnthropic = _AsyncAnthropic
    sys.modules["anthropic"] = mod


def _validator_with_cfg():
    v = object.__new__(AcceptanceValidator)
    v.config = {
        "acceptance_llm_config": {
            "anthropic_base_url": "http://x",
            "anthropic_api_key": "k",
            "model": "qwen-max",
        },
    }
    return v


@pytest.mark.asyncio
async def test_extract_returns_anchored_verdict():
    report = "访问 /dashboard 时页面白屏。"

    async def _create(**kw):
        return _FakeResp([
            _FakeBlock("ux_verdict", {
                "blocking": True,
                "issues": [
                    {
                        "page": "/dashboard", "symptom": "白屏",
                        "kind": "product", "evidence": "页面白屏",
                    },
                    {
                        "page": "/ghost", "symptom": "fake",
                        "kind": "product", "evidence": "不存在的证据串",
                    },
                ],
                "pages_verified": 2, "flows_passed": 0,
            }),
        ])

    _install_fake_anthropic(_create)
    v = _validator_with_cfg()
    out = await v._extract_ux_verdict(report, {})
    assert out is not None
    # hallucinated /ghost issue dropped by anchoring.
    assert len(out["issues"]) == 1
    assert out["unanchored_dropped"] == 1


@pytest.mark.asyncio
async def test_extract_returns_none_on_persistent_failure():
    async def _create(**kw):
        raise RuntimeError("dashscope 500")

    _install_fake_anthropic(_create)
    v = _validator_with_cfg()
    out = await v._extract_ux_verdict("首页白屏。", {})
    assert out is None


@pytest.mark.asyncio
async def test_extract_empty_report_short_circuits():
    v = _validator_with_cfg()
    out = await v._extract_ux_verdict("   ", {})
    assert out == {
        "blocking": False, "issues": [],
        "pages_verified": 0, "flows_passed": 0, "score": None,
        "unanchored_dropped": 0,
    }


# ── 问题1: structured ux score + backfill (score-collapse fix) ──────

import logging  # noqa: E402

from orchestration._acceptance import (  # noqa: E402
    _UX_VERDICT_TOOL,
    _backfill_ux_score_from_report,
    _coerce_ux_score,
)

_anchor_ux_verdict = AcceptanceValidator._anchor_ux_verdict


def _score_validator():
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    v.requirement = ""
    v._shared_dir = ""
    v._last_api_validation_stats = {}
    return v


def test_schema_requires_numeric_score():
    props = _UX_VERDICT_TOOL["input_schema"]["properties"]
    assert props["score"]["type"] == "integer"
    assert "score" in _UX_VERDICT_TOOL["input_schema"]["required"]


def test_anchor_carries_score_through():
    out = _anchor_ux_verdict(
        {"blocking": False, "issues": [], "score": 85}, "首页加载成功",
    )
    assert out["score"] == 85


def test_anchor_score_fraction_scaled():
    out = _anchor_ux_verdict(
        {"blocking": False, "issues": [], "score": 0.85}, "x",
    )
    assert out["score"] == 85


def test_anchor_missing_score_is_none():
    out = _anchor_ux_verdict({"blocking": False, "issues": []}, "x")
    assert out["score"] is None


def test_coerce_ux_score_variants():
    assert _coerce_ux_score(85) == 85
    assert _coerce_ux_score(0.7) == 70
    assert _coerce_ux_score(1.0) == 100
    assert _coerce_ux_score(150) == 100
    assert _coerce_ux_score(-5) == 0
    assert _coerce_ux_score(None) is None
    assert _coerce_ux_score(True) is None
    assert _coerce_ux_score("abc") is None
    assert _coerce_ux_score("42") == 42


def test_backfill_prefixed_heading():
    assert _backfill_ux_score_from_report("## 用户体验 (得分: 85%)\n") == 85


def test_backfill_bare_score():
    assert _backfill_ux_score_from_report("综合得分: 72%") == 72


def test_backfill_prefers_prefixed():
    text = "需求得分: 30%\n## 用户体验 (得分: 88%)"
    assert _backfill_ux_score_from_report(text) == 88


def test_backfill_absent_returns_none():
    assert _backfill_ux_score_from_report("no score here") is None
    assert _backfill_ux_score_from_report("") is None


def test_recalc_backfills_ux_and_avoids_collapse(_acceptance_logs):
    """R2-style: user_experience.score missing → without backfill the
    overall collapses to min(req_avg, 0.70).  The 85% in the report is
    recovered and lifts the score."""
    v = _score_validator()
    acceptance = {
        "score": 0.99,
        "per_requirement": {
            "r1": {"score": 1.0, "passed": True},
            "r2": {"score": 0.0, "passed": False},
        },
    }
    ux_report = "## 用户体验 (得分: 85%)\n首页加载成功"
    with _acceptance_logs.at_level(logging.WARNING):
        v._recalculate_score(acceptance, ux_report=ux_report, api_report="")
    assert acceptance.get("ux_score_backfilled") is True
    assert acceptance["user_experience"]["score"] == 85
    # req_avg = 0.5; ux backfilled: 0.6*0.85 + 0.4*0.5 = 0.71 > 0.70
    assert acceptance["score"] > 0.70
    assert any("ux-score-backfill" in r.message for r in _acceptance_logs.records)


def test_recalc_missing_ux_warns_and_caps(_acceptance_logs):
    v = _score_validator()
    acceptance = {
        "score": 0.99,
        "per_requirement": {
            "r1": {"score": 1.0, "passed": True},
            "r2": {"score": 1.0, "passed": True},
        },
    }
    with _acceptance_logs.at_level(logging.WARNING):
        v._recalculate_score(
            acceptance, ux_report="no score text", api_report="",
        )
    assert acceptance["score"] <= 0.70
    assert any("ux-score-missing" in r.message for r in _acceptance_logs.records)


def test_runtime_white_screen_cannot_be_upgraded_to_partial():
    v = _score_validator()
    acceptance = {
        "score": 0.25,
        "per_requirement": {
            "r1": {"score": 1.0, "passed": True},
            "r2": {"score": 1.0, "passed": True},
        },
    }
    ux_report = (
        "6 个路径均白屏，无可交互元素。控制台报错："
        "TypeError: e.map is not a function"
    )

    v._recalculate_score(acceptance, ux_report=ux_report, api_report="")

    assert acceptance["score"] <= 0.40
    assert acceptance["status"] == "failed"
    assert acceptance["ux_blocking_issues"]


def test_runtime_white_screen_fallback_ignores_negated_findings():
    v = _score_validator()
    acceptance = {
        "score": 0.90,
        "user_experience": {"score": 90},
        "per_requirement": {
            "r1": {"score": 1.0, "passed": True},
        },
    }
    ux_report = "页面不是白屏，也没有无可交互问题，主要操作均可完成。"

    v._recalculate_score(acceptance, ux_report=ux_report, api_report="")

    assert acceptance["score"] > 0.40
    assert not acceptance.get("ux_blocking_issues")
