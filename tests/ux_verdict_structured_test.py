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
        "pages_verified": 0, "flows_passed": 0, "unanchored_dropped": 0,
    }
