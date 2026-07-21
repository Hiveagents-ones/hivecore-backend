"""问题3 + 问题8: forced tool_use api results + baseline fallback.

- 问题3: ``_extract_api_results`` distils the free-form api report into a
  structured endpoint list via forced tool_use (qwen rarely emits the
  fenced ``api_results`` block on its own), reusing the shared counting
  helper so error accounting is identical to the fenced path.
- 问题8: ``write_baseline`` seeds its replay GET set from structured
  results / the contract's GET paths when the report text yields none, so
  the baseline is not an empty no-op.
"""

import json
import sys
import types

import pytest

from orchestration._acceptance import (
    AcceptanceValidator,
    _API_RESULTS_TOOL,
    _count_api_result_entries,
)
from orchestration._api_baseline import (
    _get_endpoints_from_structured,
    parse_spec_get_endpoints,
    write_baseline,
)


# ── shared counting helper ──────────────────────────────────────────

def test_count_entries_negative_test_aware():
    entries = [
        {"method": "GET", "url": "/ok", "status": 200, "expected_status": 200},
        {"method": "DELETE", "url": "/x", "status": 404, "expected_status": 404},
        {"method": "GET", "url": "/b", "status": 500, "expected_status": 200},
    ]
    stats = _count_api_result_entries(entries)
    assert stats["total"] == 3
    assert stats["errors_404_500"] == 1


def test_count_entries_empty_is_none():
    assert _count_api_result_entries([]) is None
    assert _count_api_result_entries("nope") is None


def test_schema_shape():
    props = _API_RESULTS_TOOL["input_schema"]["properties"]
    assert "endpoints" in props
    item = props["endpoints"]["items"]
    assert set(item["required"]) == {
        "method", "path", "status", "expected_status",
    }


# ── _extract_api_results (LLM mocked) ───────────────────────────────

class _FakeBlock:
    def __init__(self, name, inp):
        self.type = "tool_use"
        self.name = name
        self.input = inp


class _FakeResp:
    def __init__(self, content):
        self.content = content


@pytest.fixture
def fake_anthropic(monkeypatch):
    """Install a stub anthropic module for one test, restored afterwards.

    A bare ``sys.modules["anthropic"] = mod`` would leak the stub into
    every later test in the session (coupling_estimator / domain_splitter
    import the real SDK), so installation must go through monkeypatch.
    """
    def _install(create_impl):
        mod = types.ModuleType("anthropic")

        class _AsyncAnthropic:
            def __init__(self, *a, **kw):
                self.messages = types.SimpleNamespace(create=create_impl)

        mod.AsyncAnthropic = _AsyncAnthropic
        monkeypatch.setitem(sys.modules, "anthropic", mod)

    return _install


def _validator_with_cfg():
    v = object.__new__(AcceptanceValidator)
    v.config = {
        "acceptance_llm_config": {
            "anthropic_base_url": "http://x",
            "anthropic_api_key": "k",
            "model": "qwen-max",
        },
    }
    return v


@pytest.mark.asyncio
async def test_extract_returns_normalized_endpoints(fake_anthropic):
    async def _create(**kw):
        return _FakeResp([
            _FakeBlock("api_results", {
                "endpoints": [
                    {"method": "get", "path": "/api/health",
                     "status": 200, "expected_status": 200},
                    {"method": "GET", "path": "/api/broke",
                     "status": 500, "expected_status": 200},
                ],
            }),
        ])

    fake_anthropic(_create)
    v = _validator_with_cfg()
    out = await v._extract_api_results("GET /api/health 返回 200", {})
    assert out is not None
    assert out[0]["method"] == "GET"
    assert out[0]["url"] == "/api/health"
    stats = _count_api_result_entries(out)
    assert stats["total"] == 2
    assert stats["errors_404_500"] == 1


@pytest.mark.asyncio
async def test_extract_none_on_failure(fake_anthropic):
    async def _create(**kw):
        raise RuntimeError("dashscope 500")

    fake_anthropic(_create)
    v = _validator_with_cfg()
    assert await v._extract_api_results("some report", {}) is None


