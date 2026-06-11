# HomeV2 CouplingModule Balance Gate Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 在 HomeV2 CouplingModule 的"确认开始"按钮加 `getQuota()` 预检,余额不足弹现有 `PricingModal`,把 balance gate 再前移一步;同时给 TeamFormTree 的兜底预检加注释说明 beta 上它是兜底。

**Architecture:** 单文件主修改 + 单文件注释更新。HomeV2 CouplingModule 的 `handleConfirmStart` 从同步改为 `async`,在 `tier === "C"` 复杂度警告**之后**、`navigate('/teamFormTree')` **之前**插入 `getQuota` + PricingModal 渲染。TeamFormTree 仅在 Task 2(commit `5a7b620`)加的预检注释段追加一段 beta-only 说明。

**Tech Stack:** React + TypeScript + Vite + antd Button + zustand(V2 store)。复用现有 `frontend/src/api/tenant.ts:getQuota` 和 `frontend/src/components/PricingModal`。

**Spec reference:** `backend/docs/superpowers/specs/2026-05-16-coupling-confirm-balance-gate-design.md` (commit `91e632c3` on backend beta).

**Branch context:** 全部改动在 **frontend `beta`** 分支(HomeV2 是 beta 主流程)。Backend 不动,无后端 commit。

---

## File Structure

| File | Status | Responsibility |
|------|--------|---------------|
| `frontend/src/pages/HomeV2/modules/coupling/CouplingModule.tsx` | Modify (~20 lines) | 加 imports、`showPricingModal` state、`handleConfirmStart` async 改造 + getQuota 检查、JSX 末尾 PricingModal 渲染 |
| `frontend/src/components/TeamFormTree/TeamFormTree.tsx` | Modify (注释 ~5 行) | 在 `handleStartProject` 内 getQuota 预检注释段追加 beta-only 说明,不动代码 |

后端文件:**不修改**。
新文件:**无**。

---

## Task 1: HomeV2 CouplingModule pre-flight balance check

**Files:**
- Modify: `frontend/src/pages/HomeV2/modules/coupling/CouplingModule.tsx`

**Branch:** frontend `beta`

### - [ ] Step 1: Switch to frontend beta branch

```bash
cd /Users/prayer/yiju/frontend && git checkout beta && git pull origin beta --ff-only
```

Expected: switched to beta, up-to-date with origin/beta.

### - [ ] Step 2: Confirm CouplingModule.tsx exists on beta with the expected shape

```bash
cd /Users/prayer/yiju/frontend && grep -n "handleConfirmStart\|tier === \"C\"\|navigate(\"/teamFormTree\"\|确认开始" src/pages/HomeV2/modules/coupling/CouplingModule.tsx | head -10
```

Expected output should include lines roughly like:
```
70:  const handleConfirmStart = () => {
72:    if (tier === "C") {
99:    navigate("/teamFormTree", {
239:          确认开始
```

If the lines have drifted significantly (e.g., function moved or renamed), STOP and report to controller — the plan's edits are anchored to this structure.

### - [ ] Step 3: Read the current top of CouplingModule.tsx to find import block

```bash
cd /Users/prayer/yiju/frontend && sed -n '1,12p' src/pages/HomeV2/modules/coupling/CouplingModule.tsx
```

Expected: import block including `import { Button } from "antd";`, `import { useNavigate } from "react-router-dom";`, `import couplingBtnIcon from "@/assets/coupling_btn_icon.png";` etc.

### - [ ] Step 4: Add two imports

Use the Edit tool to add these two import lines into the existing import block at the top of the file. Put them logically grouped with the existing `@/...` imports. Concretely, insert these two lines right **after** `import couplingModalIcon from "@/assets/coupling_modal_icon.png";`:

```ts
import { PricingModal } from "@/components";
import { getQuota } from "@/api/tenant";
```

Verify:
```bash
cd /Users/prayer/yiju/frontend && grep -n "import.*PricingModal\|import.*getQuota" src/pages/HomeV2/modules/coupling/CouplingModule.tsx
```

