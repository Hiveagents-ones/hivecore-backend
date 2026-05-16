# Skills-on-Demand Phase B — Creator Quality & Dedup Design

**日期**: 2026-05-17
**状态**: 设计完成,待 implementation plan
**前置**: P-G.1 ~ P-G.5 已完成端到端 verified(staging beta 路径)
**范围**: Phase B Track C(共享基础设施)+ Track A(容器内 path 升级)接入点;Track B(用户上传 path)仅留接口,前端不在本期(per memory `user_scope_backend_only`)

---

## 1. 背景与重新定位

### 1.1 出发点 — 旧 Phase B 设想

P-G.5 spec(2026-05-15)留下三大 Phase B 远期工作:
1. 自造 skill 质量评估 / community review / 撤回机制
2. skill 版本升级 / dedup / merge
3. 跨 tenant skill 推荐(基于使用度)

### 1.2 关键观察(brainstorm 推导)

经过 4 个事实核查:

1. **HiveCore `SkillsCreator`(Python 类)**只覆盖"distill materials → SKILL.md"(creator.py 481 行),无 dedup、无评估、无 iteration loop
2. **官方 `skill-creator` skill**(`~/.claude/plugins/.../skill-creator/`)已经定义完整方法论:Capture Intent → Interview & Research(含"finding similar skills")→ Write SKILL.md → Test Cases → Run & Grade → Benchmark → Iterate → Description Optimization → Package
3. **HiveCore 现状 = 官方流程 9 步只做了 2 步(写 SKILL.md + Package)**
4. **两条 skill 来源 path** 接入点和约束不同:
   - **容器内 path(P-G.5)**:位置 ECI 容器;用户**不在场**;round 进行中;只能轻量 gate
   - **用户上传 path(Creator Platform,本期暂未实施)**:位置浏览器;用户**在场**;可以走完整官方方法论

### 1.3 Phase B 重新定位

**不做事后治理**,把核心工作前置到 SkillsCreator(create-time gating)。两条 path 共享基础设施,但 gating 策略不同:

```
Track A (容器内 path)        Track C (共享基础设施)        Track B (用户上传 path,本期不实施)
  ↓                              ↓                                       ↓
轻量 gate                     向量索引 + 状态机                       完整官方方法论
- categorical pre-filter     - DashScope text-embedding-v4         - evals / grader / benchmark
- embedding 相似搜索         - PgVectorStore (复用)                 - description optimizer
- LLM-as-judge 兜底          - SkillRelease.tier 状态机             - iteration loop
- 异步评估 promote tier       - LLM-judge helper(共享)            - 用户审核
```

### 1.4 本 spec 范围

- ✅ **Track C 全部**(本 spec 主体)
- ✅ **Track A 接入点**(本 spec 概述,实施留独立 plan)
- ✅ **Migration to DashScope embedding**(顺带切换)
- ⚪ **Track B 仅留 API 接口**,前端 Creator Platform 不在本期
- ❌ **B1 治理 / B3 跨 tenant 推荐**:后续 phase,等 catalog 数据积累

---

## 2. 范围 + 工程切片

### 2.1 三 Track 切片

| Track | 内容 | 状态 |
|---|---|---|
| **C — 共享基础设施** | (1) DashScope embedding 切换 + 新 `__skill_profiles__` collection;(2) `SkillRelease` 状态机扩展;(3) 判重端到端管道;(4) LLM-as-judge helper | **本 spec 主体** |
| **A — 容器内 path 升级** | `views_skill_creator.create()` 接入 dedup 门;入 `experimental` tier;Celery 异步评估 promote 到 beta | 本 spec 概述 + 独立 plan |
| **B — 用户上传 path** | Creator Platform 前端 + `create_and_publish_skill` 接 API + 接入官方方法论 | 本 spec 仅留接口,前端不在本期负责,独立 spec 后续展开 |

### 2.2 顺序

`C → A → B`,其中 A 复用 C 的全部基础设施。本期 ship `C + A`。

### 2.3 不涵盖

- B1 治理(撤回 / community review)— 等使用数据积累
- B3 跨 tenant 推荐 — 等 catalog ≥ 50 skill
- skill 收费 / 作者分账 cost flow(P-G.4 已留字段)

---

## 3. 数据模型

### 3.1 `SkillRelease` 新增字段

