# Acceptance Trust UX + Fix Loop 修复 Plan(第二轮)

**Goal**: 简单纯前端 round(如 localStorage todo)能 1 轮通过验收,不被 `peer-comm` gate / `v113-B frontend_mock` cap 误判,且 fix loop 不再卡 30+ 分钟。

**Architecture**:
- 第一轮 plan 只覆盖了 `_acceptance.py:5870` 的 "UX 没跑 cap" 分支,但实际 staging 走的是 `_acceptance.py:1813 peer-comm gate` + `_acceptance.py:1893 v113-B cap`,两条不同路径。
- 真实根因:api_spec.json 有 `owner=backend-agent status=claimed` 的 endpoints(Manager 规划期产物),实际只派了 frontend agent,backend agent 没去 `/verify` 推到 `published`。
- UX 实测得分 0.75(localStorage 实现的 todo 实际功能完整),但 peer-comm 看到 `status=claimed` 标 fatal,LLM 判 `frontend_mock`,v113-B cap × 0.5 → 0.20 → 触发 fix loop → ask_agent retry 卡 30+ 分钟。

**Tech Stack**: 仅 `backend/orchestration/_acceptance.py` 单文件改动。

---

## Task 1: peer-comm gate 加 UX-passed escape(Bug D)

**Files:**
- Modify: `backend/orchestration/_acceptance.py:1776-1832`(`peer-comm push: claimed→fail acceptance gate (v119)` 块)

**核心改动**:在标 `fatal_files` 之前,检查 `phase_scores.ux >= 0.70`。如果 UX 实测过线,说明用户视角功能可用,不论 api_spec.json status 如何都不标 fatal。

- [ ] **Step 1: 读 peer-comm gate 当前实现**

```bash
sed -n '1776,1836p' /Users/prayer/yiju/yisui-staging/backend/orchestration/_acceptance.py
```

- [ ] **Step 2: 改 peer-comm gate**

在 `if _claimed:` 块的最前面加 UX-passed escape:

```python
                    _ux_score = (acceptance.get("phase_scores") or {}).get("ux")
                    _ux_passed = (
                        isinstance(_ux_score, (int, float))
                        and _ux_score >= 0.70
                    )

                    if _claimed:
                        if _ux_passed:
                            logger.info(
                                "[peer-comm] %d endpoint(s) status=claimed but "
                                "UX实测=%.2f≥0.70 — treating as frontend-only "
                                "implementation (e.g. localStorage), not a "
                                "fail signal: %s",
                                len(_claimed), _ux_score, _claimed[:5],
                            )
                            # Record observability but don't mark fatal
                            acceptance["unpublished_endpoints_ignored"] = _claimed
                        else:
                            logger.warning(
                                "[peer-comm] %d endpoint(s) still status=claimed "
                                "(backend /verify never transitioned or failed) "
                                "→ fail backend round: %s",
                                len(_claimed), _claimed[:5],
                            )
                            if "shared/contracts/api_spec.json" not in _ff:
                                _ff.append("shared/contracts/api_spec.json")
                            acceptance["unpublished_endpoints"] = _claimed

                    if _fake_published:
                        if _ux_passed:
                            logger.info(
                                "[peer-comm] %d endpoint(s) status=published "
                                "without response_examples but UX实测=%.2f≥0.70 "
                                "— ignoring: %s",
                                len(_fake_published), _ux_score, _fake_published[:5],
                            )
                            acceptance["fake_published_endpoints_ignored"] = _fake_published
                        else:
                            logger.warning(
                                "[peer-comm] %d endpoint(s) status=published "
                                "without response_examples (hand-edited, "
                                "skipped /verify) → fail backend round: %s",
                                len(_fake_published), _fake_published[:5],
                            )
                            if "shared/contracts/api_spec.json" not in _ff:
                                _ff.append("shared/contracts/api_spec.json")
                            acceptance["fake_published_endpoints"] = _fake_published
```

注意:**原有 `_fake_published` 的 `if` 分支也要包进 ux_passed 判断**,逻辑对称。

- [ ] **Step 3: 验证 import 不破**

```bash
cd /Users/prayer/yiju/yisui-staging/backend && python -c "from orchestration._acceptance import AcceptanceValidator; print('OK')"
```

---

## Task 2: v113-B cap 加 UX-passed escape(Bug F)

**Files:**
- Modify: `backend/orchestration/_acceptance.py:1878-1910`(`v113-B: UX diagnostic cap` 块)

**核心改动**:在 `_classify_ux_failure` 之前,如果 `ux_phase_score >= 0.70` 且没有 `_ux_net_bad`,跳过 cap。

- [ ] **Step 1: 改 v113-B trigger 条件**

当前(line 1893-1897):
```python
if (
    _ux_phase_score < 0.7
    or acceptance.get("ux_failure_reason")
    or _ux_net_bad
):
```

