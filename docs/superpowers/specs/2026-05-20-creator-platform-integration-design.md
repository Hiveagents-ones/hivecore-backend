# Creator Platform Integration Design

> Status: draft, awaiting user review
> Owner: backend + frontend (staging beta)
> Related: `2026-05-15-skills-on-demand-pg5-discovery-and-autocreate.md`,
> `2026-05-17-skills-on-demand-phase-b-creator-quality-design.md`,
> `2026-05-19-skill-preview-via-official-skill-creator-design.md`

## 1. Goal

把前端 #285 拉下来的"创作者平台"5 个新页面 + `CapabilityPurchaseModal`
完整接入 backend。当前所有 UI 都是 mock，后端 `SkillCreatorSession` ViewSet
（API 套 1）已实现大半，但有 3 个缺口要补：
**publish 三字段（price_credits / visibility / tags）**、
**materials OSS presigned upload 链路**、
**运营 dashboard + skill 列表 metrics + decide-batch + 触发 SSE**。

## 2. Scope split — 两波

| | 波 1（端到端闭环） | 波 2（运营 + 协同） |
|---|---|---|
| 用户故事 | 创作者能从空白对话走完 chat → draft → 测试 → 报告 → 上架,并在工作台看到 published skill | 创作者能看自己的运营数据;Manager 在协作中能批量审批能力采购 |
| 后端工作量 | 1 migration + 2 endpoint + publish serializer 扩展 | 1 新模型 + Celery beat + 2 endpoint + 1 SSE pub |
| 前端工作量 | 5 个 mock 页接真 API + Centrifugo 订阅 | dashboard 数字接活 + RoundTable SSE 监听 + decide-batch |
| Ship 标准 | staging probe:从 `15312909181` 用户入口跑通到 `/skillManagementPage` 看到刚发的 skill | dashboard 数字活 + SSE 弹 modal + batch 一次过 |

每一波独立可 ship,波 2 不阻塞波 1。

---

## 3. 数据模型变更

### 3.1 波 1 — `SkillRelease` 加 2 字段(不是 3)

> **Audit 修正**:`visibility` 字段不加。`SkillRelease.is_public`
> (`execution/models.py:1341`)已经存在且语义完全等价
> (注释明确写"Creator Platform upload defaults False")。
> 前端 enum `public / private` 直接映射 `is_public=true / false`。
> 这样省一次 migration + 避免双源真相。

```python
# execution/models.py SkillRelease 末尾追加
price_credits = models.IntegerField(
    default=0,
    help_text='Per-invocation sale price in tenant credits, set by the '
              'creator at publish time. Separate from est_cost_cny which '
              'is the platform-side cost estimate. 0 means free.',
)
tags = models.JSONField(
    default=list, blank=True,
    help_text='Up to 8 user-assigned tags (≤32 chars each). Validated '
              'in the publish serializer (DRF), not at DB level.',
)
```

**字段关系澄清**:
- `price_credits`(新增):创作者在 SkillReportPage 设的"积分/次调用"售价
- `est_cost_cny`(已存在,`models.py:1326`):平台估算的成本(CNY)
- `royalty_percent`(已存在,`models.py:1319`):作者抽成比例(0-100)
- 三者并存:`price_credits` 是 user-facing sale price,`est_cost_cny` 是
  平台运营参考,`royalty_percent × credits_earned` 是给作者的实际收益

**为什么不进 `draft_metadata`**:发布后字段需要稳定可查询(catalog filter /
dashboard groupby),JSON 嵌套字段索引代价高。`draft_metadata` 继续只放草稿期
临时编辑值,`publish` 时 copy 进 `SkillRelease`。

**Migration 数据补丁**:已存在 release `price_credits=0`,`tags=[]`。
**`is_public` 不改**——已存在 release 各自的 `is_public` 值保留,前端公开范围
按现状继续。已存在的"public default"语义通过 `is_public` 的现状自然保留。

### 3.2 波 2 — 扩展 `SkillDailyMetric`(不是新建模型)

