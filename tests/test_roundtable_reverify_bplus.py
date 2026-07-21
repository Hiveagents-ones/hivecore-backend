"""Test: Roundtable reverify runs for all dispatched rids,
not just those with non-empty agent_response (case 3 fix).

Background: 1ed6bfa7 实证 — agent 走 tool_use 干完事 (git push),
但跳过 final text turn → agent_response="" → 原逻辑认为 "没修" →
reverify 跳过 → score 不升级 → 死锁.

Fix: 不再用 agent_response 当 gate, 所有 dispatched rid 全部进 reverify.
"""
import sys
import types
from unittest.mock import AsyncMock, MagicMock, patch
import pytest


@pytest.mark.asyncio
async def test_reverify_runs_for_empty_response_when_dispatched():
    """case 3: agent_response 空但 rid 被 dispatched → 仍进 reverify."""
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av._agent_instances = {"agent-A": MagicMock(agent_id="agent-A", url="http://x")}
    av._reverify_after_roundtable = AsyncMock()

    acceptance = {
        "per_requirement": {
            "req-1": {"passed": False, "score": 0.0, "reason": "broken"},
        },
    }
    issues = [{
        "requirement_id": "req-1",
        "agent_id": "agent-A",
        "agent_response": "",  # ← case 3
        "reason": "broken",
    }]

    await av._dispatch_reverify_after_roundtable(acceptance, issues)

    av._reverify_after_roundtable.assert_called_once()
    call_args = av._reverify_after_roundtable.call_args
    forwarded_issues = call_args[0][1]
    assert len(forwarded_issues) == 1
    assert forwarded_issues[0]["requirement_id"] == "req-1"
    assert acceptance["roundtable_dispatched"] == ["req-1"]


@pytest.mark.asyncio
async def test_reverify_skips_non_dispatched_issues():
    """rid 没 agent_id 或不在 instances → 不进 reverify."""
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av._agent_instances = {"agent-A": MagicMock()}
    av._reverify_after_roundtable = AsyncMock()

    acceptance = {"per_requirement": {}}
    issues = [
        {"requirement_id": "req-1", "agent_id": None, "agent_response": "anything"},
        {"requirement_id": "req-2", "agent_id": "unknown", "agent_response": "x"},
    ]

    await av._dispatch_reverify_after_roundtable(acceptance, issues)

    av._reverify_after_roundtable.assert_not_called()
    assert "roundtable_dispatched" not in acceptance


@pytest.mark.asyncio
async def test_reverify_forwards_both_empty_and_nonempty_responses():
    """case 3 关键: 不能再用 agent_response 当 gate.

    防回退: 未来若有人误加 `if i.get("agent_response")` 过滤,
    本测试会 fail.
    """
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av._agent_instances = {
        "agent-A": MagicMock(agent_id="agent-A"),
        "agent-B": MagicMock(agent_id="agent-B"),
    }
    av._reverify_after_roundtable = AsyncMock()

    issues = [
        {"requirement_id": "req-1", "agent_id": "agent-A", "agent_response": ""},
        {"requirement_id": "req-2", "agent_id": "agent-B", "agent_response": "done"},
    ]
    await av._dispatch_reverify_after_roundtable({"per_requirement": {}}, issues)

    forwarded = av._reverify_after_roundtable.call_args[0][1]
    assert {i["requirement_id"] for i in forwarded} == {"req-1", "req-2"}


def _inject_fake_claude_runner(verdict_text):
    """Install a fake ``claude_runner`` module whose ClaudeRunner.run
    returns a result with ``.text`` == verdict_text."""
    mod = types.ModuleType("claude_runner")

    class _FakeResult:
        def __init__(self, text):
            self.text = text

    class ClaudeRunner:
        def __init__(self, *a, **k):
            pass

        async def run(self, *a, **k):
            return _FakeResult(verdict_text)

    mod.ClaudeRunner = ClaudeRunner
    return mod


