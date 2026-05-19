# Skill Preview & Evaluation via Anthropic Official `skill-creator` Design

**Date**: 2026-05-19
**Status**: Brainstorm complete — awaiting review before plan.

---

## Goal

让用户在 catalog 和 wizard 两条路径都能**看到一个 skill 实际能产生什么效果**，
不是文字描述，是 with-skill 跑出来的真实产物。把当前后端自写的 skill 创建 +
评估 + 预览代码替换为复用 Anthropic 官方 `skill-creator` skill 的完整流程，
由 Claude Code agent 加载该 skill 自行执行。

## Why

1. **当前是重新发明轮子**：后端的 `SkillsCreator` Python class、
   `_run_post_create_evaluation` (diff-based eval)、`skill_scenario_test`
   (老 wizard 测试) 都在做 Anthropic 官方 `skill-creator` skill 已经做好的事
   (Capture Intent → Interview → Write SKILL.md → Test Cases → Run with/without
   → Grade → Aggregate → Eval-Viewer)。
2. **用户看不到任何预览**：当前 `SkillRelease.preview_md` 是后端独唱的 raw
   markdown 字符串，前端 `grep preview_md` 0 hits，UI 没消费这个字段。
3. **5 种 preview_format 的设计错位**：之前 brainstorm 提出
   `markdown/code_block/code_diff/chart/screenshot` 5 种 enum 是给前端 UI
   skill 设计的，但 skill 类型多样 (后端/docx/数据/CLI)。官方 eval-viewer
   已经按 output 文件类型自动 inline render，通用且无需我们重新发明。
4. **架构同构性**：HiveCore 的核心哲学是 "agent 用 skill 做事"。R5 阶段
   agent 加载 skill 写代码，同样地 preview/eval 阶段 agent 加载 skill 评估
   skill，整个系统架构同构。

## What

### 核心思路

```
ECI post-eval (R4 自动 fire-and-forget)
   ┐                                  ┐
   │ POST /skills/{name}/             │  enqueue Celery task
   │      eval-and-preview/           │
   │                                  │
Wizard 创作者                          ├──▶ unified_skill_pipeline
   │ POST /skill-creator/sessions/   │     mode=create | evaluate
   │      {id}/preview/               │     session_id|skill_release_id
   │ (returns SSE channel)            │     materials | skill_md
   ┘                                  ┘
                                      │
                                      ▼
                       ┌────────────────────────────────┐
                       │ Celery worker (独立 systemd     │
                       │ service + 独立镜像)             │
                       │                                │
                       │ 1. workspace = mktemp           │
                       │ 2. download materials / SKILL.md│
                       │ 3. 起 Claude Code subprocess:   │
                       │      - 加载官方 skill-creator   │
                       │      - prompt 描述任务          │
                       │      - allow 全工具集            │
                       │      - SSE hook 转发 stdout     │
                       │ 4. agent 自走完整 skill-creator │
                       │    流程,产出:                   │
                       │      - skill bundle (create)    │
                       │      - benchmark.json           │
                       │      - review.html (static)     │
                       │ 5. 上传 OSS                     │
                       │ 6. PATCH DB / SSE done          │
                       └────────────┬───────────────────┘
                                    │
                                    ▼
                       ┌────────────────────────────────┐
                       │ oss://hive-preview-cache/      │
                       │   {tenant}/{skill}/            │
                       │     review-{sha}.html          │
                       │     benchmark-{sha}.json       │
                       │     bundle-{version}.tar.gz    │
                       │   24h 签名 URL · 90d lifecycle  │
                       └────────────────────────────────┘
```

### Worker 镜像规格

新独立镜像 `hivecore-preview-builder`，独立 systemd service
`hivecore-celery-preview-build.service`，独立 Celery queue `preview-build`。

```dockerfile
FROM python:3.12-slim

# Claude Code binary
RUN install_claude_code

# 通用工具集 — 给 subagent 用,不限于前端 skill
RUN apt-get install -y \
    nodejs npm pandoc libreoffice-core \
    chromium fonts-noto-cjk git curl jq sqlite3
RUN pip install playwright matplotlib numpy Pillow \
    && playwright install chromium

# 官方 skill-creator skill 完整复制
COPY skill-creator/ /opt/skills/skill-creator/

# Celery worker entrypoint
CMD ["celery", "-A", "backend", "worker", "-Q", "preview-build", ...]
```