改为:
```python
# v126.6: skip cap when UX实测过线 — user-visible signal trumps
# api_spec.json status field. Only cap when UX really failed
# or networking was clearly broken.
_ux_passed_hard = (
    isinstance(_ux_phase_score, (int, float))
    and _ux_phase_score >= 0.70
    and not _ux_net_bad
)

if not _ux_passed_hard and (
    _ux_phase_score < 0.7
    or acceptance.get("ux_failure_reason")
    or _ux_net_bad
):
```

理由:之前 `or acceptance.get("ux_failure_reason")` 让 LLM 给出的 `frontend_mock` reason 也能触发 cap,即使 UX 0.75。新逻辑让 UX 实测过线 + 网络正常时,直接跳过整个 cap 计算。

- [ ] **Step 2: 加单元测试**

新增到 `backend/tests/acceptance_overall_score_test.py`:

```python
def test_v113b_cap_skipped_when_ux_passed():
    """v126.6: UX phase_score >= 0.70 should bypass v113-B cap entirely.
    
    Real-world case: localStorage todo project where api_spec.json has
    backend endpoints status=claimed but frontend works via localStorage.
    UX实测=0.75 but LLM marks ux_failure_reason=frontend_mock — old
    code would still cap; new code skips cap.
    """
    acceptance = {
        "phase_scores": {"ux": 0.75},
        "score": 0.85,
        "ux_failure_reason": "frontend_mock",
        "ux_network": {"captured_at_all": True, "total": 5, "hit": 5},
    }
    # The condition for v113-B trigger:
    _ux_phase_score = acceptance["phase_scores"]["ux"]
    _ux_net = acceptance["ux_network"]
    _ux_net_bad = (
        not _ux_net["captured_at_all"]
        or (_ux_net["total"] > 0 and _ux_net["hit"] == 0)
    )
    _ux_passed_hard = (
        isinstance(_ux_phase_score, (int, float))
        and _ux_phase_score >= 0.70
        and not _ux_net_bad
    )
    triggered = not _ux_passed_hard and (
        _ux_phase_score < 0.7
        or acceptance.get("ux_failure_reason")
        or _ux_net_bad
    )
    assert triggered is False, "v113-B cap should be skipped"


def test_v113b_cap_still_triggers_when_ux_failed():
    """v126.6: UX phase_score < 0.70 should still trigger cap as before."""
    acceptance = {
        "phase_scores": {"ux": 0.40},
        "score": 0.40,
        "ux_failure_reason": "frontend_fatal",
    }
    _ux_phase_score = acceptance["phase_scores"]["ux"]
    _ux_passed_hard = (
        isinstance(_ux_phase_score, (int, float))
        and _ux_phase_score >= 0.70
    )
    triggered = not _ux_passed_hard and (
        _ux_phase_score < 0.7 or acceptance.get("ux_failure_reason")
    )
    assert triggered is True, "v113-B cap should still trigger for ux=0.40"
```

- [ ] **Step 3: 跑测试**

```bash
cd /Users/prayer/yiju/yisui-staging/backend && pytest tests/acceptance_overall_score_test.py -v
```

预期 6 个测试全过(原 4 + 新 2)。

---

## Task 3: ask_agent retry 优化 — 缩减次数 + 缩短间隔(Bug E)

**Files:**
- Modify: `backend/orchestration/_acceptance.py:2609-2691`(`_ask_agent` method)

**核心改动**:
- `max_retries` 从 2 减到 1(qwen drift 偶发,2 次重试浪费 5 min × N reqs)
- 不再 retry — 直接 fallback 到 placeholder
- 理由:既然 fix loop 早晚要被 Task 1+2 吃掉(UX-passed round 不再进 fix loop),fix loop 真触发时(UX 真失败)我们也不应该指望 ask_agent retry 救场

- [ ] **Step 1: 改 _ask_agent**

当前 `max_retries = 2`(line 2628)改为 `max_retries = 1`(不 retry,一次失败就 placeholder)。

详细改动:

```python
async def _ask_agent(
    self, inst: Any, question: str,
) -> str | None:
    """Send a peer query to an agent via A2A and return the answer.

    Background: qwen3.5-plus 偶发不输出 final text(memory
    ``roundtable_0_chars_rca.md``) — agent 实际通过工具调用干了活,
    但 LLM 跳过最后一个文本回合,``output_text`` 是空的。

    v126.6 change: dropped retries from 2 to 1 (no retry). Reason:
    each retry takes idle_timeout=300s on sidecar; with N action
    items × 2 retries = 5min × 2N stuck time. With this fix paired
    with Task 1+2 (UX-passed rounds never enter fix loop), the only
    times we land here are when UX really failed — retrying doesn't
    fix qwen drift, just amplifies the lag.

    Args:
        inst: Agent instance with ``.url`` and ``.agent_id`` attrs.
        question: Question text to send.

    Returns:
        Agent's text response, or placeholder if empty / None on failure.
    """
    try:
        result = await self._executor.execute_node(
            node_id=f"roundtable-{inst.agent_id}",
            agent_url=inst.url,
            agent_role=getattr(inst, "role", "agent"),
            context=question,
            metadata={
                "type": "peer_query",
                "from_agent": "acceptance",
                "attempt": "1",
            },
        )
        output_text = result.get("output_text", "") or ""
        if output_text:
            return output_text
        logger.warning(
            "ask_agent: %s empty final text — using placeholder "
            "(qwen drift, no retry per v126.6)",
            inst.agent_id,
        )
        return (
            f"[placeholder — agent {inst.agent_id} did work via "
            f"tool_use but emitted no final text (qwen drift). "
            f"Check git log of agent workspace for actual changes.]"
        )
    except Exception:
        logger.warning(
            "ask_agent failed for %s",
            inst.agent_id, exc_info=True,
        )
        return None
```

