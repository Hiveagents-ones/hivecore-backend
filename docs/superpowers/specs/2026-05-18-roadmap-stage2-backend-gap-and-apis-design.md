# Roadmap 阶段 2 后端 Gap 补齐 + 前端 API 设计

**日期**: 2026-05-18
**状态**: 设计完成,待 implementation plan
**前置**: `~/yiju/docs/roadmap-internal-v1.md` Part 3 阶段 2(通用 Skill 平台,2026 Q2-Q3)
**前评估完成度**: ~45-50%(后端基础设施 OK,前端 + 测试沙箱 + 冷启动 D4 是大头 gap)
**本 spec 范围**: 6 个后端 gap 补齐 + 4 套前端 API
**不在范围**: 前端实施(Skill Wizard UI / TeamFormTree 重构 / 创作者仪表盘 UI / Skill 库 UI)— 本 spec 仅提供 backend API contracts

---

## 1. Gap 清单(对照 roadmap-internal-v1.md Part 3.3 + 3.7)

| Gap# | Roadmap 要求 | 当前状态 | 本 spec 目标 |
|---|---|---|---|
| **G1** | skill-test ECI 镜像(精简执行环境) | 通用 deploy/agent/ 容器 | 不新建镜像;复用现有 + `SkillTestRunner` 调度 short-lived ECI |
| **G2** | 多场景测试(3-5 场景 × 3 次) | `run_quality_judge_sync` 单次评分 | `SkillTestScenario` 模型 + `run_multi_scenario_test()` + 评估 LLM 多次打分 |
| **G3** | SkillAdoptionRecord + 按日批量评估 + 仪表盘后端 | 无 adoption tracking | 新增 2 model + Celery beat + 仪表盘 API |
| **G4** | Composer 4 类 skill 实装(tools/gates/memory/collaboration) | 静默跳过(`composer.py:90` 注释) | `assemble()` dispatch 全 8 类 + `mcp_servers` / `hooks` / memory / collab 真实产出 |
| **G5** | 对话式 Skill Creator Agent | `SkillsCreator` 单次 LLM | `SkillCreatorSession` 模型 + 多轮对话 endpoint |
| **G6** | 校验 + 冲突警告 | `assemble()` 返回 warnings: list[str] 基本 | `composer/skill_conflict.py` 完整冲突检测 + 结构化 warnings |

---

## 2. 数据模型(4 新增 + 1 改造)

### 2.1 `SkillTestScenario`(G2)

```python
# execution/models.py — 新增
class SkillTestScenario(models.Model):
    """A test scenario for evaluating a skill (Phase 2 G2)."""
    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='test_scenarios',
    )
    scenario_name = models.CharField(max_length=128, db_index=True)
    prompt = models.TextField(
        help_text='User-facing prompt that the test agent receives.',
    )
    expected_keywords = models.JSONField(
        default=list,
        help_text='List of expected substrings in the agent output. '
                  'Used by the judge as a hint; not a hard filter.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    
    class Meta:
        unique_together = [('skill_release', 'scenario_name')]
```

### 2.2 `SkillTestRun`(G2)

```python
class SkillTestRun(models.Model):
    """One execution of a SkillTestScenario inside skill-test ECI (G1+G2)."""
    
    class Status(models.TextChoices):
        QUEUED = 'queued', 'Queued'
        RUNNING = 'running', 'Running'
        COMPLETED = 'completed', 'Completed'
        FAILED = 'failed', 'Failed'
    
    scenario = models.ForeignKey(
        SkillTestScenario, on_delete=models.CASCADE,
        related_name='runs',
    )
    attempt_index = models.PositiveSmallIntegerField(
        help_text='0-2 for the 3-attempt protocol.',
    )
    status = models.CharField(max_length=16, choices=Status.choices,
                               default=Status.QUEUED, db_index=True)
    eci_container_id = models.CharField(max_length=128, blank=True, default='')
    output = models.TextField(blank=True, default='')
    error = models.TextField(blank=True, default='')
    llm_score = models.FloatField(null=True, blank=True)
    llm_reason = models.TextField(blank=True, default='')
    started_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)
    
    class Meta:
        unique_together = [('scenario', 'attempt_index')]
        indexes = [models.Index(fields=['status'])]
```