> **Audit 修正**:重大幻觉修正。`SkillDailyMetric`(`models.py:1816`)+
> `daily_skill_evaluation_task`(`orchestration/tasks.py:3873`)+ Celery beat
> `daily-skill-evaluation`(`settings.py:609`,03:00 daily)**全部已存在**。
> 数据源链路是 `SkillAdoptionRecord` → `SkillDailyMetric`,我原设计的
> `SkillProposal` 作为源头是错的(proposal 反映创建意图,adoption 反映实际调用)。
> 正确做法:**扩展现有模型 + 扩展现有 task**,不新建。

**现状 `SkillDailyMetric` 字段**:
```python
skill_release = FK
date = DateField
invocation_count = IntegerField(default=0)   # ← 已有,等于 "call_count"
helpful_count = IntegerField(default=0)       # ← 已有,等于 "success_count"
llm_quality_score = FloatField(null=True)
common_failure_modes = JSONField(default=list)
```

**本期 migration 加 2 字段**:
```python
credits_earned = models.PositiveIntegerField(
    default=0,
    help_text='Sum of price_credits × invocation_count for the day. '
              'Author income before royalty cut.',
)
unique_users = models.PositiveIntegerField(
    default=0,
    help_text='Distinct end-users (Project.owner_id) who invoked this '
              'skill on this date.',
)
```

**数据来源链路**:
```
SkillAdoptionRecord(per-round, written at agent init + Stop-hook update)
    ↓ Celery beat daily-skill-evaluation @ 03:00
    ↓ daily_skill_evaluation_task(orchestration/tasks.py:3873)
SkillDailyMetric(daily rollup, 1 row per (skill, date))
    ↓ GET /skill-creator/dashboard/ 聚合 last 7d
    ↓ GET /skills/?mine=true&with_metrics=true 聚合 last 30d
Dashboard 卡 + skill 列表
```

**`unique_users` 计算**:`SkillAdoptionRecord.project.owner_id` 去重
(`SkillAdoptionRecord` 关联 project 不直接关联 user,通过 `Project.owner_id`
代理)。

**`credits_earned` 计算**:`Σ(skill_release.price_credits × invocation_count)`,
**已存在 release 因 `price_credits=0`,所以 credits_earned=0**——这与历史数据
不冲突。

**`daily_skill_evaluation_task` 扩展**:在 line 3924 附近的 `defaults` dict
加 `credits_earned` + `unique_users` 两个键,不动现有 invocation/helpful 聚合
逻辑。

---

## 4. 接口契约

### 4.1 波 1 后端 — 2 新 + 1 扩展

#### `POST /api/v1/skill-creator/sessions/<id>/materials/presigned-upload/` 🆕

Request:
```json
{ "filename": "data_pipeline.py", "size_bytes": 4096, "mime_type": "text/x-python" }
```

Response 200:
```json
{
  "upload_url": "https://hive-preview-cache.oss-cn-hangzhou.aliyuncs.com/...?Signature=…&Expires=…",
  "oss_key": "skill-creator/<session_id>/materials/<uuid>-data_pipeline.py",
  "expires_at": "2026-05-20T10:30:00Z"
}
```

校验:
- `size_bytes ≤ 5 MB` → 413
- `mime_type ∈ {text/x-python, text/javascript, text/markdown, text/plain}` → 415
- 会话状态 ∈ {`in_progress`, `draft_ready`} → 409 `{error, current_status}`

OSS bucket 复用 `hive-preview-cache`(已有的 wizard 工作目录 bucket);key 前缀
`skill-creator/<session_id>/materials/`,与 session 生命周期对齐。

#### `POST /api/v1/skill-creator/sessions/<id>/materials/confirm-upload/` 🆕

Request:
```json
{ "filename": "data_pipeline.py", "oss_key": "...", "size_bytes": 4096, "mime_type": "text/x-python" }
```

实现:HEAD OSS 验真存在 + 大小一致后 append。

Response 200 当前完整 materials 数组:
```json
[
  {
    "filename": "data_pipeline.py",
    "oss_key": "skill-creator/.../data_pipeline.py",
    "size_bytes": 4096,
    "mime_type": "text/x-python",
    "uploaded_at": "2026-05-20T10:25:11Z"
  }
]
```

错误:
- OSS HEAD 失败 → 409 `{error: 'oss object missing'}`
- size 不匹配 → 409 `{error: 'size mismatch'}`

