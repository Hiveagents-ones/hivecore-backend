# v115.0 Orchestrator Resilience Design

**Status**: v114 3-way smoke + v112 post-mortem 实证驱动
**Goal**: 根治 v114 round 134 + v112 round 132 暴露的 4 个真实卡点
**Scope**: 4 task，单 bundle ship v115.0
**Date**: 2026-04-21

## 背景

v114.0 三路 smoke (project 335) 运行中发现的关键问题：

1. **Supervisor port_80 lie-detect 无限循环** (v114 round 134 R1, ESCALATED 130+ 次) — Agent 在 `node` 非 root 用户环境，无法 bind <1024 port，Supervisor 每 60s 刷 "lied"
2. **Task failure 被静默吞** (5 个 task `success=False` 无 retry 无上报)
3. **per_req=0 持续贯穿 v111-v114** (v112 round 132 post-mortem 确认根因：LLM 返回 sub-id 格式 `req-1553.a/b/c/d`，主 id namespace 不匹配)
4. **长跑 round token 过期 → crash loop** (v112 24h 后 BACKEND_AUTH_TOKEN 过期，orchestrator 401 crash 8 次)

三路 best 对照：
- v112 #132 stuck at 70% (per_req_empty_cap)
- v113.0 #133 at 20% (R2 fix 超时)
- v114.0 #134 at 55% (v113-B 诊断 cap 正确触发 0.78→0.55)

## Scope（4 项改动）

### 115-1 Port 校验 + Supervisor 刷新

**Problem**: Consensus R5 LLM 生成 `services.json.frontend.port=80`，Agent node 用户无 CAP_NET_BIND_SERVICE，物理上起不来 port 80。Supervisor 每 60s probe → lied → re-escalate → 无限循环。

**Fix**:

**115-1a Port 映射强制 normalize（`_consensus.py`）**

在 consensus 生成 services.json 后、写入磁盘前，加 port normalization pass：

```python
# B3 映射表：role → base port
_V115_ROLE_PORT_BASE = {
    "frontend": 3000,
    "backend":  3001,
    "admin":    3002,
    "ui":       3003,
    "api":      3004,
    # default 3009 for unknown roles
}

def _v115_normalize_port(role: str, instance_idx: int) -> int:
    """B3: 3000 + role_idx + instance_idx*10. Range [3000, 3099]."""
    base = _V115_ROLE_PORT_BASE.get(role, 3009)
    return base + instance_idx * 10
```

Consensus 写 `services.json` 前对每个 service:
- 按 role + 已分配实例数 重写 port（不信任 LLM 的 port 字段）
- 记录映射到 services.json.port_mapping_note 字段供下游追踪
- Log WARNING: "v115-1: rewrote {role} port {old} → {new}"

**115-1b Supervisor re-read services.json（`container_orchestrator.py:17477`）**

`_escalate_post_verify` 每次 probe 前重读 `/workspace/shared/services.json`：

```python
async def _escalate_post_verify(agent_id: str, drift_key: str) -> None:
    # v115-1b: re-read services.json each probe (no caching)
    try:
        sj_path = "/workspace/shared/services.json"
        with open(sj_path) as f:
            services = json.load(f)
        expected_port = _extract_expected_port(services, agent_id, drift_key)
    except Exception:
        expected_port = _cached_expected_port  # fall back to prior value
    # ... rest of check
```

允许 agent 如果自主改了 port（比如 app 重启到 3000），下次 probe 会识别新 port。

**验证**: 
- pytest 检查 services.json 所有 port ∈ [3000, 3099]
- pytest 模拟 services.json 被 agent 改写后 Supervisor 能识别新 port

---

### 115-2 Task failure retry + 回显

**Problem**: v114 round 134 R1 有 5 个 task `success=False` 被静默吞（`supervisor-port_80`, `Agent-2 task-004/009/016`, `Agent-1 task-021`），acceptance 无感知，下轮 fix 不知道失败过。

**Fix（`_a2a_executor.py` task result handler）**:

**115-2a Retry with exponential backoff**

```python
_V115_RETRY_BACKOFF = [60, 120]  # seconds between retries
_V115_MAX_RETRIES = 2

async def _handle_task_result(self, agent_id, task_id, success, stderr_tail):
    if success:
        return
    retry_key = (agent_id, task_id)
    attempt = self._task_retry_counts.get(retry_key, 0)
    if attempt < _V115_MAX_RETRIES:
        delay = _V115_RETRY_BACKOFF[attempt]
        logger.warning(
            "[v115-2a] task %s/%s failed (attempt %d/%d), "
            "retry in %ds",
            agent_id, task_id, attempt + 1, _V115_MAX_RETRIES + 1, delay,
        )
        await asyncio.sleep(delay)
        self._task_retry_counts[retry_key] = attempt + 1
        await self._dispatch_task(agent_id, task_id)  # re-send
        return
    # Exhausted — record to prior_failures
    await self._record_task_failure(agent_id, task_id, stderr_tail)
```