### 2.3 `SkillAdoptionRecord`(G3)

```python
class SkillAdoptionRecord(models.Model):
    """Per-round audit of which skills loaded onto which agents (G3)."""
    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='adoption_records',
    )
    project = models.ForeignKey(
        'api.Project', on_delete=models.CASCADE,
        related_name='skill_adoption_records',
    )
    round_seq = models.PositiveIntegerField()
    agent_runtime_id = models.CharField(max_length=128, db_index=True)
    was_helpful = models.BooleanField(
        null=True,
        help_text='NULL until evaluated by daily LLM batch.',
    )
    invocation_count = models.PositiveIntegerField(
        default=0,
        help_text='Times the agent referenced this skill in tool calls or output.',
    )
    recorded_at = models.DateTimeField(auto_now_add=True, db_index=True)
    
    class Meta:
        indexes = [
            models.Index(fields=['skill_release', 'recorded_at']),
            models.Index(fields=['project', 'round_seq']),
        ]
```

### 2.4 `SkillDailyMetric`(G3)

```python
class SkillDailyMetric(models.Model):
    """Daily rollup of adoption + LLM-judge scoring (G3 cold-start D4)."""
    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='daily_metrics',
    )
    date = models.DateField(db_index=True)
    invocation_count = models.PositiveIntegerField(default=0)
    helpful_count = models.PositiveIntegerField(default=0)
    llm_quality_score = models.FloatField(
        null=True,
        help_text='LLM-judge aggregate score over the day.',
    )
    common_failure_modes = models.JSONField(
        default=list,
        help_text='Top failure descriptions from the LLM batch judge.',
    )
    
    class Meta:
        unique_together = [('skill_release', 'date')]
        indexes = [models.Index(fields=['date', 'skill_release'])]
```

### 2.5 `SkillCreatorSession`(G5)

```python
class SkillCreatorSession(models.Model):
    """Multi-turn dialogue session for the conversational Skill Wizard (G5)."""
    
    class Status(models.TextChoices):
        IN_PROGRESS = 'in_progress', 'In Progress'
        DRAFT_READY = 'draft_ready', 'Draft Ready'
        TESTING = 'testing', 'Testing'
        TEST_DONE = 'test_done', 'Test Done'
        PUBLISHED = 'published', 'Published'
        ABANDONED = 'abandoned', 'Abandoned'
    
    id = models.UUIDField(primary_key=True, default=uuid.uuid4, editable=False)
    user = models.ForeignKey(
        settings.AUTH_USER_MODEL, on_delete=models.CASCADE,
        related_name='skill_creator_sessions',
    )
    tenant = models.ForeignKey(
        'tenants.Tenant', null=True, blank=True,
        on_delete=models.SET_NULL,
    )
    status = models.CharField(max_length=16, choices=Status.choices,
                               default=Status.IN_PROGRESS, db_index=True)
    history = models.JSONField(
        default=list,
        help_text='Turn-by-turn log: [{role: user|assistant, content: ...}, ...]',
    )
    materials = models.JSONField(
        default=list,
        help_text='Uploaded material refs: [{filename, oss_key, parsed: bool}, ...]',
    )
    draft_metadata = models.JSONField(
        default=dict,
        help_text='Skill metadata as it accumulates: name, description_short, '
                  'hivecore_type, for_templates, target_role.',
    )
    draft_skill_md_body = models.TextField(blank=True, default='')
    published_skill_release = models.ForeignKey(
        SkillRelease, null=True, blank=True,
        on_delete=models.SET_NULL,
        related_name='source_session',
    )
    test_run_summary = models.JSONField(
        default=dict,
        help_text='Latest multi-scenario test report summary.',
    )
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
```

### 2.6 `SkillRelease` 增量(可选,跟踪 daily metrics 入口)

不改 schema;通过 `skill_release.daily_metrics` reverse 访问。

---

## 3. 后端 Gap 实施细节

### 3.1 G1 — skill-test ECI 沙箱(无新镜像,Spec 控制)

**关键决策:** 复用 `deploy/agent/` 现有镜像,通过 ECI Spec 实现"精简执行环境":

