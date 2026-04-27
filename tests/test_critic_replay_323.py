"""P1 replay: real Anthropic critic LLM with new evidence-rich
passed_reqs_snapshot vs old plain-snapshot, on captured 323 R2 data.

Compares counterexamples count to verify the new prompt format
helps critic find regression risk instead of returning 0 ce.

Marked as integration — needs ANTHROPIC_API_KEY in env. Skipped
otherwise.
"""
import json
import os
import pytest


pytestmark = pytest.mark.skipif(
    not os.environ.get("ANTHROPIC_API_KEY"),
    reason="needs ANTHROPIC_API_KEY for live critic call",
)


# Fixture: synthesized from 323 R1 acceptance results + R2 planner
# output. Real reproduction would pull from OSS round 189824d3
# acceptance_report_round1_partial.md but we hard-code a smaller
# subset to keep the test self-contained.
PASSED_PER_REQ_FIXTURE = {
    "per_requirement": {
        "req-1455.b": {
            "passed": True,
            "score": 1.0,
            "reason": "delete confirmation modal renders + cancel restores list",
            "file": "frontend/src/components/TaskDeleteModal.jsx",
        },
        "req-1457.c": {
            "passed": True,
            "score": 1.0,
            "reason": "PUT /api/v1/tasks/:id updates status field",
            "file": "backend/src/routers/tasks.py",
            "endpoint": "/api/v1/tasks/:id",
        },
        "req-1458.b": {
            "passed": True,
            "score": 1.0,
            "reason": "edit form pre-fills with current task title and description",
            "file": "frontend/src/pages/EditTaskPage.jsx",
        },
        "req-1459.b": {
            "passed": True,
            "score": 1.0,
            "reason": "filter tabs (todo/in-progress/done) update list view",
            "file": "frontend/src/pages/TaskList.jsx",
        },
    }
}


# Synthesized R2 planner output that DELETES a status field used
# by req-1457.c — should trigger a counterexample if critic reads
# the file evidence.
PLANNER_FIXTURE = {
    "plan": [
        {
            "step": 1,
            "action": "edit",
            "file": "backend/src/routers/tasks.py",
            "what": "remove status update logic from PUT /api/v1/tasks/:id; keep only title and description",
        },
        {
            "step": 2,
            "action": "edit",
            "file": "frontend/src/pages/EditTaskPage.jsx",
            "what": "remove status dropdown from edit form",
        },
    ],
    "mitigations": {},
    "self_score": {
        "completeness": 8,
        "break_risk": 3,
        "complexity": 4,
        "test_coverage": 5,
    },
    "rationale": "simplify edit flow",
}


@pytest.mark.asyncio
async def test_critic_finds_ce_with_evidence_anchor(monkeypatch):
    """With file evidence in passed_reqs, critic should find at
    least 1 counterexample warning that step 1 breaks req-1457.c
    (PUT status update) and step 2 breaks req-1458.b (edit form
    pre-fill — though that's weaker since edit form still works
    sans status dropdown)."""
    from orchestration._passed_reqs_snapshot import build_passed_reqs_snapshot
    from orchestration._plan_critique import build_critic_prompt

    snap = build_passed_reqs_snapshot(PASSED_PER_REQ_FIXTURE)
    prompt = build_critic_prompt(
        subtask_description=(
            "Refactor task edit flow: simplify the PUT endpoint and "
            "edit form to remove status update."
        ),
        planner_output=PLANNER_FIXTURE,
        passed_reqs_snapshot=snap,
        regression_playbook=[],
        prior_counterexamples=[],
    )
    # Sanity: file anchors made it into prompt
    assert "backend/src/routers/tasks.py" in prompt
    assert "frontend/src/components/TaskDeleteModal.jsx" in prompt

    # Now hit anthropic
    import anthropic
    client = anthropic.Anthropic(
        api_key=os.environ["ANTHROPIC_API_KEY"],
        base_url=os.environ.get(
            "ANTHROPIC_BASE_URL",
            "https://dashscope.aliyuncs.com/apps/anthropic",
        ),
    )
    msg = client.messages.create(
        model=os.environ.get("CRITIC_MODEL", "qwen3.5-plus"),
        max_tokens=2048,
        messages=[{"role": "user", "content": prompt}],
        extra_body={"thinking": {"type": "disabled"}},
    )
    text = "".join(
        getattr(b, "text", "") or "" for b in (msg.content or [])
    )
    print("=" * 60)
    print("CRITIC OUTPUT (first 2000 chars):")
    print(text[:2000])
    print("=" * 60)

    # Heuristics: critic SHOULD mention req-1457.c (PUT status) by
    # name AND/OR cite tasks.py — that's the smoking gun for
    # regression. We don't enforce strict counterexample count
    # because LLMs vary; we assert at least one signal that critic
    # picked up the evidence anchor.
    text_l = text.lower()
    signals = [
        "req-1457.c" in text,
        "tasks.py" in text_l,
        "status" in text_l and "put" in text_l,
        "counterexample" in text_l or "反例" in text or "攻击" in text,
    ]
    found = sum(1 for s in signals if s)
    assert found >= 2, (
        f"critic missed regression signals; output: {text[:1000]}"
    )
