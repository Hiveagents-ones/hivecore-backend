# Skills-on-Demand P-G.5 — Catalog Discovery + Auto-Create Spec

> **状态:** 设计对齐完成,等开放决策定后写 plan。
> **关联:** `2026-05-14-skills-on-demand-pg4-consent-loop-design.md`(Phase A 设计),`2026-04-28-skills-first-class-migration-design.md`(原 spec 阶段 3)
> **写作日期:** 2026-05-15
> **前置:** Phase A 主体 + A.1 hotfix 已 ship 到 beta,backend API 完整路径 verified

---

## 1. 背景:Phase A 暴露的真实缺口

Phase A 主体 + Phase A.1 hotfix 完成后,staging 上 round 跑通了 `_wait_for_skill_approval` 调用,但**SkillProposal 永远是空的** —— 因为:

1. R4 LLM 不知道 catalog 里有什么 skill,无法主动 suggest
2. 即使 LLM 凭空 hallucinate kebab-case 名字,在 catalog 里查不到 → 丢到 `unknown` bucket → 不创建 proposal
3. 没有"如果 catalog 缺合适 skill 怎么办"的路径 —— round 只能用 baked baseline

P-G.5 补这两条线:**catalog 发现** + **agent 自造**。

---

## 2. 设计对齐(2026-05-15 对话锁定)

### 2.1 圆桌阶段(R1-R4)只做"决策"

R4 阶段每个 agent LLM 自己决定它负责的仓库需要哪些 skills,标记 source。**Manager (R2) 不再统一汇总 skills**(Phase A Task B.6 在 `_consensus_tool` 加 `repos[].skills` 字段方向错,弃用)。

R4 `submit_plan` tool schema 改造:

```json
{
  "subtasks": [...],          // 不变
  "estimated_files": [...],    // 不变
  "repos": [                   // 新增
    {
      "name": "backend",
      "skills": [
        {
          "name": "django-orm-basics",
          "source": "catalog",
          "reason": "查询设计"
        },
        {
          "name": "fastapi-streaming-patterns",
          "source": "create",
          "reason": "需要 SSE 流式响应,catalog 没合适的"
        }
      ]
    }
  ]
}
```

**注意**:`subtasks[].suggested_skills`(Phase A Task 5 加的 flat list)同时移除 —— 决策点单一化在 `repos[].skills`。

### 2.2 圆桌结束、agent 初始化前(Phase B.2-skills)做"执行"

聚合所有 agent 的 `repos[].skills`,按 source 分支处理:

| source | 处理流程 |
|---|---|
| `catalog` | 走 Phase A 现有 `SkillProposal` flow:partition(platform/granted/proposed)→ POST proposal → user 审批 → install |
| `create` | 调容器内 skillscreator pipeline(`orchestration/composer/skill_creator/publish.py:create_and_publish_skill`)→ 用 `reason` 作 specification 让 LLM 写 SKILL.md + 文件 → register 为 `SkillRelease(author_user=None)` (platform skill)→ install |

两个分支并行/串行执行后(catalog 等用户审批 + create 等 LLM 创建),所有 install 完才启动 sidecar agent。

### 2.3 LLM 查 catalog 用 tool 不用 prompt 注入

R4 给 LLM 提供 `lookup_skills(query)` tool。LLM 在 submit_plan 之前自己决定要不要 query,可多 round trip(query → think → submit_plan)。

不在 R4 prompt 硬塞 catalog 列表的考虑:
- catalog 未来会越来越大(自造的 + 用户上传的),硬塞会爆 token
- LLM 主动 query 更"agent-like",符合产品定位
- 但 R4 LLM loop 要支持多次 tool use 才能 work(orchestrator 内 LLM 调用层面)

### 2.4 自造 skill 走 platform 路径

`create_and_publish_skill` 时 `author_user=None`(平台所有)→ `is_platform=true` → 其他 tenant 未来 lookup 时也能直接 install 不需要审批。Catalog 跟随产品使用越跑越丰富。

**SkillProposal 里 `auto_created_skills` 字段 read-only 展示**给当前 user(让她知道 agent 自造了哪些),但**不审批**(user 已为 round 付费,agent 全权处理 round 内 skill 生成)。

---

## 3. 数据流图

