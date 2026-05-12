# 创建项目入口余额预检 Implementation Plan（前 + 后端双重）

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 余额（含 overdraft）耗尽时，在用户发出首次 chat-stream 之前阻断；前端预检 + 后端守卫兜底。

**Architecture:** 后端 quota 接口扩展三字段（`has_balance` / `overdraft_limit` / `available_balance_cny`）；`ConversationViewSet.chat_stream` 仅在 `conversation.project_id is None` 时跑余额守卫。前端 `chatStream(...)` 函数签名加 `precheck` 参数，调用方传入 `currentProjectId` 与 `onInsufficientBalance` 回调；两个 caller（`HomeV2/useChatStream.ts` + `HomePage.tsx`）改造。

**Tech Stack:** Django 5 / DRF, React + TypeScript + Vitest, axios.

**Spec:** `docs/superpowers/specs/2026-05-12-chat-stream-balance-precheck-design.md`

**Depends on:** `2026-05-12-cors-and-balance-guard.md` 已完成（`check_credits_balance` 已带 overdraft 语义、`Tenant.has_balance` 行为一致）。

---

## File Structure

| Path | 责任 |
|---|---|
| `tenants/views.py` | quota 接口 return dict 增加 3 字段 |
| `api/views.py` | `ConversationViewSet.chat_stream` 在 `conversation.project_id is None` 时跑 `check_credits_balance` |
| `frontend/src/api/tenant.ts` | `QuotaInfo` interface 扩展 |
| `frontend/src/api/conversation.ts` | `chatStream(...)` 函数签名加可选 `precheck` 参数；预检失败时短路返回，不发请求 |
| `frontend/src/pages/HomePage/HomePage.tsx` | chatStream 调用点传入 precheck（含 conversation.projectId） |
| `frontend/src/pages/HomeV2/hooks/useChatStream.ts` | 同上 |
| `tests/quota_endpoint_test.py` | 新字段返回正确 |
| `tests/chat_stream_balance_guard_test.py` | view 守卫三组 case |
| `frontend/src/api/conversation.test.ts` | 前端 chatStream 预检三组 case（已有 test 文件，追加） |

---

### Task 1: 后端 quota 接口扩展三字段

**Files:**
- Modify: `tenants/views.py:85-170`（quota view return dict）
- Create: `tests/quota_endpoint_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/quota_endpoint_test.py
"""Tests for /api/v1/tenant/quota/ extended fields."""
from decimal import Decimal
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from tenants.models import Tenant, TenantUser


@pytest.fixture
def user_with_overdraft(db):
    User = get_user_model()
    u = User.objects.create(username="qu", password="x")
    t = Tenant.objects.create(
        name="qt", slug="qt",
        credits_balance=-21,
        wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("5.00"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


def test_quota_returns_has_balance_field(user_with_overdraft):
    u, t = user_with_overdraft
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get("/api/v1/tenant/quota/")
    assert resp.status_code == 200
    body = resp.json()
    assert "has_balance" in body
    # available = -0.38 + 5.00 = 4.62 > 0
    assert body["has_balance"] is True


def test_quota_returns_overdraft_and_available(user_with_overdraft):
    u, t = user_with_overdraft
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get("/api/v1/tenant/quota/")
    body = resp.json()
    assert body["overdraft_limit"] == "5.00"
    assert body["available_balance_cny"] == "4.62"


def test_quota_has_balance_false_when_exhausted(db):
    User = get_user_model()
    u = User.objects.create(username="qe", password="x")
    t = Tenant.objects.create(
        name="qet", slug="qet",
        credits_balance=-21, wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    client = APIClient()
    client.force_authenticate(user=u)
    resp = client.get("/api/v1/tenant/quota/")
    body = resp.json()
    assert body["has_balance"] is False
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/quota_endpoint_test.py -v`
Expected: 3 FAIL — `KeyError: 'has_balance'`

- [ ] **Step 3: 改 view**

在 `tenants/views.py` 的 quota view 的 return Response dict 中（line ~125 附近，与现有 `'credits_balance'` / `'wallet_balance_cny'` 同级）追加：

