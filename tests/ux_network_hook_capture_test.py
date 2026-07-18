"""P2: UX network analysis from the MCP-Hook capture pipeline.

``_analyze_ux_network`` historically parsed the acceptance LLM's
re-transcription of the Playwright network log (``NETWORK:`` lines in the
report), which the LLM frequently drops or reformats.  The MCP-Hook writes
the raw ``browser_network_requests`` tool response to ``/tmp/mcp-hook.log``;
when present it is a structured source preferred over the report regex.

Constraint (reported honestly): ClaudeRunner's ``tool_history`` entries
only carry name/desc/turn/elapsed — NOT the tool result body — so the raw
network return is read from the MCP-Hook log, not tool_history.  Hook
payloads are truncated to 500 chars upstream, so long request lists are
partially captured.
"""
from orchestration._acceptance import (
    _analyze_ux_network,
    _extract_network_from_hook_log,
)


_CONTRACTS = [{"path": "/api/courses"}, {"path": "/api/health"}]


def test_hook_log_extraction(tmp_path):
    log = tmp_path / "mcp-hook.log"
    log.write_text(
        "[MCP-Hook] mcp__playwright__browser_navigate → ok\n"
        "[MCP-Hook] mcp__playwright__browser_network_requests → "
        "[GET] http://localhost:3000/api/courses => [200]\n"
        "[MCP-Hook] mcp__playwright__browser_click → ok\n"
        "[MCP-Hook] mcp__playwright__browser_network_requests → "
        "[GET] http://localhost:3000/api/missing => [404]\n",
        encoding="utf-8",
    )
    out = _extract_network_from_hook_log(str(log))
    assert "/api/courses => [200]" in out
    assert "/api/missing => [404]" in out
    # navigate/click lines are excluded.
    assert "browser_navigate" not in out


def test_missing_log_returns_empty():
    assert _extract_network_from_hook_log("/no/such/path.log") == ""


def test_analyze_prefers_hook_over_report():
    # report has NO parseable NETWORK lines (LLM dropped them)...
    report = "验收过程一切正常,已检查网络请求。"
    # ...but the hook captured the raw playwright returns.
    hook_text = (
        "[GET] http://localhost:3000/api/courses => [200]\n"
        "[GET] http://localhost:3000/api/health => [200]\n"
    )
    net = _analyze_ux_network(report, _CONTRACTS, hook_network_text=hook_text)
    assert net["captured_at_all"] is True
    assert net["captured_from"] == "mcp_hook"
    assert net["total"] == 2
    assert net["hit"] == 2


def test_analyze_falls_back_to_report_when_no_hook():
    report = (
        "网络检查结果:\n"
        "NETWORK: GET /api/courses → 200\n"
        "NETWORK: GET /api/other → 500\n"
    )
    net = _analyze_ux_network(report, _CONTRACTS, hook_network_text="")
    assert net["captured_from"] == "report"
    assert net["total"] == 2
    assert net["hit"] == 1


def test_analyze_hook_detects_mock():
    hook_text = "[GET] http://localhost:3000/mock/api/courses => [200]\n"
    net = _analyze_ux_network("", _CONTRACTS, hook_network_text=hook_text)
    assert net["mock"] == 1