```
R1: 各 agent 并行 discussion(LLM)
   ↓
R2: Manager submit_consensus(repos / api_contracts / required_flows)
   ↓  ← repos[].skills 字段在这里 DEPRECATED(Phase A B.6 错的方向)
R3: conflict resolution(条件)
   ↓
R4: 各 agent 并行 submit_plan
   ├─ 每个 agent LLM 可多次调 lookup_skills(query) tool 查 catalog
   ├─ LLM 决定每个 repo 的 skills list,标 source
   └─ 输出 subtasks + repos[].skills[{name, source, reason}]
   ↓
R4.5a: plan fast-reject
   ↓
🆕 Phase B.2-skills 双分支处理:
   ┌─────────────────────────────────────────┐
   │  source=catalog 分支:                   │
   │  build_proposal partition               │
   │  → platform skills → auto_install        │
   │  → granted skills → auto_install        │
   │  → 其他 → POST SkillProposal             │
   │     → 等 user 审批(24h timeout)         │
   │     → final_skills 加入 install 列表    │
   ├─────────────────────────────────────────┤
   │  source=create 分支:                    │
   │  trigger skillscreator(name + reason)   │
   │  → 异步:LLM 写 SKILL.md + 文件          │
   │  → 打 tarball + 上传 OSS                │
   │  → SkillRelease(author_user=None) 注册  │
   │  → 装到 /home/node/.claude/skills/       │
   │  → 加入 install 列表                    │
   │  → 加进 SkillProposal.auto_created_skills │
   │    (read-only 展示给 user)             │
   └─────────────────────────────────────────┘
   ↓
所有 install 完(catalog 审批通过 + create 创建完)
   ↓
Sidecar agent 启动,看见 /home/node/.claude/skills/ 内全套 skill
   ↓
真实执行 round
```

---

## 4. 需要的组件改造清单

### 4.1 R4 `submit_plan` tool schema(`container_orchestrator.py:13122-13175`)

移除 `subtasks[].suggested_skills`,新增顶层 `repos[].skills[]`:

```python
"repos": {
    "type": "array",
    "items": {
        "type": "object",
        "properties": {
            "name": {"type": "string"},
            "skills": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "source": {"type": "string", "enum": ["catalog", "create"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["name", "source"],
                },
            },
        },
    },
},
```

### 4.2 新增 R4 `lookup_skills` tool

工具描述:让 LLM 在 submit_plan 之前可以查 catalog。Implementation 思路:`lookup_skills(query)` → 容器内通过 `api_client.get('/api/v1/skills/?search=<query>')` HTTP 调 backend(catalog endpoint 需要加 search 参数支持)→ 返回 top N 个匹配。

LLM loop 也要改:R4 阶段允许多次 tool use(直到 LLM 调 submit_plan 才结束)。当前 `_run_consensus` 是 single-shot,需要 reshape 成 tool-use loop。

### 4.3 Backend catalog endpoint 加 search 支持

`api/views_skills.py: SkillCatalogViewSet` 加 `?search=<term>` 参数,内部用 `Q(name__icontains=q) | Q(description_short__icontains=q)`。

### 4.4 Phase B.2-skills 改造(`container_orchestrator.py:9619-...`)

聚合所有 agent 的 `repos[].skills`,按 source 分组:

```python
catalog_skills_by_agent = defaultdict(list)
create_skills_specs = []  # [{name, reason}, ...]
for agent_id, plan in agent_plans.items():
    for repo in plan.get('repos', []):
        for skill in repo.get('skills', []):
            if skill['source'] == 'catalog':
                catalog_skills_by_agent[agent_id].append(skill['name'])
            elif skill['source'] == 'create':
                create_skills_specs.append({
                    'name': skill['name'],
                    'reason': skill.get('reason', ''),
                    'requested_by_agent': agent_id,
                })

# catalog 分支
catalog_partition = build_proposal(
    api_client=self.api_client,
    project_id=int(self.project_id),
    suggested_by_agent=dict(catalog_skills_by_agent),
)

# create 分支(异步并行)
created_releases = await trigger_skill_creation(
    api_client=self.api_client,
    specs=create_skills_specs,
)
# created_releases = [{name, version, requested_by_agent}, ...]

# 走 _wait_for_skill_approval(catalog only;create skips approval)
decision = _wait_for_skill_approval(
    api_client=self.api_client,
    proposed_skills=catalog_partition['to_propose'],
    auto_install=catalog_partition['auto_install']
        + [r['name'] for r in created_releases],
    auto_created_skills=[                # 加进 SkillProposal payload
        {'name': r['name'], 'requested_by_agent': r['requested_by_agent']}
        for r in created_releases
    ],
)
```

### 4.5 SkillProposal payload 扩展

`SkillProposal.proposed_skills` JSONField 加新顶层 key `auto_created_skills`,frontend read-only 展示。

或者后端加新 field `auto_created_skills = models.JSONField(default=list)` — 推荐这种,清晰分离 user-approval 区和 read-only 区。这需要新 migration 0023。

### 4.6 Skillscreator wire-up

容器内代码已有 `orchestration/composer/skill_creator/publish.py: create_and_publish_skill`(P-G.2 时实现)。需要写 wrapper `trigger_skill_creation(api_client, specs)`:

```python
async def trigger_skill_creation(*, api_client, specs):
    """Trigger skill creation for each spec; return registered SkillRelease metadata."""
    results = []
    for spec in specs:
        try:
            # Call existing P-G.2 pipeline
            from orchestration.composer.skill_creator.publish import (
                create_and_publish_skill,
            )
            # creator needs to:
            # 1. Use LLM to write SKILL.md + supporting files based on `reason`
            # 2. Pack tarball
            # 3. Upload to OSS
            # 4. Register SkillRelease via api_client (HTTP, since we're in ECI)
            #    with author_user=None (platform), tier=production, is_current=True
            release = await create_and_publish_skill(
                api_client=api_client,
                name=spec['name'],
                description=spec['reason'],
                author_user=None,  # platform
            )
            results.append({
                'name': release['name'],
                'version': release['version'],
                'requested_by_agent': spec['requested_by_agent'],
            })
        except Exception as e:
            logger.exception("skill_creator failed for %s: %s", spec['name'], e)
            # 失败的 skill 不阻塞 round(降级);见 §5 P4
    return results
```