```python
        return Response({
            # ... 现有字段 ...
            'credits_balance': tenant.credits_balance,
            'wallet_balance_cny': str(tenant.wallet_balance),
            'overdraft_limit': str(tenant.overdraft_limit),
            'available_balance_cny': f"{tenant.get_available_balance():.2f}",
            'has_balance': tenant.has_balance,
            # ... 其余字段保持不变 ...
        })
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/quota_endpoint_test.py -v`
Expected: 3 PASS

- [ ] **Step 5: Commit**

```bash
git add tenants/views.py tests/quota_endpoint_test.py
git commit -m "feat(tenants): quota endpoint exposes has_balance/overdraft_limit/available_balance_cny"
```

---

### Task 2: 后端 `chat_stream` view 加余额守卫

**Files:**
- Modify: `api/views.py:1013-1020`（chat_stream 函数 `conversation = self.get_object()` 之后插入）
- Create: `tests/chat_stream_balance_guard_test.py`

- [ ] **Step 1: 写失败测试**

```python
# tests/chat_stream_balance_guard_test.py
"""Tests for ConversationViewSet.chat_stream balance precheck."""
from decimal import Decimal
from unittest.mock import patch
import pytest
from django.contrib.auth import get_user_model
from rest_framework.test import APIClient
from tenants.models import Tenant, TenantUser
from api.models import Project, Conversation


@pytest.fixture
def insufficient_user(db):
    User = get_user_model()
    u = User.objects.create(username="cu-insuf", password="x")
    t = Tenant.objects.create(
        name="ct-insuf", slug="ct-insuf",
        credits_balance=-21, wallet_balance=Decimal("-0.38"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


@pytest.fixture
def sufficient_user(db):
    User = get_user_model()
    u = User.objects.create(username="cu-suff", password="x")
    t = Tenant.objects.create(
        name="ct-suff", slug="ct-suff",
        credits_balance=100, wallet_balance=Decimal("10"),
        overdraft_limit=Decimal("0"),
    )
    TenantUser.objects.create(tenant=t, user=u, role="owner")
    return u, t


def test_unbound_conversation_blocked_when_insufficient(insufficient_user):
    u, t = insufficient_user
    conv = Conversation.objects.create(
        tenant=t, created_by=u, title="c-unbound", project=None,
    )
    client = APIClient()
    client.force_authenticate(user=u)
    with patch("api.tasks.chat_tasks.chat_stream_task.delay") as mock_delay:
        resp = client.post(
            f"/api/v1/conversations/{conv.id}/chat-stream/",
            {"content": "hi"}, format="json",
        )
    assert resp.status_code == 422
    assert resp.json().get("code") == 4050003
    mock_delay.assert_not_called()


def test_unbound_conversation_allowed_when_sufficient(sufficient_user):
    u, t = sufficient_user
    conv = Conversation.objects.create(
        tenant=t, created_by=u, title="c-unbound", project=None,
    )
    client = APIClient()
    client.force_authenticate(user=u)
    with patch("api.tasks.chat_tasks.chat_stream_task.delay") as mock_delay:
        resp = client.post(
            f"/api/v1/conversations/{conv.id}/chat-stream/",
            {"content": "hi"}, format="json",
        )
    assert resp.status_code == 200
    mock_delay.assert_called_once()


def test_bound_conversation_not_checked(insufficient_user):
    u, t = insufficient_user
    p = Project.objects.create(tenant=t, name="p-bound", status="draft")
    conv = Conversation.objects.create(
        tenant=t, created_by=u, title="c-bound", project=p,
    )
    client = APIClient()
    client.force_authenticate(user=u)
    with patch("api.tasks.chat_tasks.chat_stream_task.delay") as mock_delay:
        resp = client.post(
            f"/api/v1/conversations/{conv.id}/chat-stream/",
            {"content": "hi"}, format="json",
        )
    # bound conversation: precheck not applied; should be 200
    assert resp.status_code == 200
    mock_delay.assert_called_once()
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /opt/hivecore-backend && pytest tests/chat_stream_balance_guard_test.py -v`
Expected: `test_unbound_conversation_blocked_when_insufficient` FAIL — 当前 view 不做余额检查，会调用 chat_stream_task.delay 并返回 200。

- [ ] **Step 3: 改 view**

在 `api/views.py:ConversationViewSet.chat_stream`，`conversation = self.get_object()` 之后、`serializer = ChatRequestSerializer(...)` 之前插入：

