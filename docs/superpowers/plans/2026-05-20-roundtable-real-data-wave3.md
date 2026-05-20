# Wave 3 Implementation Plan — RoundTableMeeting 接真数据

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement task-by-task. Steps use checkbox (`- [ ]`) syntax.

**Goal:** 把 `RoundTableMeeting.tsx` 主体 UI 从硬编码 mock 切换到真实后端
数据 + SSE 实时更新。Wave 1+2 已让 CapabilityPurchaseModal 接真接口;波 3
完成圆桌页剩余 4 个区块的数据闭环。

**Architecture:** 0 个新 backend 模型/endpoint —— 现有 `team-members`、
`agent-thinkings`、`agent-task-items`、`agent-collaborations`、
`project-decisions` 5 套 DRF ViewSet + `publish_event`(`observability/
pubsub.py:89`)dual-write 到 `execution:<round_id>` channel 全够用。前端
RoundTableMeeting 拉 5 个 API + 订阅 1 个 SSE channel。

**Tech Stack:** React + TypeScript + axios + Centrifugo client。

**Spec:** 本 plan 顶部 "波 3 设计速记" 章节(无独立 spec,因为本期纯前端
接线,无新 contract)。

**Branch invariant:** `beta`。波 3 后再决定是否 promote 到 `aliyun`。

---

## 波 3 设计速记(替代正式 spec)

### 后端现状(0 改动需求,1 个 hotfix)

| 数据源 | 现有 endpoint | 现有 SSE pub |
|---|---|---|
| 团队列表 | `GET /api/v1/team-members/?project=<id>` (`api/views.py`) | 无专门事件,前端轮询或在 round-start 时拉一次 |
| Agent 思考流 | `GET /api/v1/agent-thinkings/?project=<id>` | `publish_event('agent_thinking', ...)` → `execution:<round_id>` |
| Agent 协作消息 | `GET /api/v1/agent-collaborations/?project=<id>` | `publish_event('collaboration_message', ...)` |
| Agent 任务勾选 | `GET /api/v1/agent-task-items/?project=<id>` | `publish_event('task_board_update', ...)` |
| 决策记录 | `GET /api/v1/decisions/?project=<id>` | 暂无专门 SSE pub(快照拉) |
| Skill 提案 (波 2 已接) | `GET /api/v1/rounds/<uuid>/skill-proposals/?status=pending` | `notify_proposal_ready` → `execution:round-<round_id>` ⚠️ |

> ⚠️ **Channel 命名不一致**:`observability/pubsub.py:131,141` 用裸
> `execution:<round_id>`,但 `observability/notifications.py:163` 用
> `execution:round-<round_id>`。波 2 Task 8 前端跟着 notifications 用了带
> `round-` 前缀,这就意味着 RoundTable 收不到 `agent_thinking` /
> `collaboration_message` 等事件(它们 pub 到无前缀的 channel)。
>
> **波 3 Task 1 修这个**:统一 `notify_proposal_ready` 改成裸 `execution:<round_id>`,
> 前端 channel 也改成裸命名。**改前需查 backend 其他地方有没有依赖
> `execution:round-<id>` 命名**,如果有也要同步修。

### 前端现状

`RoundTableMeeting.tsx`(347 行)主体硬编码:
- 左侧 4 个 agent(`前端智能体 / 后端智能体 / 测试智能体 / Manager`)
- 顶部 `第 3 轮 · 冲突解决 · 4 位智能体在线`
- 中间 Manager 发言 + Agent 卡片(`D1 来自后端 / D2 来自设计 / 投票中 2/4`)
- 输入框 `disabled`(无法发言)

CapabilityPurchaseModal 已接真接口(波 2)。

### 工作分解

