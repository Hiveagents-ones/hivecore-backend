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


# ── expected_status aware error counting ────────────────────────────

def test_negative_test_expected_404_not_counted():
    # DELETE a missing id: expect 404, got 404 → NOT an error.
    report = (
        "```api_results\n"
        '[{"method":"DELETE","url":"/api/courses/999",'
        '"status":404,"expected_status":404}]\n'
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["total"] == 1
    assert stats["errors_404_500"] == 0


def test_expected_200_got_500_is_error():
    report = (
        "```api_results\n"
        '[{"method":"GET","url":"/api/courses",'
        '"status":500,"expected_status":200}]\n'
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["errors_404_500"] == 1


def test_expected_200_got_204_not_error_2xx_family():
    report = (
        "```api_results\n"
        '[{"method":"POST","url":"/api/logout",'
        '"status":204,"expected_status":200}]\n'
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["errors_404_500"] == 0


def test_missing_expected_status_falls_back_to_legacy_rule():
    # No expected_status → status>=400 counts as error (backward compat).
    report = (
        "```api_results\n"
        "[\n"
        '  {"method":"GET","url":"/a","status":200},\n'
        '  {"method":"GET","url":"/b","status":404}\n'
        "]\n"
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["total"] == 2
    assert stats["errors_404_500"] == 1


def test_d8f3_scenario_all_negative_tests_expected():
    # d8f3c37a R3 reality: 20 calls, 10 negative tests whose 4xx were all
    # expected → errors must be 0, not 10.
    entries = []
    for i in range(10):
        entries.append(
            {"method": "GET", "url": f"/api/ok/{i}",
             "status": 200, "expected_status": 200}
        )
    for i in range(10):
        entries.append(
            {"method": "DELETE", "url": f"/api/missing/{i}",
             "status": 404, "expected_status": 404}
        )
    import json as _json
    report = "```api_results\n" + _json.dumps(entries) + "\n```\n"
    stats = _parse_api_results_block(report)
    assert stats["total"] == 20
    assert stats["errors_404_500"] == 0


def test_mixed_expected_and_unexpected():
    report = (
        "```api_results\n"
        "[\n"
        '  {"method":"GET","url":"/ok","status":200,"expected_status":200},\n'
        '  {"method":"DELETE","url":"/miss","status":404,"expected_status":404},\n'
        '  {"method":"GET","url":"/broke","status":500,"expected_status":200},\n'
        '  {"method":"POST","url":"/bad","status":500,"expected_status":400}\n'
        "]\n"
        "```\n"
    )
    stats = _parse_api_results_block(report)
    assert stats["total"] == 4
    # /broke (500 vs 200) and /bad (500 vs 400) are errors; the two
    # expected ones are not.
    assert stats["errors_404_500"] == 2