```python
# orchestration/composer/skill_test_runner.py 新增
SKILL_TEST_ECI_SPEC = {
    "cpu": "1",          # 精简:1 vCPU vs 通用 2-4
    "memory": "2Gi",     # 精简:2Gi vs 通用 4-8Gi
    "lifetime_seconds": 600,  # max 10min, 防失控
    "env": {
        "SKILL_TEST_MODE": "true",
        "DISABLE_NETWORK": "false",  # 网络允许,但权限受 skill body tier 约束
    },
}

async def run_skill_test_in_eci(
    *, skill_release: SkillRelease,
    scenario: SkillTestScenario, attempt: int,
) -> SkillTestRun:
    """Launch an ECI container, mount the skill, run the scenario, collect output."""
    # 1. 创建 SkillTestRun row(status=QUEUED)
    # 2. ECI spec + skill bundle OSS URL + scenario prompt 作为 task payload
    # 3. 复用现有 multi_container.build_orchestrator_eci 但 SCAFFOLD=skill_test
    # 4. 容器内部:download skill, install in /home/node/.claude/skills/, 
    #    spawn claude --print "<scenario.prompt>"
    # 5. 收集 stdout, 写回 SkillTestRun.output
    # 6. status → COMPLETED, completed_at
```

**容器执行的 shell 脚本(scaffold=skill_test):**

```bash
#!/bin/bash
# 在 deploy/agent/skill_test_entry.sh 新增
set -euo pipefail

# 1. Download skill bundle from OSS
curl -sSL "$SKILL_OSS_URL" -o /tmp/skill.tar.gz
mkdir -p /home/node/.claude/skills/"$SKILL_NAME"
tar xzf /tmp/skill.tar.gz -C /home/node/.claude/skills/"$SKILL_NAME"

# 2. Run scenario via claude --print
SCENARIO_OUTPUT=$(claude --print "$SCENARIO_PROMPT" --max-turns 10 2>&1 || echo "ERROR: $?")

# 3. POST result back to backend
curl -sSL -X POST "$BACKEND_URL/api/v1/skill-test-runs/$RUN_ID/result/" \
  -H "Authorization: Bearer $BACKEND_TOKEN" \
  -H "Content-Type: application/json" \
  -d "{\"output\": \"$SCENARIO_OUTPUT\"}"
```

### 3.2 G2 — 多场景测试

```python
# orchestration/composer/skill_scenario_test.py 新增

ATTEMPTS_PER_SCENARIO = 3
DEFAULT_SCENARIO_COUNT = 3   # 3-5 范围内取中

async def run_multi_scenario_test(
    *, skill_release: SkillRelease,
    scenarios: list[SkillTestScenario],
    judge_client, judge_model,
) -> dict:
    """Execute multi-scenario test protocol (G2).
    
    For each scenario: launch ECI N=3 times, collect outputs, LLM-judge each.
    Returns aggregated report.
    """
    all_runs = []
    for scenario in scenarios:
        for attempt in range(ATTEMPTS_PER_SCENARIO):
            run = await run_skill_test_in_eci(
                skill_release=skill_release,
                scenario=scenario, attempt=attempt,
            )
            # judge the output
            score, reason = judge_scenario_output_sync(
                client=judge_client, model=judge_model,
                scenario=scenario, run_output=run.output,
            )
            run.llm_score = score
            run.llm_reason = reason
            run.save(update_fields=['llm_score', 'llm_reason'])
            all_runs.append(run)
    
    return aggregate_test_report(all_runs)  # {pass_rate, p50_score, p95_score, variance, failures}


def auto_generate_scenarios_for_skill(
    skill_release: SkillRelease, llm_client, llm_model,
    count: int = DEFAULT_SCENARIO_COUNT,
) -> list[SkillTestScenario]:
    """Use LLM to draft realistic test prompts based on skill metadata."""
    # tool_use schema: emit_scenarios -> [{name, prompt, expected_keywords}]
```

### 3.3 G3 — Adoption Tracking + Daily Batch

**写入点:**

1. **`SkillAdoptionRecord`** — 每 round 结束时由 `container_orchestrator` 写。
   位置:`container_orchestrator.py` 的 `_finalize_round` 或 round end hook,
   遍历 `agent_skill_assignments` 写一条 record。

