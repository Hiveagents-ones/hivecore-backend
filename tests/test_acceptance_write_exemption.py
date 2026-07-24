"""Acceptance write-test exemption + roundtable short-circuit (round f0398c4c RCA).

Covers two module-level pure functions in ``orchestration._acceptance``:

- ``_filter_acceptance_induced_issues``: UX issues caused by the
  acceptance run's own unrestored write tests (recorded in the
  ``acceptance_writes.json`` ledger) are split out so they cannot drive
  a blocking verdict against the delivery.
- ``_should_short_circuit_roundtable``: when every participating agent
  has been interviewed at least once and produced zero real responses
  (placeholders only, qwen drift), remaining interviews are skipped.
"""
from orchestration._acceptance import (
    _PlaceholderResponse,
    _filter_acceptance_induced_issues,
    _should_short_circuit_roundtable,
    _unrestored_writes,
)


def _issue(evidence="", symptom="", kind="product", page="/"):
    return {
        "page": page,
        "symptom": symptom,
        "kind": kind,
        "evidence": evidence,
    }


# ---------------------------------------------------------------------------
# _unrestored_writes
# ---------------------------------------------------------------------------


def test_unrestored_writes_filters_restored_and_junk():
    writes = [
        {"method": "PUT", "url": "/api/records/1", "restored": True},
        {"method": "PUT", "url": "/api/records/2", "restored": False},
        {"method": "DELETE", "url": "/api/records/3"},  # flag missing
        "not-a-dict",
        42,
    ]
    out = _unrestored_writes(writes)
    assert [w["url"] for w in out] == ["/api/records/2", "/api/records/3"]


def test_unrestored_writes_non_list_input():
    assert _unrestored_writes(None) == []
    assert _unrestored_writes({"url": "/x"}) == []
    assert _unrestored_writes("[]") == []


# ---------------------------------------------------------------------------
# _filter_acceptance_induced_issues — hits
# ---------------------------------------------------------------------------


def test_induced_hit_via_url_last_segment():
    writes = [{
        "method": "PUT",
        "url": "/api/records/test-new.png",
        "restored": False,
    }]
    hit = _issue(
        evidence="图片加载失败 net::ERR_BLOCKED_BY_ORB test-new.png",
        symptom="记录图片无法显示",
    )
    clean = _issue(evidence="首页白屏,root 节点为空", symptom="白屏")
    genuine, induced = _filter_acceptance_induced_issues(
        [hit, clean], writes,
    )
    assert induced == [hit]
    assert genuine == [clean]


def test_induced_hit_via_resource_field_case_insensitive():
    writes = [{
        "method": "PATCH",
        "url": "/api/records/17",  # last segment "17" too short → no token
        "resource": "demo-photo",
        "restored": False,
    }]
    hit = _issue(evidence="加载 DEMO-PHOTO 资源时返回 404")
    genuine, induced = _filter_acceptance_induced_issues([hit], writes)
    assert induced == [hit]
    assert genuine == []


def test_induced_hit_via_symptom_text():
    writes = [{
        "method": "PUT",
        "url": "/api/items/sample-record?force=1",
        "restored": False,
    }]
    hit = _issue(evidence="", symptom="sample-record 详情页数据错乱")
    genuine, induced = _filter_acceptance_induced_issues([hit], writes)
    assert induced == [hit]
    assert genuine == []


# ---------------------------------------------------------------------------
# _filter_acceptance_induced_issues — non-hits
# ---------------------------------------------------------------------------


def test_restored_write_grants_no_exemption():
    writes = [{
        "method": "PUT",
        "url": "/api/records/test-new.png",
        "restored": True,
    }]
    issue = _issue(evidence="test-new.png 加载失败")
    genuine, induced = _filter_acceptance_induced_issues([issue], writes)
    assert genuine == [issue]
    assert induced == []


def test_empty_ledger_keeps_all_issues_genuine():
    issues = [_issue(evidence="白屏"), _issue(evidence="崩溃")]
    genuine, induced = _filter_acceptance_induced_issues(issues, [])
    assert genuine == issues
    assert induced == []


def test_short_tokens_do_not_match():
    # segment "ab" and resource "xy" are below the 4-char token floor
    writes = [{
        "method": "DELETE", "url": "/api/x/ab",
        "resource": "xy", "restored": False,
    }]
    issue = _issue(evidence="ab 页面出现 xy 错误")
    genuine, induced = _filter_acceptance_induced_issues([issue], writes)
    assert genuine == [issue]
    assert induced == []