@pytest.mark.asyncio
async def test_extract_empty_report_none():
    v = _validator_with_cfg()
    assert await v._extract_api_results("   ", {}) is None


@pytest.mark.asyncio
async def test_extract_incomplete_cfg_none():
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    assert await v._extract_api_results("report", {}) is None


# ── 问题8: baseline sources ─────────────────────────────────────────

def test_structured_get_filter():
    entries = [
        {"method": "GET", "url": "/a", "status": 200},
        {"method": "GET", "url": "/b", "status": 500},   # unhealthy → drop
        {"method": "POST", "url": "/c", "status": 200},  # not GET → drop
        {"method": "GET", "url": "/a", "status": 200},   # dup → drop
    ]
    out = _get_endpoints_from_structured(entries)
    assert [e["url"] for e in out] == ["/a"]


def test_parse_spec_flat_shape(tmp_path):
    spec = tmp_path / "api_spec.json"
    spec.write_text(json.dumps({"paths": {
        "/api/apps": {"method": "GET"},
        "/api/login": {"method": "POST"},
        "/api/legacy": {},  # no method → default GET
    }}))
    out = parse_spec_get_endpoints(str(spec))
    urls = sorted(e["url"] for e in out)
    assert urls == ["/api/apps", "/api/legacy"]
    assert all(e["expected_status"] == 200 for e in out)


def test_parse_spec_openapi_shape(tmp_path):
    spec = tmp_path / "api_spec.json"
    spec.write_text(json.dumps({"paths": {
        "/api/apps": {"get": {"responses": {}}},
        "/api/login": {"post": {"responses": {}}},
    }}))
    out = parse_spec_get_endpoints(str(spec))
    assert [e["url"] for e in out] == ["/api/apps"]


def test_write_baseline_falls_back_to_spec(tmp_path):
    spec = tmp_path / "api_spec.json"
    spec.write_text(json.dumps({"paths": {"/api/health": {"method": "GET"}}}))
    dest = tmp_path / "baseline.json"
    # empty report + no structured → spec fallback
    written = write_baseline(
        "", path=str(dest),
        structured_endpoints=[],
        fallback_spec_path=str(spec),
    )
    assert [e["url"] for e in written] == ["/api/health"]
    payload = json.loads(dest.read_text())
    assert payload["source"] == "api_spec_fallback"


def test_write_baseline_prefers_report_text(tmp_path):
    dest = tmp_path / "baseline.json"
    report = "### 状态码清单\nAPI: GET /api/from-report → 200\n"
    spec = tmp_path / "api_spec.json"
    spec.write_text(json.dumps({"paths": {"/api/spec": {"method": "GET"}}}))
    written = write_baseline(
        report, path=str(dest),
        structured_endpoints=[
            {"method": "GET", "url": "/api/struct", "status": 200},
        ],
        fallback_spec_path=str(spec),
    )
    assert [e["url"] for e in written] == ["/api/from-report"]
    assert json.loads(dest.read_text())["source"] == "report_text"


def test_write_baseline_uses_structured_when_no_report(tmp_path):
    dest = tmp_path / "baseline.json"
    written = write_baseline(
        "", path=str(dest),
        structured_endpoints=[
            {"method": "GET", "url": "/api/struct", "status": 200},
        ],
    )
    assert [e["url"] for e in written] == ["/api/struct"]
    assert json.loads(dest.read_text())["source"] == "structured_tool_use"


# ── deterministic stats override LLM api_score both ways ────────────

def test_recalc_api_stats_override_llm_zero():
    """19/19 healthy calls must not be zeroed by a subjective LLM 0."""
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    v._last_api_validation_stats = {"total": 19, "errors_404_500": 0}
    acceptance = {
        "score": 0.92, "status": "passed", "api_score": 0,
        "user_experience": {"score": 92},
        "per_requirement": {"req-1": {"score": 1.0, "status": "passed"}},
    }
    v._recalculate_score(acceptance, api_report="", ux_report="")
    assert acceptance["api_success_rate"] == 1.0
    # 0.5*0.92 + 0.3*1.0 + 0.2*1.0 = 0.96
    assert abs(acceptance["score"] - 0.96) < 0.01