**115-2b Prior failures 独立字段**

```python
async def _record_task_failure(self, agent_id, task_id, stderr_tail):
    failure = {
        "agent_id": agent_id,
        "task_id": task_id,
        "last_error": (stderr_tail or "")[:500],
        "attempts": _V115_MAX_RETRIES + 1,
    }
    self._task_failures.append(failure)
    # Next-round acceptance reads self._task_failures and writes to
    # acceptance["prior_failures"]; consensus R1 plan prompt injects
    # "## Prior Round Failures" section.
```

下一轮 consensus prompt (`_consensus.py` plan R1) 注入：

```
## Prior Round Failures (v115-2b)
上一轮有 3 个 task 执行失败（非 acceptance 评分不足，而是 Bash/Edit/Write 报错）：
- Agent-335-1-e0e4f9/task-021: <last_error[:200]>
- Agent-335-2-6cda2e/task-009: <last_error[:200]>
优先在本轮 plan 中包含修复步骤。
```

**验证**: 
- pytest 模拟 3 次失败 → backoff 时序 60+120+final
- pytest 验证 `acceptance["prior_failures"]` 字段存在且条目完整

---

### 115-3 per_req=0 根因精准修复

**Problem**: v112 post-mortem 确认：LLM 调 submit_requirements 返回非空 `results` 但所有 item.id 为 sub-id 格式（`req-1553.a/b/c/d`）与主 id namespace 不匹配。现有 `_missing_required_req_fields` 只检查 owner/affected_files，不验 id 格式。v114-1A/1C trigger `if not results:` 看不到此场景。最终 per_req dict 为空 → 触发老 fallback (`container_orchestrator.py:5365`) 用 overall score 合成 → **所有 req `passed=False`** (score 0.7 < 0.5? No 0.7 刚好边界，但合成逻辑默认给 fail)。

**Fix**:

**115-3a `_missing_required_req_fields` 加 id 校验（`_acceptance.py:609-651`）**

```python
def _missing_required_req_fields(
    results: list[dict] | None,
    req_ids: list[str] | None = None,  # v115-3a: pass expected IDs
) -> list[str]:
    """..."""
    missing: list[str] = []
    req_ids_set = set(req_ids or [])
    for idx, item in enumerate(results or []):
        if not isinstance(item, dict):
            continue
        if item.get("passed"):
            continue
        rid = item.get("id") or ""
        # v115-3a: id must be non-empty AND match one of expected req_ids
        bad_id = (
            not isinstance(rid, str) or not rid
            or (req_ids_set and rid not in req_ids_set)
        )
        owner = item.get("owner")
        af = item.get("affected_files")
        bad_owner = (
            not isinstance(owner, str)
            or owner not in {"backend", "frontend", "ui", "contract"}
        )
        bad_af = not (
            isinstance(af, list)
            and len(af) >= 1
            and all(isinstance(f, str) and f for f in af)
        )
        if bad_id or bad_owner or bad_af:
            missing.append(rid or f"<missing@{idx}>")
    return missing
```

Caller (line 4325) 传 req_ids：
```python
missing_ids = _missing_required_req_fields(results, req_ids=req_ids)
```

**115-3b v114-1A/1C trigger 扩展（`_acceptance.py:4411`）**

```python
# v115-3b: broaden trigger to catch sub-id mismatch case
_no_valid_results = (
    not results
    or all(
        not (
            isinstance(i.get("id"), str)
            and i.get("id")
            and i["id"] in (req_ids or [])
        )
        for i in results
    )
)
if _no_valid_results:
    # v114-1A dump + v114-1C synthesize
```

**115-3c Prompt 禁用 sub-id 格式（`_acceptance.py:4227` base_req_prompt）**

```python
base_req_prompt += (
    "\n## CRITICAL: id 字段规则（v115-3c）\n"
    f"每个 results item 的 `id` 字段必须从以下列表精确匹配: "
    f"{', '.join(req_ids)}\n"
    "**禁止使用 sub-id 格式** (如 'req-1569.a', 'req-1569.c', 'req-1553.p1')。"
    "即使原始 req 有 checkpoint 子任务，也要用 MAIN id 汇总。"
    "如果某主 req 的 sub 有 pass 有 fail，用 overall passed=false + reason 描述 sub 状态。\n"
)
```

**115-3d 删除 `container_orchestrator.py:5365-5392` 老 fallback**

115-3a/b/c 后，`_acceptance.py` v114-1C 已覆盖全部空 per_req 场景，orchestrator 侧老 fallback 变冗余。**直接删除整个 block，不保留 safety net**。