Expected: 2 matches, both newly added.

### - [ ] Step 5: Add showPricingModal state

Use the Edit tool to find this exact line near line 53:

```tsx
  const [showModal, setShowModal] = useState(false);
```

Replace it with:

```tsx
  const [showModal, setShowModal] = useState(false);
  const [showPricingModal, setShowPricingModal] = useState(false);
```

Verify:
```bash
cd /Users/prayer/yiju/frontend && grep -n "useState(false)" src/pages/HomeV2/modules/coupling/CouplingModule.tsx
```

Expected: two `useState(false)` lines side by side (`showModal` and `showPricingModal`).

### - [ ] Step 6: Rewrite handleConfirmStart with async + balance check

The current `handleConfirmStart` (line 70-102) is:

```tsx
  const handleConfirmStart = () => {
    // C 级:复杂度过高,弹 modal 警告
    if (tier === "C") {
      setShowModal(true);
      return;
    }
    // S/A/B 级:跳到团队组建页
    // 把 V2 store 里的 messages/requirements 转成 TeamFormTree 期望的格式
    const messages = storeMessages.map((m) => ({
      id: m.id,
      type: m.role,
      content: m.content,
      createdAt: m.createdAt,
    }));
    const REQ_TYPE_MAP: Record<string, string> = {
      requirement: "需求",
      constraint: "约束",
      goal: "需求",
      preference: "偏好",
      delivery: "交付标准",
    };
    const requirements = storeRequirements.map((r) => ({
      id: r.id,
      content: r.content,
      type: REQ_TYPE_MAP[r.type] ?? "需求",
      deliveryStandards: r.deliveryStandards,
      isImplicit: r.isImplicit,
      reason: r.reason,
    }));
    navigate("/teamFormTree", {
      state: { messages, requirements, conversationId },
    });
  };
```

Replace the entire function with:

```tsx
  const handleConfirmStart = async () => {
    // C 级:复杂度过高,弹 modal 警告 (优先于余额 — 修需求比充值更值)
    if (tier === "C") {
      setShowModal(true);
      return;
    }

    // Balance pre-flight: 复杂度通过后才检查余额.
    // 余额不足弹 PricingModal,不 navigate.下游 TeamFormTree 预检 +
    // 后端 confirm-team gate 是双重兜底.
    // getQuota 抖动/失败放行,信任下游兜底.
    let quota = null;
    try {
      quota = await getQuota();
    } catch {
      // intentional fallthrough; rely on TeamFormTree + server gate
    }
    if (quota && !quota.hasBalance) {
      setShowPricingModal(true);
      return;
    }

    // S/A/B 级 + 余额足:跳到团队组建页
    // 把 V2 store 里的 messages/requirements 转成 TeamFormTree 期望的格式
    const messages = storeMessages.map((m) => ({
      id: m.id,
      type: m.role,
      content: m.content,
      createdAt: m.createdAt,
    }));
    const REQ_TYPE_MAP: Record<string, string> = {
      requirement: "需求",
      constraint: "约束",
      goal: "需求",
      preference: "偏好",
      delivery: "交付标准",
    };
    const requirements = storeRequirements.map((r) => ({
      id: r.id,
      content: r.content,
      type: REQ_TYPE_MAP[r.type] ?? "需求",
      deliveryStandards: r.deliveryStandards,
      isImplicit: r.isImplicit,
      reason: r.reason,
    }));
    navigate("/teamFormTree", {
      state: { messages, requirements, conversationId },
    });
  };
```

Concrete differences vs original:
1. Function signature `() => {` → `async () => {`
2. After the `if (tier === "C") { ... }` block, inserted a new balance-check block:
   - `let quota = null;`
   - inner `try { quota = await getQuota(); } catch { /* intentional fallthrough */ }`
   - `if (quota && !quota.hasBalance) { setShowPricingModal(true); return; }`
