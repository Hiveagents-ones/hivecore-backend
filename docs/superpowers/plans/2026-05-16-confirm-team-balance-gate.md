# Confirm-Team Balance Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Move the credits-balance gate from `/projects/:id/execute/` to `/projects/:id/confirm-team/` so透支租户在按下"确认团队,开始执行"按钮的瞬间就被拦截,弹出现有 `PricingModal`,而不是在 working 页面卡成"草稿"。

**Architecture:** Two-layer defense. 前端 `TeamFormTree.handleStartProject` 在 navigate 前先 `getQuota()` 预检,余额不足 setShowPricingModal 并 abort;后端 `api/views.py:confirm_team` 入口加 `check_credits_balance` gate,余额不足抛 `BusinessError(4050003)`,与 `execution/views.py:507-515` 完全对称。

**Tech Stack:** Django REST Framework (backend), React + TypeScript + Vite (frontend), existing `tenants.guards.check_credits_balance` helper, existing `core._exceptions.BusinessError`, existing `PricingModal` component, existing `api/tenant.ts:getQuota`.

**Spec reference:** `backend/docs/superpowers/specs/2026-05-16-confirm-team-balance-gate-design.md` (commit `aa16d6f1`)

---

## File Structure

| File | Status | Responsibility |
|------|--------|---------------|
| `backend/api/views.py` | Modify (~10 lines @ line 441-442) | 在 `confirm_team` 取出 tenant 后插 balance gate |
| `backend/tests/confirm_team_balance_gate_test.py` | Create | 两个 case: 透支租户抛 4050003 / 富余租户正常进入团队装配 |
| `frontend/src/components/TeamFormTree/TeamFormTree.tsx` | Modify (~15 lines) | `handleStartProject` 预检 + 组件挂 `PricingModal` |

---

## Task 1: Backend balance gate (TDD)

**Files:**
- Test: `backend/tests/confirm_team_balance_gate_test.py` (create)
- Modify: `backend/api/views.py:441-442` (insert ~8 lines after `tenant = getattr(...)`)

**Reference patterns:**
- `backend/tests/business_error_balance_test.py` — 同款 4050003 测试,直接抄结构
- `backend/execution/views.py:503-515` — 同款 gate 代码,confirm_team 与之对称

### - [ ] Step 1: Write the failing test

Create `backend/tests/confirm_team_balance_gate_test.py` with full content below.

测试覆盖两种情况:
- **透支租户** (`wallet_balance=-0.38, overdraft_limit=0`) → 调 `confirm_team` 应抛 `BusinessError(4050003)`,`params['balance']` 为真实 `credits_balance`
- **富余租户** (`wallet_balance=10, overdraft_limit=0`) → 调 `confirm_team` 不应抛 4050003 (可能抛其他错误如 selections empty 4990003,但**不能**抛 4050003)

