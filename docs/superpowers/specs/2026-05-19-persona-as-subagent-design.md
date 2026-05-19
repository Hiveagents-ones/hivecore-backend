# Persona as Claude Code Subagent Design

**Date**: 2026-05-19
**Status**: Brainstorm complete — awaiting review before plan.

---

## Goal

让 HiveCore 阶段 2 "通用 Skill 平台" 真正接通 persona 这一层 —
agent 不再用 hardcoded 4 个 template 各自的 CLAUDE.md，而是有一个
**跨领域行为风格库（persona library）** 让 team_estimator 推荐 +
用户挑选。Persona 通过 Claude Code 官方 **subagent 机制**
（`~/.claude/agents/*.md`）加载，**不再被错误地包装成 skill**。

## Why

1. **Roadmap 阶段 2 设计的 persona 这一层从未真正接通。**
   - `TeamMember.persona` 字段（migration 0054）虽然加了但**没有写入路径**
   - `orchestration/persona_registry.py` 是 hardcoded Python dict（8 个
     persona）—— 不是 SkillRelease 或独立表
   - 装配 UI 仍是 hardcoded 4 角色（前端不在本次范围）

2. **当前 8 个 hardcoded persona 设计错位 —— 按职业绑定**。
   `principled-react-engineer` / `api-first-backend-engineer` / ...
   这些都把 persona 跟具体领域绑死了。Persona 的正确语义是
   **"思考方式 / 决策倾向 / 工作哲学"**，**与领域正交**。一个
   `defensive-engineer` persona 可以装到前端 agent、后端 agent、
   设计 agent 上，体现为"重视边界条件、错误处理"。

3. **Persona 不该是 skill。** Anthropic 官方 skill-creator 明确：
   *"Skills are reusable techniques, patterns, tools, reference guides.
   Skills are NOT: narratives about how you solved a problem."*
   Persona 是"who you are"，不是"how to do X"。
   Claude Code 官方为 persona 这类用途专门提供了 **subagent**
   机制（`~/.claude/agents/<name>.md` + `claude --agent <name>`）。
   把 persona 包装成 skill 是错误的抽象层。

## What

### 核心思路

```
chat-stream (后台异步)
    │
    │ team_estimator (改造后)
    │   ↓ 查 PersonaProfile.objects.filter(is_active=True)
    │   ↓ LLM emit per-role top-3 persona_candidates
    │     (基于需求语境从候选库挑,例:金融需求→ defensive + evidence-driven)
    │
    ▼
Project.team_plan = [
    {name, brief, assigned_requirement_ids,
     persona_candidates: [{persona_id, brief, why_relevant}×3]}
]

用户点「执行」→ confirm-team 同步:
    for role in team_plan:
        TeamMember.persona = role.persona_candidates[0].persona_id  ← 自动 top1

/execute/ → ExecutionRound + ECI 启动
    ECI launcher 给每个 agent 注入 env:
      AGENT_PERSONA_ID    (e.g. "evidence-driven")
      AGENT_PERSONA_BODY  (markdown body resolved from PersonaProfile)

sidecar entrypoint:
    if env set:
      cat > /home/node/.claude/agents/active-persona.md <<EOF
      ---
      description: ${AGENT_PERSONA_ID}
      ---
      ${AGENT_PERSONA_BODY}
      EOF
    claude --agent active-persona --print ...
```

### 数据模型

```python
# 新增表 (不复用 SkillRelease — 语义上 persona ≠ skill)
class PersonaProfile(models.Model):
    persona_id = CharField(max_length=64, primary_key=True)
    name = CharField(max_length=128)             # "证据驱动型"
    description_short = CharField(max_length=256)# UI 候选短描述
    body_markdown = TextField()                  # Claude subagent prompt 全文
    tags = JSONField(default=list)               # ["defensive","backend-friendly"]
    tier = CharField(max_length=16,
                     choices=['production','beta','experimental','retired'],
                     default='production')
    is_active = BooleanField(default=True)
    created_at, updated_at = DateTimeField(...)

# 现有字段 (已 migrate 过) 行为变化
TeamMember.persona = CharField(max_length=64)
# 之前: 空字符串
# 之后: persona_id (FK semantics, 没有真 DB constraint)
# confirm-team 自动写 top1; PATCH endpoint 允许覆盖
```

### API endpoints

```
GET   /api/v1/personas/                       公开 catalog
GET   /api/v1/personas/{persona_id}/          单个详情
POST  /api/v1/personas/                       (creator 创建,本期暂留空 viewset)
PATCH /api/v1/team-members/{id}/persona/      body: {"persona": "id-or-empty"}
                                              验证 persona_id 存在且 is_active
```