3. Rest of the function (messages/requirements mapping + navigate) is **byte-identical**.

### - [ ] Step 7: Add PricingModal JSX render

Find the existing `{showModal && (...)}` block near line 243 (the complexity-warning modal). Add a sibling block **immediately after** the closing `)}` of the showModal block but **before** the closing `</div>` of the component root.

The existing structure looks like:
```tsx
      {showModal && (
        <div
          className={styles.modalOverlay}
          ...
        >
          ...
        </div>
      )}
    </div>
  );
}
```

After edit:
```tsx
      {showModal && (
        <div
          className={styles.modalOverlay}
          ...
        >
          ...
        </div>
      )}
      {showPricingModal && (
        <PricingModal handleShowModal={() => setShowPricingModal(false)} />
      )}
    </div>
  );
}
```

The placement mirrors `HomePage.tsx:1397` and `OverviewHistory.tsx:499` (PricingModal sibling to other modals, inside the component root wrapper).

### - [ ] Step 8: Type-check

```bash
cd /Users/prayer/yiju/frontend && npx tsc --noEmit 2>&1 | head -30
```

Expected: zero TypeScript errors related to CouplingModule.tsx changes.

Notable check: antd `Button` `onClick` should accept the async handler. React/antd typing allows handlers returning `Promise<void>` (the return value is ignored). If TS complains specifically about `Promise<void>` not assignable to `void`:
- Diagnose: confirm the error is at `<Button ... onClick={handleConfirmStart}>`
- Fallback fix: wrap the handler in JSX as `onClick={() => { void handleConfirmStart(); }}` — keep `handleConfirmStart` async.

### - [ ] Step 9: Lint

```bash
cd /Users/prayer/yiju/frontend && npm run lint 2>&1 | tail -30
```

Expected: zero new lint errors related to CouplingModule.tsx. Pre-existing warnings elsewhere are OK.

Potential lint rule to watch: `@typescript-eslint/no-misused-promises` for async event handlers. If it flags `onClick={handleConfirmStart}`, apply the same wrapper fix as in Step 8.

### - [ ] Step 10: Build verification

```bash
cd /Users/prayer/yiju/frontend && npm run build 2>&1 | tail -20
```

Expected: build succeeds with no errors. Bundle size warnings are pre-existing and OK.

### - [ ] Step 11: Commit Task 1

```bash
cd /Users/prayer/yiju/frontend && git add src/pages/HomeV2/modules/coupling/CouplingModule.tsx
cd /Users/prayer/yiju/frontend && git commit -m "feat(homev2): pre-flight balance check on 确认开始 button

CouplingModule.handleConfirmStart now calls getQuota() after the
tier==='C' complexity warning and before navigating to TeamFormTree.
If hasBalance=false, open PricingModal and skip navigation.

Order: tier C warning > balance gate > navigate. Reason: when
both apply, complexity 'unfixable by money' should be surfaced
first — fixing the spec is more valuable than recharging for a
project that can't converge anyway.

Downstream defenses unchanged: TeamFormTree pre-flight (Task 2)
and POST /confirm-team/ server gate (Task 1, see specs
2026-05-16-confirm-team-balance-gate-design.md)."
```

---

## Task 2: TeamFormTree comment marking beta-only backstop

**Files:**
- Modify: `frontend/src/components/TeamFormTree/TeamFormTree.tsx` (only the comment above the getQuota pre-flight)

**Branch:** frontend `beta` (still here from Task 1)

### - [ ] Step 1: Verify we're still on beta and Task 1 commit is present

```bash
cd /Users/prayer/yiju/frontend && git branch --show-current && git log -2 --oneline
```

Expected: branch `beta`, top commit is Task 1 (`feat(homev2): pre-flight balance check on 确认开始 button`).

### - [ ] Step 2: Find the pre-flight comment block in TeamFormTree.tsx

```bash
cd /Users/prayer/yiju/frontend && grep -n "Pre-flight balance check\|let quota = null" src/components/TeamFormTree/TeamFormTree.tsx
```

