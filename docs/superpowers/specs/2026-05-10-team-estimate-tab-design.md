# 团队估算 Tab 内嵌 + suggest-agents 整体下线 设计文档

> **切片定位**:skills-on-demand 流程改造的 **P-E** 切片(独立切片,先于 P-A/B/C/D 实施)。
> **关联文档**:`2026-04-29-skills-on-demand-flow-design.md`(总流程蓝图,后续 P-A/B/C/D 的母 spec)。
> **分支**:`skills-on-demand`(长寿分支,前后端两个 repo 都已建)。

---

## 1. Goal

把"需求确认页 → 独立 TeamFormTree 拖拽画板 → 启动执行"这条三步路径,合并为"需求确认页(含'团队'tab)→ 一键启动"两步路径;LLM 团队估算从"重的库匹配 + 7-8 字段 schema"换成"轻的 role+brief+负责需求"三字段 schema。

## 2. Architecture

- **后端**:在 `chat_stream_task` 解析完 requirements 后(`requirements_final` 事件之后)接着调一次轻量 LLM(只出 role 名 + 一句话职责 + 负责的 requirement_ids),通过新的 SSE 事件 `team_estimate_start` / `role_estimate` / `team_estimate_end` 推到前端;同步把估算结果写入 `Project.team_plan`(已有字段,改 schema 复用)。`confirm_team` 接口改为从 `Project.team_plan` 读取角色,不再接收 `selections`。`suggest_agents.py` / `suggest_agents_stream.py` / `/projects/{id}/suggest-agents-stream/` 路由整体删除。
- **前端**:`RequirementsLayout` 加第 3 个 tab(切换式),tab 内容渲染估算出的角色卡片(角色名 + 职责 + 负责需求列表);"需求确认"按钮内部串联 `confirmTeam` + `startExecution`,跳过 `/teamFormTree` 直接进 `/monitoring`。`TeamFormTree` 组件目录、`/teamFormTree` 路由、`suggestAgents*` API 全部删除。
- **环境**:`skills-on-demand` 分支两 repo 共用;前端 staging 部署用 `gh workflow run deploy-aliyun-oss.yaml --ref skills-on-demand -f environment=test`,后端 staging 部署用 `STAGING_IP=<REDACTED_SERVER_IP> bash scripts/staging-services.sh deploy`;两端在 `bittest.yisuitec.com` + `testapi.yisuitec.com` 上肉眼 + e2e 双重验证后,合 aliyun 走 prod。

## 3. Tech Stack

- 后端:Django REST Framework / Celery(`chat_stream_task`)/ Redis pub-sub(SSE relay)/ Anthropic SDK(qwen DashScope vapeur,`get_agent_llm_config(purpose="suggest_agents")` 复用)
- 前端:React + TypeScript + Vite / `EventSource` SSE 消费 / antd
- DB:Django ORM(`Project.team_plan` JSONField 改 schema 复用,无新建表)
- 部署:GitHub Actions(`deploy-aliyun-oss.yaml`)/ `staging-services.sh`

## 4. 现状端到端流程

```
┌─ 用户输入需求(HomePage)
│
├─ POST /conversations/{id}/chat-stream/  (SSE)
│  └─ chat_stream_task: requirement_start → requirement_token → requirement_end
│     → requirement → requirements / requirements_final  → done
│
├─ 跳 /teamFormTree (TeamFormTree.tsx,~2510 行)
│  ├─ 进入即触发 POST /projects/{id}/suggest-agents-stream/  (SSE)
│  │  └─ suggest_agents_stream.py(532 行)+ suggest_agents.py(1101 行)
│  │     planning_start → planning_progress → role_parsed
│  │     → matching_start → agent_matched(含库匹配 _find_best_library_agent_*)
│  │     → done
│  ├─ 用户拖拽 4 槽位
│  └─ 点"启动" → useLaunchSequence
│     ├─ Phase A: POST /projects/{id}/confirm-team/ (selections 含 metaso_agent + library_agent_id)
│     ├─ Phase B: POST /executions/start
│     └─ 跳 /monitoring
└─ 监控页
```