2. **`invocation_count`** — agent 实际 invoke skill 时计数。需要 sidecar 上报。
   暂行简化:`invocation_count=1`(只要装载就 +1)。后续可通过 sidecar
   hook 改成精确计数。

**Daily Celery beat:**

```python
# orchestration/tasks.py 追加

@shared_task
def daily_skill_evaluation_task(target_date: str | None = None):
    """Per-skill daily aggregation + LLM batch quality assessment (G3)."""
    from datetime import date, timedelta
    if target_date is None:
        target = date.today() - timedelta(days=1)
    else:
        target = date.fromisoformat(target_date)
    
    # 1. 按 (skill_release, target date) group SkillAdoptionRecord
    # 2. 对每个 skill 抽样 N=5 records 喂给 evaluation LLM
    # 3. LLM tool_use:emit_daily_verdict {quality_score, failure_modes: list}
    # 4. 写 SkillDailyMetric
    # 5. helpful_count 来自 records was_helpful=True 计数
```

**Beat schedule** in settings.py:
```python
CELERY_BEAT_SCHEDULE = {
    ...
    'daily-skill-evaluation': {
        'task': 'orchestration.tasks.daily_skill_evaluation_task',
        'schedule': crontab(hour=3, minute=0),  # 凌晨 3 点
    },
}
```

### 3.4 G4 — Composer 4 类 skill 实装

```python
# orchestration/composer/composer.py 改造

def assemble(self, preset: Preset) -> AssemblyOutput:
    body = AgentBody.for_tier(preset.body_tier)
    warnings: list[ConflictWarning] = []   # 改 structured (G6)
    persona_chunks: list[str] = []
    workflow_chunks: list[str] = []
    knowledge_chunks: list[str] = []
    skill_files: dict[str, str] = {}
    mcp_servers: dict[str, dict] = {}
    hooks: dict[str, list[dict]] = {}   # event → [{...}]
    memory_config: dict = {}
    collaboration_config: dict = {}
    
    for sid in preset.skill_ids:
        skill = self._resolve(sid)
        if skill is None:
            warnings.append(ConflictWarning('unresolved', f'skill_id not resolvable: {sid}'))
            continue
        
        if isinstance(skill, (PersonaSkill, PersonaModifierSkill)):
            persona_chunks.append(_render(skill.prompt_section, role=preset.role))
        elif isinstance(skill, WorkflowSkill):
            workflow_chunks.append(_render(skill.prompt_section, role=preset.role))
        elif isinstance(skill, KnowledgeSkill):
            knowledge_chunks.append(_render(skill.skill_md, role=preset.role))
            skill_files[f"{skill.skill_id}/SKILL.md"] = _render(skill.skill_md, role=preset.role)
        elif isinstance(skill, ToolsSkill):
            # 新增:MCP servers dispatch
            for srv_name, srv_cfg in (skill.mcp_servers or {}).items():
                if srv_name in mcp_servers:
                    warnings.append(ConflictWarning(
                        'duplicate_mcp_server', f'MCP server {srv_name} overridden by {skill.skill_id}',
                    ))
                mcp_servers[srv_name] = srv_cfg
        elif isinstance(skill, GatesSkill):
            # 新增:hooks dispatch
            for event, hook_list in (skill.hooks or {}).items():
                if event in hooks and hooks[event]:
                    warnings.append(ConflictWarning(
                        'hook_event_overlap', f'event {event} has hooks from multiple skills',
                    ))
                hooks.setdefault(event, []).extend(hook_list)
        elif isinstance(skill, MemorySkill):
            # 新增:memory config merge (last-wins)
            memory_config.update(skill.memory_config or {})
        elif isinstance(skill, CollaborationSkill):
            collaboration_config.update(skill.collaboration_config or {})
    
    # 跨类冲突检测(G6 — 见 3.5)
    warnings.extend(detect_cross_skill_conflicts(preset.skill_ids, body))
    
    return AssemblyOutput(
        claude_md='\n'.join(c for c in [
            *persona_chunks, *workflow_chunks, *knowledge_chunks,
        ] if c),
        skill_files=skill_files,
        mcp_servers=mcp_servers,
        hooks=hooks,
        memory_config=memory_config,
        collaboration_config=collaboration_config,
        system_prompt='\n'.join(c for c in persona_chunks if c),
        warnings=warnings,
    )
```