Expected: 2 lines around line ~815 — the comment header and the `let quota = null;` declaration.

### - [ ] Step 3: Update the comment block

The current comment block (5 lines, lives just above `let quota = null;`) is:

```tsx
      // Pre-flight balance check: if the tenant is overdrawn, surface
      // the PricingModal at button-click instead of letting confirm-team
      // reject later (server-side gate is the authoritative backstop).
      // If getQuota itself fails (network/5xx), fall through — server gate
      // will catch real overdrafts.
      let quota = null;
```

Use the Edit tool to replace it with the extended version:

```tsx
      // Pre-flight balance check: if the tenant is overdrawn, surface
      // the PricingModal at button-click instead of letting confirm-team
      // reject later (server-side gate is the authoritative backstop).
      // If getQuota itself fails (network/5xx), fall through — server gate
      // will catch real overdrafts.
      //
      // Note (beta-only): HomeV2 主流程已在更早的 CouplingModule "确认开始"
      // 按钮做了同款 getQuota 预检 (见 specs/2026-05-16-coupling-confirm-
      // balance-gate-design.md)。本预检在 beta 上**仅作为兜底**,覆盖从
      // 侧边栏 / 历史项目 / 直链等非主流程入口进入 TeamFormTree 的场景。
      // aliyun 分支上 TeamFormTree 仍是主流程,本预检是主防线。
      let quota = null;
```

Verify:
```bash
cd /Users/prayer/yiju/frontend && grep -n "beta-only\|CouplingModule" src/components/TeamFormTree/TeamFormTree.tsx
```

Expected: 2 matches (the new comment lines).

### - [ ] Step 4: Build verification (sanity — comment-only change)

```bash
cd /Users/prayer/yiju/frontend && npm run build 2>&1 | tail -5
```

Expected: build succeeds. Comment-only changes should never break the build, but verifying defends against accidental edits.

### - [ ] Step 5: Commit Task 2

```bash
cd /Users/prayer/yiju/frontend && git add src/components/TeamFormTree/TeamFormTree.tsx
cd /Users/prayer/yiju/frontend && git commit -m "docs(team): mark TeamFormTree pre-flight as beta backstop

On beta, HomeV2 CouplingModule '确认开始' button now owns the
primary balance pre-flight (Task 1 of coupling-confirm-balance-
gate plan). TeamFormTree's pre-flight remains as a backstop for
sidebar / history / direct-link entries that skip HomeV2.

On aliyun, TeamFormTree is still the primary defense.

Comment-only change; no logic affected."
```

---

## Task 3: Push beta + deploy frontend to staging + manual smoke

**Files:** none — deployment + verification only.

**Branch:** frontend `beta`

### - [ ] Step 1: Push frontend beta to origin

```bash
cd /Users/prayer/yiju/frontend && git push origin beta
```

Expected: 2 commits pushed (Task 1 + Task 2).

### - [ ] Step 2: Build frontend

```bash
cd /Users/prayer/yiju/frontend && npm run build 2>&1 | tail -10
```

Expected: build success. Note the chunk size / build time.

### - [ ] Step 3: Sync to staging OSS + refresh CDN

Per project memory `aliyun_staging_environments` and `aliyun_frontend_infra`:
- staging bucket: `oss://test-hives/`
- staging CDN: `bittest.yisuitec.com`