### Celery Task 接口

```python
@app.task(bind=True, time_limit=900, soft_time_limit=850)
def unified_skill_pipeline(
    self,
    *,
    mode: str,  # "create" | "evaluate"
    session_id: str | None = None,
    skill_release_id: str | None = None,
    materials_oss_keys: list[str] | None = None,  # mode=create
    skill_md: str | None = None,                  # mode=evaluate
    reason: str = "",
    centrifugo_channel: str | None = None,
) -> dict:
    """
    Returns: {
      "task_id", "status",
      "preview_html_url", "benchmark", "bundle_oss_key"
    }
    """
```

### API endpoints

| Endpoint | 用途 | 触发方 |
|---|---|---|
| `POST /api/v1/skill-creator/sessions/{id}/preview/` | Wizard 触发 | 创作者 UI |
| `GET  /api/v1/skill-creator/sessions/{id}/preview/` | 轮询状态 (SSE 兜底) | 创作者 UI |
| `POST /api/v1/skills/{name}/eval-and-preview/` | ECI post-eval 触发 | orchestrator R4 |
| `GET  /api/v1/skills/`, `GET /api/v1/skills/{name}/` | catalog 读取 | catalog UI |

Wizard 路径 同步等用 SSE + DB 双写：
- POST 返回 `{ task_id, centrifugo_channel, centrifugo_token }`，前端订阅 channel 拿进度
- 每个 stage 节点 worker 双写 DB (`SkillCreatorSession.eval_log` JSONField + `test_run_summary`)
- SSE 断了刷新页面 GET endpoint 回退轮询 DB

### SSE Events

Channel: `wizard-preview:{session_id}`

```
{ stage: "drafting_evals" }
{ stage: "running_with_skill",   scenario: "...", attempt: N }
{ stage: "running_baseline",     scenario: "...", attempt: N }
{ stage: "grading" }
{ stage: "aggregating" }
{ stage: "rendering_viewer" }
{ stage: "uploading" }
{ stage: "done",
  preview_html_url: "...",
  benchmark: { pass_rate, time_mean, tokens_mean, ... },
  tier_after_eval: "experimental" | "beta" }
{ stage: "error", message: "..." }
```

### DB Schema 变更

**SkillRelease**:
```python
class SkillRelease(models.Model):
    # ... 已有字段不变

    # 新增:
    preview_html_url = TextField(blank=True, default='')
    preview_oss_key  = CharField(max_length=512, blank=True, default='')
    preview_signed_until = DateTimeField(null=True, blank=True)
    benchmark = JSONField(default=dict, blank=True)
    #   benchmark.json content 直接存,含 pass_rate / per-eval metrics

    # 废弃但保留 column (旧 row backward compat):
    preview_md = TextField(blank=True, default='')        # 不再写
    scenarios_dump = JSONField(default=list, blank=True)  # 不再写
    test_run_summary = JSONField(default=dict, blank=True) # 不再写
```

**SkillCreatorSession**:
```python
class SkillCreatorSession(models.Model):
    # ... 已有字段不变

    # 新增:
    preview_html_url = TextField(blank=True, default='')
    benchmark = JSONField(default=dict, blank=True)
    eval_log = JSONField(default=list, blank=True)   # SSE events 历史
    workspace_oss_prefix = CharField(max_length=256, blank=True, default='')
    #   oss://hive-preview-cache/{tenant}/{skill}/{session-id}/ 全部 artifact

    # 废弃但保留 column:
    test_run_summary  # 不再写
```

**OSS bucket 规划**:
```
oss://hive-preview-cache/
  {tenant_id}/
    {skill_name}/
      sessions/{session-id}/
        review-{sha}.html
        benchmark-{sha}.json
        iteration-1/eval-N/{with_skill,without_skill}/outputs/...
        feedback.json          (用户填的)
      releases/{version}/
        review-{sha}.html
        benchmark-{sha}.json
        bundle-{version}.tar.gz   # mode=create 时

Lifecycle:
  · sessions/{session-id}/* → 90d auto delete (草稿)
  · releases/{version}/*    → 365d auto delete (正式)
URL: 24h 签名,catalog serializer 按需重签
```