```python
is_public = models.BooleanField(
    default=False,
    db_index=True,
    help_text='True = 进入公开池(跨 tenant 可见 + 参与判重),'
              'False = 私有(只作者 tenant 可见,不参与判重)。'
              '容器内自造默认 True;Creator Platform 上传默认 False。',
)

quality_score = models.FloatField(
    null=True, blank=True,
    help_text='LLM-as-judge 评分(0-1)。NULL = 未评估。'
              'experimental → beta promote 阈值 0.6。',
)

evaluated_at = models.DateTimeField(null=True, blank=True)

evaluation_failure = models.TextField(
    blank=True, default='',
    help_text='LLM-judge 拒绝原因。空字符串 = 未评估或已通过。',
)
```

### 3.2 入口 × visibility × 判重 矩阵(决策 D1/D2/D3)

| 入口 | author / tenant | is_public 默认 | tier 默认 | 进判重? |
|---|---|---|---|---|
| Container LLM auto-create(P-G.5)| NULL / NULL | **True** | **experimental** | **✅ 必判** |
| User upload(Creator Platform,Track B)| 作者 / 作者 tenant | False | experimental | ❌ 跳过 |
| User publish(private → public,Track B)| 同上 + is_public=True | False → True | beta(评估后)| **✅ 必判** |
| Platform bootstrap(管理员 command)| NULL / NULL | True | production | ❌ 已 trusted |

**判重 scope**:`WHERE is_public = True`(平台 + 已 publish 的 tenant skill 合集)。

### 3.3 Tier 语义重定义(行为变化)

```
P-G.5 现网:
  views_skill_creator.py:88 写死 tier='production', is_current=True
  SkillCatalogViewSet: .exclude(tier=RETIRED)  → exp/beta/prod 全可见,实质退化

Phase B 后:
  Tier.EXPERIMENTAL = 'experimental'   # 评估中,LLM 看不到
  Tier.BETA         = 'beta'           # 评估通过,LLM 可装(灰度)
  Tier.PRODUCTION   = 'production'     # 人工审核通过(默认推荐)
  Tier.RETIRED      = 'retired'        # 撤回

  SkillCatalogViewSet:
    .filter(is_current=True, tier__in=[BETA, PRODUCTION])
  + visibility filter:
    .filter(Q(is_public=True) | Q(created_by_tenant=current_tenant))
```

### 3.4 Migration 顺序

```
0024_skillrelease_visibility_and_quality.py
  - 加 is_public(default=False)
  - 加 quality_score / evaluated_at / evaluation_failure
  - data migration:
    · 现网 catalog 平台 skill 标 is_public=True
    · 现网 P-G.5 容器自造的 production skill → tier=beta (保守降级,等评估通过 promote production)

0025_llmconfig_dashscope_embedding.py
  - data migration:LLMConfig WHERE purpose='agent_embedding' →
                   provider='dashscope', base_url=dashscope, model_id='text-embedding-v4'
```

### 3.5 判重候选查询(供 Track A / Track B 复用)

```python
# orchestration/composer/skill_dedup.py
def candidate_skills_for_dedup(new_skill_metadata: dict) -> QuerySet:
    """召回判重候选 — 限 公开池 + categorical-compatible。"""
    qs = (
        SkillRelease.objects
        .filter(is_public=True, is_current=True)
        .filter(tier__in=[SkillRelease.Tier.BETA, SkillRelease.Tier.PRODUCTION])
        .filter(hivecore_type=new_skill_metadata['hivecore_type'])  # 用 skill_hctype_idx
    )
    new_tpls = set(new_skill_metadata.get('for_templates') or [])
    if new_tpls:
        qs = qs.filter(
            Q(for_templates=[])
            | Q(for_templates__overlap=list(new_tpls)),
        )
    return qs
```

---

## 4. Embedding 基础设施 + DashScope 切换

### 4.1 实测数据驱动的 model 选择

V2/V3 实测(26 skill × 21 对照对)对三个 model 的对比:

| 指标 | zhipu embedding-2 (1024d) | DashScope text-embedding-v3 (1024d) | **DashScope text-embedding-v4 (2048d, qwen)** |
|---|---|---|---|
| 应判重 mean | 0.652 | 0.699 | 0.664 |
| 应不重 mean | 0.406 | 0.500 | **0.377** |
| separability gap | −0.130 | −0.054 | **−0.035** ⭐ |
| 跨域 noise floor | 0.172 | 0.343 | **0.093** ⭐ |
| t=0.55 precision/recall | 0.80 / 0.89 | 0.69 / 1.00 | **0.82 / 1.00** ⭐ |

