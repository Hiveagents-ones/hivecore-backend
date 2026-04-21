# v114.0 Per_req Rebuild + api_validation Stats + UX Cap Unification Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 根治 per_req=0 贯穿 v111-v113 的症状；补 v113-B 诊断式 cap 需要的 api_validation stats 数据源；移除旧 UX flat cap 让 v113-B 成为唯一 UX cap 路径。

**Architecture:** 3 项改动，全部在 `orchestration/_acceptance.py`：(1) submit_requirements 空响应重试 + fallback 合成；(2) api_report 文本解析 → stats dict；(3) 移除旧 flat cap + v113-B 触发条件扩展。每 task TDD + 独立 commit。

**Tech Stack:** Python 3.11, pytest, anthropic SDK tool_use schema, regex parsing.

**Spec:** `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-21-hivecore-v114-per-req-apistats-design.md`

---

## File Structure

**Modifies (one file only):**
- `orchestration/_acceptance.py` — 所有 3 项改动

**Creates (tests):**
- `tests/v114_per_req_fallback_test.py` — Task 1+2+3 (114-1 三层)
- `tests/v114_api_stats_test.py` — Task 4 (114-2)
- `tests/v114_ux_cap_unified_test.py` — Task 5+6 (114-3)

---

### Task 1 (114-1 Layer A): Diagnostic log for empty per_requirement

**Files:**
- Modify: `orchestration/_acceptance.py` (after retry loop finishes, approximately line 4244 — right before the `if results:` block)
- Create: `tests/v114_per_req_fallback_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v114_per_req_fallback_test.py
"""v114-1 Layer A: diagnostic log when LLM returns empty per_requirement."""
import inspect

from orchestration import _acceptance


def test_diagnostic_log_on_empty_per_req():
    src = inspect.getsource(_acceptance)
    # Must log raw response preview when results empty after retries exhausted
    assert "per_requirement_empty_dump" in src or \
           "LLM returned empty per_requirement" in src, (
        "v114-1A: must log diagnostic on empty per_requirement"
    )
    # Must include raw response preview
    assert "[:2000]" in src or "[:1500]" in src or "raw_response_preview" in src, (
        "v114-1A: diagnostic must include raw response preview"
    )
```

- [ ] **Step 2: Run test to verify fail**

```bash
cd /Users/prayer/yiju/backend
pytest tests/v114_per_req_fallback_test.py::test_diagnostic_log_on_empty_per_req -v
```

Expected: FAIL.

- [ ] **Step 3: Add diagnostic log**

Find line ~4244 (after the retry loop `for _field_attempt in range(_MAX_REQ_FIELD_RETRIES + 1):` ends and before `if results:`). Add:

```python
                # v114-1 Layer A: diagnostic log if results still empty after
                # all retries (LLM didn't call submit_requirements or returned
                # empty dict). Dumps raw response preview for future root-cause
                # analysis.
                if not results:
                    try:
                        _raw_preview = ""
                        if req_response is not None:
                            for _blk in getattr(req_response, "content", []) or []:
                                _raw_preview += str(_blk)[:800]
                        logger.warning(
                            "[v114-1A] per_requirement_empty_dump: "
                            "retries=%d req_ids=%d raw_response_preview=%s",
                            _MAX_REQ_FIELD_RETRIES + 1,
                            len(req_ids) if 'req_ids' in dir() else -1,
                            _raw_preview[:1500],
                        )
                    except Exception as _dump_e:
                        logger.warning(
                            "[v114-1A] diagnostic dump failed: %s", _dump_e,
                        )
```

- [ ] **Step 4: Run test to verify pass**

```bash
pytest tests/v114_per_req_fallback_test.py::test_diagnostic_log_on_empty_per_req -v
```

Expected: PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py tests/v114_per_req_fallback_test.py
git commit -m "feat(v114-1A): diagnostic log when per_requirement empty after retries