#### `POST /api/v1/skill-creator/sessions/<id>/publish/` 🟡 (serializer 扩展)

Request(向后兼容,新字段都有默认):
```json
{
  "version": "v1",
  "is_public": false,
  "price_credits": 150,
  "tags": ["数据清洗", "Python"]
}
```

> **Audit 修正**:去掉 `visibility` 字段——直接复用现有 `is_public`。前端 enum
> `public/private` 由前端层面映射成 `is_public=true/false`,后端 API 不引入
> 第二个字段。

校验新增:
- `price_credits ≥ 0`,integer,≤ 100000(防误操作)
- `is_public`:bool,沿用现有字段
- `tags`:数组长度 ≤ 8,每条 ≤ 32 字符,去重后存。**DRF serializer 校验**
  (不在 DB level constraint)

Response 201 现有 SkillRelease 序列化 + 新增 2 字段(`price_credits` / `tags`)。

### 4.2 波 2 后端 — 2 新 + 1 扩展 + 1 SSE

#### `GET /api/v1/skill-creator/dashboard/` 🆕

Response 200:
```json
{
  "total_calls": 54444,
  "total_calls_trend_pct": 12.3,
  "online_count": 3,
  "promotion_count": 1,
  "total_users": 1208,
  "total_users_trend_pct": 5.1,
  "total_income": 15650,
  "pending_income": 1200,
  "as_of": "2026-05-20T00:00:00Z"
}
```

实现:聚合查
```python
SkillDailyMetric.objects.filter(
    skill_release__created_by_tenant=tenant,
    date__gte=today - timedelta(days=7),
).aggregate(
    total_calls=Sum('invocation_count'),
    total_users=Sum('unique_users'),
    total_income=Sum('credits_earned'),
)
```
- `total_calls` / `total_users` / `total_income` = 当前周窗口累加
- `*_trend_pct` = (current - prev) / prev * 100,float,保留 1 位小数。
  prev 窗口 = `[today-14, today-7)`。前 14 天没数据时返 `null`。
- `online_count` = `SkillRelease.objects.filter(created_by_tenant=tenant,
  is_current=True, tier__in=[beta, production]).count()`
- `promotion_count` = 在线 skill 中 `lifecycle='promotion'` 的个数
  (lifecycle 派生规则见 §4.2 `?with_metrics=true`:30 天累计
  `invocation_count < settings.PROMOTION_CALL_THRESHOLD`,默认 1000)。
  promotion ⊆ online,所以 `promotion_count ≤ online_count`
- `pending_income` = `Σ(daily.credits_earned × release.royalty_percent / 100)`
  for 当前 tenant's releases。`royalty_percent`(`models.py:1319`)已存在,
  默认 0,所以历史 release 计算结果天然是 0。新发布的 release 由创作者自己
  设 royalty(本期 publish API 暂不暴露,沿用 default=0)。
  **MVP 简化**:`pending_income` 字段名暂定语义为"作者抽成应得",未来接入
  结算流程后改为"未结算部分"。

> **Audit 修正**:`pending_income` 不再硬返 0,而是按现有 `royalty_percent`
> 真实计算(default=0 时算出来也是 0,语义自然)。结算流程做了之后再改语义为
> "未结算 = pending - 已结算"。

#### `GET /api/v1/skills/?mine=true&with_metrics=true` 🟡 (扩展 SkillCatalogViewSet)

Query 新增:
- `mine=true`:限定 `created_by_tenant == request.tenant`,放宽 tier 限制
  (含 experimental + beta + production,排除 retired)
- `with_metrics=true`:注入 30 天累计 metrics

Response item 新增字段:
```json
{
  "id": 42, "name": "...", "version": "v1.0.0",
  "price_credits": 150, "is_public": true, "tags": ["..."],
  "metrics": {
    "call_count": 142, "success_count": 140, "success_rate": 98.5,
    "credits_earned": 0, "unique_users": 12,
    "first_call_at": "2026-05-12T..."
  },
  "lifecycle": "promotion"
}
```

