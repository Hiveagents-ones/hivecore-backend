# Acceptance Scoring + maxRounds Fix Plan

**Goal**: 修两个互锁的 P0/P1 bug 让简单纯前端项目能 1 轮通过验收,不进入 99 轮 retry loop。

**Architecture**: 前端 `ExecutionStartRequest` 字段 snake_case 化(消除前后端 case 不匹配);后端 `AcceptanceValidator` overall 计算区分 "UX 没跑" vs "UX 跑了 0 分",对纯前端项目跳过 0.70 cap。

**Tech Stack**: TypeScript (frontend) + Python (backend `_acceptance.py`)。

---

## Task 1: Bug B 前端字段 snake_case 化(单点修)

**Files:**
- Modify: `frontend/src/api/execution.ts:102-109` — `ExecutionStartRequest` interface
- Modify: `frontend/src/hooks/useLaunchSequence.ts:130-137` — startExecution 调用点

- [ ] **Step 1: 修 interface**

`frontend/src/api/execution.ts:102` 的 `ExecutionStartRequest` 改为:

```ts
export interface ExecutionStartRequest {
  requirement: string;
  // Field names must match backend DRF serializer (snake_case).
  // Other frontend types stay camelCase — this is the API boundary.
  max_rounds?: number;
  parallel?: boolean;
  pr_mode?: boolean;
  skip_validation?: boolean;
  edit_mode?: boolean;
}
```

注意 `ExecutionOptions` interface(同文件 line 94)是纯前端类型,**不传后端**,保留 camelCase 不动。

- [ ] **Step 2: 修调用点**

`frontend/src/hooks/useLaunchSequence.ts:130-137`:

```ts
const execResult = await executionApi.startExecution(projectId, {
  requirement: requirementText,
  max_rounds: 3,
  parallel: true,
  pr_mode: true,
  skip_validation: false,
  edit_mode: false,
});
```

- [ ] **Step 3: 编译验证**

```bash
cd frontend && npx tsc --noEmit 2>&1 | head -20
```

预期:0 错误。

- [ ] **Step 4: Commit**

```bash
cd frontend && git add src/api/execution.ts src/hooks/useLaunchSequence.ts
git commit -m "fix(execution): match backend snake_case for ExecutionStartRequest fields"
```

---

## Task 2: Bug A 后端纯前端项目跳过 0.70 cap

**Files:**
- Modify: `backend/orchestration/_acceptance.py:5860-5895`(`overall` 计算块)

**核心改动**:
1. 把 `have_ux` 拆成 `ux_ran`(跑过)+ `ux_pass`(达 floor)两个语义
2. 加 `_is_frontend_only_project(per_req)` 检测项目类型
3. 纯前端项目 + UX 没跑(ux_raw is None)→ 不 cap,用 req_avg
4. 其他场景维持原 0.70 cap

- [ ] **Step 1: 加 helper 函数**

在 `_acceptance.py` 中 `AcceptanceValidator` 类内,接近 `_ux_has_blocking_issues` 附近,加:

```python
@staticmethod
def _is_frontend_only_project(per_req: dict[str, dict]) -> bool:
    """Detect if all requirements are frontend/UI work.

    Used by the overall-score gate: a pure frontend project (e.g.
    React + localStorage) has no backend API to validate, so a
    failed/missing UX phase shouldn't drag the score down to 0.70.

    Args:
        per_req: Acceptance per_requirement dict (req_id → entry).

    Returns:
        `bool`:
            True if every requirement's owner is in {"frontend", "ui"}.
            False if any requirement has backend/api owner, or per_req
            is empty (can't tell — be conservative).
    """
    if not per_req:
        return False
    frontend_owners = {"frontend", "ui"}
    for entry in per_req.values():
        owner = (entry or {}).get("owner", "").lower()
        if owner and owner not in frontend_owners:
            return False
    # All known owners are frontend/ui (or empty).  Require at least
    # one explicit frontend/ui owner so an empty-owner per_req doesn't
    # accidentally pass this gate.
    return any(
        (e or {}).get("owner", "").lower() in frontend_owners
        for e in per_req.values()
    )
```

- [ ] **Step 2: 改 overall 计算逻辑**

`_acceptance.py:5868-5879` 改为:

```python
have_ux = ux_raw is not None and ux_raw > 0
ux_ran = ux_raw is not None  # New: distinguishes "didn't run" vs "ran=0"
is_fe_only = AcceptanceValidator._is_frontend_only_project(
    acceptance.get("per_requirement", {}),
)

if not have_ux:
    # No usable UX score.  Three sub-cases:
    if is_fe_only and not ux_ran:
        # Pure frontend project + UX phase never ran (no backend
        # to validate, no Playwright result).  Trust req_avg as
        # the primary signal — there's nothing else to gate on.
        if has_api_score:
            overall = 0.5 * req_avg + 0.5 * api_score
        else:
            overall = req_avg
    else:
        # Either UX ran and scored 0, OR project has backend/api
        # work that wasn't UX-validated.  Cap at 0.70 to prevent
        # the pipeline claiming success without user-visible signal.
        if has_api_score:
            overall = min(
                0.5 * req_avg + 0.5 * api_score, 0.70,
            )
        else:
            overall = min(req_avg, 0.70)
else:
    if has_api_score:
        overall = (
            0.5 * ux_score
            + 0.3 * api_score
            + 0.2 * req_avg
        )
    else:
        overall = 0.6 * ux_score + 0.4 * req_avg
```

