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

  it('fetches round detail first then 5 project-scoped endpoints', async () => {
    (apiClient.get as any).mockImplementation((url: string) => {
      const map: Record<string, unknown> = {
        '/execution/rounds/round-uuid/': {
          data: {
            id: 'round-uuid', status: 'running', round_number: 1,
            started_at: '2026-05-20T00:00:00Z', completed_at: null,
            project: 42, project_name: 'demo',
          },
        },
        '/team-members/?project=42': { data: { results: [{ id: 1, role: 'frontend' }] } },
        '/agent-thinkings/?project=42': { data: { results: [] } },
        '/agent-collaborations/?project=42&ordering=-created_at&page_size=50': { data: { results: [] } },
        '/agent-task-items/?project=42': { data: { results: [] } },
        '/decisions/?project=42': { data: { results: [] } },
      };
      return Promise.resolve(map[url] ?? { data: { results: [] } });
    });

    const { result } = renderHook(() => useRoundTableData('round-uuid'));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.round?.roundNumber).toBe(1);
    expect(result.current.round?.project).toBe(42);
    expect(result.current.teamMembers).toHaveLength(1);
    expect(result.current.teamMembers[0].role).toBe('frontend');
  });

  it('skips fetch when roundId is null', async () => {
    const { result } = renderHook(() => useRoundTableData(null));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(apiClient.get).not.toHaveBeenCalled();
  });

  it('surfaces error when round has no project', async () => {
    (apiClient.get as any).mockResolvedValue({
      data: { id: 'r', round_number: 1, status: 'running', project: null },
    });
    const { result } = renderHook(() => useRoundTableData('r'));
    await waitFor(() => expect(result.current.loading).toBe(false));
    expect(result.current.error).toContain('project');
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

export interface ExecutionRoundLite {
  id: string;
  status: string;
  roundNumber: number;
  startedAt: string | null;
  completedAt: string | null;
  project: number;
  projectName?: string;
}

export interface RoundTableData {
  loading: boolean;
  error: string | null;
  round: ExecutionRoundLite | null;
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
 * Audit-fix: receives only `roundId` and chains:
 *   1. GET /execution/rounds/<roundId>/ → extract round.project (int pk)
 *   2. Use project id to fan out the 5 project-scoped endpoints
 *
 * Args:
 *   roundId: round UUID; null → no-op (loading false, empty arrays).
 */
export function useRoundTableData(roundId: string | null): RoundTableData {
  const [loading, setLoading] = useState<boolean>(!!roundId);
  const [error, setError] = useState<string | null>(null);
  const [round, setRound] = useState<ExecutionRoundLite | null>(null);
  const [teamMembers, setTeamMembers] = useState<TeamMember[]>([]);
  const [thinkings, setThinkings] = useState<AgentThinking[]>([]);
  const [collaborations, setCollaborations] = useState<AgentCollaboration[]>([]);
  const [taskItems, setTaskItems] = useState<AgentTaskItem[]>([]);
  const [decisions, setDecisions] = useState<ProjectDecision[]>([]);

  const fetchAll = async () => {
    if (!roundId) {
      setLoading(false);
      return;
    }
    setLoading(true);
    setError(null);
    try {
      // Step 1: fetch round detail to extract projectId
      const roundResp = await apiClient.get(`/execution/rounds/${roundId}/`);
      const roundData = keysToCamelCase<ExecutionRoundLite & { project: number }>(roundResp.data);
      setRound(roundData);
      const projectId = roundData.project;
      if (!projectId) {
        throw new Error('round has no project');
      }
      // Step 2: parallel fetch all project-scoped endpoints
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
  }, [roundId]);

  return {
    loading, error, round,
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
const { roundId } = useParams<{ roundId: string }>();  // already
const data = useRoundTableData(roundId || null);  // hook chains round → project
// projectId 通过 data.round?.project 暴露给需要它的 child 组件
```

> **Audit-fix**: URL 不再需要 `?projectId=`,hook 内部从 `GET /execution/rounds/<id>/`
> 拿 `round.project` 字段反查。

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

- [ ] **Step 4.1: round 数据已在 Task 2 hook 内拉取**

Task 2 修订后,`useRoundTableData` 内部已经 `GET /execution/rounds/<roundId>/`
拿到 `round` 对象(含 `roundNumber + status + startedAt + project`)。Task 4
只需消费 `data.round`,无需再次扩展 hook。

- [ ] **Step 4.2: (已确认)endpoint 存在**

`ExecutionRoundViewSet` 在 `execution/views.py:48`,挂载在
`/api/v1/execution/rounds/` (`execution/urls.py:32`)。返回字段含
`round_number / status / started_at / project / project_name`。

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

**SSE 实时流采用独立的 `liveStream` state**(不混入 REST snapshot)。
背景:`agent_thinking` event 不含数字 `agent_id`,只有 `agent_name`
字符串;`collaboration_message` event 用字符串 `sender_agent_id`(如
`Agent-665-1-1132f8`)。这与 REST API 的 integer agent FK 类型不匹配。
本期前端 **分两路渲染**:REST 列表显示已落库消息,SSE 实时流显示
"正在发生"的浮窗,不强行合并。

Edit `useRoundTableData.ts`. Add separate state + useEffect:
```typescript
import { getRealtimeClient, makeChannel, subscribeToChannel } from '@/api/realtime';

// New types for SSE streams (matching backend SSE event shape, NOT REST schema):
export interface LiveThinking {
  agentName: string;      // string, may match teamMember.role best-effort
  content: string;
  thinkingType: string;   // 'reasoning' | 'planning' | 'task_received'
  ts: string;             // ISO
}
export interface LiveCollab {
  senderAgentId: string;  // string runtime id
  senderRole: string;
  msgType: string;
  content: string;
  targetAgentId: string | null;
  targetRole: string | null;
  ts: string;
}

// Inside the hook (in addition to existing REST state):
const [liveThinkings, setLiveThinkings] = useState<LiveThinking[]>([]);
const [liveCollabs, setLiveCollabs] = useState<LiveCollab[]>([]);

// After the initial-fetch useEffect:
useEffect(() => {
  if (!roundId) return;
  let cleanup: (() => void) | undefined;
  (async () => {
    try {
      const client = await getRealtimeClient();
      // Naked round_id channel (波 3 Task 1 unified — no `round-` prefix)
      const sub = await subscribeToChannel(
        client,
        makeChannel('execution', roundId),
        (msg: Record<string, unknown>) => {
          const t = msg.type as string;
          if (t === 'agent_thinking') {
            const entry: LiveThinking = {
              agentName: (msg.agent_name as string) || 'unknown',
              content: (msg.thinking_content as string) || '',
              thinkingType: (msg.thinking_type as string) || 'reasoning',
              ts: new Date().toISOString(),
            };
            setLiveThinkings((prev) => [...prev.slice(-49), entry]);
          } else if (t === 'collaboration_message') {
            const entry: LiveCollab = {
              senderAgentId: (msg.sender_agent_id as string) || '',
              senderRole: (msg.sender_role as string) || '',
              msgType: (msg.msg_type as string) || '',
              content: (msg.content as string) || '',
              targetAgentId: (msg.target_agent_id as string) || null,
              targetRole: (msg.target_role as string) || null,
              ts: new Date().toISOString(),
            };
            setLiveCollabs((prev) => [...prev.slice(-49), entry]);
          } else if (t === 'task_board_updated') {  // ← 正确事件名(audit 修正)
            // Re-fetch task-items (cheap, small list)
            if (round?.project) {
              apiClient.get(`/agent-task-items/?project=${round.project}`)
                .then((r) => setTaskItems(keysToCamelCase(r.data.results || r.data)))
                .catch(() => {});
            }
          } else if (t === 'round_completed') {
            // Optional: refresh round detail to flip status
            apiClient.get(`/execution/rounds/${roundId}/`)
              .then((r) => setRound(keysToCamelCase(r.data)))
              .catch(() => {});
          }
        },
      );
      cleanup = () => sub?.cleanup?.();
    } catch {
      // SSE failure is non-fatal; UI still works on snapshot
    }
  })();
  return () => cleanup?.();
}, [roundId, round?.project]);
```

Add `liveThinkings` + `liveCollabs` to the returned `RoundTableData` interface.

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

> **2026-05-20 排查更新**:plan 写完后立刻 grep 验证了所有 7 项风险;3 项
> 需要 plan 修订(已应用到本 plan 上文 task),3 项确认 OK,1 项保持原状。
> 完整 audit 见下表 + "Audit 修订点"小节。

## 排查结果总表

| # | 风险 | 实际情况 | 修订 |
|---|---|---|---|
| 1 | `GET /rounds/<id>/` 存在? | ✅ 存在,但**URL 是 `/execution/rounds/<uuid>/`** 不是 `/rounds/<uuid>/`。返回 `id, project, project_name, round_number, status, started_at, completed_at, duration_seconds, total_tokens, ...` 字段齐全 | Task 4 endpoint 改 |
| 2 | SSE event 字段含 `agent_id`? | ⚠️ 否。`agent_thinking` event 只有 `{execution_round_id, agent_name, thinking_content, thinking_type}`,**没有数字 agent_id**;`collaboration_message` event 用 `sender_agent_id`(字符串如 `Agent-664-1-56de46`),与 REST API 返回的 integer FK 类型不匹配 | Task 5 改:SSE 关联用 `agent_name` 字符串匹配 sidebar,best-effort |
| 3 | CSS 视觉一致性 | 设计 polish 范畴 | 不修;留给后续设计 iteration |
| 4 | SSE event 类型穷尽? | 实际 event_type:`execution_progress`、`agent_thinking`、`collaboration_message`、`tool_call`/`tool_called`、`task_board_updated`(不是 `task_board_update`!)、`round_completed`、`topology_update`、`artifact_created`、`filetree_updated`、`design_status_change`/`design_completed` | Task 5 改 event 名 |
| 5 | `/decisions/` endpoint? | ✅ 存在 `ProjectDecisionViewSet` 在 `router.register(r"decisions", ...)` (`api/urls.py:72`) | 无修订 |
| 6 | `projectId` 来源 | ✅ 从 `GET /execution/rounds/<uuid>/` 的 `project` 字段(integer pk)反查。**不需要 query param `?projectId=`** | Task 3 + 入口路径改:URL 只需 `/round/<roundId>` |
| 7 | CapabilityPurchaseModal channel | 唯一带 `round-` 前缀的 pub 在 `notifications.py:163`,Task 1 已覆盖修复 | 无新发现 |

## Audit 修订点(已应用到上文 task)

**Task 3 修订** — 不再需要 `?projectId=` query param:
- `RoundTableMeeting.tsx` 进入页面后,**先调 `GET /execution/rounds/<roundId>/`** 拿 `round.project`(integer)
- 再用这个 projectId 调其余 4 个 endpoint
- `useRoundTableData` 签名改为只接收 `roundId`,内部链式拿 projectId
- 入口路由 URL 简化为 `/round/<roundId>`

**Task 4 修订** — endpoint URL:
- 改为 `apiClient.get(\`/execution/rounds/\${roundId}/\`)`
- 返回字段使用 `round_number / status / started_at / project`(已确认存在)

**Task 5 修订** — SSE event 字段:
- `agent_thinking` event:用 `data.agent_name`(字符串)关联 sidebar agent,
  通过 `teamMembers.find(m => m.agent.name === data.agent_name || m.role === data.agent_name)` best-effort 匹配。匹配不上时显示"匿名 agent"
- `collaboration_message` event:用 `data.sender_agent_id`(字符串 Agent-X-Y-Z)
  显示发件人;匹配不到 sidebar 卡片时,以 `sender_role` 替代
- event_type 名修正:`task_board_update` → `task_board_updated`

## 不再做的(原 plan 列了但 audit 后确认不需要)

- **风险 6** 的 query param 兜底 → 通过反查实现,不依赖 URL 参数
- **风险 1** 的"endpoint 不存在则降级" → 已确认存在

## 仍保留的设计权衡(不修)

- **SSE 关联 sidebar best-effort**:`agent_thinking` 没有 `agent_id`,只能用
  字符串匹配。这是 backend 设计层面的限制(`publish_thinking_event` 函数签名
  有 `agent_id` 参数但实际没放进 SSE data dict,可能是 backend 后续要改的
  小 bug)。本期前端 graceful 处理。
- **AgentCollaboration REST 用 FK,SSE 用 string id**:数据流的两种表示
  不统一。本期前端分两路渲染(REST 初始 snapshot + SSE 增量浮窗),不强行
  合并到同一列表。
- **CSS 视觉**:本期只做数据接线,设计 polish 单独 iteration。
- **波 3 不动 CapabilityPurchaseModal**:它在波 2 已接真接口,本期只
  同步 channel 命名(Task 1)+ 验证回归。

---

# 执行约定

- Subagent-driven-development:每 task 派 implementer + reviewer
- 每 task 完成后 push 到 `origin/beta`
- 任何阻塞 — 停下问用户
- 严禁:`git push --force`, merge to aliyun/main
