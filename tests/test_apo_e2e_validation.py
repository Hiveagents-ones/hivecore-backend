# -*- coding: utf-8 -*-
"""End-to-end validation: APO integration effectiveness assessment.

Tests:
1. LLM resolver vs rule-based resolver quality comparison
2. Prompt registry hot-swap verification
3. Reward signal accuracy on real outputs
4. Full pipeline integration check
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

import pytest

# ---------------------------------------------------------------------------
# Test data: representative user utterances with expected ground truth
# ---------------------------------------------------------------------------
TEST_CASES = [
    {
        "utterance": "做一个展示新品发布的单页网站，要有动画效果和响应式布局",
        "expected_domains": {"frontend", "design"},
        "expected_tags_subset": {"frontend"},  # at minimum
        "description": "单页网站 - 前端+设计",
    },
    {
        "utterance": "开发一个用户认证系统，支持JWT和OAuth2.0，用FastAPI做后端，PostgreSQL存储",
        "expected_domains": {"backend", "database", "security"},
        "expected_tags_subset": {"backend", "fastapi", "security"},
        "description": "认证系统 - 后端+数据库+安全",
    },
    {
        "utterance": "搭建一个电商平台，React前端、Django后端、Redis缓存、Docker部署",
        "expected_domains": {"frontend", "backend", "database", "deployment"},
        "expected_tags_subset": {"frontend", "backend"},
        "description": "电商平台 - 全栈",
    },
    {
        "utterance": "写一个自动化测试框架，支持Selenium和Playwright的端到端测试",
        "expected_domains": {"testing"},
        "expected_tags_subset": {"testing"},
        "description": "测试框架 - 测试",
    },
    {
        "utterance": "帮我用Vue3和TypeScript做一个数据可视化仪表盘，需要接入后端GraphQL API",
        "expected_domains": {"frontend", "backend"},
        "expected_tags_subset": {"frontend"},
        "description": "数据仪表盘 - 前端+后端",
    },
]


def _get_rule_based_tags(text: str) -> set[str]:
    """Inline rule-based tag inference (same logic as _infer_tags)."""
    from agentscope.scripts._runtime import _infer_tags
    return set(_infer_tags(text))


def test_1_rule_based_baseline():
    """Step 1: Establish rule-based resolver baseline quality."""
    print("\n" + "=" * 70)
    print("TEST 1: Rule-based resolver baseline")
    print("=" * 70)

    from agentscope.scripts._runtime import _infer_tags

    total_precision = 0.0
    total_recall = 0.0

    for case in TEST_CASES:
        tags = set(_infer_tags(case["utterance"]))
        expected = case["expected_tags_subset"]
        # Map domain names to tag names (they overlap)
        expected_domains = case["expected_domains"]

        # Check recall: how many expected tags were found
        found_expected = expected & tags
        recall = len(found_expected) / len(expected) if expected else 1.0

        # Check domain recall
        found_domains = expected_domains & tags
        domain_recall = len(found_domains) / len(expected_domains) if expected_domains else 1.0

        total_recall += recall
        total_precision += domain_recall

        print(f"\n  [{case['description']}]")
        print(f"    Utterance: {case['utterance'][:50]}...")
        print(f"    Inferred tags: {sorted(tags)}")
        print(f"    Expected tags: {sorted(expected)}")
        print(f"    Expected domains: {sorted(expected_domains)}")
        print(f"    Tag recall: {recall:.0%}, Domain recall: {domain_recall:.0%}")

    avg_recall = total_recall / len(TEST_CASES)
    avg_precision = total_precision / len(TEST_CASES)
    print(f"\n  BASELINE AVERAGES: tag_recall={avg_recall:.0%}, domain_recall={avg_precision:.0%}")
    return {"tag_recall": avg_recall, "domain_recall": avg_precision}


@pytest.mark.live  # real SILICONFLOW LLM quality comparison; skipped by default
def test_2_llm_resolver_quality():
    """Step 2: Test LLM resolver quality and compare with baseline."""
    print("\n" + "=" * 70)
    print("TEST 2: LLM resolver quality (vs rule-based)")
    print("=" * 70)

    api_key = os.environ.get("SILICONFLOW_API_KEY")
    if not api_key:
        print("  SKIP: SILICONFLOW_API_KEY not set")
        return None

    # Create LLM model
    from agentscope.model import OpenAIChatModel
    model = OpenAIChatModel(
        model_name=os.environ.get("SILICONFLOW_MODEL", "Qwen/Qwen2.5-72B-Instruct"),
        api_key=api_key,
        stream=False,
        client_args={"base_url": os.environ.get("SILICONFLOW_BASE_URL", "https://api.siliconflow.cn/v1")},
    )

    from agentscope.ones._llm_requirement_resolver import LLMRequirementResolver
    from agentscope.scripts._runtime import _infer_tags
    from agentscope.aa._types import Requirement

    # Rule-based fallback
    def rule_fallback(utterance: str) -> dict[str, Requirement]:
        tags = set(_infer_tags(utterance))
        domain_set = tags & {"frontend", "backend", "database", "testing", "design", "deployment", "security"}
        return {"req-1": Requirement(tags=tags, domains=domain_set, notes=utterance)}

    resolver = LLMRequirementResolver(
        model=model,
        fallback_resolver=rule_fallback,
    )

    llm_scores = {"tag_recall": 0.0, "domain_recall": 0.0, "field_fill": 0.0}
    rule_scores = {"tag_recall": 0.0, "domain_recall": 0.0, "field_fill": 0.0}
    llm_used_count = 0

    for case in TEST_CASES:
        print(f"\n  [{case['description']}]")
        print(f"    Utterance: {case['utterance'][:60]}...")

        # Rule-based
        rule_tags = set(_infer_tags(case["utterance"]))
        rule_domains = rule_tags & {"frontend", "backend", "database", "testing", "design", "deployment", "security"}

        # LLM-based
        try:
            llm_reqs = resolver.resolve_sync(case["utterance"])
            llm_used_count += 1
        except Exception as exc:
            print(f"    LLM ERROR: {exc}")
            llm_reqs = rule_fallback(case["utterance"])

        # Aggregate LLM results
        all_llm_tags = set()
        all_llm_domains = set()
        all_llm_tools = set()
        all_llm_languages = set()
        for req in llm_reqs.values():
            all_llm_tags |= req.tags
            all_llm_domains |= req.domains
            all_llm_tools |= req.tools
            all_llm_languages |= req.languages

        # Calculate metrics
        expected_tags = case["expected_tags_subset"]
        expected_domains = case["expected_domains"]

        # Rule metrics
        r_tag_recall = len(expected_tags & rule_tags) / len(expected_tags) if expected_tags else 1.0
        r_domain_recall = len(expected_domains & rule_domains) / len(expected_domains) if expected_domains else 1.0
        r_fill = sum(1 for s in [rule_tags, set(), rule_domains, set(), case["utterance"]] if s) / 5

        # LLM metrics
        l_tag_recall = len(expected_tags & all_llm_tags) / len(expected_tags) if expected_tags else 1.0
        l_domain_recall = len(expected_domains & all_llm_domains) / len(expected_domains) if expected_domains else 1.0
        l_fill = sum(1 for s in [all_llm_tags, all_llm_tools, all_llm_domains, all_llm_languages] if s) / 5
        if any(req.notes for req in llm_reqs.values()):
            l_fill += 1 / 5

        rule_scores["tag_recall"] += r_tag_recall
        rule_scores["domain_recall"] += r_domain_recall
        rule_scores["field_fill"] += r_fill

        llm_scores["tag_recall"] += l_tag_recall
        llm_scores["domain_recall"] += l_domain_recall
        llm_scores["field_fill"] += l_fill

        print(f"    Rule tags: {sorted(rule_tags)}")
        print(f"    LLM  tags: {sorted(all_llm_tags)}")
        print(f"    LLM  domains: {sorted(all_llm_domains)}")
        print(f"    LLM  tools: {sorted(all_llm_tools)}")
        print(f"    LLM  languages: {sorted(all_llm_languages)}")
        print(f"    LLM  #reqs: {len(llm_reqs)}")
        winner_tag = "LLM" if l_tag_recall >= r_tag_recall else "RULE"
        winner_dom = "LLM" if l_domain_recall >= r_domain_recall else "RULE"
        print(f"    Tag recall:    RULE={r_tag_recall:.0%} vs LLM={l_tag_recall:.0%} -> {winner_tag}")
        print(f"    Domain recall: RULE={r_domain_recall:.0%} vs LLM={l_domain_recall:.0%} -> {winner_dom}")

    n = len(TEST_CASES)
    for key in rule_scores:
        rule_scores[key] /= n
        llm_scores[key] /= n

    print(f"\n  {'METRIC':<20} {'RULE':>8} {'LLM':>8} {'DELTA':>8}")
    print(f"  {'-'*20} {'-'*8} {'-'*8} {'-'*8}")
    for key in ["tag_recall", "domain_recall", "field_fill"]:
        delta = llm_scores[key] - rule_scores[key]
        sign = "+" if delta >= 0 else ""
        print(f"  {key:<20} {rule_scores[key]:>7.0%} {llm_scores[key]:>7.0%} {sign}{delta:>6.0%}")

    print(f"\n  LLM successfully used: {llm_used_count}/{n}")
    return {"rule": rule_scores, "llm": llm_scores, "llm_used": llm_used_count}


def test_3_prompt_registry_hotswap():
    """Step 3: Verify prompt registry hot-swap works."""
    print("\n" + "=" * 70)
    print("TEST 3: Prompt registry hot-swap verification")
    print("=" * 70)

    from agentscope.ones._prompt_registry import PromptRegistry
    from agentscope.ones.acceptance_agent import (
        VALIDATION_STRATEGY_PROMPT,
        RESULT_ANALYSIS_PROMPT,
    )

    registry = PromptRegistry()

    # Register defaults
    registry.register("acceptance.validation_strategy", VALIDATION_STRATEGY_PROMPT, source="default")
    registry.register("acceptance.result_analysis", RESULT_ANALYSIS_PROMPT, source="default")

    # Verify defaults
    assert registry.get("acceptance.validation_strategy") == VALIDATION_STRATEGY_PROMPT
    print("  [PASS] Default validation_strategy prompt loaded")

    assert registry.get("acceptance.result_analysis") == RESULT_ANALYSIS_PROMPT
    print("  [PASS] Default result_analysis prompt loaded")

    # Simulate APO hot-swap
    new_prompt = VALIDATION_STRATEGY_PROMPT + "\n\n## APO优化补充\n- 优先验证核心功能路径"
    pv = registry.register(
        "acceptance.validation_strategy",
        new_prompt,
        source="apo",
        score=0.92,
    )
    assert registry.get("acceptance.validation_strategy") == new_prompt
    assert pv.source == "apo"
    assert pv.score == 0.92
    assert pv.version == 2
    print(f"  [PASS] APO hot-swap: v{pv.version}, source={pv.source}, score={pv.score}")

    # Verify version history
    history = registry.history("acceptance.validation_strategy")
    assert len(history) == 2
    assert history[0].source == "default"
    assert history[1].source == "apo"
    print(f"  [PASS] Version history: {len(history)} versions tracked")

    # Verify rollback
    registry.set_active("acceptance.validation_strategy", 1)
    assert registry.get("acceptance.validation_strategy") == VALIDATION_STRATEGY_PROMPT
    print("  [PASS] Rollback to v1 works")

    registry.set_active("acceptance.validation_strategy", 2)
    assert registry.get("acceptance.validation_strategy") == new_prompt
    print("  [PASS] Switch back to v2 works")

    # Verify AcceptanceAgent uses registry
    from unittest.mock import MagicMock
    agent = MagicMock()
    agent._prompt_registry = registry

    # Simulate _get_prompt logic
    from agentscope.ones.acceptance_agent import AcceptanceAgent
    real_agent = AcceptanceAgent.__new__(AcceptanceAgent)
    real_agent._prompt_registry = registry
    result = real_agent._get_prompt("acceptance.validation_strategy", "fallback")
    assert result == new_prompt
    print("  [PASS] AcceptanceAgent._get_prompt reads from registry")

    print("\n  ALL HOT-SWAP TESTS PASSED")


def test_4_reward_signals():
    """Step 4: Validate reward signal computation on realistic data."""
    print("\n" + "=" * 70)
    print("TEST 4: Reward signal accuracy validation")
    print("=" * 70)

    from agentscope.ones._reward import RequirementReward, AcceptanceReward

    req_reward = RequirementReward()
    acc_reward = AcceptanceReward()

    # --- Requirement reward scenarios ---
    print("\n  Requirement Reward Scenarios:")

    # Scenario A: High-quality LLM output (all fields filled, execution passed)
    high_quality = {
        "req-1": {"tags": ["react", "frontend"], "tools": ["npm", "vite"],
                  "domains": ["frontend", "design"], "languages": ["typescript"],
                  "notes": "Build a product launch page"},
    }
    report_pass = {"accepted": True, "task_status": {"t1": "completed", "t2": "completed"}}
    score_a = req_reward.compute(high_quality, report_pass)
    print(f"    A. Full fields + passed:  {score_a:.3f} (expected ~1.0)")

    # Scenario B: Low-quality rule output (sparse fields, execution failed)
    low_quality = {
        "req-1": {"tags": ["frontend"], "tools": [], "domains": [], "languages": [], "notes": ""},
    }
    report_fail = {"accepted": False, "task_status": {"t1": "failed"}}
    score_b = req_reward.compute(low_quality, report_fail)
    print(f"    B. Sparse fields + failed: {score_b:.3f} (expected ~0.08)")

    # Scenario C: Good analysis, partial execution
    mid_quality = {
        "req-1": {"tags": ["fastapi", "backend"], "tools": ["pip"],
                  "domains": ["backend"], "languages": ["python"], "notes": "Auth system"},
    }
    report_partial = {"accepted": False, "task_status": {"t1": "completed", "t2": "failed", "t3": "completed"}}
    score_c = req_reward.compute(mid_quality, report_partial)
    print(f"    C. Full fields + partial:  {score_c:.3f} (expected ~0.8)")

    assert score_a > score_c > score_b, "Reward ordering should be A > C > B"
    print(f"    [PASS] Correct ordering: {score_a:.3f} > {score_c:.3f} > {score_b:.3f}")

    # --- Acceptance reward scenarios ---
    print("\n  Acceptance Reward Scenarios:")

    # Scenario D: Accurate pass prediction
    acc_pass = {
        "status": "passed", "score": 0.95,
        "checks": [{"passed": True}, {"passed": True}, {"passed": True}],
        "deliverable_assessment": {
            "c1": {"met": True, "evidence": "ok"},
            "c2": {"met": True, "evidence": "ok"},
        },
    }
    score_d = acc_reward.compute(acc_pass, ground_truth_passed=True)
    print(f"    D. Accurate pass:         {score_d:.3f} (expected ~1.0)")

    # Scenario E: False positive (says pass, actually fail)
    score_e = acc_reward.compute(acc_pass, ground_truth_passed=False)
    print(f"    E. False positive:        {score_e:.3f} (expected ~0.5)")

    # Scenario F: Accurate fail
    acc_fail = {
        "status": "failed", "score": 0.2,
        "checks": [{"passed": False}, {"passed": False}],
        "deliverable_assessment": {"c1": {"met": False, "evidence": "broken"}},
    }
    score_f = acc_reward.compute(acc_fail, ground_truth_passed=False)
    print(f"    F. Accurate fail:         {score_f:.3f} (expected ~0.8)")

    assert score_d > score_e, "Accurate prediction should score higher than false positive"
    assert score_f > score_e, "Accurate fail should score higher than false positive"
    print(f"    [PASS] Correct ordering: accurate({score_d:.2f},{score_f:.2f}) > false_positive({score_e:.2f})")

    print("\n  ALL REWARD SIGNAL TESTS PASSED")


def test_5_fallback_mechanism():
    """Step 5: Verify graceful degradation when LLM fails."""
    print("\n" + "=" * 70)
    print("TEST 5: Fallback mechanism verification")
    print("=" * 70)

    from unittest.mock import MagicMock
    from agentscope.ones._llm_requirement_resolver import LLMRequirementResolver
    from agentscope.aa._types import Requirement

    call_log = {"llm": 0, "fallback": 0}

    # Broken LLM
    broken_model = MagicMock()
    broken_model.side_effect = ConnectionError("LLM service unavailable")

    def counting_fallback(utterance: str) -> dict[str, Requirement]:
        call_log["fallback"] += 1
        tags = {"frontend"} if "网站" in utterance else {"backend"}
        return {"req-fb": Requirement(tags=tags, notes=utterance)}

    resolver = LLMRequirementResolver(
        model=broken_model,
        fallback_resolver=counting_fallback,
    )

    # Should fallback gracefully
    result = resolver.resolve_sync("做一个单页网站")
    assert "req-fb" in result
    assert "frontend" in result["req-fb"].tags
    assert call_log["fallback"] == 1
    print("  [PASS] LLM failure -> fallback invoked correctly")

    # Unparseable LLM output
    bad_model = MagicMock()
    bad_response = MagicMock()
    bad_response.content = "I cannot process this request, sorry!"
    bad_model.return_value = bad_response

    resolver2 = LLMRequirementResolver(
        model=bad_model,
        fallback_resolver=counting_fallback,
    )
    result2 = resolver2.resolve_sync("开发后端API")
    assert call_log["fallback"] == 2
    assert "req-fb" in result2
    print("  [PASS] Unparseable LLM output -> fallback invoked")

    # No fallback at all
    resolver3 = LLMRequirementResolver(model=broken_model)
    result3 = resolver3.resolve_sync("anything")
    assert "req-1" in result3
    assert result3["req-1"].notes == "anything"
    print("  [PASS] No fallback + LLM failure -> generic requirement returned")

    print("\n  ALL FALLBACK TESTS PASSED")


def test_6_persistence():
    """Step 6: Test prompt registry persistence (save/load cycle)."""
    print("\n" + "=" * 70)
    print("TEST 6: Registry persistence verification")
    print("=" * 70)

    import tempfile
    from agentscope.ones._prompt_registry import PromptRegistry

    registry = PromptRegistry()
    registry.register("requirement.analysis", "prompt v1", source="default")
    registry.register("requirement.analysis", "prompt v2 (apo)", source="apo", score=0.88)
    registry.register("acceptance.validation_strategy", "acceptance v1", source="default")

    with tempfile.TemporaryDirectory() as tmpdir:
        path = Path(tmpdir) / "prompts.json"

        # Save
        registry.save(path)
        assert path.exists()
        data = json.loads(path.read_text())
        assert "requirement.analysis" in data
        assert len(data["requirement.analysis"]["versions"]) == 2
        print(f"  [PASS] Saved to {path.name}: {len(data)} prompt groups")

        # Load into fresh registry
        registry2 = PromptRegistry()
        registry2.load(path)
        assert registry2.get("requirement.analysis") == "prompt v2 (apo)"
        assert registry2.get("acceptance.validation_strategy") == "acceptance v1"

        history = registry2.history("requirement.analysis")
        assert history[1].source == "apo"
        assert history[1].score == 0.88
        print("  [PASS] Loaded and verified: versions, scores, sources intact")

        # Rollback after load
        registry2.set_active("requirement.analysis", 1)
        assert registry2.get("requirement.analysis") == "prompt v1"
        print("  [PASS] Rollback after load works")

    print("\n  ALL PERSISTENCE TESTS PASSED")


def main():
    """Run all end-to-end validation tests."""
    print("=" * 70)
    print(" APO Integration End-to-End Validation")
    print(f" Time: {time.strftime('%Y-%m-%d %H:%M:%S')}")
    print("=" * 70)

    results = {}

    # Tests that don't need LLM
    results["baseline"] = test_1_rule_based_baseline()
    test_3_prompt_registry_hotswap()
    test_4_reward_signals()
    test_5_fallback_mechanism()
    test_6_persistence()

    # Test that needs LLM
    results["comparison"] = test_2_llm_resolver_quality()

    # Final summary
    print("\n" + "=" * 70)
    print(" FINAL ASSESSMENT")
    print("=" * 70)

    if results["comparison"] is not None:
        rule = results["comparison"]["rule"]
        llm = results["comparison"]["llm"]
        print(f"\n  Rule-based: tag_recall={rule['tag_recall']:.0%}, "
              f"domain_recall={rule['domain_recall']:.0%}, "
              f"field_fill={rule['field_fill']:.0%}")
        print(f"  LLM-based:  tag_recall={llm['tag_recall']:.0%}, "
              f"domain_recall={llm['domain_recall']:.0%}, "
              f"field_fill={llm['field_fill']:.0%}")

        improvements = sum(1 for k in ["tag_recall", "domain_recall", "field_fill"]
                          if llm[k] > rule[k])
        ties = sum(1 for k in ["tag_recall", "domain_recall", "field_fill"]
                   if llm[k] == rule[k])
        regressions = 3 - improvements - ties

        print(f"\n  LLM wins: {improvements}/3 metrics")
        print(f"  Ties:     {ties}/3 metrics")
        print(f"  Rule wins: {regressions}/3 metrics")

        if improvements >= 2:
            print("\n  VERDICT: APO integration provides MEANINGFUL value")
        elif improvements >= 1:
            print("\n  VERDICT: APO integration provides MARGINAL value")
        else:
            print("\n  VERDICT: APO integration needs FURTHER TUNING")
    else:
        print("\n  LLM comparison skipped (no API key)")
        print("  Non-LLM tests: ALL PASSED")
        print("  Prompt registry, rewards, fallback, persistence all working correctly")

    print("\n" + "=" * 70)


if __name__ == "__main__":
    main()