- [ ] **Step 3: 加单元测试**

新文件 `backend/tests/acceptance_overall_score_test.py`:

```python
"""Regression tests for AcceptanceValidator overall score logic.

Covers the v126.5 fix: pure frontend projects with no UX phase
should not be capped at 0.70."""

from orchestration._acceptance import AcceptanceValidator


def _fe_per_req(n: int = 3) -> dict:
    """Build per_req dict with `n` frontend-owner entries."""
    return {
        f"req-{i}": {"owner": "frontend", "passed": True, "score": 1.0}
        for i in range(n)
    }


def _backend_per_req() -> dict:
    """Per_req with mixed frontend + backend owners."""
    return {
        "req-1": {"owner": "frontend", "passed": True, "score": 1.0},
        "req-2": {"owner": "backend", "passed": True, "score": 1.0},
    }


def test_is_frontend_only_true_for_pure_fe():
    assert AcceptanceValidator._is_frontend_only_project(_fe_per_req()) is True


def test_is_frontend_only_false_for_mixed():
    assert AcceptanceValidator._is_frontend_only_project(_backend_per_req()) is False


def test_is_frontend_only_false_for_empty():
    assert AcceptanceValidator._is_frontend_only_project({}) is False


def test_is_frontend_only_false_for_owner_missing():
    # Conservative: if no owner field, don't assume frontend.
    per_req = {"req-1": {"passed": True, "score": 1.0}}
    assert AcceptanceValidator._is_frontend_only_project(per_req) is False
```

- [ ] **Step 4: 跑单元测试**

```bash
cd backend && pytest tests/acceptance_overall_score_test.py -v
```

预期:4 个 test 全过。

- [ ] **Step 5: Commit**

```bash
cd backend && git add orchestration/_acceptance.py tests/acceptance_overall_score_test.py
git commit -m "fix(acceptance): skip 0.70 cap for pure frontend projects with no UX phase"
```

---

## Task 3: 部署到 staging

- [ ] **Step 1: 部署后端**

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy
```

预期:git pull beta + migrate + restart hivecore-backend / celery / celery-chat。

- [ ] **Step 2: 部署前端**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npm run build
aliyun oss sync dist/ oss://test-hives/ \
    --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
aliyun cdn RefreshObjectCaches \
    --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

- [ ] **Step 3: Smoke check**

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh status
bash /Users/prayer/yiju/backend/scripts/staging-services.sh health
```

预期:6 个服务全 active, https://testapi.yisuitec.com/ 200。

---

## Task 4: 验证 — 起一个简单 todo round

- [ ] **Step 1: 注入 SMS**

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && source /opt/miniconda3/bin/activate venv-uv && python manage.py shell -c \"from django.core.cache import cache; cache.set('sms_verification_code:15312909181','888888',300); print(cache.get('sms_verification_code:15312909181'))\""
```

预期:`888888`。

- [ ] **Step 2: 派遣 Playwright subagent 起 round**

需求文本:"做一个简单的待办列表网页,支持添加任务、勾选完成、删除任务"

subagent 跑到 round_completed 即停止。不需要走 13 节点对账(那是另一个 spec)。

- [ ] **Step 3: 查 round_completed 事件**

```bash
ssh aliyun-staging "redis-cli -h 172.16.114.248 -a \$REDIS_PASSWORD -n 0 LRANGE stream_events:<round_id> 0 -1 | python3 -c '
import json, sys
for line in sys.stdin:
    e = json.loads(line)
    if e.get(\"type\") == \"round_completed\":
        d = e[\"data\"]
        print(\"maxRounds:\", d.get(\"maxRounds\"))
        print(\"status:\", d.get(\"status\"))
        print(\"score:\", d.get(\"score\"))
        print(\"passed/total:\", d.get(\"passedRequirements\"),\"/\", d.get(\"totalRequirements\"))
'"
```

预期:
- `maxRounds: 3` ← 证明 Bug B 修复生效
- `score > 0.70` ← 证明 Bug A 修复生效(如果 ux 真的没跑)
- `status: completed` or `passed`

- [ ] **Step 4: 整理验证报告**

把 round_completed payload 截图 + 命令输出归档到 `/Users/prayer/yiju/yisui-staging/recon/verify-2026-05-25/`。

---

## 自审清单

- ✅ Bug A 策略锁定 (a) — 区分 ux_ran vs ux_raw=0,纯前端跳过 cap
- ✅ Bug B 修复策略锁定 — 前端字段 snake_case 化(单点)
- ✅ Bug C 推后 — 等修完 Bug B 看是否还复现
- ✅ 部署路径明确(已有 scripts/staging-services.sh)
- ✅ 验证手段明确(REDIS LRANGE + round_completed event 对照)

## 不在本 plan 范围

- 不修 Bug C(板子 retry 空 error)— 等 Bug B 修后看是否复现
- 不补全 round_completed 后的"retry path 错误透传"— 单独 issue
- 不改 13 节点对账 spec — 那是另一条线