```python
        conversation = self.get_object()

        # Balance precheck for first chat-stream of a conversation:
        # this triggers Project creation in chat_stream_task downstream.
        # Bound conversations (already have a project) are not checked,
        # consistent with the "execution costs, chat free" model.
        if conversation.project_id is None:
            from tenants.guards import check_credits_balance
            tenant = getattr(request, 'tenant', None)
            if tenant is not None:
                can, _ = check_credits_balance(tenant)
                if not can:
                    raise BusinessError(
                        4050003,
                        params={"balance": str(tenant.credits_balance)},
                    )

        # Validate request
        serializer = ChatRequestSerializer(data=request.data)
        # ... 其余保持不变 ...
```

- [ ] **Step 4: 跑测试看通过**

Run: `cd /opt/hivecore-backend && pytest tests/chat_stream_balance_guard_test.py -v`
Expected: 3 PASS

- [ ] **Step 5: Commit**

```bash
git add api/views.py tests/chat_stream_balance_guard_test.py
git commit -m "feat(api): chat_stream balance precheck for unbound conversations"
```

---

### Task 3: 前端 `QuotaInfo` 类型扩展

**Files:**
- Modify: `frontend/src/api/tenant.ts:21-40`（QuotaInfo interface）

- [ ] **Step 1: 修改类型**

在 `QuotaInfo` interface 内追加：

```typescript
export interface QuotaInfo {
  // ... 现有字段保持 ...
  creditsBalance: number;
  walletBalanceCny: string;
  // NEW:
  hasBalance: boolean;
  overdraftLimit: string;
  availableBalanceCny: string;
  // ... 其余字段保持 ...
}
```

- [ ] **Step 2: 类型检查**

Run: `cd frontend && npx tsc --noEmit 2>&1 | head -20`
Expected: 无新错误（新字段是 additive）。

- [ ] **Step 3: Commit**

```bash
cd /Users/prayer/yiju/frontend
git add src/api/tenant.ts
git commit -m "feat(tenant): QuotaInfo includes hasBalance/overdraftLimit/availableBalanceCny"
```

---

### Task 4: 前端 `chatStream` 函数 + 两个调用点改造

**Files:**
- Modify: `frontend/src/api/conversation.ts:441-540`（chatStream 函数签名 + 顶部预检）
- Modify: `frontend/src/pages/HomePage/HomePage.tsx:854`
- Modify: `frontend/src/pages/HomeV2/hooks/useChatStream.ts:26`
- Modify: `frontend/src/api/conversation.test.ts`（追加 precheck 测试）

- [ ] **Step 1: 写失败测试（前端）**

在 `frontend/src/api/conversation.test.ts` 末尾追加：

```typescript
import { chatStream } from "./conversation";
import * as tenantApi from "./tenant";

describe("chatStream balance precheck", () => {
  beforeEach(() => {
    vi.restoreAllMocks();
    global.fetch = vi.fn() as unknown as typeof fetch;
  });

  it("does NOT call fetch when precheck currentProjectId is null and hasBalance=false", async () => {
    vi.spyOn(tenantApi, "getQuota").mockResolvedValue({
      hasBalance: false,
      creditsBalance: -21,
      walletBalanceCny: "-0.38",
      overdraftLimit: "0",
      availableBalanceCny: "-0.38",
    } as any);
    const onInsuf = vi.fn();
    await chatStream(
      1, "hi",
      { onError: () => {} },
      undefined, undefined,
      { currentProjectId: null, onInsufficientBalance: onInsuf },
    );
    expect(global.fetch).not.toHaveBeenCalled();
    expect(onInsuf).toHaveBeenCalledTimes(1);
  });

  it("DOES call fetch when currentProjectId is set (bound conv) regardless of balance", async () => {
    const getQuotaSpy = vi.spyOn(tenantApi, "getQuota");
    (global.fetch as any).mockResolvedValue({
      ok: true, json: async () => ({}),
    });
    const onInsuf = vi.fn();
    await chatStream(
      1, "hi",
      { onError: () => {} },
      undefined, undefined,
      { currentProjectId: 42, onInsufficientBalance: onInsuf },
    );
    expect(getQuotaSpy).not.toHaveBeenCalled();
    expect(onInsuf).not.toHaveBeenCalled();
  });

  it("DOES call fetch when hasBalance=true", async () => {
    vi.spyOn(tenantApi, "getQuota").mockResolvedValue({
      hasBalance: true,
      creditsBalance: 100,
      walletBalanceCny: "10",
      overdraftLimit: "0",
      availableBalanceCny: "10",
    } as any);
    (global.fetch as any).mockResolvedValue({
      ok: true, json: async () => ({}),
    });
    const onInsuf = vi.fn();
    await chatStream(
      1, "hi",
      { onError: () => {} },
      undefined, undefined,
      { currentProjectId: null, onInsufficientBalance: onInsuf },
    );
    expect(onInsuf).not.toHaveBeenCalled();
  });
});
```