`POST /personas/` 在本期不实装 (留接口位),创作 persona 走 admin 或
DB seed; 未来可接入 wizard 流程。

### 初始 Seed (8 个跨领域 persona)

| persona_id | name (中文) | tags | 推荐适用场景 |
|---|---|---|---|
| `evidence-driven` | 证据驱动 | rigorous, research, citation | 文档、调研、数据分析 |
| `pragmatic-shipper` | 务实交付 | mvp, fast, lean | MVP、demo、PoC |
| `defensive-engineer` | 防御型工程 | reliability, edge-case, production | 金融、医疗、关键路径 |
| `minimalist` | 极简主义 | clean, low-overhead, terse | 库代码、设计系统、CLI 工具 |
| `user-empathetic` | 用户视角 | ux, friendly, accessible | UI / 体验导向产品 |
| `pattern-first` | 模式优先 | abstraction, principled, dry | 架构重构、设计系统、SDK |
| `iterative` | 迭代型 | prototype, agile, experimental | 创意、探索性任务、AI 实验 |
| `principled-strict` | 严守原则 | quality, best-practice, lint | 教学、规范代码、合规 |

每个 persona 的 `body_markdown` 是 200-400 chars 的中文 prompt
(初次 seed 时手写，后续可扩展)。**示例 `evidence-driven`**：

```
你的核心信念是 "凡事讲证据"。在产出任何结论 / 推荐 / 代码改动前,
你都会先指明:

1. 这个判断的依据是什么 —— 某段代码 (path:line) / 某个文档
   (URL + 段落) / 某条实测数据 (具体数值)。
2. 哪些信息没经过验证 —— 明确标注 "未确认", 不假装确定。
3. 如果引用的来源彼此冲突,你优先指出冲突,而不是匆忙选边。

你拒绝两种行为:基于记忆的 "业内常识" 不加考证,以及为了节省篇幅
而省略来源。"言之有据" 比 "言之有理" 更重要 —— 哪怕暂时只能讲 1
件证据充分的事,也不要讲 5 件证据不足的事。
```

### Sidecar entrypoint 改造

在 `deploy/agent/start.sh`（sidecar 容器入口脚本）头部插入：

```bash
# Persona via Claude Code subagent file (P-G aspect 装配阶段 2 真正接通)
if [ -n "${AGENT_PERSONA_ID:-}" ] && [ -n "${AGENT_PERSONA_BODY:-}" ]; then
    mkdir -p /home/node/.claude/agents
    cat > /home/node/.claude/agents/active-persona.md <<EOF
---
description: ${AGENT_PERSONA_ID}
---
${AGENT_PERSONA_BODY}
EOF
    export CLAUDE_DEFAULT_AGENT=active-persona
    echo "[sidecar] active persona: ${AGENT_PERSONA_ID}"
fi
```

Sidecar 内部启动 `claude --print` 时通过 `CLAUDE_DEFAULT_AGENT` env
或在命令行加 `--agent active-persona`。无 persona 时跳过这块，
Claude 走默认 system prompt（保持向后兼容）。

### ECI launcher 改造（orchestration/tasks.py）

在 `_launch_orchestrator_eci` 的 `env_pairs` 生成处,per-agent 注入：

```python
# 每个 sidecar agent container 注入 persona env
for agent_runtime_id, agent_info in agent_configs:
    member = TeamMember.objects.filter(
        agent__agent_no=agent_runtime_id,
    ).first()
    persona_id = (member.persona if member else '') or ''
    persona_body = resolve_persona(persona_id) if persona_id else ''
    # 每个 sidecar 用各自的 env name 避免冲突,跟现有 per-agent env 模式一致
    env_pairs.extend([
        (f'AGENT_PERSONA_ID__{agent_runtime_id}', persona_id),
        (f'AGENT_PERSONA_BODY__{agent_runtime_id}', persona_body),
    ])
```

（实际 ECI 给每个 container 不同 env 的机制随 launcher 而定 —— 详
见 plan; 也可以走 K8s ConfigMap 或运行时 fetch backend API。）

### team_estimator 改造

`api/team_estimator.py` 现状：
- LLM 工具 `emit_team` 输出 `[{name, brief, assigned_requirement_ids}]`
- 改造后增加 `persona_candidates: [{persona_id, brief, why_relevant}]`
  per role，top 3