```bash
cd /Users/prayer/yiju/frontend && aliyun oss sync dist/ oss://test-hives/ --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
cd /Users/prayer/yiju/frontend && aliyun cdn RefreshObjectCaches --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

Expected: OSS sync completes; CDN refresh returns a task ID.

### - [ ] Step 4: Identify staging tenants for manual smoke

The same overdrawn / funded tenant lists from prior smoke remain valid. Reuse:

**Overdrawn (PricingModal expected)**:
- `phone_13458513109` (wallet=-17.72, credits=-208)
- `phone_17882212132` (wallet=-0.38)
- `phone_18616365668` (wallet=-0.70)

**Funded (happy path expected)**:
- `phone_15312909181` (wallet=586.39)
- `phone_13390592386` (wallet=9313.10)

If you need a fresh enumeration:

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell" <<'PYEOF'
from decimal import Decimal
from tenants.models import Tenant
print('=== Overdrawn ===')
for t in Tenant.objects.filter(wallet_balance__lte=Decimal("0"), is_active=True).order_by('-updated_at')[:5]:
    print(t.slug, t.wallet_balance, t.credits_balance)
print('=== Funded ===')
for t in Tenant.objects.filter(wallet_balance__gt=Decimal("0"), is_active=True).order_by('-updated_at')[:3]:
    print(t.slug, t.wallet_balance, t.credits_balance)
PYEOF
```

### - [ ] Step 5: Report ready for browser smoke

Output a concise summary for the user to do the browser smoke themselves. The summary must include:

1. Staging URL: `https://bittest.yisuitec.com`
2. Commits deployed: Task 1 + Task 2 commit SHAs
3. Expected behavior for each path:

   **Overdrawn + S/A/B tier path (typical case)**:
   - Login as overdrawn tenant → HomeV2 dashboard → 对话直到 CouplingModule 显示耦合度评估 → 点 "确认开始"
   - **Expected**: 不跳转 + PricingModal 弹出(不是复杂度警告)

   **Overdrawn + tier=C path**:
   - Same setup, but force/wait for a complex requirement that yields tier=C
   - **Expected**: 弹复杂度警告 modal,PricingModal **不**弹出(余额检查永不触发,因为 tier=C 路径先返回)

   **Funded + S/A/B tier path**:
   - Login as funded tenant → 同样路径 → 点 "确认开始"
   - **Expected**: 正常跳转 `/teamFormTree`,无 PricingModal

   **Backstop check**:
   - Login as overdrawn tenant → 从侧边栏 / 历史项目入口直接进 TeamFormTree(跳过 HomeV2)→ 点 "确认团队,开始执行"
   - **Expected**: 仍然弹 PricingModal(TeamFormTree 兜底预检触发)

4. Reminder: prod deployment 不在本 plan 范围内,等用户显式触发(per CLAUDE.md "实施只到 staging")。

### - [ ] Step 6: STOP

不动 prod。不 merge beta 到 aliyun。不动 backend(本 plan 全程后端不改动)。

---

## Self-Review Notes

- **Spec coverage** ✓:Component 1 (CouplingModule 预检) → Task 1;Component 2 (TeamFormTree 注释) → Task 2;Component 3 (后端 gate 不动) → 显式 Non-Goal,无 task;Component 4 (测试) → Task 3 manual smoke。Non-Goals 全部尊重(不动 HomePage V1、不动 TwoLevelSidebar / OverviewHistory 代码、不动后端、不动复杂度警告逻辑)。
- **Placeholder scan** ✓:每个 code block 都是完整可粘贴内容。无 TBD / TODO / "fill in"。
- **Type / signature consistency** ✓:`getQuota` 返回 `QuotaInfo`,`hasBalance: boolean`(`api/tenant.ts:29`);`PricingModal` props `handleShowModal: () => void`;Task 1 / Task 2 引用的 commit / spec / 行号均匹配实际仓库状态(已 grep 验证)。
- **检查顺序明确**:Task 1 Step 6 的 commit message 显式说"Order: tier C warning > balance gate > navigate",与 spec 一致。
- **Branch 操作**:每个 Task 都显式 `cd /Users/prayer/yiju/frontend && git checkout beta`(Task 1 Step 1) 或检查当前分支(Task 2 Step 1),避免之前在 cwd 上犯过的错。
- **CLAUDE.md 合规**:每个 Bash 命令显式 `cd 绝对路径`;commit message Conventional Commits + ≤72 char first line + 无 Co-Authored-By;实施只到 staging,prod 等用户。