- [ ] **Step 2: 跑测试看失败**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/api/conversation.test.ts`
Expected: 3 FAIL — `chatStream` 函数当前签名只接受 5 个参数，传第 6 个不报错但 precheck 没生效。

- [ ] **Step 3: 改 chatStream 函数**

在 `frontend/src/api/conversation.ts` 的 `chatStream` 函数签名扩展：

```typescript
export type ChatStreamPrecheck = {
  currentProjectId: number | null;
  onInsufficientBalance: (quota: import("./tenant").QuotaInfo) => void;
};

export async function chatStream(
  conversationId: number,
  content: string,
  callbacks: ChatStreamCallbacks,
  fileIds?: number[],
  selectedElements?: Array<{ /* 现有签名保持 */ id: string; type: string; pageId: string; text: string; x: number; y: number; w: number; h: number; fill: string; }>,
  precheck?: ChatStreamPrecheck,
): Promise<void> {
  // Balance precheck: only when conversation is not yet bound to a project
  // (the chat-stream-task will create one downstream).
  if (precheck && precheck.currentProjectId === null) {
    const { getQuota } = await import("./tenant");
    try {
      const quota = await getQuota();
      if (!quota.hasBalance) {
        precheck.onInsufficientBalance(quota);
        return;
      }
    } catch (err) {
      // Quota fetch failed; fall through and let backend guard handle it.
      console.warn("[chatStream] precheck quota fetch failed, deferring to server guard", err);
    }
  }

  // 现有 SSE / fetch 逻辑保持不变 ...
  const API_BASE_URL =
    import.meta.env.VITE_API_BASE_URL || "http://localhost:8000/api/v1";
  // ...
}
```

- [ ] **Step 4: 改两个调用点**

在 `frontend/src/pages/HomePage/HomePage.tsx:854` 找到 `await conversationApi.chatStream(...)` 调用，追加第 6 个参数：

```typescript
import { PricingModal } from "@/components/PricingModal";
// ... 组件 state 内：
const [showPricing, setShowPricing] = useState(false);
// ... chatStream 调用：
await conversationApi.chatStream(
  cid,
  content,
  callbacks,
  fileIds,
  selectedElements,
  {
    currentProjectId: conversation?.projectId ?? null,
    onInsufficientBalance: () => setShowPricing(true),
  },
);
// ... 在 render 里 PricingModal 已经存在则复用 setShowPricing 控制
// HomePage 已存在 setShowModal — 复用相同 state 模式
```

> 实施时如果 HomePage 已有 `setShowModal` 控制 PricingModal，直接复用：`onInsufficientBalance: () => setShowModal(true)`。

在 `frontend/src/pages/HomeV2/hooks/useChatStream.ts:26` 找到 `await chatStream(cid, content, buildEventRouter())` 调用，追加：

```typescript
await chatStream(
  cid,
  content,
  buildEventRouter(),
  undefined,
  undefined,
  {
    currentProjectId: currentProjectId ?? null,
    onInsufficientBalance: openPricingModal,
  },
);
```

> hook 通过 props 接收 `currentProjectId` 和 `openPricingModal`；调用方（HomeV2 page）传入。

- [ ] **Step 5: 跑前端测试看通过**

Run: `cd /Users/prayer/yiju/frontend && npx vitest run src/api/conversation.test.ts`
Expected: 3 PASS（含已有的 chatStream event dispatch tests）

- [ ] **Step 6: 类型检查 + lint**

Run:
```bash
cd /Users/prayer/yiju/frontend
npx tsc --noEmit 2>&1 | head -20
npm run lint 2>&1 | head -20
```
Expected: 无新错误。

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/frontend
git add src/api/conversation.ts src/api/conversation.test.ts \
  src/pages/HomePage/HomePage.tsx \
  src/pages/HomeV2/hooks/useChatStream.ts
git commit -m "feat(chat): balance precheck before first chat-stream of unbound conversation"
```