**痛点**:
- `suggest_agents_stream` LLM 一次出 7-8 字段(skill_ids、skills_search_queries、system_prompt、search_query 等),prompt 极重
- 库匹配(`_find_best_library_agent_vector` + `_find_best_library_agent_text` + `_compute_library_agent_score`)在 agent 已降级为模板+skills 后**无意义**
- `TeamFormTree` 独立画板拖拽对用户是冗余步骤
- 用户在画板停留时还要等 SSE 跑完才能"启动",体验断裂

## 5. 改造后端到端流程

```
┌─ 用户输入需求(HomePage)
│
├─ POST /conversations/{id}/chat-stream/  (SSE,加长)
│  ├─ requirement_start → requirement_token → requirement_end → requirement
│  ├─ requirements_final  (落 DB)
│  ├─ ★ team_estimate_start  (新)
│  ├─ ★ role_estimate × N    (新,每个角色一条)
│  ├─ ★ team_estimate_end    (新,落 Project.team_plan)
│  └─ done
│
├─ 用户在需求确认页切到第 3 tab "团队",看角色 + 职责 + 负责需求
│
└─ 点"需求确认"按钮 → useLaunchSequence
   ├─ Phase A: POST /projects/{id}/confirm-team/ (空 body,后端从 Project.team_plan 读)
   ├─ Phase B: POST /executions/start
   └─ 跳 /monitoring
```

**收益**:
- 用户操作步数:3 步 → 2 步(取消独立 /teamFormTree 停留)
- LLM 调用减重:`suggest_agents_stream` 一次重 prompt → `team_estimator` 一次轻 prompt(粗略减少 60-80% prompt token)
- 库匹配代码全删,代码行数 -1633 行(`suggest_agents.py` 1101 + `suggest_agents_stream.py` 532)
- 前端代码 -2510 行(`TeamFormTree/`)
- 角色估算和需求解析在同一 SSE 流里完成,前端无 EventSource 二次连接开销

## 6. 后端改动详细

### 6.1 新增:`backend/chat/team_estimator.py`

> **来源**:本节 schema 与 prompt 全部新写,无既有代码可复用。

```python
"""Lightweight team-role estimator for in-stream team preview."""

import logging
from typing import Any

logger = logging.getLogger(__name__)

# Tool-use schema (Anthropic format, qwen 兼容).
# 三字段保持极简,不包含 skill_ids / system_prompt / search_query.
TEAM_ESTIMATE_TOOL = {
    "name": "estimate_team_roles",
    "description": "根据需求列表预估完成项目所需的角色构成。每个角色一句话职责。",
    "input_schema": {
        "type": "object",
        "properties": {
            "roles": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {
                            "type": "string",
                            "description": "角色名称(中文,如 前端工程师 / 后端工程师 / UI 设计师)",
                        },
                        "brief": {
                            "type": "string",
                            "description": "一句话职责描述,不超过 30 字",
                        },
                        "assigned_requirement_ids": {
                            "type": "array",
                            "items": {"type": "string"},
                            "description": "该角色负责的需求 ID 列表(从输入的 requirements 中选)",
                        },
                    },
                    "required": ["name", "brief", "assigned_requirement_ids"],
                },
            },
        },
        "required": ["roles"],
    },
}

TEAM_ESTIMATE_PROMPT = """你是项目经理。根据以下需求列表,预估完成项目所需的最小角色构成。

# 需求列表
{requirements_text}

# 规则
- 角色数量控制在 2-5 个之间(不要为简单项目堆砌角色)
- 每个角色至少负责 1 条需求(不要凭空造角色)
- 每条需求至少被 1 个角色负责(不要遗漏需求)
- 同一条需求可以被多个角色协同负责(只在确实需要协作时使用)
- 不要输出 skill / 工具 / system prompt 等细节,只输出角色名 + 职责

调用 estimate_team_roles 工具返回结构化结果。
"""


def estimate_team(requirements: list[dict[str, Any]]) -> dict[str, Any]:
    """Run a single LLM call to estimate team roles.

    Args:
        requirements: List of dicts with 'id' and 'content' keys.

    Returns:
        {"roles": [{"name", "brief", "assigned_requirement_ids"}]}
        On failure returns {"roles": [], "error": str}.
    """
    # Implementation: build prompt → call LLM via get_agent_llm_config(purpose="suggest_agents")
    # → parse tool_use → return dict.
    # 失败时返回空 roles + error string,不抛异常(失败不阻塞需求确认主流程)
    ...
```