@pytest.mark.asyncio
async def test_reverify_upgrade_keeps_composite_score_not_naive_average(tmp_path):
    """问题A: after reverify upgrades a req, the score must be recomputed
    through the composite formula (0.5ux+0.3api+0.2req / 0.6ux+0.4req),
    NOT a bare per_requirement mean.

    Regression guard for round 83981bf5 where reverify overwrote the
    composite 0.5ux+0.3api+0.2req score with sum(scores)/len(scores),
    evaporating the ux/api weighting (0.6835 = 54/79).
    """
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av.config = {"cli_config": {}}
    av.sse = None
    av.workspace = MagicMock(repo_dir=str(tmp_path))
    av._shared_dir = str(tmp_path)  # no contracts → no api component
    av._last_api_validation_stats = {}

    # ux is low (50%); both reqs will end at 1.0 after upgrade.
    #   naive mean (old bug) = 1.0  → would falsely "pass"
    #   composite (no api)   = 0.6*0.5 + 0.4*1.0 = 0.70 → partial
    acceptance = {
        "score": 0.55,
        "status": "partial",
        "user_experience": {"score": 50},
        "per_requirement": {
            "req-1": {"passed": True, "score": 1.0},
            "req-2": {"passed": False, "score": 0.0, "description": "x"},
        },
    }
    issues = [{"requirement_id": "req-2", "agent_id": "agent-A"}]

    fake_mod = _inject_fake_claude_runner('{"verdict":"pass"}')
    with patch.dict(sys.modules, {"claude_runner": fake_mod}):
        await av._reverify_after_roundtable(acceptance, issues)

    # req-2 upgraded to pass
    assert acceptance["per_requirement"]["req-2"]["passed"] is True
    assert acceptance["roundtable_upgraded_reqs"] == ["req-2"]
    # composite, not naive mean
    assert acceptance["score"] == pytest.approx(0.70, abs=0.01)
    assert acceptance["score"] < 0.99  # ux weight did NOT evaporate
    assert acceptance["status"] == "partial"


@pytest.mark.asyncio
async def test_reverify_recompute_failure_preserves_prior_score(tmp_path):
    """问题A: if the composite recompute raises, keep the prior score
    (defensive — a recompute crash must not corrupt acceptance)."""
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av.config = {"cli_config": {}}
    av.sse = None
    av.workspace = MagicMock(repo_dir=str(tmp_path))
    av._shared_dir = str(tmp_path)
    av._last_api_validation_stats = {}

    acceptance = {
        "score": 0.42,
        "status": "failed",
        "user_experience": {"score": 90},
        "per_requirement": {
            "req-1": {"passed": False, "score": 0.0, "description": "x"},
        },
    }
    issues = [{"requirement_id": "req-1", "agent_id": "agent-A"}]

    fake_mod = _inject_fake_claude_runner('{"verdict":"pass"}')
    with patch.dict(sys.modules, {"claude_runner": fake_mod}), \
            patch.object(
                AcceptanceValidator, "_recalculate_score",
                side_effect=RuntimeError("boom")):
        await av._reverify_after_roundtable(acceptance, issues)

    # prior score preserved despite recompute crash
    assert acceptance["score"] == 0.42


@pytest.mark.asyncio
async def test_dispatch_swallows_reverify_exceptions():
    """`_reverify_after_roundtable` 抛异常时, _dispatch 必须 silent
    swallow (logger.warning + 不抛). 否则一次 LLM 抖动会破坏整轮 roundtable."""
    from orchestration._acceptance import AcceptanceValidator

    av = AcceptanceValidator.__new__(AcceptanceValidator)
    av._agent_instances = {"agent-A": MagicMock()}
    av._reverify_after_roundtable = AsyncMock(side_effect=RuntimeError("boom"))

    # 不应抛
    await av._dispatch_reverify_after_roundtable(
        {"per_requirement": {}},
        [{"requirement_id": "r", "agent_id": "agent-A"}],
    )