字段对齐说明:`call_count` 是 30 天 `SkillDailyMetric.invocation_count` 累加;
`success_count` 是 `helpful_count` 累加;`success_rate = success_count / call_count`
百分比(call_count=0 时返 `null`);`first_call_at` 是最早 `SkillAdoptionRecord.recorded_at`。

`lifecycle` 派生规则:
- `metrics.call_count < settings.PROMOTION_CALL_THRESHOLD` → `"promotion"`
- 否则 → `"online"`

性能:`with_metrics=true` 时 prefetch `daily_metrics` 30 天窗口
(related_name `daily_metrics`,model line 1821),避免 N+1。

#### `POST /api/v1/rounds/<uuid>/skill-proposals/decide-batch/` 🆕

Request:
```json
{ "ids": [12, 13, 15], "action": "approve" }
```

Response 200(整体不阻断):
```json
{ "decided": 3, "results": [
    { "id": 12, "ok": true },
    { "id": 13, "ok": true },
    { "id": 15, "ok": false, "error": "already decided" }
] }
```

实现:复用单条 `decide` 内核循环;任何单条失败不阻断后续;整体始终 200,靠
`results[].ok` 区分。鉴权与单条 decide 一致(round 必须 belong to 当前 tenant)。

#### SSE 事件 `skill_proposals_pending` 🆕

> **Audit 修正**:channel 命名修正 + 前端订阅状态明示。

Pub 时机:R4 `skill_proposal_builder` 写入 `SkillProposal(status='pending')` 后
立刻 pub(可能多条一起)。
Channel:`execution:<round_id>` namespace(`observability/centrifugo.make_channel`
统一构造,带环境前缀如 `staging.execution:<round_id>`)。注意:**前端
`RoundTableMeeting.tsx` 当前没有任何 channel 订阅**(grep 0 命中),需要
新加 `useEffect` + `subscribeToChannel(makeChannel('execution', roundId))`。
Payload:
```json
{
  "type": "skill_proposals_pending",
  "round_id": "abc-uuid",
  "proposal_count": 4,
  "pending_ids": [12, 13, 14, 15]
}
```
前端动作:拿到事件 → `GET /rounds/<id>/skill-proposals/?status=pending` 拉详情
→ 打开 modal。

后端 pub 实现位置:在 `orchestration/composer/skill_proposal_builder.py`
(或同等位置——P-G.4 Task 中提案落库的地方)的 `SkillProposal.objects.create`
之后,调 `observability.pubsub.publish_to_round(round_id, payload)`(若该函数
不存在则新增 wrapper,内部用 `_publish_to_centrifugo(make_channel('execution',
round_id), payload)`)。

---

## 5. SkillCreatorSession 状态机(前端绑定)

```
            ┌──────────────┐
            │ in_progress  │  ← 默认;可 turn / 上传 materials
            └──────┬───────┘
                   │ session.draft_metadata.name + draft_skill_md_body 都齐了
                   │ (advance_session_turn_sync 内部置位)
                   ▼
            ┌──────────────┐
            │ draft_ready  │  ← 可继续修订;可 POST /preview/ 触发测试
            └──────┬───────┘
                   │ POST /preview/  → unified_skill_pipeline 入队
                   ▼
            ┌──────────────┐
            │   testing    │  ← Centrifugo channel 推 [stage] 事件
            └──────┬───────┘
                   │ pipeline 写完 test_run_summary → 状态自动转 test_done
                   ▼
            ┌──────────────┐
            │  test_done   │  ← 可重新 /preview/ 复测;可 /publish/
            └──────┬───────┘
                   │ POST /publish/
                   ▼
            ┌──────────────┐
            │  published   │  (终态)
            └──────────────┘
```

任意非终态都可被 abandon(前端"放弃"按钮——本波先不做 UI)。

**前端路由 ↔ 状态映射**:

| 路由 | 允许的 session.status | 进入动作 |
|---|---|---|
| `/creatorPlatform` | `in_progress` | 若无 session 则 POST /sessions/ |
| `/basicConfigurationAndCode` | `in_progress`(allow), `draft_ready`, `test_done` | GET /sessions/<id>/ 渲染草稿 |
| `/skillTest` (Loading) | `testing` | 订阅 Centrifugo 等 done |
| `/skillReportPage` | `test_done` | 拉 test-report;publish 后跳走 |
| `/skillManagementPage` | — | 列我的 published skill |