**LLM 配置复用**:暂时复用 `purpose="suggest_agents"` 的 LLM 配置(qwen3.5-plus DashScope vapeur)。后续如需独立 purpose,在 `LLMConfig` seed 表加一行,本切片不做。

**失败兜底**:LLM 失败 / parse 失败 / 网络超时(60 秒上限),返回空 roles + error 字段,前端 tab 显示"团队估算失败,可手动重试"按钮(点击后前端再次发起 POST,后端走第二次 estimator 调用)。**不**因为 estimator 失败就让需求确认按钮不可用——用户仍可点确认按钮,后端 confirm_team 在 team_plan 为空时,回退用一个最简兜底角色("通用工程师"负责所有 requirement),避免阻塞执行链路。

### 6.2 修改:`backend/api/tasks/chat_tasks.py:chat_stream_task`

在 `requirements_final` 事件 push 完之后(第 1011 行附近),追加:

```python
# After requirements_final: estimate team roles for in-stream preview.
from chat.team_estimator import estimate_team

pub('team_estimate_start', {'message': 'Estimating team composition...'})

all_reqs_for_estimate = [
    {"id": r['id'], "content": r['content']}
    for r in (_requirements_created + _requirements_updated)
]
estimate = estimate_team(all_reqs_for_estimate)
roles = estimate.get('roles', [])

for idx, role in enumerate(roles):
    pub('role_estimate', {'role': role, 'index': idx, 'total': len(roles)})

# Persist to Project.team_plan (overwrite 模式,以最后一次为准)
project = conversation.project_set.filter(main_conversation=conversation).first()
if project:
    project.team_plan = roles
    project.save(update_fields=['team_plan', 'updated_at'])

pub('team_estimate_end', {
    'role_count': len(roles),
    'error': estimate.get('error', ''),
})
```

> **来源**:`pub` / `_requirements_created` / `_requirements_updated` 来自 `chat_tasks.py:728+` 现有逻辑。`Project.team_plan` 字段已存在(`api/models.py:368-373`)。

### 6.3 修改:`backend/api/views.py:confirm_team` (line 383)

整体重写,去掉 `selections` 参数,从 `Project.team_plan` 读取角色:

```python
@action(detail=True, methods=["post"], url_path="confirm-team")
def confirm_team(self, request, pk=None):
    """Confirm team based on Project.team_plan estimated during chat-stream.

    No selections accepted — uses estimator output as source of truth.
    Falls back to a single "通用工程师" if team_plan is empty (estimator failed).
    """
    import uuid
    from django.db import transaction

    project = self.get_object()
    conversation_id = request.data.get("conversation_id")

    roles = project.team_plan or []
    if not roles:
        # Estimator failed during chat-stream — use minimal fallback.
        all_req_ids = list(
            project.requirements.values_list('requirement_id', flat=True)
        )
        roles = [{
            "name": "通用工程师",
            "brief": "负责完成所有需求",
            "assigned_requirement_ids": all_req_ids,
        }]

    created_agents = []
    team_members = []

    with transaction.atomic():
        project.team_members.all().delete()

        for idx, role in enumerate(roles):
            agent_no = f"Agent-{project.id}-{idx + 1}-{uuid.uuid4().hex[:6]}"
            runtime_id = f"metaso_{uuid.uuid4().hex[:8]}"

            agent = Agent.objects.create(
                name=role['name'],
                agent_no=agent_no,
                duty=role['brief'],
                detail=role['brief'],
                source_type=Agent.SourceType.METASO,
                runtime_agent_id=runtime_id,
                knowledge_collection=runtime_id.replace("-", "_"),
                knowledge_initialized=False,
                profile_json={
                    "tags": [],
                    "domains": [],
                    "system_prompt": "",
                    "search_query": "",
                    "assigned_requirements": role.get('assigned_requirement_ids', []),
                    "priority": "medium",
                    "mcp_configs": [],
                    "skills_search_queries": [],
                    "skill_ids": [],
                },
                tags=[],
                domains=[],
                tenant=getattr(request, 'tenant', None),
            )
            created_agents.append(agent)
            tm = TeamMember.objects.create(
                project=project,
                agent=agent,
                template=_infer_template_from_name(role['name']),
                order=idx,
            )
            team_members.append(tm)

        if conversation_id:
            try:
                conv = Conversation.objects.get(id=conversation_id)
                if not project.main_conversation:
                    project.main_conversation = conv
                    project.save(update_fields=['main_conversation', 'updated_at'])
            except Conversation.DoesNotExist:
                pass

    return Response(
        TeamMemberSerializer(team_members, many=True).data,
        status=status.HTTP_200_OK,
    )
```