**关键依赖**:当前 `create_and_publish_skill` 直接 ORM 调 `register_skill_release` —— 这是 backend 代码,ECI 容器跑不了。需要新增 backend endpoint `POST /api/v1/skills/` 接收 tarball + metadata + register,让 ECI 容器走 HTTP 调用。**这是 Phase A.1 hotfix 同类问题的延伸**:容器内不能直接 ORM,必须走 backend API。

### 4.7 R2 `_consensus_tool` 字段精简

移除 `repos[].skills` 字段(Phase A B.6 加的)。Manager 不再决定 skills,改由 R4 各 agent 自定。

---

## 5. 决策(2026-05-15 已锁定)

| # | 决策 |
|---|---|
| **P1** | 重名拒绝 + LLM retry。Backend `POST /api/v1/skills/` 检测同名 → 返回 409 + reason(列出冲突的现有 skills),LLM 在 R4 loop 内换更细化的名字重提。10 次 iter 内一般够 1-2 次 retry。**LLM 提名,backend 不加 prefix/UUID** |
| **P2** | Creator 失败 → 跳过该 skill + round 继续。记入 `round_result.failed_create_skills`。Agent 用 baked + approved catalog skills 继续工作 |
| **P3** | 多 agent 同名 create skill:**dedup 共享 1 个 creator 任务**。Phase B.2-skills 聚合 specs 时按 name 去重(reason 用第一个 agent 的) |
| **P4** | `lookup_skills` tool 单次返回 max 50 项 |
| **P5** | R4 LLM tool-use loop max 10 iterations。超出 abort R4(degraded — 用 baked + 该 agent 已提的 skills) |
| **P6** | Catalog cache:**下个 round 才看见**自造 skill。本 round 内 R4 LLM 不会反向 query 到自己造的(避免奇怪的同 round 互相依赖) |
| **P7** | 直接删 `subtasks[].suggested_skills`(Phase A Task 5 加的字段)。Phase A 未 deploy 到 prod,staging beta 改了不影响别人 |

---

## 6. Phase 拆分

### Phase A(已完成)
- SkillRelease 字段、SkillProposal/ProjectSkillGrant/PushSubscription model
- Catalog API + proposal API + 通知 fan-out
- `_wait_for_skill_approval` + builder + bundle 部署

### P-G.5 Phase A.2(本次范围)

仅做 catalog discovery + auto-create:

1. R4 schema 改 `repos[].skills` + 移除 `subtasks[].suggested_skills`
2. R4 `lookup_skills` tool + LLM loop 支持
3. Catalog endpoint 加 `search` 参数
4. Phase B.2-skills 双分支 + 聚合
5. `trigger_skill_creation` wrapper(HTTP 调 backend)
6. Backend 新 endpoint `POST /api/v1/skills/`(用于 ECI 容器内 register)
7. `SkillProposal.auto_created_skills` 字段 + migration 0023
8. R2 _consensus_tool 精简
9. 重打 bundle + 部署 + e2e

**估计 ~600-800 行 + 1 migration + 1 bundle push + tests 改造**

### Phase B(以后)
- 自造 skill 质量评估 / community review / 撤回机制
- skill 版本升级 / dedup / merge
- 跨 tenant skill 推荐(基于使用度)

---

## 7. 与原 spec 的关系

| 原 spec(2026-04-28)阶段 | 本文档关系 |
|---|---|
| 阶段 0-1(skill 装配框架) | 已完成 |
| 阶段 2(用户审批 + agent 申请) | Phase A 完成 |
| **阶段 3**(skill discovery + auto-create) | **本文档(P-G.5 = Phase A.2)** |
| 阶段 4-5(质量评估、共享) | 远期 |

---

## 8. 验证目标(实施完后端到端能看到)

1. Round 启动 → R4 LLM 用 `lookup_skills` 查到 catalog(staging 有 2 个 skill)
2. LLM 提交 plan:`repos[].skills` 含 1 个 catalog + 1 个 create
3. Phase B.2-skills:catalog skill 走 SkillProposal 让 user 审批,create skill 调 creator 自造完整
4. SkillProposal 行包含 `proposed_skills`(待审批) + `auto_created_skills`(read-only)
5. Frontend 弹审批 UI,user approve catalog skill
6. ECI 容器内 sidecar 启动,`/home/node/.claude/skills/` 含审批的 + 自造的全套
7. Round 真实跑通 → cloud `final_result.json` 的 `skill_install_report.approved_skills` + `created_skills`(新字段)有内容

**文档结束**

下一步:用户回答 §5 P1-P7(至少 P1、P2、P4、P5)后,可调用 `superpowers:writing-plans` 写 P-G.5 Phase A.2 plan。