---

## 6. 前端 5 页接入流程

```
/creatorPlatform (CreatorPlatform.tsx)
    ↓ 入口先 GET /skill-creator/sessions/?status=in_progress(取最新)
    ↓   有 → 复用现有 session.id(回填 history + materials)
    ↓   无 → POST /sessions/  创建新会话
    ↓ session.id 存入 sessionStorage(刷新页面后再从查询恢复,双保险)
    ↓ POST /sessions/<id>/turn/  (每发一条消息;返 assistant_message + status)
    ↓ 拖文件 → presigned-upload → PUT OSS → confirm-upload
    ↓ turn response.status == 'draft_ready' → 同步 navigate(无需轮询)
/basicConfigurationAndCode?session=<id>
    ↓ GET /sessions/<id>/  (拿 draft_skill_md_body + draft_metadata)
    ↓ 编辑 skill_name → PATCH /sessions/<id>/ (draft_metadata.name)
    ↓ POST /sessions/<id>/preview/  (返 channel + token)
    ↓ navigate /skillTest?session=<id>&channel=<>&token=<>
/skillTest
    ↓ Centrifugo 订阅 channel → 看 [stage] 事件 → done
    ↓ navigate
/skillReportPage?session=<id>
    ↓ GET /sessions/<id>/test-report/  + GET /sessions/<id>/
    ↓ 用户编辑 name / price_credits / visibility / tags(全部本地 state)
    ↓ POST /sessions/<id>/publish/ {version, price_credits, visibility, tags, is_public}
    ↓ navigate
/skillManagementPage
    [波 1] 4 张卡显示 "--",列表用 GET /skills/?mine=true
    [波 2] 4 张卡接 dashboard,列表接 ?with_metrics=true
```

新增前端 api 模块 `src/api/skillCreator.ts`:

```typescript
export interface SkillCreatorSession {
  id: string;
  status: 'in_progress' | 'draft_ready' | 'testing' | 'test_done' | 'published' | 'abandoned';
  history: Array<{role: 'user' | 'assistant'; content: string; action?: string}>;
  materials: Array<{filename: string; ossKey: string; sizeBytes: number; mimeType: string; uploadedAt: string}>;
  draftMetadata: Record<string, unknown>;
  draftSkillMdBody: string;
  publishedSkillRelease: number | null;
  testRunSummary: Record<string, unknown>;
  createdAt: string;
  updatedAt: string;
}

export async function createSession(): Promise<SkillCreatorSession> { ... }
export async function getSession(id: string): Promise<SkillCreatorSession> { ... }
export async function submitTurn(id: string, message: string): Promise<TurnResponse> { ... }
export async function presignedUploadMaterial(id: string, ...): Promise<PresignedResponse> { ... }
export async function confirmUploadMaterial(id: string, ...): Promise<Material[]> { ... }
export async function enqueuePreview(id: string, mode?: 'create'|'evaluate'): Promise<PreviewEnqueueResponse> { ... }
export async function getTestReport(id: string): Promise<TestReport> { ... }
export async function publishSession(id: string, params: PublishParams): Promise<SkillRelease> { ... }
```

---

## 7. 错误码统一

| 场景 | HTTP | body |
|---|---|---|
| 会话已终态再 turn / preview / upload | 409 | `{error, current_status}` |
| draft 未就绪触发 preview | 409 | `{error: 'draft not ready'}` |
| publish 字段超限 | 400 | DRF validator errors |
| publish `is_public` 与 `visibility` 矛盾 | 400 | `{error: 'is_public/visibility mismatch'}` |
| presigned-upload mime 不允许 | 415 | `{error, allowed: [...]}` |
| presigned-upload size 超 5MB | 413 | `{error: 'too large', max_bytes: 5242880}` |
| OSS 对象不存在 confirm-upload | 409 | `{error: 'oss object missing'}` |
| decide-batch 单条失败 | 200 | `results[].ok=false` |

---

## 8. 测试策略(包测试)

### 8.1 波 1 测试