```python
"""ProjectViewSet.confirm_team should reject insufficient-balance tenants.

Mirrors the execute-endpoint behavior in
tests/business_error_balance_test.py: when ``check_credits_balance``
returns False at the confirm-team entry point, the view raises
``BusinessError(4050003)`` with ``params['balance']`` set to the
tenant's real ``credits_balance`` — preventing the team from being
confirmed and the project from advancing to phase=working when the
tenant cannot afford execution.
"""
from decimal import Decimal
from unittest.mock import patch

import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIRequestFactory

from api.models import Project
from api.views import ProjectViewSet
from core._exceptions import BusinessError
from tenants.models import Tenant


@pytest.fixture
def insufficient_tenant(db):
    User = get_user_model()
    u = User.objects.create(username="u-confirm-insuf", password="x")
    t = Tenant.objects.create(
        name="t-confirm-insuf",
        slug="t-confirm-insuf",
        credits_balance=-74,
        wallet_balance=Decimal("-2.19"),
        overdraft_limit=Decimal("0"),
    )
    return u, t


@pytest.fixture
def funded_tenant(db):
    User = get_user_model()
    u = User.objects.create(username="u-confirm-ok", password="x")
    t = Tenant.objects.create(
        name="t-confirm-ok",
        slug="t-confirm-ok",
        credits_balance=100,
        wallet_balance=Decimal("10.00"),
        overdraft_limit=Decimal("0"),
    )
    return u, t


def _make_request(user, tenant, project_id, selections):
    factory = APIRequestFactory()
    request = factory.post(
        f"/api/v1/projects/{project_id}/confirm-team/",
        {"selections": selections},
        format="json",
    )
    request.user = user
    request.tenant = tenant
    return request


def test_confirm_team_rejects_insufficient_balance(insufficient_tenant):
    """透支租户调 confirm-team 应抛 4050003,params 含真实 credits_balance."""
    u, t = insufficient_tenant
    p = Project.objects.create(tenant=t, name="proj-test", status="draft")
    request = _make_request(
        u, t, p.id,
        selections=[{"selected_type": "metaso", "metaso_agent": {"name": "x"}}],
    )

    viewset = ProjectViewSet()
    viewset.kwargs = {"pk": p.id}
    viewset.request = request
    viewset.format_kwarg = None

    with patch.object(viewset, "get_object", return_value=p):
        with pytest.raises(BusinessError) as exc_info:
            viewset.confirm_team(request, pk=p.id)

    err = exc_info.value
    assert err.code == 4050003
    assert err.params == {"balance": "-74"}
    assert err.params["balance"] == str(t.credits_balance)


def test_confirm_team_passes_balance_gate_for_funded_tenant(funded_tenant):
    """富余租户调 confirm-team 不应抛 4050003 (可能因其它原因失败但与 balance 无关)."""
    u, t = funded_tenant
    p = Project.objects.create(tenant=t, name="proj-test-ok", status="draft")
    # selections empty → 抛 4990003 (不是 4050003),证明 balance gate 已放行
    request = _make_request(u, t, p.id, selections=[])

    viewset = ProjectViewSet()
    viewset.kwargs = {"pk": p.id}
    viewset.request = request
    viewset.format_kwarg = None

    with patch.object(viewset, "get_object", return_value=p):
        with pytest.raises(BusinessError) as exc_info:
            viewset.confirm_team(request, pk=p.id)

    # selections empty 抛 4990003,证明走过了 balance gate
    # (如果 gate 在 selections check 之前误拦,这里会拿到 4050003)
    assert exc_info.value.code == 4990003
```

### - [ ] Step 2: Run test to verify it fails

```bash
cd /Users/prayer/yiju/backend && pytest tests/confirm_team_balance_gate_test.py -v
```

Expected: `test_confirm_team_rejects_insufficient_balance` **FAILS** (no BusinessError raised — gate not yet added),`test_confirm_team_passes_balance_gate_for_funded_tenant` **PASSES** (selections empty 已有 gate)。

### - [ ] Step 3: Add the balance gate in confirm_team

Edit `backend/api/views.py`. Find the exact block at line 439-442:

```python
        # Get tenant from request (for Metaso agents)
        tenant = getattr(request, 'tenant', None)

        created_agents = []
```

Replace with:

```python
        # Get tenant from request (for Metaso agents)
        tenant = getattr(request, 'tenant', None)

        # Balance gate: block team confirmation for insufficient-balance tenants
        # so they get the PricingModal at button-click instead of getting stuck
        # in phase=working/status=draft after the execute call later rejects.
        # Mirrors execution/views.py:503-515.
        if tenant:
            from tenants.guards import check_credits_balance
            can, _ = check_credits_balance(tenant)
            if not can:
                raise BusinessError(
                    4050003,
                    params={"balance": str(tenant.credits_balance)},
                )

        created_agents = []
```

Note: `BusinessError` is already imported at top-level (`api/views.py:13`), no extra import needed. `check_credits_balance` follows the lazy-import convention used elsewhere in this file (e.g., line 199, 1948).

### - [ ] Step 4: Run test to verify it passes

```bash
cd /Users/prayer/yiju/backend && pytest tests/confirm_team_balance_gate_test.py -v
```

Expected: both tests **PASS**.