> **来源**:`_infer_template_from_name` 来自 `execution/views.py`(memory 已记)。`TeamMember` / `Agent` 模型字段引用 `api/models.py`,需在实施时再读一次确认 `tenant` / `template` 等字段名未变。

### 6.4 删除清单(后端)

| 路径 | 删除范围 |
|---|---|
| `backend/execution/suggest_agents_stream.py` | 整个文件(532 行) |
| `backend/execution/suggest_agents.py` | 整个文件(1101 行) |
| `backend/backend/urls.py:75` | `path('api/v1/projects/<int:project_id>/suggest-agents-stream/', SuggestAgentsStreamView.as_view(), name='project-suggest-agents-stream')` 一行 |
| `backend/execution/views.py` | `SuggestAgentsStreamView` 类 + 顶部 `from .suggest_agents_stream import suggest_agents_stream` import + 任何 `_compute_parent_requirement_indices` 旧引用(若 estimator 不需要) |
| `backend/execution/tasks.py:1626` | `from execution.suggest_agents_stream import _compute_parent_requirement_indices` — 若 `tasks.py` 仍需要这个工具,迁移到新文件 `chat/team_estimator.py` 或 `execution/_dep_indices.py`,避免随 suggest_agents_stream 一起被删 |

> **风险**:`_compute_parent_requirement_indices` 在 `execution/tasks.py:1626` 有引用。实施前先 grep 全部使用点,迁移到独立小文件后再删 `suggest_agents_stream.py`。

### 6.5 DB 变更

`Project.team_plan` 字段 schema 复用,但语义改变:

| 字段 | 改前 schema | 改后 schema |
|---|---|---|
| `team_plan` | `[{role, skills, library_agent, metaso_agent, score, ...}]`(7-8 字段) | `[{name, brief, assigned_requirement_ids}]`(3 字段) |

**不**做 migration:
- 是 JSONField,schema 改动不需要 Django migration
- 老数据(prod 上已有 Project.team_plan)在新代码读取时,`confirm_team` 兜底逻辑会触发(因为读不到 `name` 字段会被视为空,落到"通用工程师"兜底)
- 改 `team_plan` 字段的 `help_text` 为新含义,`verbose_name` 改为 `"Team plan from team_estimator"`(走一次 `makemigrations` 自动生成 schema-only migration)

## 7. 前端改动详细

### 7.1 修改:`frontend/src/components/RequirementsLayout/RequirementsLayout.tsx`

**新增类型**:
```typescript
export interface EstimatedRole {
  name: string;
  brief: string;
  assignedRequirementIds: string[];
}
```

**新增 props**:
```typescript
estimatedRoles?: EstimatedRole[];
isTeamEstimating?: boolean;
teamEstimateError?: string;
```

**state**:
```typescript
const [activeTab, setActiveTab] = useState<"explicit" | "implicit" | "team">("explicit");
```

**tabs bar**(line 489-512 区域)替换为 3 个可点击 tab:
```tsx
<div className="requirements-layout-v2__tabs-bar--new-style ...">
  <button onClick={() => setActiveTab("explicit")} className={cn(..., activeTab === "explicit" && "active")}>
    ● 明确提及 {explicitCount}
  </button>
  <button onClick={() => setActiveTab("implicit")} className={cn(..., activeTab === "implicit" && "active")}>
    ▲ 猜您想要 {implicitCount}
  </button>
  <button
    onClick={() => setActiveTab("team")}
    disabled={!estimatedRoles?.length && !isTeamEstimating}
    className={cn(..., activeTab === "team" && "active")}
  >
    ◆ 团队 {estimatedRoles?.length ?? 0}
    {isTeamEstimating && <Loader2 size={12} className="animate-spin" />}
  </button>
</div>
```

