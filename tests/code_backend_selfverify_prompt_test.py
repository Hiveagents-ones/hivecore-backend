"""v109 A — unit tests for code-backend CLAUDE_MD self-verify hard gate."""

from orchestration.agent_templates.code_backend import CLAUDE_MD


def test_claude_md_contains_self_verify_section():
    """CLAUDE_MD must instruct backend agent to self-verify every
    contract path via curl."""
    assert "路由逐条自验证" in CLAUDE_MD, (
        "missing hard-gate heading"
    )
    assert "api_spec.json" in CLAUDE_MD, (
        "must reference the contract file agent should scan"
    )


def test_claude_md_contains_curl_loop():
    """Self-verify must be a concrete jq+curl loop the agent can run.

    The jq expression must handle BOTH list-shape and OpenAPI-shape
    api_spec.json. A silent regression to the old broken
    `.paths[].path` (which matched neither shape) must fail this test.
    """
    assert "jq" in CLAUDE_MD
    assert "type == \"array\"" in CLAUDE_MD, (
        "jq expression must branch on type == \"array\" to handle "
        "both list-shape and OpenAPI-shape api_spec.json"
    )
    assert "http_code" in CLAUDE_MD


def test_claude_md_warns_about_404_5xx():
    """Agent must know that both 404 (not registered) and 5xx
    (handler error) count as failures to fix before delivery."""
    assert "404" in CLAUDE_MD
    assert "5xx" in CLAUDE_MD or "500" in CLAUDE_MD


def test_claude_md_rejects_trust_frontend_trigger():
    """Agent must NOT wait for frontend fetch to discover missing
    routes — self-verify is the delivery bar."""
    assert (
        "不要依赖前端 fetch" in CLAUDE_MD
        or "前端 fetch 触发" in CLAUDE_MD
    )