Dumps raw response preview so future v115+ can diagnose LLM tool_use
failure mode (not called / empty dict / schema mismatch)."
```

---

### Task 2 (114-1 Layer B): Empty-dict retry trigger

**Files:**
- Modify: `orchestration/_acceptance.py` (retry loop around line 4136-4243)

- [ ] **Step 1: Append failing test**

Append to `tests/v114_per_req_fallback_test.py`:

```python
def test_empty_results_triggers_retry():
    """Layer B: retry loop must re-trigger when results is empty (not just missing fields)."""
    src = inspect.getsource(_acceptance)
    # Find retry loop body
    pos = src.find("for _field_attempt in range(")
    assert pos > 0
    chunk = src[pos:pos + 4000]
    # Must check `not results` as retry condition
    assert "not results" in chunk, (
        "v114-1B: retry loop must treat empty results as retryable"
    )
    # Must include specific prompt directive for empty case
    assert "empty" in chunk.lower() or "did not call" in chunk or "你必须" in chunk, (
        "v114-1B: retry prompt must instruct LLM to actually call submit_requirements"
    )
```

- [ ] **Step 2: Run test to verify fail**

```bash
pytest tests/v114_per_req_fallback_test.py::test_empty_results_triggers_retry -v
```

Expected: FAIL.

- [ ] **Step 3: Extend retry condition**

Find the retry loop body around line 4219-4243 (after `missing_ids = _missing_required_req_fields(results)`). Current code only breaks when `not missing_ids`; extend to also retry when `not results`.

Before:
```python
                    missing_ids = _missing_required_req_fields(
                        results,
                    )
                    if not missing_ids:
                        break
                    if _field_attempt >= _MAX_REQ_FIELD_RETRIES:
                        logger.warning(
                            "v108 T5: submit_requirements still "
                            ...
                        )
                        break
                    logger.warning(
                        "v108 T5: submit_requirements missing "
                        ...
                    )
                    await asyncio.sleep(0.3)
```

After (v114-1B):
```python
                    missing_ids = _missing_required_req_fields(
                        results,
                    )
                    # v114-1B: treat empty results as retryable (Layer B).
                    # Original v108 logic only retried on missing
                    # owner/affected_files; empty dict was silently accepted.
                    _results_empty = not results
                    if not missing_ids and not _results_empty:
                        break
                    if _field_attempt >= _MAX_REQ_FIELD_RETRIES:
                        logger.warning(
                            "v108 T5 / v114-1B: submit_requirements "
                            "still %s after %d retries — accepting "
                            "partial data (missing=%d, empty=%s)",
                            (
                                "empty" if _results_empty
                                else "missing owner/affected_files"
                            ),
                            _MAX_REQ_FIELD_RETRIES,
                            len(missing_ids),
                            _results_empty,
                        )
                        break
                    if _results_empty:
                        logger.warning(
                            "[v114-1B] submit_requirements returned "
                            "empty results; retry %d/%d with stronger "
                            "directive",
                            _field_attempt + 1,
                            _MAX_REQ_FIELD_RETRIES,
                        )
                        # Next iteration: augment prompt with strong
                        # "you must call submit_requirements" directive
                        base_req_prompt = base_req_prompt + (
                            "\n## CRITICAL: 你上一次没有调用 "
                            "submit_requirements 或返回空 results 数组。"
                            "必须为以下每个 req 填一条 per_requirement 记录："
                            + (", ".join(req_ids) if 'req_ids' in dir()
                               else "所有 req")
                            + "。每条最简格式 {id, passed, reason, owner, "
                            "affected_files}。\n"
                        )
                    else:
                        logger.warning(
                            "v108 T5: submit_requirements missing "
                            "owner/affected_files for %d req(s); "
                            "retry %d/%d",
                            len(missing_ids),
                            _field_attempt + 1,
                            _MAX_REQ_FIELD_RETRIES,
                        )
                    await asyncio.sleep(0.3)
```

- [ ] **Step 4: Run test to verify pass**

```bash
pytest tests/v114_per_req_fallback_test.py -v
```

Expected: 2/2 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/_acceptance.py tests/v114_per_req_fallback_test.py
git commit -m "feat(v114-1B): submit_requirements empty-results retry trigger

原 v108 只对 missing owner/affected_files 重试；v114 扩展到 empty
results（LLM 没调 tool 或返回空 array）。retry prompt 增强硬指令
要求每个 req 填 per_requirement 记录。"
```

---

### Task 3 (114-1 Layer C): Fallback synthesize per_req