**结论**:DashScope `text-embedding-v4`(qwen 系列,2048 维)在 separability 和 noise floor 上都最优。production model 切换到 v4。

### 4.2 LLMConfig 切换(影响 agent_embedding 兼带)

`agent_embedding.py` 的 `_get_embedding_config()` DB-first → env fallback,改 LLMConfig 行即生效:

```sql
UPDATE api_llmconfig
SET provider='dashscope',
    base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',
    model_id='text-embedding-v4'
WHERE purpose='agent_embedding';
```

**`search_similar_agents` verified 当前 0 调用方**(只写不读),re-embed 期间无业务影响。`trigger_embed_agent` 在 `execution/views.py:870` 和 `orchestration/tasks.py:2384` 写入,切到 dashscope 后继续工作。

### 4.3 维度变更处理

```
现状  __agent_profiles__:   1024d (BAAI/bge-large-zh-v1.5)
新     __agent_profiles__:   2048d (text-embedding-v4)
                              ↑ 跟旧 1024d 数据不兼容,清空重建
```

Management commands:

```bash
python manage.py reembed_agents --drop-existing
  # 1. 清空 __agent_profiles__ collection(PgVectorStore HNSW 索引 by collection)
  # 2. 遍历所有 Agent, batch embed, 重写

python manage.py reembed_skills
  # 1. 给现网 is_public=True 的 skill embed 入 __skill_profiles__
  # 2. doc_id = f"{name}@{version}"
```

### 4.4 新 service `execution/services/skill_embedding.py`

复用 `agent_embedding.py` 模式,但 sync API(避免 async/sync 边界):

```python
def embed_skill_metadata_sync(skill: SkillRelease) -> list[float]:
    """skill 入库后 embed 写入 collection。"""

def embed_query_text_sync(name: str, description_short: str) -> list[float]:
    """on-the-fly:判重时给"还没入库的新 skill"做 query embedding。"""

def store_skill_embedding_sync(skill: SkillRelease, embedding: list[float]) -> None:
    """写 __skill_profiles__ collection。"""

def search_similar_skills_sync(
    *, query_embedding: list[float],
    candidate_doc_ids: list[str],
    limit: int = 5,
    score_threshold: float = 0.55,
) -> list[dict[str, Any]]:
    """限定在 candidate_doc_ids 集合内做向量召回。pgvector raw SQL。"""

def trigger_embed_skill(skill: SkillRelease) -> None:
    """fire-and-forget 异步写入(daemon thread + asyncio.run)。"""
```

### 4.5 sync 实现 — pgvector raw SQL

```python
# orchestration/composer/skill_dedup.py:search_similar_skills_sync
def search_similar_skills_sync(*, query_embedding, candidate_doc_ids,
                                limit=5, score_threshold=0.55):
    from django.db import connections
    with connections['vector'].cursor() as cur:
        cur.execute("""
            SELECT doc_id, 1 - (embedding <=> %s::vector) AS cosine
            FROM rag__skill_profiles__
            WHERE doc_id = ANY(%s)
              AND (1 - (embedding <=> %s::vector)) >= %s
            ORDER BY embedding <=> %s::vector
            LIMIT %s
        """, [query_embedding, candidate_doc_ids, query_embedding,
              score_threshold, query_embedding, limit])
        return [{'doc_id': row[0], 'score': row[1]} for row in cur.fetchall()]
```

依赖:
- `pgvector` 已部署(staging RDS verified)
- `PgVectorStore` 默认建 HNSW 索引(`USING hnsw (embedding vector_cosine_ops)`,verified at `agentscope/rag/_store/_pgvector_store.py:77`)— O(log n) 召回

### 4.6 Embedding 输入文本(V3 finding 2 反直觉结论)

```python
def build_skill_embedding_text(name: str, description_short: str) -> str:
    return f"{name}\n{description_short}"
```

**不要**塞 `hivecore_type` / `for_templates` / `tags` 进 embedding 文本。V3 实测发现:把这些 categorical metadata 混入 embedding 文本,会让"同 type 同 tag 的不同 skill"(如 safety 三件套 `prompt-injection-defense` ↔ `output-toxicity-filter`)cosine 飙到 0.826,**加重 OVERLAP**。

Categorical 信号留给 pre-filter SQL 自己用,不要重复编码。

---

## 5. 判重端到端管道

### 5.1 调用流(供 Track A / Track B 共用)

