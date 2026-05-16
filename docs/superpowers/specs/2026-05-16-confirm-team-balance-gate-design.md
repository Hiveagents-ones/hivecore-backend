# Confirm-Team Balance Gate

**Date**: 2026-05-16
**Author**: 调查驱动 (user 127 / phone_13458513109, project 689 "水杯包装设计")
**Scope**: backend `api/views.py:confirm_team` + frontend `TeamFormTree.handleStartProject`

## Problem

透支租户走完团队组建后,前端"确认团队,开始执行"按钮把用户带到工作页面 (`phase=working`),但 `POST /projects/:id/execute/` 被 `check_credits_balance` 拦截抛 `BusinessError(4050003)`,`ExecutionRound` 未创建,`Project.status` 维持 `draft`。用户看到的页面显示"草稿",体感是"按钮按了没反应、状态卡住"。

5/15 当天后端日志记录 12 次 4050003,时间戳与项目 689/690 的 `updated_at` 精确对应。生产库 `phase=working AND status=draft` 的 stuck 项目共 33 个(部分由此原因导致)。

根因:**balance gate 只在 execute 节点(`execution/views.py:507`)拦截,confirm-team 节点没拦,导致用户视觉上"进了工作页面"才被拒**。

## Goal

把 balance gate 前移到 confirm-team 节点(前端按钮按下瞬间 + 后端 `confirm-team` 入口),余额不足直接弹现有 `PricingModal`,不跳转、不进 working phase。

## Non-Goals

- 不引入全局 `PricingModal` Provider / store (沿用现有局部 state 模式)
- 不修复存量 33 个 stuck 项目 (用户决定不动)
- 不补 Section 3 (useLaunchSequence 内 4050003 兜底导回 home + 自动弹弹窗)
- 不改 `errorHandler.ts` 中 4050003 的 action 类型 (现有 message modal 作为最后兜底保留)
- 不动 `execute` 接口的 balance gate (它是更后端的兜底,保留)
- 不重写 4050003 文案 (本次只是把触发位置前移)

## Architecture

```
[TeamFormTree.handleStartProject]   ←── 用户点击"确认团队,开始执行"
    │
    ├─→ await getQuota()             ←── 前端预检(已有 api/tenant.ts:69)
    │     ├─ quota.hasBalance=true   → navigate('/monitoring/:id') 原流程
    │     └─ quota.hasBalance=false  → setShowPricingModal(true)
    │                                  不跳转,不调 confirmTeam
    │
[MonitoringPage useLaunchSequence → confirmTeam]
    │     POST /projects/:id/confirm-team/
    │
[api.views.confirm_team]            ←── 后端兜底
    │     新增 check_credits_balance(tenant) gate
    │     不足 → BusinessError(4050003) → 422
    │     足  → 走原 team 装配 + phase=WORKING
```

两道防线:前端预检负责 UX 流畅 (不浪费一次失败 RTT),后端 gate 负责权威 (老前端 / 直调 API 也被拦)。

## Components

### Component 1 — 后端 confirm-team balance gate

**File**: `backend/api/views.py` (`confirm_team`, line 418-604)

**Change**: `tenant = getattr(request, 'tenant', None)` 已在 line 440 取出。在 line 440 之后、`transaction.atomic()` block (line 445) 之前,复用现有 tenant 变量插入 gate:

```python
# (line 440 已有) tenant = getattr(request, 'tenant', None)
if tenant:
    from tenants.guards import check_credits_balance
    can, _ = check_credits_balance(tenant)
    if not can:
        from core._exceptions import BusinessError
        raise BusinessError(
            4050003,
            params={"balance": str(tenant.credits_balance)},
        )
```

写法与 `execution/views.py:507-515` 对称(同样的 guard 函数 + 同样的 BusinessError + 同样的 params 形状)。

**Why this position**: 必须在任何 side-effect (line 447 `project.team_members.all().delete()`、创建 Metaso agent、写 TeamMember、改 `project.phase`) 之前。`check_credits_balance` 已有,错误码 `4050003` 已注册,无需新增定义。`BusinessError` 已在同函数 line 436-437 lazy import 过一次,这里再 import 一次保持就近可读。

**Interface**: 不动 confirm-team 的请求 / 响应 schema。仅在透支租户路径返回 HTTP 422 + body `{code: 4050003, params: {balance: "..."}}`。

### Component 2 — 前端预检 + 局部 PricingModal

**File**: `frontend/src/components/TeamFormTree/TeamFormTree.tsx`

**Changes**:

1. `handleStartProject` (line 804) 入口加预检:
   ```tsx
   const handleStartProject = useCallback(async () => {
     if (isStarting || !projectId) return;
     setIsStarting(true);
     try {
       let quota;
       try {
         quota = await getQuota();
       } catch {
         quota = null;  // 接口抖动放行,后端兜底
       }
       if (quota && !quota.hasBalance) {
         setShowPricingModal(true);
         return;  // 不跳转
       }
       // ... 原 slotCards 校验 + navigate 逻辑
     } finally {
       setIsStarting(false);
     }
   }, [...]);
   ```

2. 组件内新增 state + 渲染 `PricingModal`,与 HomePage (line 1397) / OverviewHistory (line 499) 同模式:
   ```tsx
   const [showPricingModal, setShowPricingModal] = useState(false);
   // JSX 末尾
   {showPricingModal && (
     <PricingModal handleShowModal={() => setShowPricingModal(false)} />
   )}
   ```

**Why `getQuota` 失败放行**: `getQuota` 接口偶发 5xx / 网络抖动时不应锁死团队启动按钮,后端 confirm-team gate 是权威防线。

**Why local state**: 现有代码库 PricingModal 一律由消费方持有局部 state,不引入新的 store / provider。

### Component 3 — 测试

- **Backend unit test** (`backend/tests/`,沿用现有 pytest 模式)
  - 准备透支 tenant fixture (`wallet_balance < 0`, `overdraft_limit = 0`)
  - POST `/api/v1/projects/:id/confirm-team/` → 断言 422 + `code=4050003`
  - 富余 tenant → 断言 200 + 现有 team_members 字段
- **Frontend manual smoke** (staging)
  - 用 user 127 (现状已透支) 登录 → 走完团队组建 → 点"确认团队,开始执行" → 应**不跳转 + 弹 PricingModal**
  - 给用户 127 充值 → 重试 → 应正常跳到 MonitoringPage 并执行

## Data Flow

1. 用户在 TeamFormTree 页面点击"确认团队,开始执行"
2. 前端 `handleStartProject` 触发 → 调 `GET /api/v1/tenant/quota/` → 检查 `hasBalance`
3a. 余额充足 → 路由 `/monitoring/:id` → MonitoringPage 内 `useLaunchSequence` 调 `POST /confirm-team/` → 后端 gate 通过 → team 装配 + `phase=WORKING` → `POST /execute/` → ExecutionRound 创建
3b. 余额不足 → 直接 `setShowPricingModal(true)` → 用户在 PricingModal 中充值或关闭 → 关闭后停留在团队组建页,可重新点击
3c. 罕见竞态:前端预检通过但中间余额耗尽 → confirm-team 返回 4050003 → useLaunchSequence catch(err) → 当前无 4050003 分支,沿用现有 fail path (MonitoringPage 显示错误状态)。本次不优化,留待后续按真实流量决定是否补 Section 3。

## Error Handling

| 场景 | 行为 |
|------|------|
| `getQuota` 5xx / 网络错 | 视为放行,继续 navigate;后端 gate 兜底拦截 |
| `getQuota` 返回 `hasBalance=false` | 不跳转,弹 PricingModal,按钮回弹 |
| confirm-team 422 / 4050003 | 沿用现有 useLaunchSequence catch 路径 (进 fail state,本次不新增 UI 处理) |
| confirm-team 其他错误 | 现有 useLaunchSequence catch 路径不变 |

axios 拦截器 (`api/client.ts:88-147`) 只处理 401 token 刷新,其余错误透传给调用方。useLaunchSequence catch 当前显式分支:409 / 429。其他状态码 (含 422) 走最外层 throw,MonitoringPage 显示失败 state。本设计**不**在 useLaunchSequence 内为 4050003 加分支 — 那是 Section 3,显式不做。

## Migration / Rollout

- 后端先发,无破坏性 (只在透支租户路径新增一道 4050003);前端发布前后兼容
- 前端跟着发布即可,无需 feature flag (memory: HiveCore 不做灰度)
- 存量 stuck 项目按用户决策不动,自然废弃

## Risks

1. **`getQuota` 接口语义变化**:目前返回 `hasBalance: boolean`,直接由后端 `Tenant.has_balance` 投射 → 后端模型字段变名会同步坏 quota API,但 `Tenant.has_balance` 是模型上的稳定属性,风险低
2. **PricingModal 弹出但用户充值后没自动重试**:用户关闭弹窗后留在团队组建页,需手动再点"确认团队,开始执行"。可接受 — 充值完一般需要刷新页面 / 确认到账
3. **预检接口加一次 RTT**:`getQuota` 走 GET 轻量请求,延迟 ~50-200ms,可接受

## Open Questions

无 (设计已与用户对齐:Section 1+2 采纳,Section 3 不做,存量项目不动)。