设计哲学（用户 2026-04-21 原则）：**"fallback 永远是有问题之后的补救，而不是解决问题"**。保留 fallback 会：
- 掩盖 115-3a/3b/3c 未来可能的遗漏
- Fallback 合成的 `passed=False` 污染 regression 判定
- 代码冗余两套逻辑

删除后下游保证：`data["per_requirement"]` 要么非空（正常路径），要么已由 v114-1C synthesize（单一兜底路径）。若 v114-1C 自己也失败 → 让错误 surface 到 acceptance log，下次 v115.x 迭代修根因。

**验证**: 
- pytest 3 场景：results=[]、all ids empty、all ids are sub-id → 3 场景都触发 v114-1C synthesize
- pytest `_missing_required_req_fields([{id:'req-1569.c',...}], req_ids=['req-1569'])` 返回 non-empty
- pytest 检查 orchestrator.py 5365-5392 行已删除

---

### 115-4 Long-running round token refresh + crash 熔断

**Problem**: v112 round 132 跑 16.5h 后 BACKEND_AUTH_TOKEN (MAX_AGE=7200=2h) 过期 → orchestrator 401 crash → ECI auto-restart → 又 401 crash → restart count +=1 → 循环。Django `signing.SignatureExpired` 被前面的 `except BadSignature` 先捕获 return None (而不是 raise)，导致 DRF 认证链继续走 JWT → InvalidToken 401。

**Fix**:

**115-4a Backend `/api/v1/internal/tokens/refresh` endpoint**

新建 `authentication/views.py` 或 `api/views.py`:

```python
class InternalTokenRefreshView(APIView):
    """v115-4a: Refresh internal_service token for long-running rounds."""
    authentication_classes = [InternalServiceTokenAuthentication]
    # 允许过期 token 刷新（特殊授权）
    permission_classes = [IsAuthenticated]

    def post(self, request):
        auth = request._internal_service_auth
        new_token = _generate_internal_token(
            execution_round_id=auth["execution_round_id"],
            tenant_id=auth["tenant_id"],
        )
        return Response({"token": new_token, "max_age": 7200})
```

但问题：InternalServiceTokenAuthentication 已经会拒绝过期 token。需要加 grace window：

```python
# authentication/backends.py InternalServiceTokenAuthentication:
REFRESH_GRACE = 86400  # 24h — expired tokens within this window can refresh

def authenticate(self, request):
    # ...
    try:
        payload = signing.loads(
            token, salt=self.SALT, max_age=self.MAX_AGE,
        )
        request._token_expired = False
    except signing.SignatureExpired:
        # v115-4a: allow expired token in grace window for refresh
        is_refresh = request.path.endswith("/tokens/refresh/")
        if is_refresh:
            payload = signing.loads(
                token, salt=self.SALT, max_age=self.REFRESH_GRACE,
            )
            request._token_expired = True
        else:
            raise AuthenticationFailed("Internal service token expired")
    except signing.BadSignature:
        return None
    # ... bug fix: SignatureExpired 必须在 BadSignature 之前 except（它继承自 BadSignature）
```

**关键 bug fix**: 现有代码 `except signing.BadSignature` 在前 → SignatureExpired (继承自 BadSignature) 先被吞 → return None。必须调换顺序。

**115-4b Orchestrator 启动自检 + 主动续期（`container_orchestrator.py` 入口）**

```python
# v115-4b: at startup, check token expiry and refresh if < 2h left
async def _check_and_refresh_token():
    tok = os.environ.get("BACKEND_AUTH_TOKEN", "")
    try:
        ts_b62 = tok.split(":")[1]
        from django.utils.baseconv import base62  # or fallback parser
        ts = base62.decode(ts_b62)
        age_h = (time.time() - ts) / 3600
        if age_h > 1.5:  # > 1.5h → preemptively refresh
            logger.warning(
                "[v115-4b] token age %.1fh, refreshing preemptively", age_h,
            )
            resp = await httpx.post(
                f"{BACKEND_API_URL}/api/v1/internal/tokens/refresh/",
                headers={"Authorization": f"Bearer {tok}"},
            )
            new_tok = resp.json()["token"]
            os.environ["BACKEND_AUTH_TOKEN"] = new_tok
            # Persist to /etc/hivecore-celery-extra.env for restart
            with open("/etc/hivecore-celery-extra.env", "a") as f:
                f.write(f"\nBACKEND_AUTH_TOKEN={new_tok}\n")
    except Exception as e:
        logger.warning("[v115-4b] token refresh failed: %s", e)
```

定期（每 1h）在 orchestrator main loop 中也跑一次。