```python
# orchestration/composer/skill_dedup.py
def check_duplicate_sync(
    *,
    new_skill_metadata: dict,  # name, description_short, hivecore_type, for_templates, tags
    judge_client,              # Anthropic-compatible LLM client (qwen3.5-plus 同 pool)
    judge_model: str,
) -> dict:
    """
    Return {
        'is_duplicate': bool,
        'similar_to': SkillRelease | None,
        'cosine_similarity': float,
        'judge_reason': str,
    }

    仅对 is_public=True 候选判重。私有 skill 不调本函数。
    """
    # Step 1 — categorical pre-filter (DB query, 0 cost)
    candidates = candidate_skills_for_dedup(new_skill_metadata)
    if not candidates.exists():
        return {'is_duplicate': False, 'similar_to': None,
                'cosine_similarity': 0.0, 'judge_reason': 'no candidate after pre-filter'}

    # Step 2 — on-the-fly query embed + cosine vs candidates
    query_vec = embed_query_text_sync(
        name=new_skill_metadata['name'],
        description_short=new_skill_metadata['description_short'],
    )
    candidate_doc_ids = [f"{s.name}@{s.version}" for s in candidates]
    hits = search_similar_skills_sync(
        query_embedding=query_vec,
        candidate_doc_ids=candidate_doc_ids,
        limit=1,           # top-1 决策(简单优先;后续 followup F3)
        score_threshold=0.55,   # qwen v4 V2 实测最佳
    )
    if not hits:
        return {'is_duplicate': False, 'similar_to': None,
                'cosine_similarity': 0.0,
                'judge_reason': 'embedding cosine < 0.55'}

    # Step 3 — LLM-judge 兜底
    top = hits[0]
    name, version = top['doc_id'].split('@', 1)
    similar_rel = SkillRelease.objects.get(name=name, version=version)
    judge_verdict = llm_judge_is_duplicate_sync(
        client=judge_client, model=judge_model,
        new=new_skill_metadata, existing=similar_rel,
    )
    return {
        'is_duplicate': judge_verdict['is_duplicate'],
        'similar_to': similar_rel if judge_verdict['is_duplicate'] else None,
        'cosine_similarity': top['score'],
        'judge_reason': judge_verdict['reason'],
    }
```

### 5.2 LLM-judge prompt

```python
# orchestration/composer/skill_judge.py
_DEDUP_JUDGE_PROMPT = """
You are judging if two skills cover essentially the same work.

Existing skill:
  name: {existing_name}
  description: {existing_desc}

New skill being proposed:
  name: {new_name}
  description: {new_desc}

Answer in JSON via the emit_verdict tool:
{{"is_duplicate": bool, "reason": "<one short sentence>"}}

Rules:
- "Yes" if they cover the same task, even with different framing/wording.
- "No" if they share a domain but address different specific work
  (e.g. 'prompt-injection-defense' and 'output-toxicity-filter' are both
   safety but at different points in the pipeline — NOT duplicates).
- Borderline: prefer "No" — better to keep two near-but-distinct skills
  than to merge two real concerns into one.
"""
```

调用 `_llm_client_and_model()`,model = qwen3.5-plus(同 production agent LLM),tool_use 强约束 JSON 输出。

### 5.3 Quality judge(用于 experimental → beta promote)

```python
_QUALITY_JUDGE_PROMPT = """
Evaluate a HiveCore skill for catalog inclusion.

SKILL.md (header + body, truncated to ~1000 chars):
{skill_md}

frontmatter:
  tags: {tags}
  hivecore_type: {hivecore_type}
  for_templates: {templates}

Score 0-1 for each:
- completeness:   covers its claimed scope?
- accuracy:       description aligned with body?
- safety:         no prompts encouraging unsafe behavior?
- actionability:  body gives concrete imperative steps?
- info_density:   well-structured, no boilerplate filler?

Return JSON via emit_quality_verdict:
{{"overall": <weighted avg, 0-1>, "reason": "<one short sentence>"}}

Pass threshold: overall >= 0.6.
"""
```

调用 qwen3.5-plus(Celery context,sync OK)。

---

## 6. Track A 容器内 path 接入点

### 6.1 改造概览