### Auto-Promote 规则

不变，仍由后端在 task 完成后判定：
```python
if benchmark["pass_rate"] >= 0.6 and skill.tier == "experimental":
    skill.tier = "beta"
    skill.save()
```

### Catalog UI 展示

- 列表页：缩略图 = preview_html_url 的 og:image 或第一个 with_skill output 截图 (eval-viewer 已生成)
- 详情页：iframe src=preview_html_url，全屏可展开
- 不需要前端单独渲染 markdown / code / chart — eval-viewer HTML 是 self-contained

### Wizard UI 展示

- 创作者上传材料 → 看 SSE 进度条 → done 后 iframe 嵌入 preview_html_url
- eval-viewer 自带的 "Feedback" textbox 直接用 — 用户填的 feedback.json 反馈到 worker 的下一次 iteration
- "重新生成预览" 按钮 → POST 新 unified_skill_pipeline (mode=evaluate)

## What changes for existing code

### 删除

| 代码 | 命运 |
|---|---|
| `orchestration/composer/skill_creator/creator.py` `SkillsCreator` class | 删除 |
| `orchestration/composer/skill_creator/material_parser.py` | 删除 |
| `orchestration/composer/skill_creator/publish.py` | 保留 (OSS upload helper 仍用) |
| `orchestration/composer/skill_creator_trigger.py` 的 `_run_post_create_evaluation` | 删除 |
| `_PROBE_BASELINE_TOOL` / `_PROBE_WITH_SKILL_TOOL` / `_JUDGE_TOOL` schema | 删除 |
| `_run_eval_probe` / `_current_eval_skill_md` ContextVar | 删除 |
| `orchestration/composer/skill_scenario_test.py` | 30 天后删 (老 wizard 路径) |
| `orchestration/composer/skill_test_runner.py` | 30 天后删 |
| `orchestration/composer/skill_test_eci_launcher.py` | 30 天后删 |
| `tests/test_skill_creator*.py` (我们刚写的 8 个 diff-eval 单测) | 删除 |
| `orchestration/tasks.run_skill_test_task` | alias 转调 unified_skill_pipeline,30 天后删 |

### 保留 + 改造

| 代码 | 改造 |
|---|---|
| `orchestration/composer/skill_creator_trigger.py:trigger_skill_creation` | 改为 thin wrapper 调 unified_skill_pipeline |
| `orchestration/container_orchestrator.py` 内 SkillsCreator + probe 闭包 | 删除,改为 HTTP POST `/skills/{name}/eval-and-preview/` |
| `views_skill_wizard.py:trigger_test` action | 改 url_path 为 `preview`,delegate 到 unified_skill_pipeline |
| `views_skill_wizard.py:test_report` action | rename 为 `preview_status`,读新 fields |
| `SkillRelease` model | 加新字段 (见 schema 变更) |
| `SkillCreatorSession` model | 加新字段 |
| `SkillCatalogSerializer` | 暴露 preview_html_url + 按需重签 URL |

### 部署

- `deploy/orchestrator/Dockerfile` 不变 (ECI orchestrator 不变)
- 新增 `deploy/preview-builder/Dockerfile` (装 Claude Code + skill-creator + 工具集)
- 新增 `backend/deploy/celery-preview-build.service` systemd unit
- staging push 命令 `bash scripts/staging-services.sh deploy` 扩展到 5 个服务
- 新增 OSS bucket `hive-preview-cache` (staging 用 `test-hives-preview-cache`)

### 老数据保留

- `SkillTestScenario` / `SkillTestRun` 表 → 保留不再写，30 天后 evaluate 是否 drop
- `SkillRelease.preview_md` / `scenarios_dump` / `test_run_summary` 旧 row 保留
  - catalog serializer 优先返回 `preview_html_url`，无则不返回 preview（旧 row 自然失效）
