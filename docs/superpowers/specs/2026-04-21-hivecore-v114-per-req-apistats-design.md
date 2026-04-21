# v114.0 — Acceptance per_req Rebuild + api_validation Stats Collection

**Status**: 由 v112 smoke 实证 + v113 部分依赖推导
**Goal**: 根治 per_req=0 持续症状（贯穿 v111-v113 所有 round），修 v113-B 诊断式 cap 缺的 api_validation 数据源
**Scope**: 2 项改动，约 1 周工期

---

## 背景

### 观察：per_req=0 贯穿 3 版本
v111 R1-R7 `per_req=26`（正常），但 v112 R1-R6 `per_req=0`（异常，所有 acceptance 都 per_requirement 为空）：
```
v112 R1: Acceptance result: score=0.2, status=partial, per_req=0
v112 R2: ... per_req=0
v112 R3: ... per_req=0  ← per_req_empty_cap 触发 0.78 → 0.70
v112 R6: ... per_req=0
```

v112-7 checkpoint 拆分（req → req.a/b/c）可能让 LLM 困惑 submit_requirements schema；但代码层 `_MAX_REQ_FIELD_RETRIES=3` 只对"missing owner/affected_files"重试，对"tool 根本没被调"无保护。

### 连锁影响（per_req=0 导致）
1. **per_req_empty_cap 误伤**: v112 R3/R6 -10 点 (0.78→0.70)
2. **v112-5 blocked_by_other_req 无法工作**: _post_process 要遍历 per_req 里的 blocker 关系，empty → no-op
3. **v112-2 Mock penalty 无法工作**: 同上
4. **v113-B backend_drift 诊断信号缺失**: `_last_api_validation_stats` 未收集（v113-B 只写消费端）
5. **DB Requirement.status 不更新**: tasks.py 遍历 per_req → empty → 状态停留

### v113 相邻但未解
- v113-B 诊断式 UX cap 用 `_last_api_validation_stats` 判断 backend_drift，但 orchestrator 侧从不填这个字段

---

## 设计原则

- **观察驱动**: 先 diagnostic log 确认 LLM 实际返回结构，再决定 fallback 细节
- **防御性 fallback**: 重试 3 次 + 空则从 overall score 反推 per_req（每 req 默认整体分，fatal_files 里的标 failed）
- **数据管道对称**: v113 消费侧已写，v114 补生产侧 (`_api_report_raw` → 解析 → `_last_api_validation_stats`)
- **零破坏**: 不动 v112/v113 已验证的机制（Mock penalty / blocked / fatal_files），只补数据源

---

## 改动 1 (114-1): Per_req 空场景根治

### 当前代码路径 (`_acceptance.py`)
```
_run_scoring (submit_requirements LLM call, retry up to _MAX_REQ_FIELD_RETRIES=3)
  ↓
  if response.per_requirement has entries missing owner/affected_files → retry
  if response.per_requirement is empty (entire tool not called) → NO retry, accept empty
  ↓
acceptance["per_requirement"] = {}  ← bug
  ↓
_post_process_per_requirement (遍历 empty, no-op)
_run_acceptance inline Mock/blocked/UX cap (same, no-op)
```

### 修复 3 层

#### Layer A: Diagnostic log (永不删，记录根因)
LLM 响应里如果 per_requirement 为空，log 完整 raw_response 前 2000 字符 + submit_requirements tool_use 数量。这样下次 v115 可以直接看到 LLM 是"没调 submit_requirements"、"调了但返回空 dict"、"返回 string 未解析"。

#### Layer B: submit_requirements "empty dict" retry
扩展现有 retry 逻辑 (`_MAX_REQ_FIELD_RETRIES=3`)：
- 原 trigger: missing owner/affected_files
- 新 trigger: `per_requirement` 是空 dict 或 list

增加 prompt 强约束（在 retry prompt 里）:
```
注意：你上一次没有调用 submit_requirements 或返回为空。
必须为 [req-X, req-Y, ...] 每个 req（共 N 个）填一条 per_requirement 记录。
```

#### Layer C: Fallback synthesize (retry 都失败时)
在 `_post_process_per_requirement` 前检查：若 `per_requirement` 为空，从 overall score + fatal_files 反推：
```python
def _synthesize_per_req_fallback(
    acceptance: dict,
    requirements: list[dict],  # from project_spec
) -> dict:
    """v114-1: 当 LLM 没填 per_requirement 时，反推一份。
    
    - 每 req 默认 passed=True, score=overall
    - fatal_files 里的 req_id → passed=False, score=0.3
    - blocked_by_other_req 留空
    - is_mock_fallback 留空
    """
```

调用时点：`_run_acceptance` 的 `_post_process_per_requirement` 之前。