**内容区**按 `activeTab` 切换:
- `activeTab === "explicit"`: 渲染原有 `requirements.filter(r => !r.isImplicit)`
- `activeTab === "implicit"`: 渲染 `requirements.filter(r => r.isImplicit)`
- `activeTab === "team"`: 渲染角色卡片,每张卡:
  ```
  ┌──────────────────────────────┐
  │ ◆ 前端工程师                  │
  │   搭建页面与交互                │
  │ ─────────────────────────     │
  │ 负责需求:                      │
  │   • req-1: 用户登录页面        │
  │   • req-3: 商品列表展示        │
  └──────────────────────────────┘
  ```
  - 角色卡只读(用户决策已落"3=B,纯只读",不允许编辑)
  - estimator 失败时显示错误提示 + "重新估算"按钮(点击后 → 前端发 POST `/projects/{id}/re-estimate-team/`,后端再跑一次 estimator,本切片**不实现**这个端点,留下按钮 disabled + tooltip "暂不支持重试,请重新发送需求")

> **简化**:为减少切片范围,本期不实现重试按钮的后端,只在 estimator 失败时显示"团队估算失败,执行将使用通用工程师角色"提示文字,用户可直接点"需求确认"按钮走兜底路径。

### 7.2 修改:`frontend/src/pages/HomePage/HomePage.tsx`

新增 SSE 事件处理:
```typescript
// 在 chat-stream SSE 处理器内
case 'team_estimate_start':
  setIsTeamEstimating(true);
  setEstimatedRoles([]);
  setTeamEstimateError('');
  break;
case 'role_estimate': {
  const data = JSON.parse(event.data);
  const role = keysToCamelCase(data.role);
  setEstimatedRoles(prev => [...prev, role]);
  break;
}
case 'team_estimate_end': {
  const data = JSON.parse(event.data);
  setIsTeamEstimating(false);
  if (data.error) setTeamEstimateError(data.error);
  break;
}
```

`handleConfirmRequirements` 改为:
```typescript
const handleConfirmRequirements = async () => {
  // 不再 navigate('/teamFormTree')
  // 直接进入 launch sequence(在 HomePage 内挂一个 useLaunchSequence 实例,
  // 或 navigate 到一个轻量的 /launching 中转页,推荐前者)
  await runLaunchSequence({ conversationId, projectId, requirementText });
  navigate(`/monitoring?roundId=${executionRoundId}`);
};
```

### 7.3 修改:`frontend/src/hooks/useLaunchSequence.ts`

`Phase A` confirmTeam 调用去掉 `selections` 参数:
```typescript
projectApi.confirmTeam(projectId, {
  conversation_id: conversationId ?? undefined,
}),
```

`SlotCardData` import 删除。`buildSelections` 函数删除。

### 7.4 修改:`frontend/src/api/project.ts`

`confirmTeam` 函数签名改为:
```typescript
export async function confirmTeam(
  projectId: number,
  payload: { conversation_id?: string }
): Promise<{ createdAgentIds: number[]; teamMembers: TeamMember[] }>
```

删除 `suggestAgents` / `suggestAgentsEnhanced` / `suggestAgentsStream` 三个函数。

### 7.5 删除清单(前端)

| 路径 | 删除范围 |
|---|---|
| `frontend/src/components/TeamFormTree/` | 整个目录(`TeamFormTree.tsx` ~2510 行 + `FlowData.tsx` + `SineEdge.tsx` + `types.ts` + `index.ts` + `*.css`) |
| `frontend/src/components/index.ts:23` | `export { TeamFormTree } from "./TeamFormTree";` |
| `frontend/src/App.tsx:17` | `TeamFormTree` import |
| `frontend/src/App.tsx:60` | `location.pathname === "/teamFormTree" \|\| ...` 条件分支 |
| `frontend/src/App.tsx:100` | `<Route path="/teamFormTree" element={<TeamFormTree />} />` |
| `frontend/src/components/TwoLevelSidebar/TwoLevelSidebar.tsx:248` | `navigate("/teamFormTree", { ... })` 调用 → 改为不导航(或改为 navigate 到 /monitoring) |
| `frontend/src/components/StartProjectNot/StartProjectNot.tsx:94-98` | `projectApi.suggestAgentsEnhanced` 调用整段(连同它启动的"立即开始"流程) |
| `frontend/src/api/project.ts:181` | `suggestAgents` 函数 |
| `frontend/src/api/project.ts:197` | `suggestAgentsEnhanced` 函数 |
| `frontend/src/api/project.ts:416` | `suggestAgentsStream` 函数 |