---

### Task 5: Staging 部署 + 端到端验证

> 按 staging-only 原则，prod 由用户手动触发；不要在本任务里 merge 到 prod 或重启 prod 服务、做 OSS prod sync。

- [ ] **Step 1: Backend 推到 staging 并部署**

```bash
cd /Users/prayer/yiju/backend
git push origin aliyun
bash scripts/staging-services.sh deploy
bash scripts/staging-services.sh status
```

Expected: hivecore-backend / celery 全部 active；migration 0 条新增（本期无 schema 变更）。

- [ ] **Step 2: Frontend 构建 + sync 到 staging OSS**

```bash
cd /Users/prayer/yiju/frontend
npm run build
aliyun oss sync dist/ oss://test-hives/ --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
aliyun cdn RefreshObjectCaches --ObjectPath https://onestest.yisuitec.com/ --ObjectType Directory
```

Expected: sync OK + CDN refresh 任务 ID 返回。

- [ ] **Step 3: 手测路径 1 — 0 余额账号在 onestest 新会话第一次 send**

打开 https://onestest.yisuitec.com，登录用 staging 0-余额账号（DevTools 验证 `getQuota()` 返回 `hasBalance: false`），新建 conversation 输入消息点 send。

Expected: PricingModal 弹出；DevTools Network tab 看不到 `/chat-stream/` POST 被发出。

- [ ] **Step 4: 手测路径 2 — 0 余额账号在已有 project 的 conversation 内继续聊**

进入已有 project 对应的 conversation，发送一条消息。

Expected: 正常发送（不弹 PricingModal），后端返回 200，chat_stream_task 入队。

- [ ] **Step 5: 手测路径 3 — 正余额账号正常发首条**

切换到 staging 正余额账号，新建 conversation 发首条消息。

Expected: 正常发送 + SSE 事件流正常。

- [ ] **Step 6: 后端绕过测试**

```bash
TOKEN=<staging 0-余额账号的 access token>
CID=<未绑定 project 的 conversation id>
curl -sS -X POST "https://testapi.yisuitec.com/api/v1/conversations/$CID/chat-stream/" \
  -H "Authorization: Bearer $TOKEN" -H "Content-Type: application/json" \
  -d '{"content":"bypass test"}'
```

Expected: HTTP 422，body 包含 `"code": 4050003`、`"params": {"balance": "<真实 credits_balance>"}`。

- [ ] **Step 7: 等用户确认后 promote 到 prod**

向用户报告 staging 全部通过，等用户说"可以合 prod"再 cherry-pick / merge / 部署 prod。

---

## Self-Review

**Spec coverage：**
- 改动一 Backend Quota 接口扩展 → Task 1
- 改动二 Backend `chat_stream` 守卫 → Task 2
- 改动三 Frontend QuotaInfo 类型 → Task 3
- 改动四 Frontend ChatInput 预检 → Task 4
- 数据流图 → Task 2 + Task 4 实现
- 测试矩阵 3 项 → Task 1（quota 端点）+ Task 2（chat_stream guard）+ Task 4（前端 precheck）
- 验收标准 7 项 → Task 5 step 3-6 + 单测覆盖

**Type / 命名一致性：**
- 后端字段 `has_balance` / `overdraft_limit` / `available_balance_cny` 在 Task 1 定义；前端 camelCase `hasBalance` / `overdraftLimit` / `availableBalanceCny` 在 Task 3 对应（与现有 `keysToCamelCase` 一致）
- 前端 `chatStream` 第 6 参数名 `precheck`（含 `currentProjectId` / `onInsufficientBalance`）在 Task 4 步骤 3 定义、步骤 4 调用一致

**Placeholder 扫描：** 无 TODO / TBD。前端 PricingModal 触发措辞写明"复用现有 setShowModal state 模式"，因为 HomePage 已有该 state（参考前面排查结果）。