新字段在 `AssemblyOutput`:
- `memory_config: dict`
- `collaboration_config: dict`
- `warnings: list[ConflictWarning]`(replace `list[str]`,backward-compat 通过 `.message` 序列化)

### 3.5 G6 — 冲突检测

```python
# orchestration/composer/skill_conflict.py 新增
from dataclasses import dataclass

@dataclass
class ConflictWarning:
    code: str         # e.g. 'duplicate_persona', 'hook_event_overlap', 'tier_escalation'
    message: str
    severity: str = 'warning'   # info | warning | error
    related: list[str] = None   # related skill_ids

def detect_cross_skill_conflicts(skill_ids: list[str], body: AgentBody) -> list[ConflictWarning]:
    """Detect issues across loaded skills (G6)."""
    warnings: list[ConflictWarning] = []
    
    # 多个 PersonaSkill 装载警告
    personas = [s for s in resolved_skills if isinstance(s, PersonaSkill)]
    if len(personas) > 1:
        warnings.append(ConflictWarning(
            code='multiple_personas',
            message=f'装载多个 persona skill (将合并 prompt,可能稀释角色定位): '
                    f'{[p.skill_id for p in personas]}',
            severity='warning',
        ))
    
    # 权限档位升级检测
    max_required_tier = max((s.required_body_tier for s in resolved_skills), default=BodyTier.SANDBOXED)
    if max_required_tier > body.tier:
        warnings.append(ConflictWarning(
            code='tier_escalation',
            message=f'skills 需要 {max_required_tier} 档位,但当前 body 是 {body.tier} — 部分能力不可用',
            severity='error',
        ))
    
    return warnings
```

### 3.6 G5 — 对话式 Skill Creator Agent

**核心:** 多轮 dialogue,每 turn LLM 决定 next action(ask / request_upload / generate_draft / trigger_test / publish)。

```python
# orchestration/composer/skill_creator_dialogue.py 新增

_DIALOGUE_TOOL = {
    "name": "emit_dialogue_action",
    "description": "Decide what to do next in the skill creation dialogue.",
    "input_schema": {
        "type": "object",
        "required": ["action", "message"],
        "properties": {
            "action": {
                "type": "string",
                "enum": ["ask", "request_upload", "generate_draft", "trigger_test", "finalize"],
            },
            "message": {"type": "string"},
            "draft_update": {
                "type": "object",
                "description": "Partial update to draft_metadata (merged into session).",
                "properties": {
                    "name": {"type": "string"},
                    "description_short": {"type": "string"},
                    "hivecore_type": {"type": "string"},
                    "for_templates": {"type": "array", "items": {"type": "string"}},
                },
            },
            "skill_md_body": {"type": "string", "description": "Only on generate_draft."},
        },
    },
}

def advance_session_turn_sync(
    session: SkillCreatorSession, user_message: str,
    llm_client, llm_model,
) -> dict:
    """Process one user turn, return assistant response."""
    history = list(session.history)
    history.append({"role": "user", "content": user_message})
    
    prompt = _build_dialogue_prompt(session)
    resp = llm_client.messages.create(
        model=llm_model, max_tokens=2000,
        tools=[_DIALOGUE_TOOL],
        tool_choice={"type": "tool", "name": "emit_dialogue_action"},
        thinking={"type": "disabled"},
        messages=[{"role": "user", "content": prompt}],
    )
    # parse tool_use, update session, return action
```

---

## 4. API 设计(4 套,共 ~22 endpoints)

### 4.1 Skill Wizard API(G5 — 对话创作)

