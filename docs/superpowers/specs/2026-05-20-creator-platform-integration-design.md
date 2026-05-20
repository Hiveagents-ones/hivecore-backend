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

### 3.1 波 1 — `SkillRelease` 加 3 字段

```python
# execution/models.py SkillRelease 末尾追加
price_credits = models.IntegerField(
    default=0,
    help_text='Per-invocation cost in tenant credits. 0 means free.',
)
visibility = models.CharField(
    max_length=16,
    choices=[('public', 'public'), ('private', 'private')],
    default='private',
    help_text='Catalog visibility for this release.',
)
tags = ArrayField(
    models.CharField(max_length=32),
    size=8,
    default=list,
    blank=True,
    help_text='Up to 8 user-assigned tags (≤32 chars each).',
)
```

**为什么不进 `draft_metadata`**:发布后字段需要稳定可查询(catalog filter /
dashboard groupby),JSON 嵌套字段索引代价高。`draft_metadata` 继续只放草稿期
临时编辑值,`publish` 时 copy 进 `SkillRelease`。

**Migration 数据补丁**:已存在的 release 默认置为 `visibility='public'`(保留
现在的可见性),`price_credits=0`,`tags=[]`。`is_public` 字段同步对齐
(`is_public=True ⇔ visibility='public'`)。

### 3.2 波 2 — 新增 `SkillUsageMetric`

```python
# execution/models.py 新增
class SkillUsageMetric(models.Model):
    """Daily usage rollup per skill release.

    Populated by ``aggregate_skill_metrics`` Celery beat task (runs at
    UTC 00:10). Source: ``SkillProposal`` (round-scoped) +
    ``ExecutionRound.completed_at`` (success/failure outcome).
    """

    skill_release = models.ForeignKey(
        SkillRelease, on_delete=models.CASCADE,
        related_name='usage_metrics',
    )
    date = models.DateField(db_index=True)
    call_count = models.IntegerField(default=0)
    success_count = models.IntegerField(default=0)
    credits_earned = models.IntegerField(default=0)
    unique_users = models.IntegerField(default=0)
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        unique_together = ('skill_release', 'date')
        indexes = [models.Index(fields=['date'])]
```

**为什么按 `SkillRelease` 聚合而不按 `name`**:同一 name 多 version;用户切版本
时旧版的指标要保留可查。dashboard 计算时按 `name` group_by 二次聚合(每个
creator 同名 skill 算同一条线)。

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
  "visibility": "private",
  "tags": ["数据清洗", "Python"]
}
```

校验新增:
- `price_credits ≥ 0`,integer
- `visibility ∈ {public, private}`
- `is_public` 和 `visibility` 必须一致(`is_public=true ⇔ visibility='public'`);
  传矛盾的 → 400 `{error: 'is_public/visibility mismatch'}`
- `tags` 数组长度 ≤ 8,每条 ≤ 32 字符,去重后存

Response 201 现有 SkillRelease 序列化 + 新增 3 字段。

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
SkillUsageMetric.objects.filter(
    skill_release__created_by_tenant=tenant,
    date__gte=today - timedelta(days=7),
)
```
- `total_calls` / `total_users` / `total_income` = 当前周窗口累加
- `*_trend_pct` = (current - prev) / prev * 100,float,保留 1 位小数。
  prev 窗口 = `[today-14, today-7)`。前 14 天没数据时返 `null`。
- `online_count` = `SkillRelease.objects.filter(created_by_tenant=tenant,
  is_current=True, tier__in=[beta, production]).count()`
- `promotion_count` = 在线 skill 中 `lifecycle='promotion'` 的个数
  (lifecycle 派生规则见 §4.2 `?with_metrics=true`:30 天累计
  `call_count < settings.PROMOTION_CALL_THRESHOLD`,默认 1000)。
  promotion ⊆ online,所以 `promotion_count ≤ online_count`
- `pending_income` = `credits_earned` 中尚未结算的(`SkillUsageMetric` 上加
  `is_settled` 字段?——MVP 简化:`pending_income` 直接返 0,等结算流程做了再接)

