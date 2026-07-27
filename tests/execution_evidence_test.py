"""Tests for P4 execution-evidence mechanical verification.

Covers evidence loading (shape defense), the binary verifiers (http via
a local HTTP server, command via shell exit codes), the chunk-critic
prompt block, and the "unverifiable claim fails" rule.
"""

import http.server
import json
import os
import threading

import pytest


def _validator_with_shared(tmp_path):
    """Build a bare validator carrying only what the evidence path needs."""
    from orchestration._acceptance import AcceptanceValidator

    v = AcceptanceValidator.__new__(AcceptanceValidator)
    v._shared_dir = str(tmp_path)
    return v


def _write_evidence(tmp_path, actions):
    path = os.path.join(str(tmp_path), "execution_evidence.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"version": "v1", "actions": actions}, fh,
                  ensure_ascii=False)
    return path


# ---------------------------------------------------------------------------
# Loading / shape defense
# ---------------------------------------------------------------------------

def test_load_missing_file_returns_empty(tmp_path):
    v = _validator_with_shared(tmp_path)
    assert v._load_execution_evidence() == []


def test_load_filters_malformed_entries(tmp_path):
    v = _validator_with_shared(tmp_path)
    _write_evidence(tmp_path, [
        {"req_id": "req-1", "action": "ok"},
        "not-a-dict",
        {"action": "missing req_id"},
        None,
    ])
    loaded = v._load_execution_evidence()
    assert len(loaded) == 1
    assert loaded[0]["req_id"] == "req-1"


def test_load_survives_corrupt_json(tmp_path):
    v = _validator_with_shared(tmp_path)
    path = os.path.join(str(tmp_path), "execution_evidence.json")
    with open(path, "w") as fh:
        fh.write("{broken json")
    assert v._load_execution_evidence() == []


# ---------------------------------------------------------------------------
# Verification — command type
# ---------------------------------------------------------------------------

def test_command_verify_pass_and_fail(tmp_path):
    v = _validator_with_shared(tmp_path)
    _write_evidence(tmp_path, [
        {"req_id": "req-1", "action": "创建标记文件",
         "verify": {"type": "command", "cmd": "true"}},
        {"req_id": "req-2", "action": "必然失败的动作",
         "verify": {"type": "command", "cmd": "false"}},
    ])
    report = v._verify_execution_evidence()
    assert report["req-1"][0]["passed"] is True
    assert report["req-2"][0]["passed"] is False
    assert "exit 1" in report["req-2"][0]["detail"]


def test_missing_verify_clause_fails(tmp_path):
    """Unverifiable claims are not evidence — they fail."""
    v = _validator_with_shared(tmp_path)
    _write_evidence(tmp_path, [
        {"req_id": "req-1", "action": "宣称做了但没有 verify"},
        {"req_id": "req-2", "action": "verify 类型未知",
         "verify": {"type": "telepathy"}},
    ])
    report = v._verify_execution_evidence()
    assert report["req-1"][0]["passed"] is False
    assert report["req-2"][0]["passed"] is False


# ---------------------------------------------------------------------------
# Verification — http type (real local server)
# ---------------------------------------------------------------------------