### - [ ] Step 5: Run the broader test suite to catch regressions

```bash
cd /Users/prayer/yiju/backend && pytest tests/business_error_balance_test.py tests/guards_overdraft_test.py tests/confirm_team_balance_gate_test.py -v
```

Expected: all tests PASS. (Existing execute-endpoint balance test and overdraft guard test should still pass — gate is additive,not modifying their paths.)

### - [ ] Step 6: Commit

```bash
cd /Users/prayer/yiju/backend && git add api/views.py tests/confirm_team_balance_gate_test.py
cd /Users/prayer/yiju/backend && git commit -m "feat(api): balance gate at confirm-team entry

Block team confirmation for insufficient-balance tenants so the
PricingModal can fire at button-click instead of leaving projects
stuck in phase=working/status=draft after execute rejects them.

Mirrors the gate in execution/views.py:503-515. New test file
confirm_team_balance_gate_test.py covers both insufficient and
funded tenant paths."
```

---

## Task 2: Frontend pre-flight + PricingModal in TeamFormTree

**Files:**
- Modify: `frontend/src/components/TeamFormTree/TeamFormTree.tsx`
  - `handleStartProject` (around line 804)
  - Imports at top
  - JSX render section near other modals/portals

### - [ ] Step 1: Read the current handleStartProject and imports

```bash
cd /Users/prayer/yiju/frontend && grep -n "import.*PricingModal\|import.*getQuota\|handleStartProject\|^import" src/components/TeamFormTree/TeamFormTree.tsx | head -25
```

Confirm the file does **not** yet import `PricingModal` or `getQuota`. Note the existing import block location and the `handleStartProject` definition starts near line 803-848.

### - [ ] Step 2: Add imports

Find the existing import block at the top of `frontend/src/components/TeamFormTree/TeamFormTree.tsx`. Add these two lines alongside other component / api imports (group with similar imports):

```ts
import { PricingModal } from "@/components";
import { getQuota } from "@/api/tenant";
```

Note: `@/components` already re-exports `PricingModal` (see `frontend/src/components/index.ts:15`). `getQuota` is the exact symbol from `frontend/src/api/tenant.ts:69`.

### - [ ] Step 3: Add showPricingModal state

Find the existing `useState` block near `const [isStarting, setIsStarting] = useState<boolean>(false);` (line 235). Add right after it:

```ts
const [showPricingModal, setShowPricingModal] = useState<boolean>(false);
```

### - [ ] Step 4: Add pre-flight check in handleStartProject

Find the existing `handleStartProject` at line 803-848. The current body starts with:

```tsx
  const handleStartProject = useCallback(async () => {
    if (isStarting || !projectId) return;

    setIsStarting(true);

    // 从当前节点状态读取主槽位卡片数据（纯内存操作）
    const primarySlots = nodes.filter(
      (n) =>
        n.type === "slot" &&
        (n.data as SlotNodeData | undefined)?.isPrimarySlot,
    );
    ...
```

Wrap the body in a `try / finally` and insert the pre-flight at the very top of the `try`:

```tsx
  const handleStartProject = useCallback(async () => {
    if (isStarting || !projectId) return;

    setIsStarting(true);
    try {
      // Pre-flight balance check: if the tenant is overdrawn, surface
      // the PricingModal at button-click instead of letting confirm-team
      // reject later (server-side gate is the authoritative backstop).
      // If getQuota itself fails (network/5xx), fall through — server gate
      // will catch real overdrafts.
      let quota = null;
      try {
        quota = await getQuota();
      } catch {
        // intentional fallthrough; rely on server gate
      }
      if (quota && !quota.hasBalance) {
        setShowPricingModal(true);
        return;
      }

      // 从当前节点状态读取主槽位卡片数据（纯内存操作）
      const primarySlots = nodes.filter(
        (n) =>
          n.type === "slot" &&
          (n.data as SlotNodeData | undefined)?.isPrimarySlot,
      );
      const slotCards = primarySlots
        .map((slot) => (slot.data as SlotNodeData)?.card)
        .filter((card): card is SlotCardData => !!card && !!card._role);

      if (slotCards.length === 0) {
        antMessage.error("请至少选择一个 Agent");
        return;
      }

      const requirementText = requirements.map((r) => r.content).join("\n");

      // 立即跳转，将启动所需数据通过 state 传递
      navigate(`/monitoring/${projectId}`, {
        state: {
          messages,
          requirements,
          projectId,
          launchData: {
            slotCards,
            conversationId,
            requirementText,
          },
        },
      });
    } finally {
      setIsStarting(false);
    }
  }, [
    navigate,
    messages,
    requirements,
    conversationId,
    projectId,
    isStarting,
    nodes,
  ]);
```

