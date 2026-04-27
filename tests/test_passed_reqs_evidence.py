"""P1 tests: passed_reqs_snapshot now exposes file evidence to critic.

The acceptance per_requirement schema includes a `file` field
(set in _acceptance.py:2074-2080 from rdata.get('file')). The
old build_passed_reqs_snapshot only pulled hints from a fixed
key list (endpoint/files/selectors/curl/test_commands) so single
file_hint values stayed buried in untouched fields. This test
verifies the new builder surfaces `file` to critic.
"""
from orchestration._passed_reqs_snapshot import build_passed_reqs_snapshot


def test_passed_req_with_file_includes_evidence():
    acceptance = {
        "per_requirement": {
            "req-1456.b": {
                "passed": True,
                "score": 0.95,
                "reason": "selector verified working",
                "file": "src/components/StatusSelector.tsx",
            },
            "req-1457.c": {
                "passed": True,
                "score": 1.0,
                "reason": "endpoint returns 200",
                "endpoint": "/api/v1/tasks",
                "file": "src/api/tasks.routes.ts",
            },
            "req-1458.b": {
                "passed": False,
                "score": 0.0,
                "reason": "missing batch delete UI",
            },
        }
    }
    snap = build_passed_reqs_snapshot(acceptance)
    # Only passed reqs included
    assert len(snap) == 2
    by_id = {e["req_id"]: e for e in snap}
    # Each passed entry exposes `file` (top-level convenience field
    # for critic prompt) AND keeps it inside hints dict.
    assert by_id["req-1456.b"]["file"] == "src/components/StatusSelector.tsx"
    assert by_id["req-1456.b"]["hints"]["file"] == "src/components/StatusSelector.tsx"
    assert by_id["req-1457.c"]["file"] == "src/api/tasks.routes.ts"
    assert by_id["req-1457.c"]["hints"]["endpoint"] == "/api/v1/tasks"


def test_passed_req_without_file_omits_field():
    """Reqs without file_hint should not have empty `file` field
    polluting the snapshot — render keeps the entry compact."""
    acceptance = {
        "per_requirement": {
            "req-x": {"passed": True, "score": 1.0, "reason": "ok"},
        }
    }
    snap = build_passed_reqs_snapshot(acceptance)
    assert len(snap) == 1
    # No `file` key at all (or empty string), but `req_id`/`reason`/`hints` still set
    assert snap[0]["req_id"] == "req-x"
    assert snap[0]["reason"] == "ok"
    assert snap[0].get("file", "") == ""


def test_critic_prompt_renders_file_evidence_explicitly():
    """build_critic_prompt should put `file` as a visible anchor
    (e.g. `证据: src/foo.ts`) NOT bury it inside `hints={...}` repr."""
    from orchestration._plan_critique import build_critic_prompt
    snap = [
        {
            "req_id": "req-1",
            "reason": "selector works",
            "file": "src/Foo.tsx",
            "hints": {"file": "src/Foo.tsx"},
        },
        {
            "req_id": "req-2",
            "reason": "endpoint returns 200",
            "file": "src/api/bar.routes.ts",
            "hints": {"file": "src/api/bar.routes.ts", "endpoint": "/api/bar"},
        },
    ]
    prompt = build_critic_prompt(
        subtask_description="add new feature",
        planner_output={"plan": [{"step": 1, "file": "src/Other.tsx", "what": "edit"}]},
        passed_reqs_snapshot=snap,
        regression_playbook=[],
        prior_counterexamples=[],
    )
    # File evidence must appear visibly in the rendered prompt
    assert "src/Foo.tsx" in prompt
    assert "src/api/bar.routes.ts" in prompt
    # Should be in passed-reqs section (the "已通过的 requirements" block),
    # not buried in raw planner JSON dump.
    passed_section = prompt.split("已通过的 requirements")[1].split("回归模式")[0]
    assert "req-1" in passed_section
    assert "src/Foo.tsx" in passed_section
    assert "req-2" in passed_section
    assert "src/api/bar.routes.ts" in passed_section


def test_empty_acceptance_returns_empty_list():
    assert build_passed_reqs_snapshot(None) == []
    assert build_passed_reqs_snapshot({}) == []
    assert build_passed_reqs_snapshot({"per_requirement": {}}) == []
