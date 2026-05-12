# 创建项目入口余额预检 Design（前端 + 后端双重）

**Date**: 2026-05-12
**Scope**: Backend (`api/views.py`, `tenants/views.py`) + Frontend (`frontend/src/api/tenant.ts`, ChatInput 调用点)
**Goal**: 余额（含 overdraft）耗尽时，在用户发出首次 chat-stream 之前阻断，避免"先建 draft Project + Requirement，执行才被拒"的死路径
**Depends on**: `2026-05-12-cors-and-balance-guard-design.md` 中守卫真值化（`check_credits_balance` 已带 overdraft 语义）

## 背景

实证用户 17882212132 的项目链路：

| 项目 | 创建时间 | 状态 / phase | progress | ExecutionRound |
|---|---|---|---|---|
| 632 | 5/9 11:06 | draft / working | 0% | 0 条 |
| 650 | 5/11 23:47 | draft / team_building | 0% | 0 条 |
| 652 | 5/12 09:43 | draft / working | 0% | 0 条 |

5/9 之后用户余额 credits=-21 / wallet=-0.38 / overdraft=0，每次想跑项目都被 `ExecutionStartView` 守卫拦（5/11 23:50、5/12 08:08/08:09/09:49/09:50 共 5 次 4050003）。Project 已经被建出来 + Requirement 也被解析存了 5-8 条，**只是无法执行**。用户感知就是"项目创建完就卡住"，体感"无法创建项目"。

需求：在用户即将触发 `chat_stream_task`（celery 异步建 Project）之前判定余额，不要让用户填完表才知道没钱。

## 设计目标

- 余额不足时，用户在前端按 send 即弹充值引导（PricingModal），**不发 chat-stream 请求**
- 后端 `ConversationViewSet.chat_stream` 同样守卫兜底（防止前端绕过）
- 仅拦"即将建 Project 的首次 chat-stream"（conversation 未绑定 Project）；项目内对话不拦，与现有"执行才计费、聊天免费"模型一致
- 前端不需要新建任何 API client（复用 `getQuota()`）

非目标：
- 不引入 chat token 计费策略
- 不动现有 `chat_stream_task` celery 实现
- 不缓存余额（每次"未绑定 project 的 chat-stream 前"实时拉，避免与充值/扣费 race）

## 改动一：Backend Quota 接口扩展

`tenants/views.py` 中 `/api/v1/tenant/quota/` 接口的 `QuotaInfo` serializer 增加三个字段：

| 字段 | 类型 | 来源 |
|---|---|---|
| `has_balance` | `bool` | `tenant.has_balance`（已有 property） |
| `overdraft_limit` | `str`（Decimal） | `tenant.overdraft_limit` |
| `available_balance_cny` | `str`（Decimal） | `tenant.get_available_balance()`（已有方法） |

前端用 `has_balance` 直接做布尔判定，不需要自己算 wallet + overdraft（避免精度 / 字段同步问题）。

## 改动二：Backend `chat_stream` 守卫

`api/views.py:ConversationViewSet.chat_stream`（line 1012）开头：

```python
@action(detail=True, methods=["post"], url_path="chat-stream")
def chat_stream(self, request, pk=None):
    conversation = self.get_object()

    # Balance precheck for first chat-stream of a conversation
    # (the one that will trigger Project creation in chat_stream_task)
    if conversation.project_id is None:
        from tenants.guards import check_credits_balance
        can, _ = check_credits_balance(request.tenant)
        if not can:
            raise BusinessError(
                4050003,
                params={"balance": str(request.tenant.credits_balance)},
            )

    # ... 现有逻辑 ...
    chat_stream_task.delay(...)
```

判定条件：
- `conversation.project_id is None`：当前对话尚未绑定 Project，下一次 chat_stream_task 会 `Project.objects.create(...)`（参考 `api/tasks/chat_tasks.py` 三处创建点）
- `not check_credits_balance(...)`：余额（含 overdraft）≤ 0

已绑定 project 的项目内对话不进 if 分支，行为完全不变。

## 改动三：Frontend `getQuota` 类型扩展

`frontend/src/api/tenant.ts` 的 `QuotaInfo` interface 增加：

```typescript
export interface QuotaInfo {
  // ... 现有字段 ...
  hasBalance: boolean;
  overdraftLimit: string;
  availableBalanceCny: string;
}
```