## 8. SSE 事件契约

新增三个事件,在现有 `chat-stream` SSE 流里追加(不开新连接):

| event | data schema |
|---|---|
| `team_estimate_start` | `{ "message": "Estimating team composition..." }` |
| `role_estimate` | `{ "role": { "name": str, "brief": str, "assigned_requirement_ids": [str] }, "index": int, "total": int }` |
| `team_estimate_end` | `{ "role_count": int, "error": str }`(error 为空字符串表示成功) |

时间顺序保证:`requirements_final` 之后、`done` 之前。

## 9. 环境矩阵 + Staging Gate

完整矩阵参见 memory `staging_prod_full_isolation.md`。本切片实施流程:

```
0. 已建 worktree:
   /Users/prayer/yiju/backend/.worktrees/skills-on-demand   [skills-on-demand]
   /Users/prayer/yiju/frontend/.worktrees/skills-on-demand  [skills-on-demand]

1. 在 worktree 内按 plan 提交所有改动(每个 task 一个 commit)
2. 后端 staging 部署:
     cd /Users/prayer/yiju/backend/.worktrees/skills-on-demand
     STAGING_IP=<REDACTED_SERVER_IP> bash scripts/staging-services.sh deploy
3. 前端 staging 部署:
     cd /Users/prayer/yiju/frontend/.worktrees/skills-on-demand
     git push origin skills-on-demand
     gh workflow run deploy-aliyun-oss.yaml --ref skills-on-demand -f environment=test
4. test-e2e simple-code 在 bittest.yisuitec.com 跑通
   (验证码注入命令 + sms 接收 + Playwright 操作目标域名都要切到 staging)
5. test-e2e medium-code 在 bittest.yisuitec.com 跑通
6. 用户在 bittest.yisuitec.com 上肉眼验证:
   ├─ 输入需求 → 看到 3 个 tab + 团队 tab 出现角色
   ├─ 切换 tab 内容正确切换
   ├─ 点"需求确认" → 直接进 /monitoring,中间无 /teamFormTree 闪现
   └─ 检查 staging DB Project.team_plan 字段 schema 正确
7. 用户 OK → 后端: PR skills-on-demand → aliyun,merge 后:
     ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull origin aliyun && \
       sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-chat"
   前端: PR skills-on-demand → aliyun,merge 后用 workflow_dispatch 选 prod 部署
8. 在 bit.yisuitec.com 上 smoke simple-code 一次确认无回归
```

**Staging gate 不可跳过的项**:
- test-e2e simple-code 必须 pass
- 用户肉眼验证 tab 切换 + 一键启动(LLM 估算质量主观判断,只有人类能验)
- staging DB Project.team_plan schema 与代码读取一致

## 10. 边界情况

| 场景 | 处理 |
|---|---|
| Estimator LLM 失败/超时 | `team_estimate_end` 带 error 字段;前端 tab 显示错误提示;`confirm_team` 兜底为单一"通用工程师"负责所有 req |
| Estimator 输出空 roles 数组 | 视同失败,走兜底 |
| Estimator 输出的 `assigned_requirement_ids` 含不存在的 ID | 后端 `confirm_team` 落 Agent 时,`profile_json.assigned_requirements` 字段保留(下游 `_run_consensus` 阶段会从 project.requirements 重新对齐,不会因为 ID 错配崩溃) |
| 用户在 estimator 仍在跑时点"需求确认" | 按钮 disabled 直到 `team_estimate_end`,或允许点击但显示 loading;**选 disabled**(更清晰) |
| 老 prod 项目 Project.team_plan 字段是旧 schema | `confirm_team` 读到没有 `name` 字段就认为空,走兜底 |
| 用户重新发送需求 | `chat_stream_task` 再跑一次 estimator,`Project.team_plan` overwrite |
| Conversation 已有 main_conversation 但 Project 重新建 | 现有 `confirm_team` 已处理(memory 有此 pitfall),新版本保留这段逻辑 |
| 同一 Conversation 触发多次 confirm_team | 现有 `project.team_members.all().delete()` 会清空旧 TeamMember,新版本继续这样做 |