7 个 task:
| # | 范围 | 模型 |
|---|---|---|
| 1 | Backend hotfix: 统一 `execution:<round_id>` channel(无 `round-` 前缀) | haiku |
| 2 | 前端: useRoundTableData hook(并发拉 5 个 API 初始快照) | sonnet |
| 3 | 前端: 左侧 agent 列表接真数据(team-members + persona) | sonnet |
| 4 | 前端: 顶部状态栏接真数据(round_number + team_member 在线数) | haiku |
| 5 | 前端: 中间消息流接 agent-collaborations + agent-thinkings,SSE 增量追加 | sonnet |
| 6 | 前端: agent 卡片下 task-items(投票/决策),SSE 触发刷新 | sonnet |
| 7 | E2E 验证 + 截图 | 人工 |

---

## File Structure

**Backend**:
- Modify: `observability/notifications.py:163` — channel 命名修正
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`(波 2 加的 SSE 订阅 channel 名同步改)
- Modify (test): `backend/tests/observability/test_notifications.py`(若已有)or `tests/api/test_skill_proposal_*.py` 任一个含 channel assertion

**Frontend**:
- Create: `frontend/src/pages/RoundTableMeeting/useRoundTableData.ts` — 自定义 hook
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx` — 主组件改造
- Modify (small): `frontend/src/api/agent.ts` / `frontend/src/api/project.ts`(可选,补缺失 query params)

---

# Phase A — Backend channel 命名统一

## Task 1: 统一 `execution:<round_id>` 命名(无 `round-` 前缀)

**Files:**
- Modify: `backend/observability/notifications.py:163`
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`(波 2 commit 那里)
- Modify (test): 查 `tests/` 下含 `round-` 字符串的断言,同步改

- [ ] **Step 1.1: 查依赖 `round-<id>` 的所有点**

```bash
cd /Users/prayer/yiju/yisui-staging/backend
grep -rn "round-\${round_id}\|f'round-{.*round.*id}'\|\"round-\"\\s*+" \
  --include="*.py" 2>/dev/null | grep -v __pycache__ | head -20
```

预期只有 `notifications.py:163`。如还有其他点,**全部要同步改**到裸 `execution:<round_id>`。

- [ ] **Step 1.2: Write failing test**

如果 `tests/observability/test_notifications.py` 存在,加一个测试:
```python
@pytest.mark.django_db
def test_notify_proposal_ready_publishes_to_naked_round_id_channel(mocker):
    """波3 channel naming unify: must publish to execution:<id>, NOT execution:round-<id>."""
    from observability.notifications import notify_proposal_ready
    from execution.models import SkillProposal, ExecutionRound, ...  # add fixtures

    mocked_publish = mocker.patch('observability.notifications._publish_to_centrifugo')
    # ... create proposal + round (use existing fixtures from test_skill_proposal_api.py)
    notify_proposal_ready(proposal)

    # Pull the channel arg
    assert mocked_publish.called
    channel = mocked_publish.call_args.args[0] if mocked_publish.call_args.args else None
    # Channel should be exactly "execution:<round_id>" (with env prefix in front, but no "round-")
    assert 'round-' not in channel, f"channel still has round- prefix: {channel}"
```

如果该 test 文件不存在,创建。

- [ ] **Step 1.3: Run test → verify FAIL**

```bash
pytest tests/observability/test_notifications.py -v -k naked_round_id
```
Expected: FAIL (current code uses `round-{round_obj.id}`)

- [ ] **Step 1.4: Fix `notifications.py:163`**

Edit `backend/observability/notifications.py`. Find:
```python
client.publish(
    make_channel('execution', f'round-{round_obj.id}'),
    payload,
)
```

Replace with:
```python
client.publish(
    make_channel('execution', str(round_obj.id)),
    payload,
)
```

- [ ] **Step 1.5: Run test → verify PASS**

- [ ] **Step 1.6: 同步前端 channel**

Edit `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx` (波 2 加的
`makeChannel('execution', 'round-' + roundId)` 处):
```typescript
// before:
const channel = makeChannel('execution', `round-${roundId}`);
// after:
const channel = makeChannel('execution', roundId);
```

- [ ] **Step 1.7: 前端 typecheck + 后端测试合并**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx tsc --noEmit 2>&1 | grep RoundTable | head
```