**Files:**
- Modify: `orchestration/_acceptance.py` (add module-level helper + call in `_run_scoring` after retry exhausted, approximately line 4278)

- [ ] **Step 1: Append failing test**

Append to `tests/v114_per_req_fallback_test.py`:

```python
def test_synthesize_per_req_fallback_helper_exists():
    from orchestration._acceptance import _synthesize_per_req_fallback
    # basic call returns dict
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.7, "fatal_files": []},
        requirements=[{"id": "req-1"}, {"id": "req-2"}],
    )
    assert isinstance(result, dict)


def test_synthesize_per_req_defaults_to_overall_passed():
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.8, "fatal_files": []},
        requirements=[{"id": "req-1"}, {"id": "req-2"}],
    )
    assert "req-1" in result and "req-2" in result
    # Overall 0.8 >= 0.7 → default passed
    assert result["req-1"]["passed"] is True


def test_synthesize_per_req_marks_fatal_files_failed():
    from orchestration._acceptance import _synthesize_per_req_fallback
    # When fatal_files hint names a req_id substring, mark failed
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.8, "fatal_files": ["frontend/req-2/HomePage.tsx"]},
        requirements=[{"id": "req-1"}, {"id": "req-2"}],
    )
    assert result["req-1"]["passed"] is True  # not in fatal
    # req-2 appears in fatal_files path → failed
    assert result["req-2"]["passed"] is False


def test_synthesize_per_req_low_overall_scores_failed():
    from orchestration._acceptance import _synthesize_per_req_fallback
    result = _synthesize_per_req_fallback(
        acceptance={"score": 0.3, "fatal_files": []},
        requirements=[{"id": "req-1"}],
    )
    assert result["req-1"]["passed"] is False


def test_run_scoring_calls_fallback_when_results_empty():
    """Source-level: _run_scoring must call _synthesize_per_req_fallback
    after retry loop exhausts and results still empty."""
    import inspect
    src = inspect.getsource(_acceptance)
    assert "_synthesize_per_req_fallback" in src, (
        "v114-1C: _synthesize_per_req_fallback must be called"
    )
    # Should be called in the branch where results are still empty
    # (i.e. paired with Layer A diagnostic log or right after)
    pos_helper = src.find("_synthesize_per_req_fallback(")
    pos_dump = src.find("per_requirement_empty_dump")
    assert pos_helper > 0 and pos_dump > 0
    # Call site must be within 3000 chars of the dump (same branch)
    assert abs(pos_helper - pos_dump) < 3000, (
        "v114-1C: fallback synthesize must happen near empty-dump log"
    )
```

- [ ] **Step 2: Run test to verify fail**

```bash
pytest tests/v114_per_req_fallback_test.py -v
```

Expected: 5 pass (prior 2) + new 5 fail = 7 total tests, 2 pass / 5 fail.

- [ ] **Step 3: Add module-level helper**

Near `_format_precheck_hints` (around line 661) and before the v113-B helpers block, add:

```python
def _synthesize_per_req_fallback(
    acceptance: dict,
    requirements: list,
) -> dict:
    """v114-1C: synthesize per_requirement dict when LLM tool_use failed.

    Args:
        acceptance: acceptance dict containing overall ``score`` and
            optional ``fatal_files`` list of file path strings.
        requirements: list of requirement dicts; each must have ``id`` key.

    Returns:
        dict keyed by req_id → {score, passed, reason, synthesized: True}.

    Rules:
    - Default each req's ``passed`` = (overall score >= 0.7)
    - Any req whose id appears as substring in any fatal_files path → failed
    - score mirrors overall (0-100 scale converted to match existing entries)
    - All entries flagged ``synthesized: True`` so downstream audit trails
      can distinguish LLM-provided vs fallback data.
    """
    if not isinstance(requirements, list):
        return {}
    overall = acceptance.get("score", 0.0)
    if not isinstance(overall, (int, float)):
        overall = 0.0
    default_passed = overall >= 0.7
    fatal_files = acceptance.get("fatal_files", []) or []
    if not isinstance(fatal_files, list):
        fatal_files = []
    fatal_str = " ".join(
        str(f) for f in fatal_files if isinstance(f, str)
    )

    out: dict = {}
    for req in requirements:
        if not isinstance(req, dict):
            continue
        rid = req.get("id", "")
        if not rid:
            continue
        # Mark failed if req_id appears in any fatal_files path
        in_fatal = bool(rid) and rid in fatal_str
        passed = False if in_fatal else default_passed
        out[rid] = {
            "score": 0 if in_fatal else (100 if default_passed else 30),
            "passed": passed,
            "reason": (
                f"[v114-1C synthesized] fatal_files references {rid}"
                if in_fatal else
                f"[v114-1C synthesized] inferred from overall score "
                f"{overall:.2f}"
            ),
            "synthesized": True,
        }
    return out
```