**What changed concretely:**
1. Wrapped existing body in `try { ... } finally { setIsStarting(false); }` (previously `setIsStarting(false)` ran inline only on `slotCards.length === 0`, leaving the button locked on success path — which was OK because the page navigates away; with try/finally it's also reset on the pre-flight reject path so the user can reopen PricingModal or retry).
2. Removed the inline `setIsStarting(false)` on the empty-slotCards branch (now handled by `finally`).
3. Inserted pre-flight `getQuota` block at top.

The dependency list stays identical (no new variables captured — `getQuota` is a module-level import, `setShowPricingModal` is a setter so React guarantees stable identity).

### - [ ] Step 5: Render PricingModal at component bottom

Find the closing `</>` or top-level wrapper of the TeamFormTree return JSX. Locate where other inline modals or portals are rendered (search for existing `Modal` / `Drawer` / portal patterns in the file). Add just inside the outermost fragment/wrapper, alongside other floating UI:

```tsx
{showPricingModal && (
  <PricingModal handleShowModal={() => setShowPricingModal(false)} />
)}
```

If no existing inline modal is found, place it right before the closing tag of the root return element (mirrors `HomePage.tsx:1397` and `OverviewHistory.tsx:499` patterns).

### - [ ] Step 6: Type-check and lint

```bash
cd /Users/prayer/yiju/frontend && npx tsc --noEmit 2>&1 | head -30
cd /Users/prayer/yiju/frontend && npm run lint 2>&1 | tail -30
```

Expected: zero TypeScript errors related to your changes; lint passes (warnings unrelated to your changes are OK if pre-existing).

### - [ ] Step 7: Build verification

```bash
cd /Users/prayer/yiju/frontend && npm run build 2>&1 | tail -20
```

Expected: build succeeds. (No new dependencies added — only existing imports from `@/components` and `@/api/tenant`.)

### - [ ] Step 8: Commit

```bash
cd /Users/prayer/yiju/frontend && git add src/components/TeamFormTree/TeamFormTree.tsx
cd /Users/prayer/yiju/frontend && git commit -m "feat(team): pre-flight balance check on 确认团队 button

Call getQuota() before navigating to /monitoring/:id. If
hasBalance=false, open PricingModal instead of navigating, so
overdrawn tenants get the recharge prompt at button-click rather
than landing on a working page that shows 'draft' forever
(prod case: user 127, project 689 on 2026-05-15).

Backend gate at /confirm-team/ is the authoritative backstop;
this is the UX-side fast-path."
```

---

## Task 3: Staging deployment + smoke test

按 user CLAUDE.md "实施只到 staging,prod 由用户手动触发"。本任务到 staging 为止,不动 prod。

### - [ ] Step 1: Deploy backend to staging

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy
```

Expected: 输出包含 `git pull` 结果、`migrate` 成功、三个 service (`hivecore-backend`, `hivecore-celery`, `hivecore-celery-chat`) `active (running)`.

### - [ ] Step 2: Verify staging backend up

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh health
```

Expected: `https://testapi.yisuitec.com/` 返回健康响应。

### - [ ] Step 3: Build + deploy frontend to staging (bittest.yisuitec.com)

```bash
cd /Users/prayer/yiju/frontend && npm run build
cd /Users/prayer/yiju/frontend && aliyun oss sync dist/ oss://test-hives/ \
    --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
cd /Users/prayer/yiju/frontend && aliyun cdn RefreshObjectCaches \
    --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

Expected: oss sync 完成、CDN 刷新提交成功。

Reference: project memory `aliyun_staging_environments` and `aliyun_frontend_infra` — bittest → test-hives bucket。

### - [ ] Step 4: Manual smoke — overdrawn path

Setup: 在 staging 库找一个 `wallet_balance < 0` 的 tenant,登录其用户 (or 临时把测试账号的 `wallet_balance` 调成 -1 元)。

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell" <<'PYEOF'
from tenants.models import Tenant
# 列出可用 staging tenant
for t in Tenant.objects.all()[:10]:
    print(t.id, t.slug, t.wallet_balance, t.has_balance)
PYEOF
```

Choose an overdrawn tenant (or temporarily set one negative — restore afterwards). Login at `https://bittest.yisuitec.com/` as that tenant's user, create a project through chat, reach the team-confirmation step, click **"确认团队,开始执行"**.

Expected:
- 页面**不**跳转到 `/monitoring/:id`
- `PricingModal` 弹窗出现 (积分充值 / 订阅卡片)
- 关闭弹窗后留在团队组建页,按钮可重新点击

### - [ ] Step 5: Manual smoke — funded path

Setup: 用一个 `wallet_balance > 0` 的 tenant 重复上述流程。

Expected:
- 点击"确认团队,开始执行" → 正常跳转 `/monitoring/:id`
- `MonitoringPage` 显示启动进度 → `ExecutionRound` 创建 → 进入 SSE 连接
- 项目 `status` 从 `draft` 变为 `in_progress`,`phase` 从 `team_building` 变为 `working`

### - [ ] Step 6: Direct API smoke (bypassing frontend pre-flight)

验证后端 gate 独立生效(模拟老前端 / 直调场景):

```bash
# 用透支 tenant 的 access token
curl -X POST https://testapi.yisuitec.com/api/v1/projects/<PROJECT_ID>/confirm-team/ \
  -H "Authorization: Bearer <TOKEN>" \
  -H "Content-Type: application/json" \
  -d '{"selections":[{"selected_type":"metaso","metaso_agent":{"name":"x"}}]}'
```

Expected: HTTP 422, body 含 `"code": 4050003` 和 `"balance": "<负数>"`.

### - [ ] Step 7: Restore any tweaked staging tenant balance

如果 Step 4 临时改了 `wallet_balance`,这步恢复:

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell" <<'PYEOF'
from decimal import Decimal
from tenants.models import Tenant
t = Tenant.objects.get(slug="<the-slug-you-tweaked>")
t.wallet_balance = Decimal("<original-value>")
t.save(update_fields=["wallet_balance"])
print("restored", t.slug, t.wallet_balance)
PYEOF
```

### - [ ] Step 8: Report

向 user 报告 staging 验证结果:每条 expected 是否达成,后端日志是否打到 4050003,前端是否弹 PricingModal。**不**触发 prod 部署 — 等 user 显式指令。

---

## Self-Review Notes

- **Spec coverage** ✓:Component 1 (后端 gate) → Task 1;Component 2 (前端预检 + Modal) → Task 2;Component 3 (测试) → Task 1 Step 1/2/4/5 (后端) + Task 3 Step 4/5/6 (前端 manual smoke + curl)。Non-Goals 已显式不做(Section 3、stuck 项目修复、errorHandler 修改)。
- **Placeholders** ✓:无 TBD / TODO / "implement similar"。每个 code block 是完整可粘贴内容。
- **Type / signature consistency** ✓:`getQuota()` 返回 `QuotaInfo`,`hasBalance: boolean` (`api/tenant.ts:29`);`PricingModal` props `handleShowModal: () => void` (与 HomePage / OverviewHistory 用法一致);后端 `BusinessError(4050003, params={"balance": str(...)})` 与 `execution/views.py:513-515` 完全对称。
- **Risk reminder**:Task 3 Step 4 如果临时改 staging tenant 余额,Step 7 必须恢复 — 不要遗忘。