```
# 全部 require authentication; session ownership 校验
POST   /api/v1/skill-creator/sessions/                  → 创建新 session
  Body: {} (optional initial_message)
  201:  {id, status, history, draft_metadata}

GET    /api/v1/skill-creator/sessions/{id}/             → 查 session
  200:  {id, status, history, materials, draft_metadata, draft_skill_md_body, test_run_summary}

POST   /api/v1/skill-creator/sessions/{id}/turn/        → 推进一 turn
  Body: {"message": "..."}
  200:  {assistant_action, assistant_message, draft_metadata, status}
  Error 409: session is in terminal status (PUBLISHED / ABANDONED)

POST   /api/v1/skill-creator/sessions/{id}/upload/      → 上传材料
  Body: multipart/form-data file
  201:  {material_id, filename, parsed_preview}

POST   /api/v1/skill-creator/sessions/{id}/test/        → 触发 multi-scenario 测试
  Body: {"scenarios": [optional override; else auto-generated]}
  202:  {test_run_id, status: queued, scenarios_count}

GET    /api/v1/skill-creator/sessions/{id}/test-report/ → 测试报告
  200:  {pass_rate, per_scenario: [...], failure_summary, p50_score}
  404:  no test triggered yet

POST   /api/v1/skill-creator/sessions/{id}/publish/     → 入库 SkillRelease
  Body: {"version": "v1", "is_public": false}
  201:  {skill_release_id, name, version, tier}
  409:  test_report not ready / draft incomplete

DELETE /api/v1/skill-creator/sessions/{id}/             → 软删,status=ABANDONED
  204
```

### 4.2 Skill Library API(用户浏览 + 详情)

```
GET /api/v1/skills/                            # 已有(扩展 filter)
  Query: ?hivecore_type=knowledge&for_template=code-backend
         &search=django&min_quality_score=0.6&page=1&page_size=50
  200: pagination of skill catalog

GET /api/v1/skills/{id}/                       # 已有(增强)
  200: SkillRelease detail + latest_daily_metric + test_report_summary

GET /api/v1/skills/{id}/usage-stats/           # 新
  Query: ?days=7 | 30
  200: {
    invocation_count_total, helpful_count_total,
    daily_series: [{date, invocation_count, helpful_count, llm_score}],
  }

GET /api/v1/skills/{id}/test-report/           # 新
  200: latest multi-scenario test report (SkillTestRun aggregated)
  404: no test reports
```

### 4.3 Creator Dashboard API(创作者仪表盘)

```
GET /api/v1/me/authored-skills/                # 我创作的 skills
  Query: ?status=published|draft (skill_release.tier filter)
  200: list of {skill_release_id, name, tier, created_at, total_invocations, helpful_rate, status}

GET /api/v1/me/skill-adoption-curve/           # 采纳曲线
  Query: ?days=30&skill_id=<optional, all if missing>
  200: {
    overall: {invocations_total, helpful_rate},
    per_day: [{date, invocations, helpful_rate}],
    top_skills: [{skill_id, name, invocations}],
  }

GET /api/v1/me/skill-failure-modes/            # 最常 fail 的 scenarios
  Query: ?skill_id=<optional>
  200: {
    failure_modes: [{description, count, sample_outputs: [...]}],
  }
```

### 4.4 Assembly API(装配阶段)

```
POST /api/v1/projects/{id}/recommend-skills/   # AA 推荐
  Body: {"requirement": "...", "target_role": "code-backend"}
  200: {
    presets: [
      {preset_id, role, skill_ids: [...], rationale, body_tier},
      ...
    ],
  }

POST /api/v1/projects/{id}/preview-assembly/   # Composer 预览
  Body: {"skill_ids": [...], "role": "code-backend"}
  200: {
    derived_body_tier: "workshop",
    skill_files_count, mcp_servers_count, hooks_count,
    claude_md_preview: <truncated 1000 chars>,
    warnings: [{code, message, severity, related: [...]}],
  }

POST /api/v1/projects/{id}/confirm-skills/     # 最终选择
  Body: {"agent_runtime_id": "...", "skill_ids": [...]}
  200: {confirmed: true, count}
  此 endpoint 同时写 SkillAdoptionRecord for tracking.
```

---

## 5. 后端集成点(改造现有代码)

### 5.1 `views_skill_creator.py` — 扩展

新增 viewset `SkillCreatorSessionViewSet` 在新文件 `views_skill_wizard.py`。
现有 `views_skill_creator.py` 保留 `SkillCreatorViewSet`(用于 ECI 容器自动 create,Phase B path)。

### 5.2 `tasks.py` — 新 Celery task

```python
@shared_task  # 同步 ECI 启动 + 等结果回传
def run_skill_test_task(scenario_id, attempt_index):
    ...

@shared_task  # daily beat 
def daily_skill_evaluation_task(target_date=None):
    ...
```

### 5.3 `container_orchestrator.py` — 写 adoption record