> 注:settlement(结算)流程目前不在范围内,`pending_income` 第一版固定返 0。
> 这是已知简化,留 TODO 在代码注释。

#### `GET /api/v1/skills/?mine=true&with_metrics=true` 🟡 (扩展 SkillCatalogViewSet)

Query 新增:
- `mine=true`:限定 `created_by_tenant == request.tenant`,放宽 tier 限制
  (含 experimental + beta + production,排除 retired)
- `with_metrics=true`:注入 30 天累计 metrics

Response item 新增字段:
```json
{
  "id": 42, "name": "...", "version": "v1.0.0",
  "price_credits": 150, "visibility": "public", "tags": ["..."],
  "metrics": {
    "call_count": 142, "success_count": 140, "success_rate": 98.5,
    "credits_earned": 0, "first_call_at": "2026-05-12T..."
  },
  "lifecycle": "promotion"
}
```

`lifecycle` 派生规则:
- `metrics.call_count < settings.PROMOTION_CALL_THRESHOLD` → `"promotion"`
- 否则 → `"online"`

性能:`with_metrics=true` 时 prefetch `usage_metrics` 30 天窗口,避免 N+1。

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

Pub 时机:R4 `skill_proposal_builder` 写入 `SkillProposal(status='pending')` 后
立刻 pub(可能多条一起)。
Channel:现有 `round:<round_id>` channel(前端 RoundTableMeeting 已订阅)。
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
    ↓ POST /sessions/  (返 session.id,存入 sessionStorage)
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

### 9.1 SkillRelease 新字段 migration

```python
# execution/migrations/00XX_skillrelease_pricing_visibility_tags.py
operations = [
    migrations.AddField('SkillRelease', 'price_credits',
        models.IntegerField(default=0)),
    migrations.AddField('SkillRelease', 'visibility',
        models.CharField(max_length=16, default='public',  # 注意默认 public
                         choices=[('public','public'),('private','private')])),
    migrations.AddField('SkillRelease', 'tags',
        ArrayField(models.CharField(max_length=32), size=8, default=list)),
    migrations.RunPython(_backfill_visibility_from_is_public, _reverse_noop),
]

def _backfill_visibility_from_is_public(apps, schema_editor):
    """Align visibility with the existing is_public flag.

    Pre-existing releases were created when only is_public existed; we
    preserve their effective visibility:
      is_public=True  → visibility='public'  (no change, that's the default)
      is_public=False → visibility='private'
    New rows (post-migration) default to private and must opt into public
    explicitly via the publish API.
    """
    SkillRelease = apps.get_model('execution', 'SkillRelease')
    SkillRelease.objects.filter(is_public=False).update(visibility='private')
```

> **关键**:`AddField.default='public'` 与"新建 release 默认 private"看似矛盾。
> 解法是 migration 完成后立刻把字段默认改成 `private`(在新 schema 中) ——
> 但 Django migration AddField 的 default 只用于 backfill。新建走
> serializer 默认(`default='private'`,见 §4.1)。

### 9.2 SkillUsageMetric 初始化

新建后台表为空。Celery beat `aggregate_skill_metrics` 第一次跑时从历史
`SkillProposal.decided_at` 回溯 30 天聚合(一次性 bootstrap)。后续每日增量。
波 2 上线前用 management command `python manage.py bootstrap_skill_metrics`
手动跑一次确保 dashboard 第一天有数据。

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
2. ✅ publish 三字段归属:全 SkillRelease
3. ✅ visibility MVP 范围:public/private
4. ✅ Metric 数据源:SkillUsageMetric + Celery beat
5. ✅ Materials 上传链路:OSS presigned PUT
6. ✅ Modal 触发:SSE 事件 skill_proposals_pending
7. ✅ 趋势字段:真算 WoW
8. ✅ decide-batch:后端加
9. ✅ 测试范围:包测试(unit + integration + staging probe)
10. ✅ Migration 默认值:已存在 release 默认 public(保留可见性);新建走
    serializer 默认 private
