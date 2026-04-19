"""v107.1 C — unit tests for task-description rules recap."""

from orchestration.container_orchestrator import (
    _append_rules_recap,
    _TASK_RULES_RECAP,
)


def test_appends_recap_to_task():
    t = _append_rules_recap({
        "task_id": "t1",
        "description": "implement login page",
    })
    assert "BLOCKING" in t["description"]
    assert "implement login page" in t["description"]
    # original task_id preserved
    assert t["task_id"] == "t1"


def test_idempotent_on_already_recapped():
    t1 = _append_rules_recap({"description": "x"})
    t2 = _append_rules_recap(t1)
    assert t2["description"].count("BLOCKING（再次提醒）") == 1


def test_handles_missing_description():
    t = _append_rules_recap({"task_id": "t2"})
    assert "BLOCKING" in t["description"]


def test_non_dict_returns_unchanged():
    assert _append_rules_recap("not a dict") == "not a dict"
    assert _append_rules_recap(None) is None


def test_recap_mentions_svc_start():
    assert "svc-start" in _TASK_RULES_RECAP


def test_recap_mentions_no_proc_scan():
    assert "find /proc" in _TASK_RULES_RECAP
    assert "killall" in _TASK_RULES_RECAP


def test_recap_mentions_schema_validation():
    assert "schema" in _TASK_RULES_RECAP.lower() or "zod" in _TASK_RULES_RECAP


def test_does_not_mutate_original():
    orig = {"task_id": "t", "description": "hello"}
    result = _append_rules_recap(orig)
    assert orig["description"] == "hello"  # unchanged
    assert result is not orig


def test_recap_mentions_contract_first():
    from orchestration.container_orchestrator import _TASK_RULES_RECAP
    assert "api_spec.json" in _TASK_RULES_RECAP
    assert ("先 edit" in _TASK_RULES_RECAP) or ("先声明" in _TASK_RULES_RECAP)