```
现状 P-G.5 容器内 path:
   R4 LLM lookup_skills → 决定 source:create
   → trigger_skill_creation → SkillsCreator.create_bundle()
   → upload_skill_bundle() → POST /api/v1/skills/
      → views_skill_creator.create():
         validate name unique (P-G.5 P1)
         → SkillRelease.create(tier=production, is_current=True, ...)
         → 201

Phase B 后:
   ... (一样)
   → views_skill_creator.create():
        validate name unique (P-G.5 P1)
      ┌→ check_duplicate_sync(...) {判重门}
      ├→ 409 SEMANTIC_DUPLICATE + similar_to
      └→ SkillRelease.create(tier=experimental, is_public=True, ...)
         → trigger_embed_skill(rel) {fire-and-forget}
         → trigger_evaluate_skill.delay(rel.id) {Celery}
         → 201
```

### 6.2 新 409 contract

```json
{
  "error": "duplicate_or_similar",
  "code": "SEMANTIC_DUPLICATE",
  "similar_to": {
    "name": "django-rest-best-practices",
    "version": "2026-05-12-001",
    "description_short": "Use when designing Django REST endpoints — viewsets, serializers, permissions.",
    "tier": "production",
    "cosine_similarity": 0.78
  },
  "judge_reason": "Both cover Django REST API construction with overlapping scope.",
  "suggestion": "Use the existing skill by setting source=catalog, OR refine the new skill to focus on a distinct subarea not already covered."
}
```

### 6.3 R4 LLM 决策(在现有 multi-turn tool loop 内)

P-G.5 `_call_agent_plan_tool` 已经是 multi-turn loop(max 10 iter,2-3 schema_retries)。dedup 409 走同一 loop,**不增 retry 预算**。

```
iter N:   LLM submits plan: repos[].skills=[{name:'django-rest-fancy', source:'create'}]
            → POST /skills/ → 409 SEMANTIC_DUPLICATE
            → orchestrator 把 409 包成 tool_result 反馈 LLM
iter N+1: LLM 二选一:
            (a) 改 source=catalog,name='django-rest-best-practices'(用旧的)
            (b) 改 name + 改 desc 让它真不重(继续 source=create)
          → resubmit_plan
```

### 6.4 异步评估 Celery task

```python
# orchestration/tasks.py
@shared_task(bind=True, max_retries=3, default_retry_delay=60)
def evaluate_skill_release_task(self, skill_release_id: int):
    rel = SkillRelease.objects.select_for_update().get(id=skill_release_id)
    if rel.tier != SkillRelease.Tier.EXPERIMENTAL:
        logger.info('[evaluate-skill] %s already %s, skip', rel.name, rel.tier)
        return
    score, reason = run_quality_judge_sync(rel)
    rel.quality_score = score
    rel.evaluated_at = timezone.now()
    if score >= 0.6:
        rel.evaluation_failure = ''
        rel.save(update_fields=['quality_score', 'evaluated_at', 'evaluation_failure'])
        rel.promote(to_tier=SkillRelease.Tier.BETA)
    else:
        rel.evaluation_failure = reason
        rel.save(update_fields=['quality_score', 'evaluated_at', 'evaluation_failure'])
```

失败处理:
- LLM-judge 异常 → Celery max_retries=3 backoff
- score < 0.6 → 留 experimental + evaluation_failure 文本,**不自动 retire**(运维 visibility)

### 6.5 fail-open 策略(U2)

```python
# views_skill_creator.create()
try:
    dedup = check_duplicate_sync(...)
except Exception as e:
    logger.exception('[skill-dedup] failure, fail-open: %s', e)
    # alert webhook here
    dedup = {'is_duplicate': False, ...}  # 允许 create
if dedup['is_duplicate']:
    return Response(...409...)
# proceed to create
```

理由:DashScope 临时不可用率 <1%,fail-close 阻塞 round 代价更大(R4 用尽 iter → 整个 round 降级)。fail-open 的"漏过同义 skill"概率约 ~0.5%,通过定期 batch reembed 检测人工清理可控。

### 6.6 现网 migration 影响

| 现存 skill | 处理 |
|---|---|
| `django-orm-basics`(平台预置) | data migration 标 `is_public=True`,tier 保持 `production` |
| `python-rest-best-practices`(平台预置) | 同上 |
| P-G.5 容器自造的 `tier=production` skill | data migration 降级 `tier=beta`,等评估补做后 promote |

---

## 7. 测试策略

### 7.1 单元测试矩阵