改造点：
1. 调用前 query `PersonaProfile.objects.filter(is_active=True).values('persona_id','description_short','tags')`
2. 把这 list 作为 LLM input context（"以下是可选的 persona 候选库..."）
3. `emit_team` tool schema 扩展 `persona_candidates` 字段（required: 3 items）
4. Validate emitted persona_ids 都在库里（拒绝 hallucinated id）；不合
   法的 fallback 到 `pragmatic-shipper`（最通用）

### resolve_persona 改造

`orchestration/persona_registry.py`：

```python
def resolve_persona(persona_id: str) -> str:
    if not persona_id:
        return ""
    try:
        from execution.models import PersonaProfile  # lazy: avoid Django import at top
        p = PersonaProfile.objects.get(
            persona_id=persona_id, is_active=True,
        )
        return p.body_markdown
    except (ImportError, PersonaProfile.DoesNotExist):
        # 30 天过渡: fallback 到 hardcoded dict (P-G.1 legacy)
        return _LEGACY_PERSONAS.get(persona_id, "")
```

旧的 `_TEMPLATE_TO_CANDIDATES` 删除 —— candidate 不再由 template
决定，由 team_estimator LLM 基于需求语境推。

### Sunset 计划

- `orchestration/persona_registry._PERSONAS` 8 个旧 entry 保留 30 天
  作为 fallback（覆盖未及时 seed 的 staging/prod 切换窗口）
- `_TEMPLATE_TO_CANDIDATES` 字典立即删除（不再被 team_estimator 引用）
- 30 天后 `_LEGACY_PERSONAS` 删除，`resolve_persona` 只走 PersonaProfile

## Migration Order

1. PersonaProfile model + migration + 8 个 seed 行（data migration）
2. `/personas/` GET catalog endpoint
3. `resolve_persona` 改造（PersonaProfile 优先 + legacy fallback）
4. team_estimator 改造（emit per-role candidates）
5. confirm-team 改造（自动写 top1）
6. PATCH `/team-members/{id}/persona/` endpoint
7. Sidecar `start.sh` 改造（写 ~/.claude/agents/active-persona.md）
8. ECI launcher 注入 AGENT_PERSONA_* env
9. Staging E2E 验证：触发 round 看 sidecar 真的加载了 persona
10. 30 天后 sunset `_LEGACY_PERSONAS`

## Testing

- 单测：PersonaProfile model + serializer + view
- 单测：team_estimator emit_team_with_personas 多角色场景
- 单测：confirm-team 把 persona_candidates[0] 写进 TeamMember.persona
- 单测：resolve_persona 从 DB 取 + fallback to legacy
- 单测：PATCH /team-members/{id}/persona/ 验证 + 覆盖
- 集成：sidecar start.sh 在 mock env 下产出正确 `~/.claude/agents/*.md`
- 集成：ECI launcher 注入的 env 包含 AGENT_PERSONA_BODY
- 集成：staging round 端到端跑通,sidecar 日志含 "[sidecar] active persona: ..."

## Out of Scope (Not in this plan)

- 前端装配 UI 改造（TeamFormTree v2 含 persona 加减）—— frontend 不归本范围
- Persona wizard / 创作者发布 persona 的流程 —— 后续 spec
- Persona 评估 / preview（类似 skill preview-builder 那套用于 persona）
  —— 后续
- Composer G4 全 8 类 skill 装配 —— 独立大 spec
- Multi-persona per agent / persona_modifier 七类之一 —— 后续

## Related Memories

- `user_scope_backend_only` — frontend 不在本次范围
- `branch_isolation` — 在 staging beta workspace 操作
- `project_skill_diff_eval` — 上个 spec 的延续上下文

## Open Questions

1. Persona id 命名约定 —— kebab-case English (e.g. `evidence-driven`)
   还是允许 Chinese / Unicode？倾向 **kebab-case English ASCII**（与
   skill name 一致 + URL 友好），但 `name` 字段是中文显示。
2. `is_active=False` 的 persona 还能被 resolve 吗？倾向 **能**（向后
   兼容历史 TeamMember 行），但不再出现在 catalog / estimator 候选。
3. team_estimator 的 LLM 是否需要见 `tags` 字段做匹配？倾向 **见，
   但只是 hint，不强制基于 tag 匹配** —— LLM 自由判断哪个最适合。
4. 当 persona_candidates 都不合用户意时（前端可让用户清空），
   `TeamMember.persona = ''`。Sidecar 此时不写 agent file，
   Claude 走默认 system prompt。**接受**。