### 测试 (114-1)
1. `_synthesize_per_req_fallback({}, reqs)` → 所有 req 默认 passed
2. fatal_files 里的 req_id → synthesize 为 failed
3. Layer B retry 触发条件：scoring_prompt 含 "you did not call submit_requirements or returned empty"
4. Diagnostic log：空 per_req 时 logger.warning 出现 "per_requirement_empty_dump" 或类似

---

## 改动 2 (114-2): api_validation stats collection

### 当前状态
- `_api_report_raw` 已 stash（_run_acceptance 里 `self._api_report_raw = api_report or ""`, line 2774）
- `_last_api_validation_stats` v113-B 写了消费者（`_classify_ux_failure`），但 orchestrator 侧**从未填充**

### 修复
在 `_run_acceptance` 把 `api_report` 解析成 stats，stash 到 `self._last_api_validation_stats`：

```python
def _parse_api_validation_stats(api_report: str) -> dict:
    """v114-2: 从 api-validation ClaudeRunner 的文本 report 解析统计。
    
    Looks for patterns like:
    - "GET /api/foo → 200"
    - "POST /api/bar → 500 Internal Server Error"
    - "404 Not Found"
    
    Returns:
        {"total": N, "errors_404_500": N, "status_codes": {200: N, 404: N, ...}}
    """
    import re
    if not api_report:
        return {"total": 0, "errors_404_500": 0, "status_codes": {}}
    # Match " → NNN" or " status NNN" or " NNN OK/Not Found/Error"
    pattern = re.compile(r"(?:→|status|\s)(\d{3})\b")
    codes = [int(m) for m in pattern.findall(api_report)]
    total = len(codes)
    errors = sum(1 for c in codes if c in (404, 500, 502, 503))
    from collections import Counter
    return {
        "total": total,
        "errors_404_500": errors,
        "status_codes": dict(Counter(codes)),
    }
```

在 `_run_acceptance` 内，`self._api_report_raw = api_report or ""` 之后（line 2774）加：
```python
self._last_api_validation_stats = _parse_api_validation_stats(api_report or "")
logger.info(
    "[v114-2] api_validation stats: total=%d, err_404_500=%d",
    self._last_api_validation_stats["total"],
    self._last_api_validation_stats["errors_404_500"],
)
```

### 测试 (114-2)
1. `_parse_api_validation_stats("GET /api/foo → 200\nPOST /api/bar → 500")` → total=2, errors=1
2. 空 string → total=0
3. grep `_acceptance.py:_run_acceptance` 调用 `_parse_api_validation_stats`

---

## 非目标（v114.0 不做，延后）

- ❌ per_req_empty_cap 软化: 若 114-1 根治 per_req=0，cap 自然不触发；若未根治且仍想软化 → v114.1
- ❌ A2A push 指数 backoff: v114.1 候选
- ❌ Subtask 数 cap / token 成本监控: v114.2
- ❌ per-agent best snapshot: v114.2+
- ❌ v112-7 checkpoint 拆分是否导致 LLM submit_requirements 困惑: 先观察 114-1 Layer A diagnostic log 再决定

---

## Risk × Mitigation

| Risk | Mitigation |
|---|---|
| Layer C synthesize 默认 passed=True 过宽，掩盖实际 LLM 低分 | 配合 Diagnostic log 可审计；每次触发 logger.warning 包含 overall score 基础值 |
| api_report 文本格式跨 project 差异大，regex 漏 match | pattern 设多种 (`→ NNN`, `status NNN`, `NNN OK`)；漏 match 返 total=0 → backend_drift 不误触发（保守） |
| retry 多跑 3 次增加 token / 延时 | 现有限额 3 不变；新 retry 只在完全空时触发（多数 case 只触发 0-1 次） |
| Layer B 强约束 prompt 让 LLM 误以为必须穷举 → token 爆炸 | 在 prompt 里明确 "每个 req 一行最简格式"，避免 LLM 展开过多 |

---

## 成功标准

| 指标 | baseline (v112/v113) | v114.0 目标 |
|---|---|---|
| per_req=0 命中轮次 | 6/6 (v112) | **≤ 1/N**（只在极端 LLM 失败场景） |
| per_req_empty_cap 触发 | 2 次/6 轮 | **≤ 0 次**（因为 per_req 非空） |
| v113 backend_drift 诊断数据可用率 | 0% | **100%** |
| Mock penalty 实际起效（非 no-op） | 未验证 | 至少 1 个 Mock req 被扣半分的 log |
| DB Requirement.status 更新 | 无 | 至少部分 req 状态更新 |

---

## 实施顺序

Day 1-3: 114-1 (3 layer fix + tests)  
Day 4-5: 114-2 (parse + integration + tests)  
Day 6: v114.0 smoke（在 v113 结果出来后决定是否同项目跑）

**~1 周**。独立 commit per layer + per task, TDD.
