"""Unit tests for v106 T4a — UX validator tool-error classification.

A tool error should NOT clamp ux_score to 0.40; only real
user-visible blockers do.
"""

from orchestration._acceptance import AcceptanceValidator


def test_chromium_crash_is_tool_error_not_real_blocker():
    report = "NETWORK: error — browser has been closed"
    assert AcceptanceValidator._ux_has_blocking_issues(report) == []
    assert "browser_crashed" in (
        AcceptanceValidator._ux_tool_errors(report)
    )


def test_playwright_timeout_is_tool_error():
    report = (
        "Navigating /login ... Playwright timeout; "
        "Timeout 30000ms exceeded."
    )
    assert "playwright_timeout" in (
        AcceptanceValidator._ux_tool_errors(report)
    )


def test_mcp_error_is_tool_error():
    report = "mcp__playwright__browser_navigate returned tool error"
    assert "mcp_error" in (
        AcceptanceValidator._ux_tool_errors(report)
    )


def test_session_closed_is_tool_error():
    report = "browser snapshot failed: target closed"
    assert "session_closed" in (
        AcceptanceValidator._ux_tool_errors(report)
    )


def test_connection_refused_is_tool_error():
    report = "net::ERR_CONNECTION_REFUSED at http://localhost:5173"
    assert "dns_refused" in (
        AcceptanceValidator._ux_tool_errors(report)
    )


def test_blank_page_is_real_blocker_not_tool_error():
    report = "访问首页返回空白页，没有任何元素渲染"
    assert AcceptanceValidator._ux_has_blocking_issues(report) != []
    # May or may not list tool errors depending on overlap, but the
    # important assertion is the blocker list is non-empty.


def test_runtime_error_is_real_blocker():
    report = "Uncaught runtime error: ReferenceError: X is not defined"
    assert "页面崩溃" in (
        AcceptanceValidator._ux_has_blocking_issues(report)
    )


def test_empty_report_returns_empty():
    assert AcceptanceValidator._ux_tool_errors("") == []
    assert AcceptanceValidator._ux_has_blocking_issues("") == []


def test_clean_report_returns_empty():
    report = (
        "Navigated to /, found header logo and 4 nav items. "
        "Login form submitted, response 200."
    )
    assert AcceptanceValidator._ux_has_blocking_issues(report) == []
    assert AcceptanceValidator._ux_tool_errors(report) == []