| 类型 | 范围 |
|---|---|
| Unit | `materials presigned-upload` mime/size 校验;`publish` serializer 字段校验;migration `is_public=True → visibility='public'` data backfill |
| Integration | E2E 接口链:create session → turn(mock LLM) → materials upload(mock OSS HEAD) → preview(mock unified_skill_pipeline.delay) → publish |
| Frontend unit | `skillCreator.ts` api 函数(MSW mock);路由 ↔ status 守卫;CapabilityPurchaseModal/SkillReportPage 表单校验 |
| **Staging probe** | `tests/staging/probe_creator_platform.py`:用 `15312909181` 用户的 token,完整跑 create→turn→upload→preview→publish,验证最后 SkillRelease 真的写入 + 出现在 `/skills/?mine=true`。**人工触发,不进 CI**(因为依赖真 LLM + 真 OSS) |

### 8.2 波 2 测试

| 类型 | 范围 |
|---|---|
| Unit | `aggregate_skill_metrics` Celery 任务(给定 `SkillProposal` fixture,生成正确的 `SkillUsageMetric` 行) |
| Integration | `dashboard` 接口 WoW 计算(造 14 天 metric 数据);`?mine=true&with_metrics=true` 注入正确;`decide-batch` 部分成功场景 |
| Frontend unit | dashboard 组件渲染 + 趋势字段降级;RoundTable 收到 `skill_proposals_pending` → 拉 list → 打开 modal 的事件链 |
| **Staging probe** | `tests/staging/probe_dashboard_and_batch.py`:推 mock metrics 数据 → 拉 dashboard 校验数字 → 造 3 条 SkillProposal → 用 batch 一次决策 → 验证 SSE 弹 modal |

### 8.3 测试夹具放置

- 后端 unit/integration:`backend/tests/` 现有目录,follow 现有命名
  (`test_skill_creator_*.py`)
- staging probe:`backend/tests/staging/`(新建子目录),不进 `pytest tests/`
  默认收集,需显式 `pytest tests/staging/ -k probe_creator_platform
  --staging-token=<...>` 跑

---

## 9. Migration / 兼容性

### 9.1 SkillRelease 新字段 migration(波 1)

```python
# execution/migrations/00XX_skillrelease_price_tags.py
operations = [
    migrations.AddField('SkillRelease', 'price_credits',
        models.IntegerField(default=0)),
    migrations.AddField('SkillRelease', 'tags',
        models.JSONField(default=list, blank=True)),
]
```

> **Audit 修正**:不加 `visibility` —— `is_public` 已存在,直接复用。没有
> data backfill RunPython 步骤——`is_public` 字段保留各 release 现状,
> 历史数据"已公开的继续公开,未公开的继续不公开"。

### 9.2 SkillDailyMetric 字段扩展(波 2)

```python
# execution/migrations/00XX_skilldailymetric_credits_unique_users.py
operations = [
    migrations.AddField('SkillDailyMetric', 'credits_earned',
        models.PositiveIntegerField(default=0)),
    migrations.AddField('SkillDailyMetric', 'unique_users',
        models.PositiveIntegerField(default=0)),
    migrations.RunPython(_backfill_unique_users, migrations.RunPython.noop),
]

def _backfill_unique_users(apps, schema_editor):
    """Backfill unique_users for existing daily metrics.

    Walks SkillAdoptionRecord by (skill_release, date) and counts
    distinct Project.owner_id. credits_earned stays 0 for historical rows
    because price_credits=0 by default — no backfill needed.
    """
    from django.db.models import Count
    SkillAdoptionRecord = apps.get_model('execution', 'SkillAdoptionRecord')
    SkillDailyMetric = apps.get_model('execution', 'SkillDailyMetric')
    for metric in SkillDailyMetric.objects.iterator():
        uniq = (
            SkillAdoptionRecord.objects
            .filter(
                skill_release=metric.skill_release,
                recorded_at__date=metric.date,
            )
            .values_list('project__owner_id', flat=True)
            .distinct()
            .count()
        )
        SkillDailyMetric.objects.filter(pk=metric.pk).update(unique_users=uniq)
```

**已有 daily aggregator(`orchestration/tasks.py:3873`)同步扩展**:在 `defaults`
dict(line 3924)加 `credits_earned` + `unique_users`。不动 schedule、不新加
Celery beat。

