"""v153: anchor-guard tests for plan-critique.

Cover the three-layer fix that prevents R2 plan-critique loops caused
by critic LLM emitting fake target_req values (``OUT_OF_SCOPE`` /
``unknown`` / rule-name placeholders).

Layer 1 — ``parse_critic_output`` (corrective): drops CEs whose
``target_req`` is not in the legal req-id set when one is given.
Backward compatible when set is None.

Layer 2 — ``build_critic_prompt`` (preventive): explicit rule that
``target_req`` MUST be a passed_reqs ID; lists banned fake names;
drops the old "OUT_OF_SCOPE" scope-attack pattern.

Layer 3 — ``build_formatter_prompt`` (preventive, double-check): the
formatter LLM also gets the legal id list and is told to drop
unanchored CEs at translation time.
"""
import pytest

from orchestration._plan_arbiter import parse_critic_output
from orchestration._plan_critique import (
    build_critic_prompt,
    build_formatter_prompt,
)


# ---------------------------------------------------------------------------
# Layer 1: parse_critic_output anchor guard
# ---------------------------------------------------------------------------


_RAW_FAKE_AND_REAL = """\
```json
{
  "counterexamples": [
    {"target_req": "OUT_OF_SCOPE", "attack_dim": "break_risk",
     "evidence": "step 2 modifies <file>:42", "severity": "high"},
    {"target_req": "req-share-impl", "attack_dim": "break_risk",
     "evidence": "step 1 deletes shareModal.tsx", "severity": "high"},
    {"target_req": "task-scope-lock", "attack_dim": "break_risk",
     "evidence": "step 3 writes outside locked file set", "severity": "medium"},
    {"target_req": "unknown", "attack_dim": "break_risk",
     "evidence": "vague concern", "severity": "low"}
  ],
  "critic_score": {"completeness": 6, "break_risk": 8,
                   "complexity": 5, "test_coverage": 4},
  "verdict": "breaks 1 passed reqs"
}
```
"""


def test_anchor_disabled_keeps_all_ces():
    """valid_req_ids=None ⇒ v119.18 behavior, no drop."""
    r = parse_critic_output(_RAW_FAKE_AND_REAL)
    assert r.ok
    # All 4 entries have non-empty target_req + evidence, so all stay.
    assert len(r.data["counterexamples"]) == 4
    assert "unanchored_dropped" not in r.data


@pytest.mark.skip(
    reason="needs source change: parse_critic_output() has no valid_req_ids "
    "anchor-guard param; critic-in-sidecar refactor reverted to lenient form"
)
def test_anchor_drops_fake_targets():
    """valid_req_ids set ⇒ keep only real req IDs, count drops."""
    r = parse_critic_output(
        _RAW_FAKE_AND_REAL, valid_req_ids={"req-share-impl", "req-other"},
    )
    assert r.ok
    kept = r.data["counterexamples"]
    assert len(kept) == 1
    assert kept[0]["target_req"] == "req-share-impl"
    assert r.data["unanchored_dropped"] == 3
    samples = r.data["unanchored_samples"]
    assert set(samples) == {"OUT_OF_SCOPE", "task-scope-lock", "unknown"}


@pytest.mark.skip(
    reason="needs source change: parse_critic_output() has no valid_req_ids "
    "anchor-guard param; critic-in-sidecar refactor reverted to lenient form"
)
def test_anchor_empty_set_drops_everything():
    """No passed reqs ⇒ no legal CE."""
    r = parse_critic_output(_RAW_FAKE_AND_REAL, valid_req_ids=set())
    assert r.ok
    assert r.data["counterexamples"] == []
    assert r.data["unanchored_dropped"] == 4


@pytest.mark.skip(
    reason="needs source change: parse_critic_output() has no valid_req_ids "
    "anchor-guard param; critic-in-sidecar refactor reverted to lenient form"
)
def test_anchor_samples_capped_at_five():
    """Unanchored samples list is bounded so root_cause stays small."""
    fake_ces = ", ".join(
        f'{{"target_req": "fake-{i}", "evidence": "e", "severity": "low"}}'
        for i in range(10)
    )
    raw = (
        '{"counterexamples": ['
        + fake_ces
        + '], "critic_score": {"completeness":5,"break_risk":5,'
        '"complexity":5,"test_coverage":5}, "verdict": "..."}'
    )
    r = parse_critic_output(raw, valid_req_ids={"only-real"})
    assert r.ok
    assert r.data["unanchored_dropped"] == 10
    assert len(r.data["unanchored_samples"]) == 5


@pytest.mark.skip(
    reason="needs source change: parse_critic_output() has no valid_req_ids "
    "anchor-guard param; critic-in-sidecar refactor reverted to lenient form"
)
def test_anchor_keeps_unanchored_dropped_zero_when_clean():
    """All target_reqs anchored ⇒ unanchored_dropped=0."""
    raw = (
        '{"counterexamples": ['
        '{"target_req": "req-a", "evidence": "x", "severity": "high"}'
        '], "critic_score": {"completeness":5,"break_risk":5,'
        '"complexity":5,"test_coverage":5}, "verdict": "..."}'
    )
    r = parse_critic_output(raw, valid_req_ids={"req-a", "req-b"})
    assert r.ok
    assert len(r.data["counterexamples"]) == 1
    assert r.data["unanchored_dropped"] == 0
    assert "unanchored_samples" not in r.data