- [ ] **Step 4: Call fallback in _run_scoring when results empty**

At the diagnostic-log block inserted in Task 1 (around line 4244 after Task 2's changes), extend the `if not results:` branch to also call the synthesize helper:

Before (current Task 1 result):
```python
                if not results:
                    try:
                        _raw_preview = ""
                        ...
                        logger.warning(
                            "[v114-1A] per_requirement_empty_dump: "
                            ...
                        )
                    except Exception as _dump_e:
                        logger.warning(...)
```

After (extend):
```python
                if not results:
                    try:
                        _raw_preview = ""
                        if req_response is not None:
                            for _blk in getattr(req_response, "content", []) or []:
                                _raw_preview += str(_blk)[:800]
                        logger.warning(
                            "[v114-1A] per_requirement_empty_dump: "
                            "retries=%d req_ids=%d raw_response_preview=%s",
                            _MAX_REQ_FIELD_RETRIES + 1,
                            len(req_ids) if 'req_ids' in dir() else -1,
                            _raw_preview[:1500],
                        )
                    except Exception as _dump_e:
                        logger.warning(
                            "[v114-1A] diagnostic dump failed: %s", _dump_e,
                        )
                    # v114-1C: fallback synthesize when retries exhausted
                    try:
                        _fallback_per_req = _synthesize_per_req_fallback(
                            acceptance=data,
                            requirements=[
                                {"id": _rid} for _rid in (
                                    req_ids if 'req_ids' in dir() else []
                                )
                            ],
                        )
                        if _fallback_per_req:
                            data["per_requirement"] = _fallback_per_req
                            data["per_requirement_synthesized"] = True
                            logger.warning(
                                "[v114-1C] synthesized per_requirement for "
                                "%d req(s) from overall score + fatal_files",
                                len(_fallback_per_req),
                            )
                    except Exception as _syn_e:
                        logger.warning(
                            "[v114-1C] fallback synthesize failed: %s",
                            _syn_e,
                        )
```

- [ ] **Step 5: Run tests to verify pass**

```bash
pytest tests/v114_per_req_fallback_test.py -v
```

Expected: 7/7 PASS.

- [ ] **Step 6: Regression check**

```bash
pytest tests/v113_*.py tests/v112_mock_penalty_test.py tests/v111_fatal_aware_revert_test.py -v
```

Expected: all green.

- [ ] **Step 7: Commit**

```bash
git add orchestration/_acceptance.py tests/v114_per_req_fallback_test.py
git commit -m "feat(v114-1C): fallback synthesize per_requirement when LLM fails

_synthesize_per_req_fallback 从 overall score + fatal_files 反推
每 req 的 passed/score。retry 全失败时触发，设 per_requirement_synthesized
flag 便于下游 audit。default passed = (overall >= 0.7)；fatal_files
包含的 req_id 标 failed。"
```

---

### Task 4 (114-2): api_validation stats parser + integration

**Files:**
- Modify: `orchestration/_acceptance.py` (add `_parse_api_validation_stats` helper near `_synthesize_per_req_fallback`; call in `_run_acceptance` around line 2774)
- Create: `tests/v114_api_stats_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v114_api_stats_test.py
"""v114-2: api_validation stats parser."""
import inspect

from orchestration import _acceptance


def test_parse_api_stats_helper_exists():
    assert hasattr(_acceptance, "_parse_api_validation_stats")


def test_parse_api_stats_empty_report():
    from orchestration._acceptance import _parse_api_validation_stats
    result = _parse_api_validation_stats("")
    assert result == {"total": 0, "errors_404_500": 0, "status_codes": {}}


def test_parse_api_stats_counts_status_codes():
    from orchestration._acceptance import _parse_api_validation_stats
    report = """
    GET /api/foo → 200
    POST /api/bar → 500 Internal Server Error
    GET /api/baz → 404 Not Found
    GET /api/ok → 200
    """
    result = _parse_api_validation_stats(report)
    assert result["total"] == 4
    assert result["errors_404_500"] == 2  # 500 + 404
    assert result["status_codes"] == {200: 2, 500: 1, 404: 1}


def test_parse_api_stats_alternative_formats():
    from orchestration._acceptance import _parse_api_validation_stats
    # "status 503" pattern
    report = "Request failed with status 503"
    result = _parse_api_validation_stats(report)
    assert result["total"] == 1
    assert result["errors_404_500"] == 1


def test_run_acceptance_stashes_stats():
    src = inspect.getsource(_acceptance)
    # Must call _parse_api_validation_stats in _run_acceptance
    assert "_parse_api_validation_stats" in src
    # Must stash to self._last_api_validation_stats
    assert "_last_api_validation_stats = _parse_api_validation_stats" in src or \
           "self._last_api_validation_stats =" in src, (
        "v114-2: _run_acceptance must stash stats to self._last_api_validation_stats"
    )
```

- [ ] **Step 2: Run test to verify fail**

```bash
pytest tests/v114_api_stats_test.py -v
```

Expected: 5/5 FAIL.

- [ ] **Step 3: Add helper**

Near `_synthesize_per_req_fallback` (from Task 3), add:

```python
def _parse_api_validation_stats(api_report: str) -> dict:
    """v114-2: parse api-validation ClaudeRunner text report into stats.

    Extracts HTTP status codes from patterns like:
    - ``"GET /api/foo → 200"``
    - ``"POST /api/bar → 500 Internal Server Error"``
    - ``"status 503"``
    - ``" 404 Not Found"``

    Args:
        api_report: raw text output from api-validation phase.

    Returns:
        ``{"total": int, "errors_404_500": int, "status_codes": {code: count}}``.
    """
    import re
    from collections import Counter
    if not api_report:
        return {"total": 0, "errors_404_500": 0, "status_codes": {}}
    # Match "→ 200", "status 503", " 404 Not Found", "HTTP/1.1 200"
    pattern = re.compile(
        r"(?:→|status[:\s]+|HTTP/\d\.\d\s+|\s)(\d{3})(?:\b|\s)",
    )
    codes = [int(m) for m in pattern.findall(api_report)]
    if not codes:
        return {"total": 0, "errors_404_500": 0, "status_codes": {}}
    total = len(codes)
    err_codes = {404, 500, 502, 503}
    errors = sum(1 for c in codes if c in err_codes)
    return {
        "total": total,
        "errors_404_500": errors,
        "status_codes": dict(Counter(codes)),
    }
```

- [ ] **Step 4: Wire up in _run_acceptance**

Find `self._api_report_raw = api_report or ""` (around line 2774). After this line, add:

```python
        self._api_report_raw = api_report or ""
        # v114-2: parse api_report into stats for v113-B diagnostic cap
        try:
            self._last_api_validation_stats = _parse_api_validation_stats(
                api_report or "",
            )
            logger.info(
                "[v114-2] api_validation stats: total=%d err_404_500=%d",
                self._last_api_validation_stats.get("total", 0),
                self._last_api_validation_stats.get("errors_404_500", 0),
            )
        except Exception as _e:
            logger.warning("[v114-2] api stats parse failed: %s", _e)
            self._last_api_validation_stats = {}
```

- [ ] **Step 5: Run tests to verify pass**

```bash
pytest tests/v114_api_stats_test.py -v
```

Expected: 5/5 PASS.

- [ ] **Step 6: Regression check**

```bash
pytest tests/v113_diagnostic_ux_cap_test.py tests/v114_per_req_fallback_test.py -v
```

Expected: green.

- [ ] **Step 7: Commit**

```bash
git add orchestration/_acceptance.py tests/v114_api_stats_test.py
git commit -m "feat(v114-2): api_validation stats parser + stash to self

_parse_api_validation_stats regex 解析 HTTP 状态码（→NNN / status NNN
/ HTTP/1.1 NNN / bare NNN 多模式）；_run_acceptance 把结果 stash
到 self._last_api_validation_stats，供 v113-B _classify_ux_failure
判断 backend_drift。"
```

---

### Task 5 (114-3 part 1): Remove ux_network_no_capture + ux_network_all_mock from _apply_score_caps

**Files:**
- Modify: `orchestration/_acceptance.py` (lines 4928-4946 of `_apply_score_caps`)
- Create: `tests/v114_ux_cap_unified_test.py`

- [ ] **Step 1: Write failing test**

```python
# tests/v114_ux_cap_unified_test.py
"""v114-3: UX cap unified through v113-B diagnostic path."""
import inspect

from orchestration import _acceptance


def test_apply_score_caps_drops_ux_network_no_capture():
    src = inspect.getsource(_acceptance)
    pos = src.find("def _apply_score_caps")
    # If method name differs, search by body signature
    if pos == -1:
        pos = src.find("proposed_caps: list[tuple[float, str, str]] = []")
    assert pos > 0
    chunk = src[pos:pos + 4000]
    # v114-3: these two legacy caps must be GONE from proposed_caps logic
    # (string can still appear in comments/tests, but NOT as proposed_caps.append)
    assert 'proposed_caps.append' in chunk, "baseline: method still has proposed_caps"
    # Count "ux_network_no_capture" inside the _apply_score_caps function body:
    # should be 0 (removed) or only in comments with keyword "removed" or "v114"
    no_capture_occurrences = chunk.count("ux_network_no_capture")
    # acceptable: 0 occurrences OR only in a comment mentioning v114 removal
    if no_capture_occurrences > 0:
        # find line containing it; must be a removal/migration note
        lines_with = [
            L for L in chunk.split("\n") if "ux_network_no_capture" in L
        ]
        for L in lines_with:
            assert ("v114" in L.lower() or "removed" in L.lower()
                    or "replaced" in L.lower()), (
                f"v114-3: leftover ux_network_no_capture cap proposal: {L}"
            )


def test_apply_score_caps_drops_ux_network_all_mock():
    src = inspect.getsource(_acceptance)
    pos = src.find("def _apply_score_caps")
    if pos == -1:
        pos = src.find("proposed_caps: list[tuple[float, str, str]] = []")
    assert pos > 0
    chunk = src[pos:pos + 4000]
    all_mock_occurrences = chunk.count("ux_network_all_mock")
    if all_mock_occurrences > 0:
        lines_with = [
            L for L in chunk.split("\n") if "ux_network_all_mock" in L
        ]
        for L in lines_with:
            assert ("v114" in L.lower() or "removed" in L.lower()
                    or "replaced" in L.lower()), (
                f"v114-3: leftover ux_network_all_mock cap proposal: {L}"
            )


def test_per_req_empty_cap_preserved():
    """Safety net cap stays."""
    src = inspect.getsource(_acceptance)
    # per_req_empty_cap is still a legitimate safety net
    assert "per_req_empty_cap" in src
```

- [ ] **Step 2: Run test to verify fail**

```bash
pytest tests/v114_ux_cap_unified_test.py -v
```

Expected: 2 fail (ux_network_* still in method), 1 pass.

- [ ] **Step 3: Remove ux_network_* from _apply_score_caps**

Find lines 4903-4946 in `_apply_score_caps`. Remove the entire UX network block (from the comment `# P0.3b: UX network-request contract cap.` through the `elif` that appends `ux_network_all_mock`) and replace with a comment:

Before (to delete):
```python
        # P0.3b: UX network-request contract cap.
        # If the UX validator didn't report any NETWORK: lines, or
        # captured requests but none matched declared contract paths,
        # the frontend is almost certainly Mock-driven and the UX
        # score cannot be trusted.  Cap hard before the weighted
        # scoring runs.
        ux_report = ux_report or ""
        contracts: list[dict] = []
        try:
            contract_path = os.path.join(
                self._shared_dir or "", "contracts", "api_spec.json",
            )
            if self._shared_dir and os.path.exists(contract_path):
                with open(contract_path, encoding="utf-8") as _cf:
                    _loaded = json.load(_cf)
                if isinstance(_loaded, list):
                    contracts = [
                        c for c in _loaded if isinstance(c, dict)
                    ]
                elif isinstance(_loaded, dict):
                    contracts = [_loaded]
        except (AttributeError, OSError, ValueError, TypeError):
            contracts = []
        net_info = _analyze_ux_network(ux_report, contracts)
        acceptance["ux_network"] = net_info
        if not net_info["captured_at_all"]:
            proposed_caps.append((
                0.20,
                "ux_network_no_capture",
                "UX validator did not capture browser_network_requests "
                "— cannot prove frontend actually talks to backend.",
            ))
        elif (
            net_info["total"] > 0
            and net_info["hit"] == 0
            and contracts
        ):
            proposed_caps.append((
                0.30,
                "ux_network_all_mock",
                f"UX captured {net_info['total']} requests but ZERO "
                f"matched contract paths — Mock-only frontend "
                f"suspected (mock indicators: {net_info['mock']}).",
            ))
```

After (v114-3 replacement):
```python
        # v114-3: The ux_network_no_capture (0.20) and ux_network_all_mock
        # (0.30) flat caps have been REMOVED from this method and
        # migrated to the v113-B diagnostic cap path in
        # _post_process_per_requirement. We still compute net_info here
        # so downstream _classify_ux_failure can consume acceptance["ux_network"]
        # as a trigger signal.
        ux_report = ux_report or ""
        contracts: list[dict] = []
        try:
            contract_path = os.path.join(
                self._shared_dir or "", "contracts", "api_spec.json",
            )
            if self._shared_dir and os.path.exists(contract_path):
                with open(contract_path, encoding="utf-8") as _cf:
                    _loaded = json.load(_cf)
                if isinstance(_loaded, list):
                    contracts = [
                        c for c in _loaded if isinstance(c, dict)
                    ]
                elif isinstance(_loaded, dict):
                    contracts = [_loaded]
        except (AttributeError, OSError, ValueError, TypeError):
            contracts = []
        net_info = _analyze_ux_network(ux_report, contracts)
        acceptance["ux_network"] = net_info
```

- [ ] **Step 4: Run tests to verify pass**

```bash
pytest tests/v114_ux_cap_unified_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 5: Regression check**

```bash
pytest tests/v113_*.py tests/v112_mock_penalty_test.py -v
```

Expected: green.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/v114_ux_cap_unified_test.py
git commit -m "fix(v114-3a): remove legacy ux_network_* flat caps from _apply_score_caps

v113.0 R1 实测：score 0.35 → 0.30 via ux_network_all_mock flat cap，
v113-B diagnostic 完全没触发（因为旧 cap 先跑，且触发条件不含
ux_network 信号）。移除这两个 flat cap 腾路给 v113-B；保留
acceptance[ux_network] 计算供 Task 6 的诊断路径消费。"
```

---

### Task 6 (114-3 part 2): Extend v113-B trigger to include ux_network signal

**Files:**
- Modify: `orchestration/_acceptance.py` (inline v113-B block around line 1527)

- [ ] **Step 1: Append failing test**

Append to `tests/v114_ux_cap_unified_test.py`:

```python
def test_v113b_trigger_checks_ux_network():
    """v114-3b: v113-B diagnostic cap block must check ux_network signal."""
    src = inspect.getsource(_acceptance)
    # Find v113-B block
    pos = src.find("v113-B: UX diagnostic cap")
    assert pos > 0
    chunk = src[pos:pos + 3000]
    # Must check acceptance[ux_network] field
    assert "ux_network" in chunk, (
        "v114-3b: v113-B trigger must inspect acceptance['ux_network']"
    )
    # Trigger must check captured_at_all OR hit==0 patterns
    assert ("captured_at_all" in chunk
            or ('"hit"' in chunk and '== 0' in chunk)
            or "hit.*== 0" in chunk), (
        "v114-3b: trigger must check captured_at_all or hit == 0 from ux_network"
    )
```

- [ ] **Step 2: Run test to verify fail**

```bash
pytest tests/v114_ux_cap_unified_test.py::test_v113b_trigger_checks_ux_network -v
```

Expected: FAIL.

- [ ] **Step 3: Extend v113-B trigger**

Find the v113-B block (around line 1527). The existing trigger is:
```python
_ux_phase_score = _phase_scores.get("ux", 1.0)
if _ux_phase_score < 0.7 or acceptance.get("ux_failure_reason"):
```

Replace with:
```python
_ux_phase_score = _phase_scores.get("ux", 1.0)
# v114-3b: extend trigger to include ux_network signal (replaces legacy
# ux_network_no_capture / ux_network_all_mock flat caps in _apply_score_caps)
_ux_network = acceptance.get("ux_network", {}) or {}
_ux_net_bad = (
    (not _ux_network.get("captured_at_all", True))
    or (
        _ux_network.get("total", 0) > 0
        and _ux_network.get("hit", 0) == 0
    )
)
if (
    _ux_phase_score < 0.7
    or acceptance.get("ux_failure_reason")
    or _ux_net_bad
):
```

- [ ] **Step 4: Run tests to verify pass**

```bash
pytest tests/v114_ux_cap_unified_test.py tests/v113_diagnostic_ux_cap_test.py -v
```

Expected: all green (4 + 11 tests).

- [ ] **Step 5: Regression check**

```bash
pytest tests/v113_*.py tests/v112_mock_penalty_test.py tests/v114_*.py -v
```

Expected: all green.

- [ ] **Step 6: Commit**

```bash
git add orchestration/_acceptance.py tests/v114_ux_cap_unified_test.py
git commit -m "feat(v114-3b): extend v113-B diagnostic cap trigger with ux_network

v113-B 原触发条件 _ux_phase_score<0.7 OR LLM-filled ux_failure_reason
在 per_req=0 + LLM 没填 reason 时永远 False。加 ux_network 字段检查
(captured_at_all=False 或 total>0 && hit==0) 作为第 3 种触发。与
Task 5 移除的旧 flat cap 语义对齐但走诊断路径。"
```

---

## Integration Tests

After all 6 tasks:

```bash
cd /Users/prayer/yiju/backend
pytest tests/v114_*.py -v
```

Expected: all passing (7 + 5 + 4 = 16 tests).

Regression:

```bash
pytest tests/v113_*.py tests/v112_*.py tests/v111_fatal_aware_revert_test.py tests/acceptance_precheck_hints_test.py -v
```

Expected: all green.

---

## Self-Review Checklist

**Spec coverage:**

| Spec task | Plan tasks | 状态 |
|---|---|---|
| 114-1 Layer A (diagnostic log) | Task 1 | ✅ |
| 114-1 Layer B (empty retry) | Task 2 | ✅ |
| 114-1 Layer C (fallback synthesize) | Task 3 | ✅ |
| 114-2 (api_stats parser + stash) | Task 4 | ✅ |
| 114-3 Part 1 (remove legacy caps) | Task 5 | ✅ |
| 114-3 Part 2 (v113-B trigger extension) | Task 6 | ✅ |

**Type consistency:**
- `_synthesize_per_req_fallback(acceptance: dict, requirements: list) -> dict` 定义 Task 3，调用 Task 3 ✅
- `_parse_api_validation_stats(api_report: str) -> dict` 定义 Task 4，调用 Task 4 ✅
- `self._last_api_validation_stats: dict` 已在 v113-B Task 5 init，Task 4 此处 stash ✅
- `acceptance["ux_network"]` 已由 `_apply_score_caps` 写入，Task 6 消费 ✅

**Placeholder scan:** 无 TBD / implement later。

---

## Commit Summary

6 独立 commits：

| Task | Scope | |
|---|---|---|
| 1 | 114-1A diagnostic log | feat(v114-1A) |
| 2 | 114-1B empty-results retry | feat(v114-1B) |
| 3 | 114-1C fallback synthesize | feat(v114-1C) |
| 4 | 114-2 api stats parser | feat(v114-2) |
| 5 | 114-3a remove legacy flat caps | fix(v114-3a) |
| 6 | 114-3b trigger extension | feat(v114-3b) |

---

## Deployment handoff

Tasks 1-6 complete → build v114.0 bundle → deploy to aliyun → spawn parallel smoke on project 335 (with v112 + v113.0 still running for 3-way comparison).
