"""P1: structured per-endpoint api_results block parsing.

The regex-based ``_parse_api_validation_stats`` over-counts narrative
mentions such as "…返回了 500 Internal Server Error" as if they were
endpoint failures.  ``_parse_api_results_block`` reads a fenced
``api_results`` JSON block emitted by the api-validation agent and counts
errors deterministically (status >= 400), bypassing the regex entirely.
When the block is absent, callers fall back to the regex parser.
"""
from orchestration._acceptance import (
    _parse_api_results_block,
    _parse_api_validation_stats,
)


def test_structured_block_ignores_narrative_500():
    report = (
        "测试过程中,登录接口一度返回了 500 Internal Server Error,"
        "后来修复。最终所有端点均正常。\n\n"
        "### 状态码清单\n"
        "API: GET /api/health → 200\n"
        "API: POST /api/auth/login → 200\n\n"
        "```api_results\n"
        '[{"method":"GET","url":"/api/health","status":200},'
        '{"method":"POST","url":"/api/auth/login","status":200}]\n'
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats is not None
    assert stats["total"] == 2
    # narrative "500 Internal Server Error" NOT counted.
    assert stats["errors_404_500"] == 0


def test_structured_block_mixed_error_codes():
    report = (
        "```api_results\n"
        "[\n"
        '  {"method":"GET","url":"/a","status":200},\n'
        '  {"method":"GET","url":"/b","status":412},\n'
        '  {"method":"GET","url":"/c","status":500},\n'
        '  {"method":"GET","url":"/d","status":404}\n'
        "]\n"
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["total"] == 4
    # 412, 500, 404 all >= 400 → 3 errors.
    assert stats["errors_404_500"] == 3
    assert stats["status_codes"][412] == 1


def test_no_block_returns_none_for_regex_fallback():
    report = (
        "### 状态码清单\n"
        "API: GET /api/health → 200\n"
        "API: GET /api/missing → 404\n"
    )
    assert _parse_api_results_block(report) is None
    # regex fallback still works on the same report.
    stats = _parse_api_validation_stats(report)
    assert stats["total"] == 2
    assert stats["errors_404_500"] == 1


def test_malformed_block_returns_none():
    report = "```api_results\nnot json at all\n```\n"
    assert _parse_api_results_block(report) is None


def test_empty_report_returns_none():
    assert _parse_api_results_block("") is None
    assert _parse_api_results_block(None) is None


def test_block_with_non_dict_entries_skipped():
    report = (
        "```api_results\n"
        '["garbage", {"method":"GET","url":"/x","status":503}, 42]\n'
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["total"] == 1
    assert stats["errors_404_500"] == 1