class _Handler(http.server.BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/promo":
            body = "<html>全场八折 限时优惠</html>".encode("utf-8")
            self.send_response(200)
        else:
            body = b"not found"
            self.send_response(404)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass


@pytest.fixture()
def local_server():
    server = http.server.HTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_http_verify_contains_pass(tmp_path, local_server):
    v = _validator_with_shared(tmp_path)
    _write_evidence(tmp_path, [
        {"req_id": "req-1", "action": "上线限时优惠公告",
         "verify": {"type": "http", "url": f"{local_server}/promo",
                    "expect_contains": "全场八折"}},
    ])
    report = v._verify_execution_evidence()
    assert report["req-1"][0]["passed"] is True


def test_http_verify_missing_text_fails(tmp_path, local_server):
    v = _validator_with_shared(tmp_path)
    _write_evidence(tmp_path, [
        {"req_id": "req-1", "action": "公告文案错误",
         "verify": {"type": "http", "url": f"{local_server}/promo",
                    "expect_contains": "全场五折"}},
    ])
    report = v._verify_execution_evidence()
    assert report["req-1"][0]["passed"] is False
    assert "missing" in report["req-1"][0]["detail"]


def test_http_verify_404_fails_unless_expected(tmp_path, local_server):
    v = _validator_with_shared(tmp_path)
    _write_evidence(tmp_path, [
        {"req_id": "req-1", "action": "页面不存在",
         "verify": {"type": "http", "url": f"{local_server}/gone"}},
        {"req_id": "req-2", "action": "显式期待 404（下线验证）",
         "verify": {"type": "http", "url": f"{local_server}/gone",
                    "expect_status": "404"}},
    ])
    report = v._verify_execution_evidence()
    assert report["req-1"][0]["passed"] is False
    assert report["req-2"][0]["passed"] is True


# ---------------------------------------------------------------------------
# Prompt block
# ---------------------------------------------------------------------------

def test_prompt_block_empty_without_evidence(tmp_path):
    v = _validator_with_shared(tmp_path)
    v._execution_evidence_report = {}
    assert v._format_execution_evidence_block() == ""


def test_prompt_block_renders_verdicts(tmp_path):
    v = _validator_with_shared(tmp_path)
    v._execution_evidence_report = {
        "req-1": [{"action": "上线公告", "passed": True,
                   "detail": "GET http://x -> 200"}],
        "req-2": [{"action": "发布失败", "passed": False,
                   "detail": "GET http://y -> 404"}],
    }
    block = v._format_execution_evidence_block()
    assert "req-1" in block and "全部动作验证通过" in block
    assert "req-2" in block and "存在验证失败的动作" in block
    assert "动作无可验证证据" in block  # the no-evidence rule text


def test_agent_rules_mention_evidence_contract():
    from orchestration.container_orchestrator import _TASK_RULES_RECAP
    assert "execution_evidence.json" in _TASK_RULES_RECAP
    assert "req_id" in _TASK_RULES_RECAP


# ---------------------------------------------------------------------------
# Confirmation-flow guardrail (project 800 e2e finding)
# ---------------------------------------------------------------------------

def _write_gate_log(tmp_path, entries):
    path = os.path.join(str(tmp_path), "user_gate_log.json")
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(entries, fh, ensure_ascii=False)


def test_confirmation_regex_flags_typical_phrasings(tmp_path):
    v = _validator_with_shared(tmp_path)
    texts = {
        "req-1": "公告条文案在上线前必须使用 request_confirmation 工具向我确认",
        "req-2": "发布前需要用户确认变更摘要",
        "req-3": "经我同意后再修改首页",
        "req-4": "确认后再实施发布",
        "req-5": "做一个菜单展示区(无确认要求)",
    }
    block = v._format_confirmation_flow_block(texts)
    for rid in ("req-1", "req-2", "req-3", "req-4"):
        assert rid in block
    assert "req-5" not in block


def test_confirmation_block_forces_fail_without_gate_log(tmp_path):
    v = _validator_with_shared(tmp_path)
    block = v._format_confirmation_flow_block(
        {"req-1": "上线前必须向我确认文案"},
    )
    assert "无" in block
    assert "passed=false" in block
    assert "request_confirmation" in block


def test_confirmation_block_relaxes_when_user_replied(tmp_path):
    v = _validator_with_shared(tmp_path)
    v.execution_round_id = "round-1"
    _write_gate_log(tmp_path, [
        {"event": "requested", "execution_round_id": "round-1", "request_id": "r1", "question_digest": "q1", "question": "文案OK?"},
        {"event": "replied", "execution_round_id": "round-1", "request_id": "r1", "question_digest": "q1", "answer": "yes"},
    ])
    block = v._format_confirmation_flow_block(
        {"req-1": "上线前必须向我确认文案"},
    )
    assert "用户回复 1 次" in block
    assert "按内容质量正常判定" in block


@pytest.mark.parametrize("entries", [
    [
        {"event": "requested", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1"},
        {"event": "replied", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1", "answer": "no"},
    ],
    [{"event": "replied", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1", "answer": "yes"}],
    [
        {"event": "requested", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1"},
        {"event": "replied", "execution_round_id": "round-b", "request_id": "r1", "question_digest": "q1", "answer": "yes"},
    ],
    [
        {"event": "requested", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1"},
        {"event": "replied", "execution_round_id": "round-a", "request_id": "r2", "question_digest": "q1", "answer": "yes"},
    ],
])
def test_confirmation_stays_unmet_without_matching_yes_pair(tmp_path, entries):
    v = _validator_with_shared(tmp_path)
    v.execution_round_id = "round-a"
    _write_gate_log(tmp_path, entries)
    v._format_confirmation_flow_block({"req-1": "上线前必须向我确认文案"})
    assert v._confirmation_unmet == ["req-1"]


def test_confirmation_relaxes_only_for_matching_yes_pair(tmp_path):
    v = _validator_with_shared(tmp_path)
    v.execution_round_id = "round-a"
    _write_gate_log(tmp_path, [
        {"event": "requested", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1"},
        {"event": "replied", "execution_round_id": "round-a", "request_id": "r1", "question_digest": "q1", "answer": "yes"},
    ])
    v._format_confirmation_flow_block({"req-1": "上线前必须向我确认文案"})
    assert v._confirmation_unmet == []


def test_confirmation_block_empty_without_flagged_reqs(tmp_path):
    v = _validator_with_shared(tmp_path)
    assert v._format_confirmation_flow_block(
        {"req-1": "普通展示需求"},
    ) == ""


def test_gate_log_loader_shape_defense(tmp_path):
    v = _validator_with_shared(tmp_path)
    _write_gate_log(tmp_path, {"not": "a list"})
    assert v._load_user_gate_log() == []


# ---------------------------------------------------------------------------
# Confirmation circuit-breaker in the final verdict (round 800-2)
# ---------------------------------------------------------------------------

def _scoring_validator():
    from unittest.mock import MagicMock
    from orchestration._acceptance import AcceptanceValidator as AV
    v = AV.__new__(AV)
    v.config = {}
    v.task_board = MagicMock(global_tasks={})
    v.requirement = ""
    v._shared_dir = ""
    return v


def _high_scoring_acceptance():
    return {
        "score": 0.98,
        "status": "passed",
        "api_score": 100,
        "per_requirement": {
            f"req-{i}": {"score": 100, "passed": True, "reason": "ok"}
            for i in range(1, 19)
        } | {"req-conf": {"score": 100, "passed": True, "reason": "内容已实现"}},
        "user_experience": {"score": 95},
    }


def test_confirmation_breaker_blocks_passed_verdict():
    """98% overall must NOT ship when a confirmation went missing."""
    v = _scoring_validator()
    v._confirmation_unmet = ["req-conf"]
    acceptance = _high_scoring_acceptance()
    v._recalculate_score(
        acceptance, ux_report="network ok", api_report="ok",
    )
    assert acceptance["status"] != "passed"
    assert acceptance["confirmation_blocked"] == ["req-conf"]
    entry = acceptance["per_requirement"]["req-conf"]
    assert entry["passed"] is False
    assert "request_confirmation" in entry["reason"]


def test_confirmation_breaker_idle_when_confirmed():
    """With the gate satisfied (or no flagged reqs) the verdict is
    untouched."""
    v = _scoring_validator()
    v._confirmation_unmet = []
    acceptance = _high_scoring_acceptance()
    v._recalculate_score(
        acceptance, ux_report="network ok", api_report="ok",
    )
    assert acceptance["status"] == "passed"
    assert "confirmation_blocked" not in acceptance
    assert acceptance["per_requirement"]["req-conf"]["passed"] is True


# ---------------------------------------------------------------------------
# Confirmation broadcast into task descriptions (round 800-3 root cause)
# ---------------------------------------------------------------------------

def test_confirmation_notice_extracts_demanding_lines():
    from orchestration.container_orchestrator import _confirmation_notice_for
    req = (
        "做一个咖啡店官网。\n"
        "把公告文案改为「新品上市」。这是对线上内容的修改,上线前必须使用 "
        "request_confirmation 工具向我展示最终文案,经我确认后再实施。\n"
        "页面要响应式。"
    )
    notice = _confirmation_notice_for(req)
    assert "request_confirmation" in notice
    assert "经我确认后再实施" in notice
    assert "平台强制" in notice
    assert "响应式" not in notice  # only demanding lines are quoted


def test_confirmation_notice_empty_for_plain_requirements():
    from orchestration.container_orchestrator import _confirmation_notice_for
    assert _confirmation_notice_for("做一个博客,支持标签分类") == ""
    assert _confirmation_notice_for("") == ""


def test_rules_recap_broadcasts_notice_to_tasks():
    from orchestration.container_orchestrator import (
        _append_rules_recap, _confirmation_notice_for,
        _confirmation_question_for,
    )
    requirement = "公告改为「七夕限定」,上线前必须向我确认后再实施"
    notice = _confirmation_notice_for(requirement)
    question = _confirmation_question_for(requirement)
    task = {"task_id": "t1", "description": "改公告条组件"}
    out = _append_rules_recap(task, notice, question)
    assert "用户确认要求（平台强制" in out["description"]
    assert "BLOCKING（再次提醒）" in out["description"]
    assert out["metadata"]["user_gate_preflight_required"] == "true"
    assert "七夕限定" in out["metadata"]["user_gate_preflight_question"]
    # Idempotent on re-push.
    again = _append_rules_recap(out, notice, question)
    assert again["description"].count("用户确认要求（平台强制") == 1


def test_rules_recap_unchanged_without_notice():
    from orchestration.container_orchestrator import _append_rules_recap
    task = {"task_id": "t1", "description": "普通任务"}
    out = _append_rules_recap(task, "")
    assert "用户确认要求" not in out["description"]
    assert "user_gate_preflight_required" not in out.get("metadata", {})


def test_confirmation_question_contains_full_requested_change():
    from orchestration.container_orchestrator import _confirmation_question_for

    requirement = (
        "请把文案改为「七夕限定：双人拿铁第二杯半价，仅限本周！」。"
        "在修改前必须使用 request_confirmation 向我确认。"
    )
    question = _confirmation_question_for(requirement)
    assert "七夕限定：双人拿铁第二杯半价，仅限本周！" in question
    assert "确认前不会修改代码" in question
    assert _confirmation_question_for("普通页面优化") == ""


# ---------------------------------------------------------------------------
# user-gate MCP registration (project 800 r1-r4 root cause)
# ---------------------------------------------------------------------------

def test_eci_launcher_injects_agent_id_env():
    """AGENT_ID must reach the sidecar or the confirmation tool vanishes."""
    import inspect
    from orchestration import eci_launcher

    src = inspect.getsource(eci_launcher)
    assert '("AGENT_ID", agent_id)' in src, (
        "AGENT_ID env injection missing — user-gate MCP will not register"
    )


def test_claude_runner_gate_falls_back_to_agent_role():
    """The bundled runner must register user-gate from AGENT_ROLE too."""
    from pathlib import Path

    runner_src = Path(
        "/Users/prayer/yiju/deploy/agent/claude_runner.py"
    ).read_text(encoding="utf-8")
    assert 'os.environ.get("AGENT_ROLE")' in runner_src
    idx = runner_src.index("_ug_agent_id")
    window = runner_src[idx:idx + 400]
    assert "AGENT_ID" in window and "AGENT_ROLE" in window


def test_a2a_executor_carries_injected_confirmation_notice():
    """The push path lives on _A2AExecutor, which has no requirement of
    its own — the notice must be injected, not read via getattr."""
    import inspect
    from orchestration import container_orchestrator as co

    src = inspect.getsource(co)
    # push sites must consume the injected attribute
    assert src.count("self.confirmation_notice, self.confirmation_question") == 2
    # executor declares the attribute
    exec_src = inspect.getsource(co._A2AExecutor)
    assert "self.confirmation_notice = \"\"" in exec_src
    assert "self.confirmation_question = \"\"" in exec_src
    # orchestrator injects it (construction + requirement refresh)
    assert src.count("self.executor.confirmation_notice = ") == 2
    assert src.count("self.executor.confirmation_question = ") == 2
    # and the old silent-noop pattern is gone
    assert 'getattr(self, "requirement", "") or "",\n        )\n        tasks' not in src