`getQuota()` 函数签名不变（`keysToCamelCase` 自动转换）。

## 改动四：Frontend ChatInput 预检

定位发送点：`frontend/src/` 下调用 chat-stream 的组件（实现时 grep `chat-stream` 或 chat send action）。

在 send handler 顶部插入：

```tsx
const handleSend = async () => {
  // 余额预检：仅在 conversation 尚未绑定 project 时
  if (!conversation.projectId) {
    try {
      const quota = await getQuota();
      if (!quota.hasBalance) {
        showPricingModal({
          reason: "insufficient_balance",
          balance: quota.creditsBalance,
        });
        return;
      }
    } catch (err) {
      // quota 接口失败时不阻塞用户发送，由后端兜底守卫拦截
      console.warn("Quota precheck failed, falling back to server guard", err);
    }
  }

  // 现有 chat-stream POST 逻辑
  await postChatStream(...);
};
```

后端兜底失败时，`apiClient` 拿到 422 + 4050003，复用现有 `errorHandler.ts:429` 的 `"积分不足，当前余额：{balance}"` 模板弹窗。

`showPricingModal` 复用现有 `PricingModal` 组件（前面排查时已发现该组件存在于 `frontend/src/components/PricingModal/`）。

## 数据流

```
[Browser ChatInput.handleSend]
  ├─ if !conversation.projectId:
  │   ├─ getQuota() → quota
  │   ├─ if !quota.hasBalance: PricingModal + return (不发请求)
  │   └─ else: continue
  └─ POST /api/v1/conversations/<id>/chat-stream/

[Backend ConversationViewSet.chat_stream]
  ├─ if conversation.project_id is None:
  │   ├─ check_credits_balance(tenant)
  │   └─ if not can: raise BusinessError(4050003)  ← 兜底
  └─ chat_stream_task.delay(...)  ← 现有路径

[Celery chat_stream_task]
  └─ 现有逻辑无变更
```

## 测试

| 测试文件 | 覆盖 |
|---|---|
| `tests/quota_endpoint_test.py` | `/api/v1/tenant/quota/` 返回 `has_balance` / `overdraft_limit` / `available_balance_cny` 三个新字段；值与 `Tenant.has_balance` / `Tenant.get_available_balance()` 一致 |
| `tests/chat_stream_balance_guard_test.py` | 三组 case：未绑定 project + has_balance=False → 422/4050003；未绑定 + has_balance=True → 200 + 调用 chat_stream_task；已绑定 + has_balance=False → 200（不拦） |
| Frontend `__tests__/ChatInput.balance.test.tsx` | mock getQuota 返回 hasBalance=false，模拟点击 send → 不发请求 + 调 showPricingModal；hasBalance=true → 直接发；conversation.projectId 已存在时不调 getQuota 直接发 |

## 部署 / 回滚

部署顺序（依赖 Spec 1 已上线）：
1. Backend：合 quota serializer 扩展 + chat_stream 守卫 → 重启 hivecore-backend
2. Frontend：合 QuotaInfo 类型扩展 + ChatInput 预检 → 构建 + OSS sync + CDN refresh
3. 手测：用 0 余额账号在 ones.yisuitec.com 上点 send → 弹 PricingModal；正余额账号正常发起对话

回滚：
- Backend：git revert 1 commit
- Frontend：git revert 1 commit + 重新 build / sync
- Quota 接口的新字段属于 additive，前端老版本不受影响（不会读到也不会报错）

## 验收标准

- [ ] `/api/v1/tenant/quota/` 响应包含 `has_balance` / `overdraft_limit` / `available_balance_cny` 三字段
- [ ] 0 余额（含 overdraft）账号在新 conversation 第一次点 send → 不发 chat-stream，弹 PricingModal
- [ ] 0 余额账号在已有 project 的 conversation 内继续对话 → 正常发，不弹
- [ ] 正余额账号在新 conversation 第一次点 send → 正常发，调 chat_stream_task
- [ ] 直接 curl POST /chat-stream（绕过前端）+ 0 余额 + 未绑定 project → 422 + 4050003
- [ ] 同上 + 已绑定 project → 200（不拦）
- [ ] 现有项目内聊天行为无回归

## 范围外（未来工作）

- 余额到账后自动放行 stuck 的 draft 项目
- 工单 watchdog（pending 超时 → upload_failed）
- chat token 计费策略变更（如启用，须重新评估守卫边界）
