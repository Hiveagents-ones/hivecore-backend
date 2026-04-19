"""P0.2: priority-based tech-stack override."""
from orchestration.container_orchestrator import (
    _agent_priority,
    _detect_plan_stack,
    _rewrite_plan_stack,
    _resolve_stack_conflict,
)


def test_priority_order():
    assert _agent_priority("code-backend") < _agent_priority(
        "code-frontend")
    assert _agent_priority("code-frontend") < _agent_priority("design")
    assert _agent_priority("design") < _agent_priority("qa")
    # unknown → lowest priority
    assert _agent_priority("random") > _agent_priority("qa")


def test_detect_vue_plan():
    plan = {"subtasks": [
        {"files": ["src/App.vue", "src/router.js"],
         "description": "setup vue-router"},
    ]}
    assert _detect_plan_stack(plan) == "vue"


def test_detect_react_plan():
    plan = {"subtasks": [
        {"files": ["src/App.tsx"],
         "description": "setup react-router-dom"},
    ]}
    assert _detect_plan_stack(plan) == "react"


def test_rewrite_vue_to_react():
    plan = {"subtasks": [
        {"files": ["src/App.vue", "src/router.js"],
         "description": "install vue-router and setup routes"},
    ]}
    out = _rewrite_plan_stack(plan, "vue", "react")
    assert out["subtasks"][0]["files"][0] == "src/App.jsx"
    assert "react-router-dom" in out["subtasks"][0]["description"]
    # original untouched (deepcopy)
    assert plan["subtasks"][0]["files"][0] == "src/App.vue"


def test_resolve_conflict_prefers_high_priority_agent():
    # frontend agent insists Vue, backend agent implies React via
    # its consumer contract — backend is higher priority, so frontend
    # plan gets rewritten to React.
    plans = {
        "agent-fe": {"subtasks": [
            {"files": ["src/App.vue"],
             "description": "use vue-router"},
        ]},
        "agent-be": {"subtasks": [
            {"files": ["backend/index.tsx"],
             "description": "react ssr backend"},
        ]},
    }
    configs = [
        {"agent_id": "agent-fe", "role": "code-frontend"},
        {"agent_id": "agent-be", "role": "code-backend"},
    ]
    out, logs = _resolve_stack_conflict(plans, configs)
    # fe plan must now mention jsx / react-router-dom
    fe_files = out["agent-fe"]["subtasks"][0]["files"][0]
    assert ".jsx" in fe_files
    # log entry recorded
    assert any("Tech stack override" in lg for lg in logs)
    assert any("agent-fe" in lg for lg in logs)


def test_no_conflict_no_changes():
    plans = {
        "agent-fe": {"subtasks": [
            {"files": ["src/App.tsx"], "description": "react"},
        ]},
        "agent-be": {"subtasks": [
            {"files": ["backend/index.tsx"], "description": "react"},
        ]},
    }
    configs = [
        {"agent_id": "agent-fe", "role": "code-frontend"},
        {"agent_id": "agent-be", "role": "code-backend"},
    ]
    out, logs = _resolve_stack_conflict(plans, configs)
    assert logs == []
    assert out == plans