- [ ] **Step 1.8: Commit**

后端:
```bash
cd /Users/prayer/yiju/yisui-staging/backend
git add observability/notifications.py tests/observability/test_notifications.py
git commit -m "fix(centrifugo): unify execution channel to naked round_id"
```

前端:
```bash
cd /Users/prayer/yiju/yisui-staging/frontend
git add src/pages/RoundTableMeeting/RoundTableMeeting.tsx
git commit -m "fix(round-table): subscribe to naked execution:<round_id> channel"
```

---

# Phase B — 前端 hook + 页面骨架

## Task 2: `useRoundTableData` hook

**Files:**
- Create: `frontend/src/pages/RoundTableMeeting/useRoundTableData.ts`
- Create (test): `frontend/src/pages/RoundTableMeeting/useRoundTableData.test.ts`

- [ ] **Step 2.1: Write failing tests**

Create `frontend/src/pages/RoundTableMeeting/useRoundTableData.test.ts`:
```typescript
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { renderHook, waitFor } from '@testing-library/react';
import { useRoundTableData } from './useRoundTableData';

vi.mock('@/api/client', () => ({
  default: {
    get: vi.fn(),
  },
}));
import apiClient from '@/api/client';

describe('useRoundTableData', () => {
  beforeEach(() => vi.clearAllMocks());

  it('fetches 5 endpoints in parallel and returns shape', async () => {
    (apiClient.get as any).mockImplementation((url: string) => {
      const map: Record<string, unknown> = {
        '/team-members/?project=42': { data: { results: [{ id: 1, role: 'frontend' }] } },
        '/agent-thinkings/?project=42': { data: { results: [] } },
        '/agent-collaborations/?project=42&ordering=-created_at&page_size=50': { data: { results: [] } },
        '/agent-task-items/?project=42': { data: { results: [] } },
        '/decisions/?project=42': { data: { results: [] } },
      };
      return Promise.resolve(map[url] ?? { data: { results: [] } });
    });

    const { result } = renderHook(() => useRoundTableData('42', 'round-uuid'));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.teamMembers).toHaveLength(1);
    expect(result.current.teamMembers[0].role).toBe('frontend');
  });

  it('skips fetch when projectId is null', async () => {
    const { result } = renderHook(() => useRoundTableData(null, 'round-uuid'));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(apiClient.get).not.toHaveBeenCalled();
  });
});
```

- [ ] **Step 2.2: Run test → verify FAIL**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
npx vitest run src/pages/RoundTableMeeting/useRoundTableData.test.ts
```
Expected: FAIL (`Cannot find module './useRoundTableData'`)

- [ ] **Step 2.3: Write `useRoundTableData.ts`**

```typescript
import { useEffect, useState } from 'react';
import apiClient from '@/api/client';
import { keysToCamelCase } from '@/api/utils';

export interface TeamMember {
  id: number;
  role: string;
  status: 'Complete' | 'Error' | 'Working' | 'Await';
  progress: number;
  progressTotal: number;
  cost: string;
  agent: { id: number; agentNo: string; name?: string };
  persona: string;
  isDeptManager: boolean;
  isQa: boolean;
}

export interface AgentThinking {
  id: number;
  agentId: number;
  content: string;
  createdAt: string;
}

export interface AgentCollaboration {
  id: number;
  agentId: number;
  direction: 'sent' | 'received';
  fromAgentId: number | null;
  toAgentId: number | null;
  content: string;
  createdAt: string;
}

export interface AgentTaskItem {
  id: number;
  agentId: number;
  category: string;
  content: string;
  isChecked: boolean;
  order: number;
}

export interface ProjectDecision {
  id: number;
  title: string;
  status: string;
  createdAt: string;
}