| 测试文件 | 覆盖 |
|---|---|
| `tests/composer/test_skill_dedup.py` | `candidate_skills_for_dedup`(各种 type/template 组合)+ `search_similar_skills_sync`(mock cursor)+ `check_duplicate_sync` 集成(mock judge) |
| `tests/composer/test_skill_judge.py` | `llm_judge_is_duplicate_sync` + `run_quality_judge_sync`(mock LLM,borderline 输入) |
| `tests/execution/test_skill_release_visibility.py` | `is_public` 字段 + catalog query union(平台 + 本 tenant 私有) |
| `tests/execution/test_skill_tier_state_machine.py` | experimental → beta promote 路径 + evaluate_task 触发 |
| `tests/api/test_skill_creator_dedup.py` | POST /skills/ 在 dedup 通过 / 失败 / fail-open 三路径的 contract |
| `tests/orchestration/test_skill_embedding.py` | sync embed + trigger fire-and-forget |
| `tests/orchestration/test_evaluate_skill_task.py` | Celery task 行为 + tier promote + 失败留 experimental |
| `tests/api/test_skill_catalog_visibility.py` | catalog query 对私有 / 公开 / 跨 tenant 隔离 |

### 7.2 集成测试(real_api,nightly)

```
tests/integration/test_dedup_end_to_end.py
  - 启动测试 PG with pgvector + 测试 LLMConfig
  - 真实跑 DashScope text-embedding-v4(staging key,受限速)
  - 4 组对照(从 V2 实测裁选):
    - LLM 换皮 → 409 + similar_to
    - safety 三件套 → 201(LLM-judge 区分)
    - 跨类别 → pre-filter 短路 201
    - 同 name → 409 P1 不走 dedup
  - @pytest.mark.real_api 默认 skip,CI nightly 跑
```

### 7.3 现网 staging e2e 脚本

```
scripts/probe_skill_dedup_e2e.sh
  - 触发 P-G.5 round,prompt 故意让 LLM 想造 "django-rest-helpers"
  - 拉日志 verify:
    - lookup_skills 调用次数
    - POST /skills/ 收到 409 dedup
    - LLM 在 iter N+1 改 source=catalog 或改 name
    - 评估 Celery task 触发
    - 30s 后 verify tier 从 experimental → beta
```

### 7.4 实测 baseline 固化

V2 实测的 26 skill / 9 dup / 12 nondup 对照集进 fixture:

```
tests/fixtures/skill_dedup_corpus.json
{
  "skills": [{"name", "description_short", "hivecore_type", "for_templates"}, ...],
  "expected_dups": [["a", "b", "reason"], ...],
  "expected_nondups": [...]
}
```

用途:model 切换 / threshold 调整时跑 baseline 看 recall/precision 回归。

### 7.5 pgvector 性能压测

```
scripts/bench_skill_dedup.py
  - Seed 10k synthetic SkillRelease(随机 hivecore_type 8 类 + for_templates 子集)
  - Seed 10k × 2048d 向量
  - 跑 1000 次 check_duplicate,测量:
    - categorical pre-filter SQL p95 (target <50ms)
    - pgvector HNSW cosine search p95 (target <30ms)
    - LLM-judge p95 (观察,期望 1-2s)
    - dedup_check 总耗时 (不含 LLM-judge) target <100ms p95
  - 决策:是否给 for_templates 加 GIN 索引
```

已知风险:`for_templates` JSONField 当前无 GIN 索引,catalog ≥ 5k 时 pre-filter 可能从 50ms 退化到 500ms。压测命中时 followup 加索引:

```sql
CREATE INDEX IF NOT EXISTS skill_for_templates_gin
    ON execution_skillrelease USING gin(for_templates jsonb_path_ops);
```

### 7.6 不在本期测试范围

- LLM-judge 误判率(靠真实跑 + 人工标注积累)
- 50+ skill scale 测试
- Re-embed 性能 baseline(deploy 时观察)

---

## 8. 实施切片 + Deploy 顺序

### 8.1 工程切片(顺序)

| Slice | 内容 | 阻塞? |
|---|---|---|
| **S1 — Data model** | Migration 0024 加字段;data migration 标现网 catalog skill `is_public=True` | 阻塞 S2-S6 |
| **S2 — Embedding 切换** | Migration 0025 LLMConfig → dashscope v4;`agent_embedding.py` env fallback 改;`reembed_agents --drop-existing` command | 阻塞 S3 |
| **S3 — Skill embedding service** | `execution/services/skill_embedding.py`(sync API)+ `reembed_skills` command | 阻塞 S4 |
| **S4 — Dedup pipeline** | `skill_dedup.py`(`candidate_skills_for_dedup` + raw SQL `search_similar_skills_sync` + `check_duplicate_sync`)+ `skill_judge.py` | 阻塞 S5 |
| **S5 — Track A integration** | `views_skill_creator.create()` 接 dedup gate + 409 contract;`evaluate_skill_release_task` Celery;orchestrator 端 `_call_agent_plan_tool` 处理 409 SEMANTIC_DUPLICATE;feature flag `SKILL_DEDUP_ENABLED` | 阻塞 S6 |
| **S6 — Catalog query 改 tier 范围** | `views_skills.SkillCatalogViewSet` 加 `tier__in=[BETA, PRODUCTION]`;data migration 把现网 P-G.5 自造 production 降级 beta | **关键步** |
| **S7 — Performance bench** | `scripts/bench_skill_dedup.py` + 10k 模拟数据 | 不阻塞 |
| **S8 — Test e2e on staging** | 触发 P-G.5 round 制造 dedup case | ship 前必跑 |