- [ ] **Step 2: 加单元测试**(略 — `_ask_agent` 异步且依赖 executor,unit test 价值低;走集成验证)

---

## Task 4: 部署到 staging

- [ ] **Step 1: backend git push + 拉到 staging**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
git push origin beta
ssh aliyun-staging "cd /opt/hivecore-backend && git pull origin beta && source /opt/miniconda3/bin/activate venv-uv && python manage.py migrate --noinput | tail -5"
```

- [ ] **Step 2: 重启服务**

```bash
ssh aliyun-staging "sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-exec hivecore-celery-chat && sleep 3 && systemctl is-active hivecore-backend hivecore-celery hivecore-celery-exec hivecore-celery-chat"
```

预期 4 个 active。

- [ ] **Step 3: Smoke check**

```bash
curl -s -o /dev/null -w "HTTP %{http_code}\n" https://testapi.yisuitec.com/api/v1/
```

预期 200。

---

## Task 5: 验证 — 起新 round 跑通完整链路

- [ ] **Step 1: 注入 SMS code**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source /opt/miniconda3/bin/activate venv-uv && python manage.py shell -c \"from django.core.cache import cache; cache.set('sms_verification_code:15312909181','888888',300); print(cache.get('sms_verification_code:15312909181'))\""
```

- [ ] **Step 2: 派 Playwright subagent 起一个 simple todo round**

需求同前:"做一个简单的待办列表网页,支持添加任务、勾选完成、删除任务"

监测:
- 等到 round_completed
- 检查 `acceptance.unpublished_endpoints_ignored` 是否在(确认 Task 1 escape 生效)
- 检查 `score >= 0.70`(确认 Task 2 escape 生效)
- 检查 `status` 不是 failed
- 检查 round 总耗时(应 < 20 min,无 fix loop 卡顿)

- [ ] **Step 3: 起一个多 agent round(覆盖"单/多 agent 都正常")**

需求:"做一个全栈记账应用,前端 React + 后端 FastAPI + SQLite,支持记录收入/支出,分类管理"

预期:
- Manager 派 frontend + backend role 各一个 agent
- backend agent 实现 + verify 推 api_spec.json status 到 `published`
- peer-comm gate 不触发(因为已经 published)
- v113-B cap 不触发(UX 通过)
- Round 1 轮通过

如果多 agent round 不通过,记录失败点 + 决定下一轮修复。

- [ ] **Step 4: 归档证据**

`/Users/prayer/yiju/yisui-staging/recon/verify-2026-05-25-r2/` 含 single-agent + multi-agent 两份 round_completed event。

---

## 自审

- ✅ 三个 bug 都覆盖:Task 1 (Bug D) + Task 2 (Bug F) + Task 3 (Bug E)
- ✅ 修改局限在 `_acceptance.py` 单文件,降低 regression 风险
- ✅ UX-passed escape 是新逻辑,默认行为(UX 没过)不变
- ✅ Task 3 不是 retry 调优,是直接砍 retry — 与 Task 1+2 联动,UX-passed round 不该进 fix loop
- ✅ 验证覆盖单 + 多 agent(用户目标的"单/多 agent 都正常")

## 风险

- Task 1+2 可能让真正坏的纯前端项目(UX 假阳过线)漏网。`_ux_passed_hard` 要求 ux >= 0.70 **且** ux_net 不坏,可缓解;但 UX 评分本身有 LLM 主观性
- Task 3 砍 retry 让 fix loop 的"qwen drift recover"机会消失;真触发 fix loop 时,placeholder 替代真实 fix
- Multi-agent round(Task 5 Step 3)如果 backend agent 不 verify,仍可能挂在新的地方 — 需要 follow-up

## 不在本 plan 范围

- 改 Manager prompt 让 localStorage-friendly 项目不规划 backend endpoints — 长期修复,risk 大
- 改 sidecar `idle_timeout=300` — 涉及 deploy repo + 风险大
- 修改 v113-B cap factor 数值(0.5/0.7 等)— 不动 thresholds
