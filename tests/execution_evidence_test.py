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