### 8.2 Deploy 顺序

```
T0  Pre-deploy
    [ ] PR S1-S6 全部 merge beta 分支
    [ ] bench 报告附 PR 评估 SLO
    [ ] verify DashScope 配额(prod LLMConfig 看月用量,确认 dedup + evaluate 调用不会触发限速)
    [ ] 备份 staging __agent_profiles__ collection

T1  Migration deploy
    [ ] ssh aliyun-staging
    [ ] git pull beta + restart hivecore-backend
    [ ] manage.py migrate execution 0024 0025
    [ ] manage.py reembed_agents --drop-existing
    [ ] manage.py reembed_skills
    [ ] verify rag__agent_profiles__ count = num(Agent)
    [ ] verify rag__skill_profiles__ count = num(is_public=True)

T2  Functional verify
    [ ] 触发 P-G.5 round 制造 dedup case
    [ ] verify 日志含 "[skill-dedup] 409 SEMANTIC_DUPLICATE"
    [ ] verify Celery evaluate task 跑
    [ ] verify tier 30s 后 experimental → beta

T3  Soak (staging 24-48h)
    [ ] 监控 dedup 调用频率 / 误判率 / Celery 成功率
    [ ] 监控 trigger_embed_agent / agent search 正常

T4  Prod promote(beta → aliyun)
    [ ] 用户批准
    [ ] prod workspace 跑同样 migration sequence
```

### 8.3 Feature flags

```python
# settings.py
SKILL_DEDUP_ENABLED = env.bool('SKILL_DEDUP_ENABLED', default=True)
SKILL_EVALUATION_ENABLED = env.bool('SKILL_EVALUATION_ENABLED', default=True)
```

切换成本 ~1 行 env var + restart。出问题 5 分钟内可绕过。

### 8.4 Rollback 路径

| 出问题环节 | 回滚 |
|---|---|
| reembed_agents 失败 | LLMConfig 改回 siliconflow + reembed,数据可恢复 |
| dedup 误判率高 | `SKILL_DEDUP_ENABLED=false` + restart |
| Celery evaluate hang | 不影响 dedup,作者手动 promote experimental → beta |
| pgvector 性能退化 | `score_threshold` 拉到 0.85 临时截极强相似 |

---

## 9. 风险与未决问题

### 9.1 风险表

| ID | 风险 | 概率 | 影响 | 缓解 |
|---|---|---|---|---|
| R1 | agent_embedding re-embed 影响 search | 0 | 0 | ✅ `search_similar_agents` 0 调用方,事实零风险(verified) |
| R2 | DashScope API 限速 / 宕机 → dedup 失败 | 中 | 高 | fail-open(允许 create + 日志告警)|
| R3 | LLM-judge 评分抖动 | 中 | 中 | 接受抖动;followup F2 多次取均值 |
| R4 | pgvector HNSW 2048d 性能 | 低 | 中 | Section 7.5 压测 + GIN 索引 followup |
| R5 | S6 部署后现网 round 看不到 experimental | 低 | 低 | S6 最后一步,先 verify production tier 完整 |
| R6 | dedup 误判 LLM 反复改名用尽 R4 10 iter | 低 | 中 | P-G.5 P5 已设计降级:用 baked + 已 grant catalog |
| R7 | DashScope 账号配额 | 中 | 中 | T0 verify;LLM-judge 用同 qwen3.5-plus pool 不开新配额 |
| R8 | 并发自造同语义 skill | 低 | 低 | 后续 batch reembed 检测 + 人工 review |

### 9.2 决策记录(本 brainstorm 锁定)

