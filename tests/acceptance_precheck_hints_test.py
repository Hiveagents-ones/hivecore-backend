"""v109 E — unit tests for PreCheck hints injection into acceptance prompts."""

from orchestration._acceptance import _format_precheck_hints


def test_empty_hints_returns_empty_string():
    """Both stashes empty → no block appended to prompts."""
    assert _format_precheck_hints([], []) == ""
    assert _format_precheck_hints(None, None) == ""


def test_drift_only_appended():
    """Drift entries render under a heading; each message is present."""
    drift = [
        {"message": "frontend calls /api/v1/downloads but not declared"},
        {"message": "frontend calls /api/v1/installs but not declared"},
        {"message": "frontend calls /api/v1/shares but not declared"},
    ]
    block = _format_precheck_hints(drift, [])
    assert "contract drift" in block or "未声明" in block
    for d in drift:
        assert d["message"] in block


def test_api_errors_only_appended():
    """api_unreachable entries render under a heading; message present."""
    api_errs = [
        {"message": "API GET /api/v1/foo 在 backend:8080 返回错误"},
    ]
    block = _format_precheck_hints([], api_errs)
    assert "api_unreachable" in block or "路由返回错误" in block
    assert api_errs[0]["message"] in block


def test_both_appended_with_cap_20():
    """Cap each list at 20 entries to protect LLM context size."""
    drift = [{"message": f"drift-{i}"} for i in range(25)]
    api_errs = [{"message": f"err-{i}"} for i in range(25)]
    block = _format_precheck_hints(drift, api_errs)
    assert block.count("drift-") == 20, (
        f"expected 20 drift lines, got {block.count('drift-')}"
    )
    assert block.count("err-") == 20, (
        f"expected 20 err lines, got {block.count('err-')}"
    )


def test_hint_block_has_scoring_directive():
    """Block must tell the LLM to mark failed and emit action_items."""
    drift = [{"message": "x"}]
    block = _format_precheck_hints(drift, [])
    assert "failed" in block
    assert "action_items" in block


def test_format_helper_accepts_missing_message_key():
    """Graceful fallback when entry has no 'message' key."""
    # entry without "message" should not crash; helper stringifies it
    block = _format_precheck_hints(
        [{"type": "contract_drift", "path": "/api/foo"}], [],
    )
    assert block  # non-empty
    # Either the dict is str()'d or something representative is there
    assert "/api/foo" in block or "contract_drift" in block


def test_format_helper_accepts_bare_string_entry():
    """Some earlier code path may stash strings instead of dicts."""
    block = _format_precheck_hints(["raw drift message"], [])
    assert "raw drift message" in block


def test_env_issues_directive_mentions_service_unreachable():
    """When only env_issues are present, trailer must explicitly
    address service-unreachable scoring, not generic code-bug text."""
    env = [{"message": "服务 backend 在端口 8000 不可达"}]
    block = _format_precheck_hints([], [], env_issues=env)
    assert "服务不可达" in block or "无法实际验证" in block, (
        f"env-only trailer missing service-unreachable directive: {block}"
    )
    assert "failed" in block
    # must NOT contradict by saying "不是环境问题" when env_issues present
    assert "不是环境问题" not in block, (
        "env-only trailer contradicts heading"
    )


def test_both_env_and_code_directives_present():
    """When env and code both present, both directives must render."""
    drift = [{"message": "drift-x"}]
    env = [{"message": "env-x"}]
    block = _format_precheck_hints(drift, [], env_issues=env)
    assert "环境问题" in block and "服务不可达" in block
    assert "code 层 bug" in block or "drift" in block