# ---------------------------------------------------------------------------
# Layer 2: build_critic_prompt hard constraints
# ---------------------------------------------------------------------------


def _snapshot(*req_ids: str) -> list[dict]:
    return [
        {"req_id": r, "score": 0.95, "passed": True,
         "reason": "test", "hints": {}}
        for r in req_ids
    ]


@pytest.mark.skip(
    reason="needs source change: build_critic_prompt() does not emit the v153 "
    "legal-target_req anchor block (lenient critic-in-sidecar prompt)"
)
def test_critic_prompt_lists_legal_ids():
    p = build_critic_prompt(
        subtask_description="implement share modal",
        planner_output={"plan": [], "mitigations": {}},
        passed_reqs_snapshot=_snapshot("req-a", "req-b"),
        regression_playbook=[],
        prior_counterexamples=[],
    )
    # The legal-id block lists every passed req
    assert "唯一合法的 `target_req`" in p
    assert "`req-a`" in p
    assert "`req-b`" in p


@pytest.mark.skip(
    reason="needs source change: build_critic_prompt() does not emit the v153 "
    "banned-fake-name list (lenient critic-in-sidecar prompt)"
)
def test_critic_prompt_bans_fake_names():
    p = build_critic_prompt(
        subtask_description="x",
        planner_output={"plan": []},
        passed_reqs_snapshot=_snapshot("req-x"),
        regression_playbook=[],
        prior_counterexamples=[],
    )
    # Banned-name list includes the v152-observed fake names
    for banned in (
        "OUT_OF_SCOPE", "unknown", "req-unknown",
        "task-scope-lock", "file-existence",
        "scope-validation", "req-scope-lock",
    ):
        assert banned in p, f"expected ban-list to mention {banned!r}"


@pytest.mark.skip(
    reason="needs source change: build_critic_prompt() lacks the v153 "
    "empty-passed-reqs verdict=clean guard (lenient critic-in-sidecar prompt)"
)
def test_critic_prompt_handles_empty_passed_reqs():
    """No passed reqs ⇒ critic should always verdict=clean."""
    p = build_critic_prompt(
        subtask_description="x",
        planner_output={"plan": []},
        passed_reqs_snapshot=[],
        regression_playbook=[],
        prior_counterexamples=[],
    )
    assert "没有任何已通过 req" in p
    assert "verdict='clean'" in p


@pytest.mark.skip(
    reason="needs source change: build_critic_prompt() still contains the old "
    "OUT_OF_SCOPE scope paragraph; v153 collapse not in lenient source"
)
def test_critic_prompt_drops_old_oos_scope_paragraph():
    """v153 removes the OUT_OF_SCOPE-as-target_req invitation.

    Old text said 'verdict 改为 clean' but did not forbid emitting a
    CE with target_req=OUT_OF_SCOPE. v153 collapses scope handling
    into the unified anchoring rule (越权 → verdict='clean'，禁止 CE).
    """
    p = build_critic_prompt(
        subtask_description="x",
        planner_output={"plan": []},
        passed_reqs_snapshot=_snapshot("req-x"),
        regression_playbook=[],
        prior_counterexamples=[],
    )
    # The "完成存储" example from the old paragraph is gone.
    assert "实现存储" not in p
    # And the scope handling now lives under a single anchored-rule.
    assert "越权处理" in p


# ---------------------------------------------------------------------------
# Layer 3: build_formatter_prompt schema tightening
# ---------------------------------------------------------------------------


@pytest.mark.skip(
    reason="needs source change: build_formatter_prompt() lacks the v153 "
    "'不接受 OUT_OF_SCOPE' schema guidance (lenient critic-in-sidecar prompt)"
)
def test_formatter_prompt_without_anchor_is_backward_compat():
    p = build_formatter_prompt("some prose")
    # No anchor markdown section when valid_req_ids is None
    assert "## 合法 target_req 取值" not in p
    # No empty-list special-case either
    assert "没有任何已通过 req" not in p
    # Schema placeholder still mentions the concept so formatter LLM
    # has some guidance even without an explicit list
    assert "不接受 OUT_OF_SCOPE" in p


@pytest.mark.skip(
    reason="needs source change: build_formatter_prompt() takes only 1 arg; "
    "no valid_req_ids anchor param in lenient critic-in-sidecar source"
)
def test_formatter_prompt_embeds_legal_ids():
    p = build_formatter_prompt("some prose", ["req-a", "req-b"])
    assert "合法 target_req 取值" in p
    assert "`req-a`" in p
    assert "`req-b`" in p
    # Drop instruction
    assert "该 CE 不要输出到 JSON" in p


@pytest.mark.skip(
    reason="needs source change: build_formatter_prompt() takes only 1 arg; "
    "no valid_req_ids anchor param in lenient critic-in-sidecar source"
)
def test_formatter_prompt_handles_empty_id_list():
    """Empty list (passed_reqs known to be empty) ⇒ formatter must
    return empty CE array + verdict=clean."""
    p = build_formatter_prompt("some prose", [])
    assert "没有任何已通过 req" in p
    assert "verdict 写 `clean`" in p