def test_unrelated_issue_stays_genuine():
    writes = [{
        "method": "PUT", "url": "/api/records/test-new.png",
        "restored": False,
    }]
    issue = _issue(evidence="登录按钮点击无响应", symptom="交互失效")
    genuine, induced = _filter_acceptance_induced_issues([issue], writes)
    assert genuine == [issue]
    assert induced == []


# ---------------------------------------------------------------------------
# _filter_acceptance_induced_issues — malformed-input tolerance
# ---------------------------------------------------------------------------


def test_missing_fields_never_raise():
    writes = [
        {"method": "PUT"},                    # no url / resource / restored
        {"url": None, "resource": None, "restored": False},
        "junk",
        None,
    ]
    issues = [
        {},                                    # no evidence / symptom
        {"evidence": None, "symptom": None},
        "not-a-dict",
        _issue(evidence="正常问题"),
    ]
    genuine, induced = _filter_acceptance_induced_issues(issues, writes)
    assert induced == []
    assert genuine == issues


def test_non_list_inputs_never_raise():
    genuine, induced = _filter_acceptance_induced_issues(None, None)
    assert genuine == []
    assert induced == []
    genuine, induced = _filter_acceptance_induced_issues(
        "oops", {"url": "/api/records/test-new.png", "restored": False},
    )
    assert genuine == []
    assert induced == []


def test_empty_issue_text_does_not_match_everything():
    writes = [{
        "method": "PUT", "url": "/api/records/test-new.png",
        "restored": False,
    }]
    blank = _issue(evidence="", symptom="")
    genuine, induced = _filter_acceptance_induced_issues([blank], writes)
    assert genuine == [blank]
    assert induced == []


# ---------------------------------------------------------------------------
# _should_short_circuit_roundtable
# ---------------------------------------------------------------------------


def test_short_circuit_all_placeholder():
    assert _should_short_circuit_roundtable(
        {"a1", "a2"}, {"a1", "a2"}, 0,
    ) is True


def test_no_short_circuit_with_real_response():
    assert _should_short_circuit_roundtable(
        {"a1", "a2"}, {"a1", "a2"}, 1,
    ) is False


def test_no_short_circuit_before_all_attempted():
    assert _should_short_circuit_roundtable(
        {"a1", "a2"}, {"a1"}, 0,
    ) is False


def test_no_short_circuit_without_participants():
    assert _should_short_circuit_roundtable(set(), set(), 0) is False
    assert _should_short_circuit_roundtable(None, None, 0) is False


def test_extra_attempted_agents_still_trip():
    # attempted may be a superset (e.g. stale entries) — still counts
    assert _should_short_circuit_roundtable(
        {"a1"}, {"a1", "a2"}, 0,
    ) is True


# ---------------------------------------------------------------------------
# _PlaceholderResponse sentinel
# ---------------------------------------------------------------------------


def test_placeholder_sentinel_is_str_and_detectable():
    p = _PlaceholderResponse("[placeholder — agent A ...]")
    assert isinstance(p, str)
    assert isinstance(p, _PlaceholderResponse)
    assert not isinstance("[placeholder — plain str]", _PlaceholderResponse)


class TestAcctestMarkerFallback:
    """Ledger-less exemption via the __acctest__ temp-record marker.

    Round 3e06585f: api-validation was circuit-breaker-killed before
    it could delete its temp records or write the ledger; the marker
    itself is the only surviving fingerprint.
    """

    def test_marker_matches_without_ledger(self):
        issues = [
            {"kind": "product", "symptom": "列表仅剩测试商品",
             "evidence": "GET /api/products → __acctest__ 订单测试商品"},
            {"kind": "product", "symptom": "真实缺陷",
             "evidence": "主图 404"},
        ]
        genuine, induced = _filter_acceptance_induced_issues(issues, [])
        assert len(induced) == 1
        assert "__acctest__" in induced[0]["evidence"]
        assert len(genuine) == 1

    def test_marker_case_insensitive(self):
        issues = [{"symptom": "残留 __ACCTEST__ 记录", "evidence": ""}]
        genuine, induced = _filter_acceptance_induced_issues(issues, None)
        assert len(induced) == 1 and genuine == []

    def test_no_marker_no_ledger_all_genuine(self):
        issues = [{"symptom": "白屏", "evidence": "route /x crashed"}]
        genuine, induced = _filter_acceptance_induced_issues(issues, [])
        assert genuine == issues and induced == []