## 11. 风险与回退

**风险**:
1. 前端 `TeamFormTree` 删除后,如果 estimator 估算质量太差(角色不合理 / 漏需求),用户没有任何手动调整入口
2. `Project.team_plan` schema 改动会让 prod 老项目重新点"需求确认"时走兜底单角色路径(不影响新项目)
3. estimator LLM 调用增加 chat-stream 总时延(预计 +3-8 秒)

**应对**:
1. 估算质量在 staging 用 simple-code / medium-code / complex-code 三档需求做 30+ 次试跑统计角色合理度,主观打分 ≥7/10 才合 prod;若不达标,先回退到本切片不做、改回 P-A 优先
2. prod 老项目影响面:只有"已建 Project 但未启动执行"的悬空项目,实际数量极少(用户基本是新建一个跑一个),可接受
3. 时延通过 SSE 流式呈现给用户(team_estimate_start 时 tab loading 转圈,role_estimate 逐个出),用户感知是"还在工作"而非"卡住"

**回退策略**:本切片不留 feature flag(遵循 `feedback_no_grayscale.md`)。出问题的回退方式:
- 后端:`git revert` 对应 commit 范围,重新部署
- 前端:GitHub Actions 重新部署上个 prod commit(`gh workflow run deploy-aliyun-oss.yaml --ref <last-prod-sha> -f environment=prod`)

## 12. 验证计划

| 阶段 | 项目 | 检查 |
|---|---|---|
| 单元测试 | `backend/chat/team_estimator.py` | mock LLM 调用,验证空输入 / 空输出 / 正常输出 / parse 错误四种情况 |
| 单元测试 | `backend/api/views.py:confirm_team` | 验证 team_plan 为空走兜底、有数据走正常流、Conversation 关联正确 |
| 集成测试 | `chat_stream_task` end-to-end | mock LLM,跑一次完整 chat-stream,验证 SSE 事件序列 + Project.team_plan 落库正确 |
| 单元测试 | `RequirementsLayout` | 三个 tab 切换、角色卡渲染、estimator loading/error 状态 |
| e2e | simple-code | bittest.yisuitec.com 上跑通 |
| e2e | medium-code | bittest.yisuitec.com 上跑通 |
| 肉眼 | tab 切换 + 一键启动 | 用户在 bittest 验证 |
| Smoke | prod simple-code | bit.yisuitec.com 验证无回归 |

## 13. Self-Review

按 brainstorming skill 要求的 4 项检查:

- **占位符扫描**:6.1 节 `estimate_team` 函数体只写了注释 `...`,这是 spec 期望的"展示意图,实施时按 plan 补完整代码"。本 spec 不是 plan,占位符可接受;plan 阶段必须补完整实现。
- **内部一致性**:第 5 节流程图标记 `team_estimate_*` 为新事件 → 第 8 节 SSE 契约定义 ↔ 第 6.2 节后端 pub 调用 ↔ 第 7.2 节前端 case 处理 — 四处一致。`Project.team_plan` 字段 6.5 / 7 / 10 三处描述一致(3 字段 schema)。
- **范围检查**:本切片只改"需求确认页 → 团队组建 → 启动"三步路径,不动圆桌、skills、Skill Creator,适合一个 plan 容纳。
- **模糊检查**:7.1 节"重新估算"按钮 — 已明确本切片不实现,留 disabled tooltip。其他无歧义。

---

**下一步**:用户 review 本 spec → 如有改动直接编辑文件提反馈 → 通过后调用 `superpowers:writing-plans` 写 plan → 进入 subagent-driven-development。