**115-4c Celery crash-loop 熔断（`orchestration/tasks.py`）**

```python
# v115-4c: if ECI orchestrator RestartCount >= 3, abort the round
async def _check_crash_loop(execution_round_id):
    eci_id = _get_eci_for_round(execution_round_id)
    if not eci_id:
        return
    resp = aliyun.DescribeContainerGroups(ContainerGroupIds=[eci_id])
    for c in resp["ContainerGroups"][0]["Containers"]:
        if c["Name"] == "orchestrator" and c["RestartCount"] >= 3:
            round_obj = ExecutionRound.objects.get(id=execution_round_id)
            round_obj.status = "aborted"
            round_obj.save()
            logger.error(
                "[v115-4c] round %s orchestrator crash-loop (restart=%d), "
                "marking aborted",
                execution_round_id, c["RestartCount"],
            )
            # Delete ECI to free resources
            aliyun.DeleteContainerGroup(ContainerGroupId=eci_id)
            return True
    return False
```

Celery watcher task 每 5min 检查一次 running round。

**验证**: 
- pytest `/api/v1/internal/tokens/refresh/` 过期 token + grace window 有效时 → 返回新 token
- pytest 过期 token 且超 grace window → 401
- pytest orchestrator 启动时 token 剩余 < 2h → 主动调 refresh
- pytest ECI RestartCount=3 → round 状态 aborted + ECI deleted

---

## File Structure

```
Modifies:
  orchestration/_consensus.py                  # 115-1a port normalize
  orchestration/container_orchestrator.py      # 115-1b Supervisor re-read + 115-3d delete old fallback + 115-4b startup token refresh
  orchestration/_a2a_executor.py               # 115-2a/2b retry + prior_failures
  orchestration/_acceptance.py                 # 115-3a/3b/3c id validation
  orchestration/tasks.py                       # 115-4c celery crash-loop fuse
  authentication/backends.py                   # 115-4a except order fix + REFRESH_GRACE
  authentication/views.py (new or ext)         # 115-4a refresh endpoint
  backend/urls.py                              # 115-4a URL route

Creates (tests):
  tests/v115_port_mapping_test.py              # 115-1
  tests/v115_task_retry_test.py                # 115-2
  tests/v115_per_req_id_check_test.py          # 115-3
  tests/v115_token_refresh_test.py             # 115-4
```

## 验证成功的指标

ship 后 smoke round 335 新跑 1 个 round（v115.0 bundle），目标：
- R1 能正常进入 acceptance，per_req ≥ 26 (no synthesize fallback)
- `ESCALATED port_80` 无刷屏（Supervisor 读到新 port 后判正常）
- 若某 task 失败 → log 见 `[v115-2a] task X/Y failed (attempt N/3)` 真有 retry
- round 跑 4h+ → 日志见 `[v115-4b] refreshing preemptively` 主动续期
- best score > v114 R1 的 55%（目标 70%+）

## Self-Review

**Placeholder scan**: 无 TBD / implement later / appropriate error handling placeholder。

**Internal consistency**: 
- 115-3a 改 signature 后 caller (line 4325) 要同步更新（已注释）
- 115-3d 删 orchestrator 老 fallback，依赖 115-3a/3b 覆盖全场景（已在 115-3b trigger 扩展里保证）
- 115-4a except 顺序修复是 pre-requisite，115-4b 才能 expected 工作

**Scope**: 单实施 plan 范围，~8-10 commit（与 v114 的 7 commit 相当）。

**Ambiguity**: 
- 115-1a 默认 role `3009` 给 unknown role — 若 instance >=10 会撞车到 admin base+100，需加 assert
- 115-4b "preemptive refresh" 阈值 1.5h 是经验值，可 env override

---

## Commit 列表（预估）

| Task | Scope | Prefix |
|---|---|---|
| 115-1a | Consensus port normalize | `feat(v115-1a)` |
| 115-1b | Supervisor re-read | `fix(v115-1b)` |
| 115-2a | Task retry backoff | `feat(v115-2a)` |
| 115-2b | Prior failures field | `feat(v115-2b)` |
| 115-3a | _missing_required id 校验 | `fix(v115-3a)` |
| 115-3b | v114-1A/1C trigger 扩展 | `fix(v115-3b)` |
| 115-3c | Prompt ban sub-id | `feat(v115-3c)` |
| 115-3d | 删老 fallback | `refactor(v115-3d)` |
| 115-4a | /tokens/refresh endpoint + except order fix | `feat(v115-4a)` |
| 115-4b | Orchestrator startup refresh | `feat(v115-4b)` |
| 115-4c | Celery crash-loop fuse | `feat(v115-4c)` |

11 commits，预估实施时间 1-2h（subagent-driven）+ 1 smoke round 验证。