```python
# round 结束后,_finalize_round 内
for agent_id, skill_ids in agent_skill_assignments.items():
    for skill_id in skill_ids:
        SkillAdoptionRecord.objects.create(
            skill_release_id=skill_id,
            project_id=project_id,
            round_seq=round_seq,
            agent_runtime_id=agent_id,
            invocation_count=1,   # 简化版,后续 sidecar 上报精确
        )
```

### 5.4 `composer.py` `AssemblyOutput` 增加字段

```python
@dataclass
class AssemblyOutput:
    claude_md: str
    skill_files: dict[str, str]
    mcp_servers: dict[str, dict]
    hooks: dict[str, list[dict]]
    memory_config: dict = field(default_factory=dict)     # 新
    collaboration_config: dict = field(default_factory=dict)  # 新
    system_prompt: str = ''
    warnings: list[ConflictWarning] = field(default_factory=list)  # 改 type
```

---

## 6. 实施切片(对照 roadmap 子阶段 A/B/C/D)

| 子阶段 | Roadmap 范围 | 本期落地 |
|---|---|---|
| **A. 对话 + 装配** | Composer + Skill Creator Agent | G4 Composer 实装 + G5 对话 Creator + API 套 4 装配 |
| **B. 材料 + 测试镜像** | 解析器 + skill-test ECI | G1 SkillTestRunner + G2 多场景测试模型 |
| **C. 评估 + 前端** | 评估 LLM + Wizard UI | G2 多场景 LLM 评分 + API 套 1 Skill Wizard(前端 PM 用 contract 实施 UI) |
| **D. 冷启动 D4** | 采集 + 仪表盘 + viewer | G3 AdoptionRecord + DailyMetric + Celery beat + API 套 2 Library + API 套 3 Dashboard |

---

## 7. 风险与未决

### 7.1 风险

| 风险 | 影响 | 缓解 |
|---|---|---|
| skill-test ECI 启动开销大(分钟级) | Wizard 测试 UX 慢 | 异步 ECI + WebSocket/SSE 推进度;前端 polling 也可 |
| 测试用 LLM 成本(3 场景 × 3 次 × N skills/天)| token 月费上升 | 评估 LLM 用 cheap model;限频 / 配额 |
| Composer 4 类实装可能 break 现有 round | 阶段 1 项目跑不了 | 加 feature flag `COMPOSER_FULL_ASSEMBLY=true`,默认 off,灰度 |
| `SkillAdoptionRecord` 表增长快(每 round per agent per skill)| DB 体积 | 30d 自动归档;只保留 daily 聚合 |
| 多 persona 装载用户难懂 warning | UX 噪音 | warnings 按 severity 分层,前端默认折叠 info/warning,只展开 error |

### 7.2 未决(本期不解决,follow-up)

- F1: sidecar 上报精确 invocation_count(本期只 `=1`)
- F2: SkillAdoptionRecord 30d 归档机制
- F3: 测试用 ECI 镜像独立优化(本期复用通用)
- F4: SkillTestScenario 用户手动编辑(本期只支持 LLM 自动生成)

---

## 8. 决策记录

| ID | 决策 | 锁定值 |
|---|---|---|
| D1 | skill-test ECI 镜像 | 复用 `deploy/agent/`,通过 ECI Spec 控制精简 |
| D2 | 测试 attempts | 3 次 / scenario,固定 |
| D3 | 测试 scenarios 默认数 | 3(roadmap "3-5" 区间下界) |
| D4 | scenarios 来源 | LLM 自动生成 + 可选用户 override(API 提供 override) |
| D5 | adoption record 粒度 | 每 round 每 agent 每 skill 一条 |
| D6 | daily eval 时间 | 每日 03:00 (low-traffic 时段) |
| D7 | Composer 4 类装配 feature flag | `COMPOSER_FULL_ASSEMBLY` env 默认 True(新部署 default-on)|
| D8 | 冲突 severity | info / warning / error 三档,前端按 severity 分层渲染 |
| D9 | Skill Wizard session | UUIDField pk,user-scoped,自动 ABANDONED 30 天后 |
| D10 | Wizard LLM 用哪个 model | qwen3.5-plus(同 dedup judge,共享 LLMConfig)|

---

**文档结束 — 等 plan**