def test_recalc_api_stats_still_deflate_inflated_llm():
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    v._last_api_validation_stats = {"total": 10, "errors_404_500": 5}
    acceptance = {
        "score": 0.95, "status": "passed", "api_score": 100,
        "user_experience": {"score": 90},
        "per_requirement": {"req-1": {"score": 1.0, "status": "passed"}},
    }
    v._recalculate_score(acceptance, api_report="", ux_report="")
    assert acceptance["api_success_rate"] == 0.5


# ── no-api-contract projects strip the api component ────────────────

def _validator_with_shared(tmp_path, spec_content=None):
    v = object.__new__(AcceptanceValidator)
    v.config = {}
    v._shared_dir = str(tmp_path)
    (tmp_path / "contracts").mkdir(exist_ok=True)
    if spec_content is not None:
        (tmp_path / "contracts" / "api_spec.json").write_text(
            json.dumps(spec_content))
    return v


def _doc_acceptance():
    return {
        "score": 0.92, "status": "passed", "api_score": 0,
        "user_experience": {"score": 95},
        "per_requirement": {"req-1": {"score": 1.0, "status": "passed"}},
    }


def test_recalc_strips_api_when_no_contract(tmp_path):
    v = _validator_with_shared(tmp_path)  # no api_spec.json at all
    # No api-validation ran (total=0): a genuine doc/frontend project.
    v._last_api_validation_stats = {"total": 0, "errors_404_500": 0}
    acc = _doc_acceptance()
    v._recalculate_score(acc, api_report="", ux_report="")
    assert "api_score" not in acc
    # 0.6*0.95 + 0.4*1.0 = 0.97
    assert abs(acc["score"] - 0.97) < 0.01


def test_recalc_keeps_api_when_validation_measured_endpoints(tmp_path):
    # 问题C: contract file transiently absent but the api-validation
    # phase measured real endpoint calls (total>0).  The measured
    # behaviour is strong evidence of an API project, so the api
    # component must NOT be stripped even without a contract file.
    v = _validator_with_shared(tmp_path)  # no api_spec.json at all
    v._last_api_validation_stats = {"total": 8, "errors_404_500": 2}
    acc = _doc_acceptance()
    acc["api_score"] = 80
    v._recalculate_score(acc, api_report="", ux_report="")
    assert "api_score" in acc
    # api anchored to measured success rate 6/8 = 0.75
    assert acc.get("api_success_rate") == 0.75


def test_recalc_strips_api_on_empty_skeleton(tmp_path):
    v = _validator_with_shared(tmp_path, {"paths": {}})  # ghost-owner skeleton
    acc = _doc_acceptance()
    v._recalculate_score(acc, api_report="", ux_report="")
    assert "api_score" not in acc


def test_recalc_keeps_api_with_real_contract(tmp_path):
    v = _validator_with_shared(
        tmp_path, {"paths": {"/api/apps": {"method": "GET"}}})
    v._last_api_validation_stats = {"total": 10, "errors_404_500": 0}
    acc = _doc_acceptance()
    v._recalculate_score(acc, api_report="", ux_report="")
    assert acc.get("api_success_rate") == 1.0


# ── truncated per-req chunk salvage ─────────────────────────────────

from orchestration._acceptance import _salvage_json_list


def test_salvage_truncated_array():
    s = '\n[{"id": "r1", "passed": true}, {"id": "r2", "passed": false}, {"id": "r3", "pas'
    out = _salvage_json_list(s)
    assert [o["id"] for o in out] == ["r1", "r2"]


def test_salvage_complete_array():
    out = _salvage_json_list('[{"a": 1}, {"b": 2}]')
    assert len(out) == 2


def test_salvage_not_array_returns_empty():
    assert _salvage_json_list('{"a": 1}') == []
    assert _salvage_json_list("garbage") == []
    assert _salvage_json_list("") == []