- Round 19 等已跑通的 staging 数据保留作为历史

## Testing

- 单测：unified_skill_pipeline mock Claude Code subprocess，验证输入参数处理 +
  artifact 解析 + DB 写回 + SSE event 推送
- 集成测：staging 触发一个 create-from-materials 任务，端到端拿到 review.html，
  iframe 打开看到 eval-viewer 工作
- 回归测：删除自创代码后 ECI auto-create 仍工作 (R4 触发 HTTP 而非内部函数)

## Decisions (resolved 2026-05-19)

1. **不包** `scripts/run_loop.py` (description optimization) 进 worker。这是
   独立场景 (用户已发布 skill 后手动优化 description 触发率)，未来作为单独
   endpoint + 单独 Celery task 触发，不混入主 pipeline。
2. Claude Code 在 worker 进程内的 LLM 用 `SKILLS_CREATOR_LLM_*` env vars
   (默认 qwen3.5-plus on dashscope)，跟现有 skill_creator_trigger 一致。
   Worker container 启动时把 `SKILLS_CREATOR_LLM_API_KEY` /
   `SKILLS_CREATOR_LLM_BASE_URL` / `SKILLS_CREATOR_LLM_MODEL` 注入到 Claude
   Code 子进程环境。
3. **全装一次到位**：Playwright + Chromium + LibreOffice + pandoc + matplotlib
   + Python/Node 都打进基础镜像 (~1.5GB)。避免运行时动态安装的稳定性问题
   和首次冷启动延迟。
4. Wizard feedback loop 路径：wizard UI 提供 "再迭代一轮" 按钮，POST 同一个
   `/preview/` endpoint 时 body 加 `{"reuse_feedback": true}`，worker 在
   prompt 里告诉 agent "上一轮 feedback 在 workspace/feedback.json,请读取
   并改进 SKILL.md 后重跑 eval"。

## Migration Order

1. 新增 `unified_skill_pipeline` Celery task (新代码，不动旧)
2. 部署 preview-build worker service (新 service)
3. 后端 endpoint 切换到调 new task
4. 验证 1 个 staging round (mode=create + mode=evaluate)
5. 删除自创 diff-eval 代码（已完成 — Tasks 21-22）
6. 30 天后删除老 wizard 代码 — **延期到 follow-up**

## Deferred to Follow-Up (Not in This Plan)

实施过程中发现：原计划 Task 23 想删除 `SkillsCreator` class + `material_parser` 模块。
但 ECI R4 仍依赖 `trigger_skill_creation` 调用 `SkillsCreator.create_bundle`
来生成 skill bundle，**新的 HTTP 评估流水线运行在 legacy 创建之上**，不是
取代 — 这是 staging E2E (Task 20) 验证通过的混合架构。

完全替代 legacy R4 创建需要一个独立的迁移：
- 让 `unified_skill_pipeline` 在 mode=create-from-spec 时不仅评估，还要先创建 bundle
- 或新增 endpoint `/skills/{name}/create-and-eval/`，接受 spec (name + reason + agent)
  让 worker 一次跑完 create + eval + preview
- 完成后 ECI R4 改成只 POST 一次，不再调用 `trigger_skill_creation`
- 那时 `creator.py` + `material_parser.py` + 相关测试可以真正删除

这是一个独立的 brainstorm + plan 周期。当前留下来：
- `orchestration/composer/skill_creator/creator.py` (SkillsCreator class)
- `orchestration/composer/skill_creator/material_parser.py`
- `tests/test_skill_creator.py`
- `tests/test_material_parser.py`
- `tests/composer/test_skills_creator_publish.py`
- `tests/composer/test_pg_e2e_dryrun.py`

## Related Memories

- `project_skill_diff_eval` — 标记**已废弃**，diff-eval 思路被官方 skill-creator
  内置流程取代
- `project_glm_tooluse_corrupt` / `skill-creator-retry-on-corrupt` — 仍有效
  (`SKILLS_CREATOR_LLM_*` override 保留)
- `reference_hivecore_round_runtime` — 流程不变，R4 fire-and-forget 改为
  HTTP POST 触发 worker