### 9.3 dashboard 上线前 bootstrap

波 2 上线后第一天 dashboard 数据来自波 2 migration 的 unique_users backfill +
之后每天 03:00 的增量聚合。**不需要单独的 bootstrap management command**——
RunPython 已经把历史 SkillDailyMetric 行补好 unique_users(credits_earned 因
历史 price_credits=0 天然为 0)。

### 9.3 部署顺序

1. 波 1 后端 deploy(migration + 新 endpoint)
2. 波 1 前端 deploy(接入)
3. staging probe 全绿
4. 波 2 后端 deploy(新模型 migration + Celery beat + dashboard + decide-batch +
   SSE pub)
5. 波 2 前端 deploy
6. staging probe 全绿
7. 用户验收 → 切 production

每一波独立可回滚:前端可继续用 mock 数据(降级),后端字段都有合理默认。

---

## 10. Out-of-scope(已知不做)

- **结算流程**(`pending_income` 真实计算):本设计先固定返 0
- **可见范围 `team`**:本期 MVP 只 public/private,team 后续做
- **素材删除**:创作者重新上传即可,不提供单独 delete materials 接口
- **publish 后字段修改**:`SkillRelease` 一旦发布字段冻结(可改 tier、is_current,
  但 price/visibility/tags 不可改)。要改请创建新 version
- **dashboard 实时刷新**:每日聚合 + 前端拉取,不做实时 push
- **decide-batch 鉴权细粒度**:与单条 decide 一致(round-level),不做
  per-proposal 二次校验
- **CreatorPlatform 多 session 切换 UI**:目前一个用户同时只跑一个活跃 session;
  在多个 in-progress session 时前端默认拿最新一个

---

## 11. Open Questions(已答完)

1. ✅ 范围切片:2 波
2. ✅ publish 字段归属:**全 SkillRelease(2 个新字段,不是 3 个)**
   ——audit 修正:`visibility` 重复 `is_public`,删
3. ✅ visibility MVP 范围:public/private(通过 `is_public` 实现,**不引入
   `visibility` 字段**)
4. ✅ Metric 数据源:**扩展现有 `SkillDailyMetric` + `daily_skill_evaluation_task`**
   ——audit 修正:不新建 `SkillUsageMetric`(已存在)
5. ✅ Materials 上传链路:OSS presigned PUT
6. ✅ Modal 触发:SSE 事件 skill_proposals_pending,channel **`execution:<round_id>`**
   ——audit 修正:不是 `round:<round_id>`
7. ✅ 趋势字段:真算 WoW
8. ✅ decide-batch:后端加
9. ✅ 测试范围:包测试(unit + integration + staging probe)
10. ✅ Migration 默认值:**`is_public` 保留各 release 现状,不强行 backfill**
    ——audit 修正:不需要"已存在 release 默认 public",`is_public` 字段已经
    携带正确的历史值

---

## 12. Audit log(2026-05-20 self-review)

修正了 4 个 spec 缺陷:

| ID | 修正内容 |
|---|---|
| A | 删除 `visibility` 字段——复用现有 `is_public`(`models.py:1341`) |
| B | 用 `SkillDailyMetric`(`models.py:1816`)扩展 2 字段,而不是新建 `SkillUsageMetric`;沿用 `daily_skill_evaluation_task`(`tasks.py:3873`)+ 现有 Celery beat |
| C | Channel 命名从虚构的 `round:` 改为实际的 `execution:`(`pubsub.py:131` make_channel);明示前端 RoundTableMeeting 当前无订阅,需要新加 |
| D | `pending_income` 不再硬返 0,改为 `Σ(credits_earned × royalty_percent / 100)`,使用现有 `royalty_percent` 字段(`models.py:1319`,default=0)|
| E | 加 §3.1 字段关系澄清(`price_credits` vs `est_cost_cny` vs `royalty_percent`) |
| F | §6 流程图明示 CreatorPlatform 入口先 GET `?status=in_progress` 复用 session |
| G | §3.2 明示 `unique_users` 通过 `Project.owner_id` 去重计算 |
| H | §6 流程图明示用 `SkillCreatorSessionViewSet.list()` + query filter,不需新 endpoint |