export interface RoundTableData {
  loading: boolean;
  error: string | null;
  teamMembers: TeamMember[];
  thinkings: AgentThinking[];
  collaborations: AgentCollaboration[];
  taskItems: AgentTaskItem[];
  decisions: ProjectDecision[];
  refresh: () => Promise<void>;
}

/**
 * Fetch all data needed by RoundTableMeeting in parallel.
 *
 * Args:
 *   projectId: number-string from URL/state; null → no-op (loading stays false)
 *   roundId: round UUID; currently unused for fetch (all endpoints are
 *     project-scoped), reserved for SSE subscription in the caller.
 */
export function useRoundTableData(
  projectId: string | null,
  // roundId reserved for future per-round endpoints; not used in fetch URLs
  // eslint-disable-next-line @typescript-eslint/no-unused-vars
  _roundId: string | null,
): RoundTableData {
  const [loading, setLoading] = useState<boolean>(!!projectId);
  const [error, setError] = useState<string | null>(null);
  const [teamMembers, setTeamMembers] = useState<TeamMember[]>([]);
  const [thinkings, setThinkings] = useState<AgentThinking[]>([]);
  const [collaborations, setCollaborations] = useState<AgentCollaboration[]>([]);
  const [taskItems, setTaskItems] = useState<AgentTaskItem[]>([]);
  const [decisions, setDecisions] = useState<ProjectDecision[]>([]);

  const fetchAll = async () => {
    if (!projectId) {
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      const [tm, th, co, ti, dc] = await Promise.all([
        apiClient.get(`/team-members/?project=${projectId}`),
        apiClient.get(`/agent-thinkings/?project=${projectId}`),
        apiClient.get(
          `/agent-collaborations/?project=${projectId}&ordering=-created_at&page_size=50`,
        ),
        apiClient.get(`/agent-task-items/?project=${projectId}`),
        apiClient.get(`/decisions/?project=${projectId}`),
      ]);
      setTeamMembers(keysToCamelCase<TeamMember[]>(tm.data.results || tm.data));
      setThinkings(keysToCamelCase<AgentThinking[]>(th.data.results || th.data));
      setCollaborations(
        keysToCamelCase<AgentCollaboration[]>(co.data.results || co.data),
      );
      setTaskItems(keysToCamelCase<AgentTaskItem[]>(ti.data.results || ti.data));
      setDecisions(keysToCamelCase<ProjectDecision[]>(dc.data.results || dc.data));
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setLoading(false);
    }
  };

  useEffect(() => {
    fetchAll();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [projectId]);

  return {
    loading, error,
    teamMembers, thinkings, collaborations, taskItems, decisions,
    refresh: fetchAll,
  };
}
```

- [ ] **Step 2.4: Re-run test → verify PASS**

```bash
npx vitest run src/pages/RoundTableMeeting/useRoundTableData.test.ts
npx tsc --noEmit 2>&1 | grep RoundTable | head
```

- [ ] **Step 2.5: Commit**

```bash
git add src/pages/RoundTableMeeting/useRoundTableData.ts \
        src/pages/RoundTableMeeting/useRoundTableData.test.ts
git commit -m "feat(round-table): useRoundTableData hook (5 parallel fetches)"
```

---

# Phase C — 前端各区块接真数据

## Task 3: 左侧 agent 列表(team-members)

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`

- [ ] **Step 3.1: 读现状**

现状左侧 `agentList` (line ~30-90) 是硬编码 `const agentList = [{id:1,name:'前端智能体'},...]`。

- [ ] **Step 3.2: Replace**

在 component 顶部:
```typescript
const { roundId } = ...; // from useParams (already)
const projectId = searchParams.get('projectId'); // new — URL must carry
                                                 // ?projectId=<id> when entering
const data = useRoundTableData(projectId, roundId || null);
```

Replace the hardcoded `agentList.map(...)` JSX block with:
```typescript
{data.loading ? (
  <div className={styles.sidebarLoading}>加载中...</div>
) : data.error ? (
  <div className={styles.sidebarLoading}>加载失败: {data.error}</div>
) : data.teamMembers.length === 0 ? (
  <div className={styles.sidebarLoading}>未分配 agent</div>
) : (
  data.teamMembers.map((m) => (
    <div key={m.id} className={styles.agentItem}>
      <div className={styles.agentBody}>
        <AvataAnt
          icon={<UserOutlined ... />}
          size={24} shape="square"
          style={{ background: '#a7d9b822' }}
        />
        <div className={styles.agentName}>
          {m.agent.name || m.role || '未命名'}
        </div>
      </div>
      <div
        className={`${styles.agentStatus} ${
          m.status === 'Working' ? styles.agentStatusWorking :
          m.status === 'Complete' ? styles.agentStatusComplete :
          m.status === 'Error' ? styles.agentStatusError :
          styles.agentStatusAwait
        }`}
        title={`${m.progress}/${m.progressTotal}`}
      />
    </div>
  ))
)}
```

- [ ] **Step 3.3: 加 CSS 状态色**

Edit `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.module.css`,
append:
```css
.sidebarLoading { padding: 16px; color: #888; font-size: 13px; }
.agentStatusWorking { background-color: #1890ff !important; }
.agentStatusComplete { background-color: #52c41a !important; }
.agentStatusError { background-color: #ff4d4f !important; }
.agentStatusAwait { background-color: #ccc !important; }
```

- [ ] **Step 3.4: Typecheck + dev manual test**

```bash
npx tsc --noEmit 2>&1 | grep RoundTable | head
npm run dev
# 浏览器打开 /round/<roundId>?projectId=<id>,看左侧渲染真 team_members
```

- [ ] **Step 3.5: Commit**

```bash
git add src/pages/RoundTableMeeting/RoundTableMeeting.tsx \
        src/pages/RoundTableMeeting/RoundTableMeeting.module.css
git commit -m "feat(round-table): wire sidebar agent list to team-members API"
```

---

## Task 4: 顶部状态栏(round_number + 在线数)

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`

- [ ] **Step 4.1: 加 ExecutionRound 拉取**

需要 `ExecutionRound.round_number` 字段。前端缺这个 wrapper,现挂在
`useRoundTableData` 上扩展。Edit `useRoundTableData.ts`:
```typescript
// Add to interface:
export interface ExecutionRoundLite {
  id: string;
  status: string;
  roundNumber: number;
  startedAt: string;
}

// Add to hook state:
const [round, setRound] = useState<ExecutionRoundLite | null>(null);

// In fetchAll, add to Promise.all (handle null roundId):
const rdReq = _roundId
  ? apiClient.get(`/rounds/${_roundId}/`).catch(() => null)
  : Promise.resolve(null);
// ... await rdReq → setRound(keysToCamelCase(...))
```

- [ ] **Step 4.2: 验证 `/rounds/<id>/` endpoint 存在**

```bash
grep -n "rounds.*router\|^router.register.*round" \
  /Users/prayer/yiju/yisui-staging/backend/api/urls.py | head
```
若 endpoint 不存在,**STOP + 报告给 controller**(可能要后端补 ViewSet)。
预期存在(execution module 应有 ExecutionRound DRF route)。

- [ ] **Step 4.3: 替换顶部硬编码**

Find in `RoundTableMeeting.tsx`:
```typescript
<div className={styles.headerSubtitle}>
  第 3 轮 · 冲突解决 · 4 位智能体在线
</div>
```
Replace with:
```typescript
<div className={styles.headerSubtitle}>
  第 {data.round?.roundNumber ?? '?'} 轮 · {data.round?.status ?? '准备中'}
  {' · '}
  {data.teamMembers.filter(m => m.status === 'Working').length}
  /
  {data.teamMembers.length} 位智能体在线
</div>
```

- [ ] **Step 4.4: Typecheck + dev test**

- [ ] **Step 4.5: Commit**

```bash
git add src/pages/RoundTableMeeting/RoundTableMeeting.tsx \
        src/pages/RoundTableMeeting/useRoundTableData.ts
git commit -m "feat(round-table): wire header status to round + team members"
```

---

## Task 5: 中间消息流 + SSE 增量

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`
- Modify: `frontend/src/pages/RoundTableMeeting/useRoundTableData.ts`

- [ ] **Step 5.1: Hook 加 SSE 增量更新**

Edit `useRoundTableData.ts`. Add a separate useEffect for SSE subscription:
```typescript
import { getRealtimeClient, makeChannel, subscribeToChannel } from '@/api/realtime';

// Inside the hook function, after the initial-fetch useEffect, add:
useEffect(() => {
  if (!_roundId) return;
  let cleanup: (() => void) | undefined;
  (async () => {
    try {
      const client = await getRealtimeClient();
      // Naked round_id channel (波 3 Task 1 unified)
      const sub = await subscribeToChannel(
        client,
        makeChannel('execution', _roundId),
        (msg: Record<string, unknown>) => {
          const t = msg.type as string;
          if (t === 'agent_thinking') {
            const entry: AgentThinking = {
              id: Date.now(),
              agentId: 0,  // 后端不一定带 agent_id;UI 可按 agent_name 找
              content: (msg.thinking_content as string) || '',
              createdAt: new Date().toISOString(),
            };
            setThinkings((prev) => [...prev.slice(-49), entry]);
          } else if (t === 'collaboration_message') {
            const entry: AgentCollaboration = {
              id: Date.now(),
              agentId: 0,
              direction: 'received',
              fromAgentId: null,
              toAgentId: null,
              content: (msg.content as string) || '',
              createdAt: new Date().toISOString(),
            };
            setCollaborations((prev) => [...prev.slice(-49), entry]);
          } else if (t === 'task_board_update') {
            // Re-fetch task-items (cheap, small list)
            apiClient.get(`/agent-task-items/?project=${projectId}`).then((r) => {
              setTaskItems(keysToCamelCase(r.data.results || r.data));
            }).catch(() => {});
          }
        },
      );
      cleanup = () => sub?.cleanup?.();
    } catch {
      // SSE failure is non-fatal; UI still works on snapshot
    }
  })();
  return () => cleanup?.();
}, [_roundId, projectId]);
```

- [ ] **Step 5.2: 替换中间硬编码消息流**

`RoundTableMeeting.tsx` 中间区块(Manager/D1/D2/投票...)替换为渲染
`data.collaborations` 倒序时间列表 + 在每个 agent 卡片底部 footnote 显示
最新一条 `data.thinkings`(filter by agent_id)。

简化版骨架(保留视觉风格,只换数据):
```typescript
<div className={styles.feedContainer}>
  {data.collaborations.length === 0 ? (
    <div className={styles.feedEmpty}>(暂无消息)</div>
  ) : (
    data.collaborations
      .slice()
      .sort((a, b) => a.createdAt.localeCompare(b.createdAt))
      .map((msg) => (
        <div key={msg.id} className={styles.feedMsg}>
          <div className={styles.feedMsgHeader}>
            <span>Agent #{msg.agentId}</span>
            <span className={styles.feedMsgTime}>
              {new Date(msg.createdAt).toLocaleTimeString()}
            </span>
          </div>
          <div className={styles.feedMsgBody}>{msg.content}</div>
        </div>
      ))
  )}
  {data.thinkings.length > 0 && (
    <div className={styles.thinkingPanel}>
      <span className={styles.thinkingLabel}>💭 最新思考:</span>
      <span>{data.thinkings[data.thinkings.length - 1].content.slice(0, 120)}...</span>
    </div>
  )}
</div>
```

> **Note**: 保留旧 `Manager` / `Agent` 子组件结构,只改它们的 props 数据源。
> 完整 redesign 留给后续 UI iteration。

- [ ] **Step 5.3: Append CSS**

```css
.feedContainer { padding: 16px; display: flex; flex-direction: column; gap: 12px; }
.feedEmpty { color: #888; padding: 24px; text-align: center; }
.feedMsg { border-left: 2px solid #1890ff; padding-left: 12px; }
.feedMsgHeader { font-size: 12px; color: #888; display: flex; justify-content: space-between; }
.feedMsgBody { font-size: 14px; margin-top: 4px; }
.feedMsgTime { font-variant-numeric: tabular-nums; }
.thinkingPanel { background: #fffae6; padding: 8px 12px; border-radius: 6px; font-size: 12px; margin-top: 8px; }
.thinkingLabel { font-weight: 600; margin-right: 6px; }
```

- [ ] **Step 5.4: Manual dev test**

`/round/<roundId>?projectId=<id>` —— 看初始 collaborations 列表;手动通过 backend
shell pub 一个 fake `agent_thinking` 看是否实时追加。

- [ ] **Step 5.5: Commit**

```bash
git commit -m "feat(round-table): wire message feed + SSE incremental updates"
```

---

## Task 6: Agent 任务/决策卡片

**Files:**
- Modify: `frontend/src/pages/RoundTableMeeting/RoundTableMeeting.tsx`

- [ ] **Step 6.1: 把 `data.taskItems` 按 agent 分组**

```typescript
const tasksByAgent = data.taskItems.reduce<Record<number, AgentTaskItem[]>>(
  (acc, t) => {
    (acc[t.agentId] ||= []).push(t);
    return acc;
  },
  {},
);
```

- [ ] **Step 6.2: Render 每个 agent 卡片下显示其 task items**

在 agent 卡片(右栏顶部 Manager + 下方各 agent)中插入:
```typescript
{tasksByAgent[m.agent.id]?.length > 0 && (
  <ul className={styles.agentTaskList}>
    {tasksByAgent[m.agent.id].slice(0, 5).map((t) => (
      <li key={t.id} className={t.isChecked ? styles.taskDone : ''}>
        <span>{t.isChecked ? '✓' : '○'}</span>
        <span>{t.content}</span>
      </li>
    ))}
  </ul>
)}
```

- [ ] **Step 6.3: 显示 `data.decisions` 在顶部 banner**

如果 `data.decisions.length > 0`,在中间消息流上方加:
```typescript
{data.decisions.length > 0 && (
  <div className={styles.decisionBanner}>
    📌 已固化 {data.decisions.length} 条决策
  </div>
)}
```

- [ ] **Step 6.4: CSS + commit**

```css
.agentTaskList { list-style: none; padding: 8px 0 0 0; font-size: 12px; }
.agentTaskList li { display: flex; gap: 6px; }
.taskDone { color: #888; text-decoration: line-through; }
.decisionBanner { background: #f6ffed; padding: 6px 12px; border-radius: 4px; }
```

```bash
git commit -m "feat(round-table): wire task items + decisions per agent"
```

---

# Phase D — E2E 验证

## Task 7: Staging E2E + 截图存档

- [ ] **Step 7.1: Push + deploy frontend**

```bash
cd /Users/prayer/yiju/yisui-staging/frontend
rtk proxy git push origin beta
npm run build
aliyun oss sync dist/ oss://test-hives/ \
  --endpoint oss-cn-hangzhou.aliyuncs.com --exclude "*.map" --force
aliyun cdn RefreshObjectCaches \
  --ObjectPath 'https://bittest.yisuitec.com/' --ObjectType Directory
```

如果 Task 1 改了 backend,先 deploy backend:
```bash
ssh aliyun-staging "cd /opt/hivecore-backend && git fetch origin beta && \
  git reset --hard origin/beta && \
  sudo systemctl restart hivecore-backend hivecore-celery"
```

- [ ] **Step 7.2: 找一个有真数据的 (projectId, roundId)**

```bash
ssh aliyun-staging 'cd /opt/hivecore-backend && set -a && source .env && set +a && \
DJANGO_SETTINGS_MODULE=backend.settings /opt/miniconda3/envs/venv-uv/bin/python << "PYEOF"
import django; django.setup()
from api.models import AgentCollaboration, AgentThinking
from execution.models import ExecutionRound
# Find project with most agent_collaborations
from django.db.models import Count
top = (AgentCollaboration.objects.values('project_id')
       .annotate(c=Count('id')).order_by('-c').first())
print('top project:', top)
if top:
    r = ExecutionRound.objects.filter(project_id=top['project_id']).order_by('-started_at').first()
    print(f'roundId: {r.id}, projectId: {r.project_id}, status: {r.status}')
PYEOF'
```

- [ ] **Step 7.3: 浏览器验证**

打开 `https://bittest.yisuitec.com/round/<roundId>?projectId=<projectId>` 截图:
- e2e-round-01-sidebar-real.png — 左侧 team_members 真数据
- e2e-round-02-header-real.png — 顶部 round_number + 在线数
- e2e-round-03-feed-real.png — 中间 collaborations 列表
- e2e-round-04-tasks-real.png — 每个 agent 下 task items
- e2e-round-05-modal-still-works.png — 后端 pub `skill_proposal_ready` 后 modal 仍然弹起(回归测试)

- [ ] **Step 7.4: 回归验证波 1+2 完整链路**

跑波 2 task 10 的 staging probe 看 dashboard / decide-batch 仍 OK:
```bash
STAGING_TOKEN=<...> pytest tests/staging/probe_dashboard_and_decide.py -v
```

- [ ] **Step 7.5: 验收报告给用户**

文字 + 5 张截图 + probe 全绿。

---

# 收尾 / 验收

- [ ] 7 个 task 全 PASS
- [ ] 后端 `pytest tests/observability/` 全绿
- [ ] 前端 `npx tsc --noEmit` 0 errors
- [ ] 前端 `npx vitest run` 全绿(useRoundTableData 测试 + 波 1+2 既有测试)
- [ ] staging E2E 截图 5 张
- [ ] **不**自动 promote `beta` → `aliyun`

---

# 风险 / 已知未做

1. **`ExecutionRound` DRF endpoint 可能不存在或字段不全**:Task 4 假设 `GET
   /rounds/<id>/` 返回 `round_number + status + started_at`。如不存在,
   Task 4 退化为只显示 `team_members` 在线计数,先不显示 round_number。
2. **`agent_id` 关联 thinking/collaboration 到 sidebar 卡片**:Task 5 简化
   渲染时 `agent_id=0` 占位,导致"哪个 agent 在 think"在 UI 上不清。完整
   关联留给后续 polish。
3. **CSS 视觉一致性**:本 plan 用 utility CSS 类名补丁,可能与原 mock 视觉
   不完全对齐。视觉 polish 留给设计 iteration。
4. **SSE 事件类型穷尽**:Task 5 只处理 `agent_thinking` /
   `collaboration_message` / `task_board_update`。其他 event 类型
   (`tool_call`, `tool_called`, ...)留给后续。
5. **决策(ProjectDecision)只展示 count**:Task 6 只在顶部 banner 显示数量,
   完整决策面板留给后续。
6. **`projectId` 来自 query param `?projectId=`**:URL 里要带,否则页面降级
   显示空。理想做法是从 `/rounds/<id>/` 拿 project_id;但避免依赖未确认的
   endpoint,本期用 query param 兜底。
7. **波 3 不动 CapabilityPurchaseModal**:它在波 2 已接真接口,本期只
   同步 channel 命名(Task 1)+ 验证回归。

---

# 执行约定

- Subagent-driven-development:每 task 派 implementer + reviewer
- 每 task 完成后 push 到 `origin/beta`
- 任何阻塞 — 停下问用户
- 严禁:`git push --force`, merge to aliyun/main