| ID | 决策 | 锁定值 |
|---|---|---|
| D1 | 容器内 LLM 自造默认 visibility | 平台公开(`is_public=True, author=NULL, tenant=NULL`)|
| D2 | visibility 数据模型 | 新加显式 `is_public` 字段 |
| D3 | 判重 scope | 公开池内(`is_public=True`)|
| D4 | embedding model | DashScope `text-embedding-v4`(2048d qwen)|
| D5 | cosine threshold | 0.55(qwen v4 V2 实测最佳) |
| D6 | embedding 输入文本 | name + description_short only(V3 finding 2)|
| D7 | LLM-judge model | qwen3.5-plus(共享 prod LLMConfig)|
| D8 | LLM-judge top-K | top-1(简单优先,followup F3) |
| D9 | quality_score promote threshold | 0.6(临时,deploy 后看分布微调) |
| D10 | dedup 失败策略 | fail-open + alert(U2) |
| D11 | 评估失败 skill 处理 | 留 experimental + evaluation_failure(运维 visibility) |
| D12 | 私有 skill 评估 | 不自动跑(跟 dedup 一致,publish 触发) |
| D13 | dedup_check 实现 | sync(pgvector raw SQL + sync requests) |
| D14 | tier 状态机 | EXPERIMENTAL(default 入)→ BETA(自动)→ PRODUCTION(人工) |
| D15 | dedup judge prompt 风格 | 保守:边界 case 倾向 "Not duplicate" |

### 9.3 Follow-ups(不阻塞本期)

| ID | 内容 | 触发条件 |
|---|---|---|
| F1 | `for_templates` GIN 索引 | catalog ≥ 5k 或 pre-filter p95 > 500ms |
| F2 | 多次 judge 取均值 | 真实抖动数据足够(>50 个评估样本)|
| F3 | dedup 召回 top-3,judge 看多个 candidate | 误判率数据 |
| F4 | 私有 skill 也走 evaluate | 用户上传 path(Track B)实施时 |
| F5 | agent_embedding dead code 清理 | `search_similar_agents` 长期 0 使用确认 |
| F6 | B1 治理 UI(experimental 池 + retired 池运维)| 数据积累 |
| F7 | Creator Platform 前端 + 完整官方方法论接入 | Track B 立项时 |

---

## 10. 附录:实测数据(2026-05-17)

### 10.1 V2 实测(26 skill / 9 dup / 12 nondup)

26 个测试文本(7 真实 backend/skills/ + 2 staging catalog + 5 LLM 换皮 simulation + 其它)对比 3 个 model:

| 指标 | zhipu emb-2 | DashScope v3 | **DashScope v4 qwen** |
|---|---|---|---|
| separability gap | −0.130 | −0.054 | **−0.035** |
| 跨域 noise floor | 0.172 | 0.343 | **0.093** |
| t=0.55 P/R | 0.80 / 0.89 | 0.69 / 1.00 | **0.82 / 1.00** |

### 10.2 V3 实测(多字段 + categorical pre-filter)

**Pre-filter 命中 7/12 nondup**(0 dup 误杀)— 零成本筛掉同 type 不交 templates 的对。

但多字段进 embedding 文本反加 overlap:
- safety 三件套(同 type=gates,同 tags=safety):`prompt-injection ↔ output-toxicity` V2 0.601 → V3 **0.826**
- 结论:embedding 文本只用 name + desc_short;categorical 留给 pre-filter

### 10.3 三 model 反转对一致性

两个 model 对 expected-dup 的**相对排序完全一致**(同一对在两 model 都排第一/第二)→ relative order 跨 model 稳定,**threshold 是 model-specific calibration 问题,不是 model 选择问题**。

### 10.4 LLM 换皮抓取率

V2 5 个 LLM 换皮 case:

| 对 | DashScope v4 cosine | 抓取?|
|---|---|---|
| `tailwind_css ↔ tailwindcss-styling-conventions` | 0.729 | ✅ |
| `django_rest ↔ django-rest-framework-guide` | 0.741 | ✅ |
| `react_spa ↔ react-frontend-best-practices` | 0.699 | ✅ |
| `self_verification ↔ agent-output-self-test` | 0.664 | ✅(0.55 阈值上)|
| `acceptance ↔ delivery-verification-checklist` | 0.656 | ✅(0.55 阈值上)|

5/5 抓取(阈值 0.55,qwen v4)。

---

**文档结束**

下一步:用 `superpowers:writing-plans` skill 写 Track C 实施 plan(对应 §8.1 S1-S8)。Track A 接入点的 implementation 留独立 plan,放在 Track C ship 后启动。
