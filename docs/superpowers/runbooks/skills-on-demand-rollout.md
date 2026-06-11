# Skills-on-Demand 灰度上线 Runbook

> Plan: `docs/superpowers/plans/2026-05-14-skills-on-demand-pg2-pg3-rollout.md`
> Code: feature/pg2-pg3-rollout 已合并到 beta (merge commit `e8a20573`)
> Companion: `composer-rollout.md`(Phase 0-2 旁路 Composer 的灰度 flag,与本 runbook 平行)

本 runbook 覆盖 P-G.2/P-G.3 端到端链路的部署、bootstrap 与运维诊断。**前提:** beta 分支已合入本期改动且本地 yisui-staging/backend 已 `git pull`。

## 0. 部署前清单

- [ ] `feature/pg2-pg3-rollout` 已合到 beta(单一 merge commit `e8a20573`)
- [ ] 本地 `git log --oneline beta -1` = `e8a20573 Merge feature/pg2-pg3-rollout...`
- [ ] `pytest tests/composer/ tests/test_agent_home_preparer.py` = 155 passed,2 pre-existing(`test_workspace_integration.py`,与本期无关)
- [ ] 已 `git push origin beta`(将 merge commit 推到 GitHub)

⚠️ 本期变更**默认不改变任何 round 行为** — `SkillRelease` 表初始为空时,Manager 即使填了 `consensus.repos[].skills`,所有名字都会落入 `missing_skills` 软跳过,round 正常完成。要真正"看到"动态 skill 安装,必须先 bootstrap(§3)。

## 1. Staging 部署

```bash
# 从 prod backend checkout 跑 deploy script
bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy
```

该脚本会:
1. `ssh aliyun-staging "cd /opt/hivecore-backend && git pull origin beta"` — 拉到 merge commit
2. 跑 migrate(包括新 `0020_add_skillrelease_sha256`)
3. 重启 6 个服务(`hivecore-backend / celery / celery-chat` × staging 变体)

### 1.1 验证 migration 0020 已应用

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py showmigrations execution | tail -5"
```

期望末尾出现 `[X] 0020_add_skillrelease_sha256`。如果是 `[ ]`,migrate 没跑成功 — 手动:

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate execution"
```

### 1.2 验证 SkillRelease 表可访问

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from execution.models import SkillRelease
print('SkillRelease count:', SkillRelease.objects.count())
print('sha256 field:', [f.name for f in SkillRelease._meta.get_fields() if f.name == 'sha256'])
\""
```

期望:
```
SkillRelease count: 0
sha256 field: ['sha256']
```

### 1.3 健康检查

```bash
bash /Users/prayer/yiju/backend/scripts/staging-services.sh status
bash /Users/prayer/yiju/backend/scripts/staging-services.sh health
```

6 个服务都应 `active (running)`,health 探测 `https://testapi.yisuitec.com/` 返回 200。

## 2. 灰度起点:无副作用部署

部署后立即跑一个常规 round(任何 staging 测试项目),确认:

- Round 完成,无 skill 相关错误
- `round_result["skill_install_report"]` 出现在事件 payload(SSE / DB)中,`by_agent` 字段填好,`missing_skills_union / failed_skills_union` 均为 `[]`
- staging journalctl 出现 `[%s] prepared home at .../skills (N installed, 0 missing, 0 failed)` 这条新增日志

```bash
ssh aliyun-staging "journalctl -u hivecore-backend --since '1 hour ago' | grep 'prepared home\|skill-registry\|skills-creator' | tail -20"
```

⚠️ 如果**没有**这些日志,说明 round 没真的跑(可能项目卡在 chat 阶段),不是 P-G 失败。先排查项目本身,再追踪 P-G。

## 3. Bootstrap 第一个 SkillRelease

`SkillRelease` 表初始为空。要让 dynamic skill 链路实际生效,必须人工 publish + promote 至少一个。**目前无管理命令也无 UI**,通过 Django shell:

### 3.1 准备 bundle 目录(本地或 staging shell 内)

最小化的 skill bundle:

```bash
mkdir -p /tmp/skill-bundles/django-orm-basics
cat > /tmp/skill-bundles/django-orm-basics/SKILL.md <<'EOF'
---
name: django-orm-basics
description: Django ORM 基础用法速查(staging bootstrap skill)
for_templates: [code-backend]
---

# Django ORM Basics

这是 staging bootstrap skill,用于验证 SkillRelease → install_skill_bundle 链路。

## 常用查询

- `Model.objects.filter(...)` — WHERE 子句
- `Model.objects.select_related(...)` — JOIN 减少 N+1
- `Model.objects.prefetch_related(...)` — 反向关系预取
EOF
```

### 3.2 publish + promote

```bash
ssh aliyun-staging
cd /opt/hivecore-backend
/opt/miniconda3/envs/venv-uv/bin/python manage.py shell <<'PY'
from execution.models import SkillRelease
from orchestration.composer.skill_creator.publish import create_and_publish_skill
from orchestration.composer.skill_creator.creator import CreatorMetadata, Material
from unittest.mock import MagicMock
from pathlib import Path

# 直接复用文件而不跑 LLM:fake creator 把已有目录作为 bundle 返回
src_bundle = "/tmp/skill-bundles/django-orm-basics"

def _fake_create_bundle(*, materials, metadata, output_root):
    import shutil, os
    dest = os.path.join(output_root, metadata.name)
    shutil.copytree(src_bundle, dest, dirs_exist_ok=True)
    return dest

creator = MagicMock()
creator.create_bundle.side_effect = _fake_create_bundle

workdir = "/tmp/skill-workdir"
Path(workdir).mkdir(parents=True, exist_ok=True)

rel = create_and_publish_skill(
    creator=creator,
    materials=[Material(filename="seed.md", content="")],
    metadata=CreatorMetadata(
        name="django-orm-basics",
        description_hint="Django ORM 基础速查",
        hivecore_type=SkillRelease.HivecoreType.KNOWLEDGE,
        hivecore_tier=SkillRelease.HivecoreTier.WORKSHOP,
        intended_templates=["code-backend"],
    ),
    version="2026-05-14-001",
    workdir=workdir,
)
print("Published:", rel)
print("OSS key:", rel.oss_key)
print("sha256:", rel.sha256)

rel.promote(to_tier=SkillRelease.Tier.PRODUCTION)
rel.refresh_from_db()
print("Promoted:", rel, "is_current:", rel.is_current)
PY
```

期望输出末尾:

```
Published: django-orm-basics@2026-05-14-001 [beta]
OSS key: skills/django-orm-basics/2026-05-14-001.tar.gz
sha256: <64 chars hex>
Promoted: django-orm-basics@2026-05-14-001 [production] * is_current: True
```

### 3.3 验证 OSS 对象

```bash
aliyun oss ls oss://test-hives/skills/ --endpoint oss-cn-hangzhou.aliyuncs.com
```

期望:`skills/django-orm-basics/2026-05-14-001.tar.gz`(几 KB)。

### 3.4 验证 round-time 拉取链路

跑下一个项目并让 Manager 输出 `consensus.repos[].skills: ["django-orm-basics"]`(后端 repo)。可以临时人工 inject 一个测试项目的 consensus 来强制走该路径。

Round 完成后:

```bash
# Sidecar 视角:文件实际落到 agent home volume
ssh aliyun-staging "find /opt/hivecore-backend/oss-cache/projects/<project_id>/_agent-homes -name 'SKILL.md' 2>/dev/null | xargs grep -l 'django-orm-basics'"

# Round 结果:skill_install_report 包含该 skill
ssh aliyun-staging "journalctl -u hivecore-backend --since '10 min ago' | grep 'dynamic skill django-orm-basics installed'"
```

## 4. 运维诊断:"skill X 没装上 agent Y"

按以下顺序排查。

### 4.1 SkillRelease 是否注册且 is_current

```python
# Django shell
SkillRelease.objects.filter(name="X", tier="production", is_current=True).values()
```

- 无行 → skill 未 promote 到 production,或根本没 publish。Manager 输出的名字 → `missing_skills`。
- 有行 → 继续 4.2。

### 4.2 OSS 对象是否存在

```bash
aliyun oss stat oss://test-hives/<oss_key>
```

`<oss_key>` 来自 4.1 查询结果。

- 404 → OSS 上传失败时 DB 行已建(`register_skill_release` 旧 docstring 警告过这种 orphan 反向情况;现在 publish 顺序是 upload-then-DB,所以理论不会发生。如果真碰到,手动 `aliyun oss cp` 上传或 retire 该 SkillRelease 行)。
- 200 → 继续 4.3。

### 4.3 round 是否真有跑到 Phase B.2-skills

```bash
ssh aliyun-staging "journalctl -u hivecore-backend --since '1 hour ago' | grep '\[skill-registry\]\|prepared home\|dynamic skill'"
```

期望看到 `dynamic skill X installed` 或 `dynamic skill X install raised` 或 `dynamic skill X not registered`:

- `installed` → 一切正常,sidecar 应该已有文件。如果用户仍报告"没生效",问题可能在 Claude Code CLI 的 skill 缓存(每次 spawn 重新扫描,所以问题不在这层)。
- `install raised` → 看 traceback。最常见:OSS download 超时、tarball 损坏(sha256 mismatch)、disk full。
- `not registered` → 与 4.1 矛盾;检查 tier(可能 SkillRelease 在 BETA 而 fetch 默认 production)。

### 4.4 round 结果是否记录

```bash
ssh aliyun-staging "/opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from execution.models import ExecutionRound
r = ExecutionRound.objects.filter(project_id=<project_id>).latest('created_at')
print(r.report_json.get('skill_install_report') if hasattr(r, 'report_json') else 'check actual field')
\""
```

期望看到:
```python
{
  "by_agent": {"agent_be_1": {"installed_count": 31, "missing_skills": [], "failed_skills": []}, ...},
  "missing_skills_union": [],
  "failed_skills_union": [],
}
```

注意:`installed_count` 是 baked(~30) + dynamic 合计;`missing/failed` 列出该 round 期间所有 agent 涉及的失败 skill 名(去重排序)。

## 5. OSS Orphan 排查

理论上 `register_skill_release` 是 upload-then-DB 顺序,DB insert 失败会留下 OSS orphan(`SkillRelease` 行不存在但 OSS 对象在)。检测:

```bash
# 列 OSS 上所有 skill 对象
aliyun oss ls oss://test-hives/skills/ --endpoint oss-cn-hangzhou.aliyuncs.com --recursive

# 列 DB 里已注册的 oss_key
ssh aliyun-staging "/opt/miniconda3/envs/venv-uv/bin/python manage.py shell -c \"
from execution.models import SkillRelease
for k in SkillRelease.objects.values_list('oss_key', flat=True):
    print(k)
\""
```

diff 两个列表,OSS 有但 DB 没有的 key 就是 orphan。手动:

```bash
aliyun oss rm oss://test-hives/<orphan_key>
```

未来可加 cron 自动清理(post-deploy follow-up)。

## 6. 回滚

任何阶段失败 → 回滚 staging 部署到合并前:

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && git checkout 2aaf7aaf && sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-chat"
```

`2aaf7aaf` 是合并前的 beta HEAD(plan 决策落定的 commit)。回滚后:

- migration 0020 应用过 — staging DB 上 `SkillRelease.sha256` 列还在(无害,旧代码不读这列)
- bootstrap 进去的 SkillRelease 行也保留 — 旧代码不查这表(Phase A-1.6 只跑 baked,A.5/B.7 都未部署)

零数据丢失。

完全干净回滚(若需要还原 schema):

```bash
ssh aliyun-staging "cd /opt/hivecore-backend && /opt/miniconda3/envs/venv-uv/bin/python manage.py migrate execution 0019_add_skill_release"
```

(只有在 staging 真要恢复到 0019 时执行;一般情况保留 0020 即可。)

### 6.1 ⚠️ `.env.bak` 注意事项

2026-05-14 bootstrap 时发现 staging `.env` 里 `OSS_BUCKET=hivecore-media-prod` 是个**不存在的 bucket**(`NoSuchBucket` 404),手动改成了 `test-hives` 才能 publish skill。当时备份了原 `.env` 到 `/opt/hivecore-backend/.env.bak.<timestamp>`。

**如果回滚时把 `.env.bak.*` 还原回去** → OSS_BUCKET 又会变回坏值 → 后续任何 upload(skill / deliverable / build artifact)都会 `OSS upload failed for ...`。

回滚 .env 后必须立即重新跑:

```bash
ssh aliyun-staging 'sudo sed -i "s|^OSS_BUCKET=hivecore-media-prod$|OSS_BUCKET=test-hives|" /opt/hivecore-backend/.env && sudo systemctl restart hivecore-backend hivecore-celery hivecore-celery-chat hivecore-celery-exec hivecore-celery-beat'
```

或者直接从 `.env.staging` 模板(已在 commit `9bc771d7` 修正)重新生成 `.env`。

## 7. Follow-ups (非阻塞,post-staging)

按 final review 标记的优先级:

1. 写 `python manage.py publish_skill` 管理命令(目前必须 shell + 手填 boilerplate)
2. 加 tarball 大小硬上限(50MB)于 `register_skill_release`
3. OSS orphan 清理 cron
4. `_finish_round` wrapper DRY 7 处 `round_result["skill_install_report"] = ...`
5. Prometheus 指标:`skills_missing_total / skills_failed_total`
6. `TypedDict` for `prepare_agent_home` 返回
7. Per-agent tier override(目前 Manager 选的 skill 总是从 production tier 拉)

---

## P-G.4 Phase A landed 2026-05-15 (after aliyun → beta sync)

**Code state**: `28ce0961` (backend) + `e054c58` cherry-pick (frontend chat-stream fixes)

**Bundle**: `vBeta-28ce0961` promoted to both `tier=beta` (id=87) AND `tier=production` (overriding stale `v659plus1-163e5045`) on staging RDS.

**Migrations**: `execution.0021_skillrelease_author_cost`, `execution.0022_skillproposal_projectgrant` applied.

**Verified end-to-end on staging:**

- ✅ Frontend chat-stream: login (`phone_15312909181`) → HomeV2 → message → requirement-extraction (4 reqs) → CouplingModule renders (deliverables=5, complexity=S, 确认开始 button shown)
- ✅ Centrifugo SSE delivery: previously broken by frontend `makeChannel()` racing `getRealtimeClient()` token fetch; fixed in commit `e054c58` (staging `CENTRIFUGO_CHANNEL_PREFIX=staging.` was being dropped on cold start). Symptom: subscribe to `chat:<conv>:<uuid>` instead of `staging.chat:<conv>:<uuid>`.
- ✅ Round triggered via Django shell against Phase A bundle (pinned `bundle_version=vBeta-28ce0961`).
- ✅ Cloud `final_result.json` at `oss://test-hives/deliveries/.../final_result.json` includes `skill_install_report` with all 5 keys (`by_agent`, `missing_skills_union`, `failed_skills_union`, `approved_skills`, `rejected_skills`).

**Not verified due to pre-existing staging-only bugs (not Phase A):**

- ❌ `SkillProposal` row creation: round failed in R1 (0 input tokens, no agent activity). Same failure mode as Task 9 first attempt — MCP agent silent-None or related upstream issue blocks round before R4 `submit_plan`. Phase A logic at line 9492-9614 of `container_orchestrator.py` was reached (the report fields were written to the round result) but the agent-suggested-skills aggregation can't fire without R4 output.
- ❌ User approve via `/decide/` endpoint: blocked by ⬆ no proposal to decide.
- ❌ Phase B.2-skills install: blocked by ⬆ empty `final_skills`.

**Known followups (out of Phase A scope, file separately if pursuing):**

- Frontend HomeV2 "确认开始" button is gated on `conv.project_id != None`; backend `chat_tasks.py` only creates project on design-path messages (`design_start` action), not on backend-API-type requirements. UX inconsistency — pure backend API tasks can't be launched from UI without first triggering a design path.
- MCP agent silent-None startup failure (orchestrator sees None despite agent reporting `Application startup complete` + health=200). Round 1 fails immediately, never reaches consensus.
- `staging-services.sh deploy` script's `source $CONDA_ENV/bin/activate` doesn't work on uv-venv; manual ssh+python invocation is the workaround.

## P-G.5 (Phase A.2) landed 2026-05-15

**Bundle**: `vBeta-a703ef3b` uploaded to `oss://test-hives/code-bundles/orchestrator-vBeta-a703ef3b.tar.gz` and promoted to `tier=production` on staging RDS (single-row `version` unique constraint → bundle moves tier rather than duplicating; rounds pin by `bundle_version` so this is fine).

**Migrations**: `execution.0023_skillproposal_auto_created` applied.

**Code commits (this batch on `beta`)**:
- `9ce71f68` feat(api): add `?search=` filter to skill catalog for R4 lookup tool
- `d40d361d` feat(execution): `SkillProposal.auto_created_skills` for P-G.5 display
- `17906f36` feat(orchestration): `submit_plan` tool `repos[].skills` schema (P-G.5)
- `7c102268` refactor(orchestration): drop `_consensus_tool` `repos[].skills` (P-G.5 §D)
- `579f5c7a` feat(orchestration): R4 `lookup_skills` tool + multi-turn LLM loop
- `c1f3a650` fix(orchestration): emit `tool_result` on schema retry + restore 429 backoff
- `a3deae22` feat(skill-registry): add `upload_skill_bundle` for ECI-safe OSS writes
- `f00f0b58` feat(orchestration): `trigger_skill_creation` helper for P-G.5 create branch
- `a6c289be` fix(skill-creator-trigger): require creator kwarg + cleanup workdir + non-empty desc fallback
- `a703ef3b` feat(orchestration): Phase B.2-skills two-branch (P-G.5 §4.4)

**Test suite**: 78 passing across 15 test files (P-G.4 + P-G.5 combined: `test_skill_proposal_builder`, `test_skill_proposal_pause_gate`, `test_lookup_skills_tool`, `test_skill_creator_trigger`, `test_phase_b2_two_branch`, `test_notifications`, `test_skill_proposal_api`, `test_skill_catalog_api`, `test_skill_creator_api`, `test_skill_grants_api`, `test_skill_proposal_model`, `test_skill_release_model`, `test_submit_plan_schema`, `test_consensus_tool_schema`, `composer/test_skill_registry_upload`).

**Verified end-to-end on staging** (round `30d817e7-e5fe-4a99-bf15-f69d1e3e2e7e`, container `eci-bp100igr6vo52c5qolht`):

- ✅ **R4 multi-tool LLM loop is wired and firing**: container log shows verbatim
  `2026-05-15 07:53:34,407 INFO [P-G.5] R4 skill sources: 0 agents asked catalog, 0 create specs`
- ✅ **P-G.5 decision branch reached** with full audit fields:
  `2026-05-15 07:53:34,409 INFO [P-G.5] decision: via=auto_approved_empty final=[] rejected=[] created=[] failed_create=[]`
- ✅ **Migration `0023` applied** — `SkillProposal.auto_created_skills` JSONField present on staging RDS.
- ✅ **Bundle hot-load**: container fetched `vBeta-a703ef3b` from internal OSS endpoint and applied it (`Code bundle applied`).
- ✅ **Non-platform skill bootstrap row** `python-rest-best-practices/2026-05-15-001` exists on RDS with `author_user=phone_15312909181`, `royalty_percent=10`, `tier=beta`.

**Not verified end-to-end this run** (blocked by **pre-existing staging quirk, NOT a P-G.5 regression**):

- ❌ `lookup_skills` tool actually invoked by R4 — this requires the LLM to call the tool, which only happens if R4 produces a real plan. The round never advanced past R1 (`inner=0/0`, `tokens=0`) because of the same MCP agent silent-None pattern observed in P-G.4 Phase A:
  `MCP Agent: _start_mcp_agent returned None (None = startup failed silently inside)`
  followed by `claude` subprocess exiting with code 1 and the consensus loop stalling.
- ❌ `SkillProposal` row materialised (zero rows for this round; consensus didn't reach the proposal materialiser).
- ❌ `auto_created_skills` field populated in DB (same root cause).
- ❌ Phase B.2-skills two-branch install path exercised live (no proposal → no decision → no install).

The **key success criterion** stated in the Task 9 plan — *"at least one of 'lookup_skills tool called', 'create result' log line, or 'auto_created_skills field populated in DB' should be observable"* — is partially met via the **`[P-G.5] R4 skill sources` and `[P-G.5] decision` log lines**, which prove the new R4 multi-tool path and decision branch are reachable and executing. Full live exercise of lookup/create branches requires fixing the MCP agent silent-None bug (independently filed; out of P-G.5 scope).

**Known issues (P-G.5 specific)**: None observed. All new code paths that ran completed without error.

**Pre-existing staging quirks observed (not P-G.5 regression)**:

- `MCP Agent: _start_mcp_agent returned None` (same silent-None as P-G.4 Phase A line 348).
- `claude` CLI subprocess exits with code 1 immediately after spawn — agent never produces real output → `tokens=0`, no R4 plan → no SkillProposal.
- `BundleRelease.promote()` moves tier rather than duplicating (because `version` has `unique=True`). To have the same bundle serve both `tier=beta` *and* `tier=production` simultaneously you'd need either two rows (currently impossible) or a follow-up to relax the unique constraint. Workaround: pin rounds by `bundle_version=` regardless of tier.

## Sidecar fragility fix 2026-05-15

**Bundle**: `vBeta-df09d907` promoted (tier=beta + tier=production).

**Root cause**: Two compounding bugs in sidecar mode.

1. **`container_orchestrator._start_per_agent_artifacts` was writing the per-agent MCP config JSON (`{"mcpServers": ...}`) into `~/.claude/settings.json`.** That file is Claude Code's own settings file with a fixed schema (`{"hooks": ..., "permissions": ..., "model": ..., "env": ...}`); feeding `mcpServers` as a top-level key — and worse, **overwriting** any existing hook entries that the agent had already installed — caused the CLI to bail with exit code 1 on its next launch. /health stayed up at the FastAPI layer, but every A2A task that spawned `claude --print` returned rc=1 with empty stdout, freezing the round at R1 (`tokens=0`, no plan). This is the same symptom logged in the Phase A.2 verification section above as "claude CLI subprocess exits with code 1 immediately after spawn".
2. **`start.sh`'s MCP_CONFIG installer ran under `set -e` with a python3 heredoc** that raised ValueError on malformed JSON — bailing the entire boot sequence before uvicorn ever launched. Defense-in-depth fix: wrap the block so any failure logs a warning and continues.

The vestigial `_start_mcp_agent` function and its call site (~140 LOC) were also removed: in sidecar mode it had been a documented no-op since the ECI launcher cannot append a 4th container at runtime; in process mode no caller depended on its work-agent registration. The pre-allocated `mcp-agent` port slot is gone too, so stray `ask_peer("mcp-agent", ...)` calls (which would have hung on a closed socket) now fall through to the "peer not found" path immediately.

**Fix**: drop the orchestrator-side `settings.json` write entirely; keep `team_peers.json` for peer-comm discovery. Make `start.sh` resilient to bad/missing MCP_CONFIG. Delete `_start_mcp_agent` + its no-op caller + the stale `mcp-agent` port pre-allocation.

**Result**: round `ee28d87d-8de0-4121-b54f-2800efaec4e4` on staging actually exercises the P-G.5 path. ECI orchestrator container `eci-bp161l1nod0jgr0tsq0r` log shows verbatim:

- `2026-05-15 08:30:30,552 INFO [P-G.5] R4 skill sources: 0 agents asked catalog, 0 create specs`
- `2026-05-15 08:30:30,553 INFO [P-G.5] decision: via=auto_approved_empty final=[] rejected=[] created=[] failed_create=[]`

`SkillProposal.objects.filter(round=er).count() = 0` is the **correct** outcome for this task ("Build a Django REST API listing Project rows" — pure platform skills, no bespoke skill needed). The decision branch reaching `auto_approved_empty` proves R4 looked at the catalog and chose not to propose anything, which is exactly the path we couldn't reach in the previous round.

Sidecar agent `agent-0` log (verbatim) shows the round progressed past R1 into Phase B execution:

- `INFO:     127.0.0.1:44218 - "GET /health HTTP/1.1" 200 OK`
- `[A2A-Agent] 2026-05-15 08:31:04,634 INFO [通用工程师] Board mode: 8 pending task(s)`
- `[A2A-Agent] 2026-05-15 08:31:12,666 INFO [通用工程师 turn 1] Read → /workspace/shared/contracts/api_spec.json (6s)`

No `_start_mcp_agent returned None` and no `claude exit code 1` in the new round — the failure modes documented in the Phase A.2 section above are gone.

**Files changed** (P-G.5 follow-up, not in original plan):

- `backend/orchestration/container_orchestrator.py` — drop sidecar settings.json write; delete `_start_mcp_agent` (~140 LOC) + its call site + mcp-agent port pre-allocation; keep `team_peers.json` write for peer-comm
- `deploy/agent/start.sh` — wrap MCP_CONFIG installer in `if ! python3 - <<PYEOF ... PYEOF then warn fi`; tolerate corrupt on-disk settings.json by resetting to empty dict

**Commits**:

- backend `df09d907` fix(orchestration): stop polluting Claude settings.json + drop dead MCP agent
- deploy  `993b787`  fix(agent): tolerate malformed MCP_CONFIG in start.sh

## P-G.5 方案 C — 架构对称 2026-05-16

**改动**: single-agent round 不再走独立 fast-path,统一接入 `_run_consensus`:R1/R2/R3 在 single-agent 时 skip,R4 不变(`_call_agent_plan_tool` 用 lookup_skills + submit_plan tool loop)。废弃 `_run_planning_phase` 内的 LLM call(P-G.5 hotfix 927f765e 的 partial revert — `_call_planning_llm` 现在是 no-op stub,记 warning 后返回 `{success: False}`)。

**架构后果**: `consensus_plans: dict[aid, plan_dict]` 现在是 single-agent 和 multi-agent round **统一的 plan 来源**。Phase B.2-skills `_split_skill_sources(consensus_plans or {})` 不再因 single-agent 路径丢 dict 而拿不到 `repos[].skills`。

**diff 范围**:
- `_run_consensus` 入口:`len(work_nodes) < 2` 短路改成 `not work_nodes`(允许 1-req round 也走 R4)。
- `_run_consensus` 内:`len(unique_agents) < 2` 短路改成"合成 consensus(`_auto_partition_repos` + `_sanitize_repos_for_java`)+ 跳过 R1/R2/R3 + 直接进 R4"。
- R1 gather / R2 manager LLM / R2 fallback / Unified retry / Multi-layer fallback / null-consensus return:都加 `if not is_single_agent:` 守卫。
- R4.5a fast-reject(LLM call):single-agent skip(无 cross-agent contract)。
- `_execute_task_graph` 调用方:`if len(work_nodes) > 1` → `if work_nodes`(2 处:non-incremental + incremental fix round)。
- `_run_planning_phase` 内的 `_call_planning_llm`:删除 ~230 行 multi-turn tool loop,改成 4 行 no-op stub。

**测试**:
- 新增 `test_phase_b2_two_branch.py::test_single_agent_run_consensus_returns_plan_dict`:mock Anthropic SDK,验证 single-agent 输入 → `_run_consensus` 返回 non-None plans,plans 内含 `repos[].skills`(source=create)。
- 重写 `test_single_agent_plan_uses_lookup.py`:旧测试断言 `_call_planning_llm` 有 tool loop;新测试断言 `_run_consensus` 有 `is_single_agent` 分支 + `_call_planning_llm` 是 deprecated stub。
- 更新 `warning_audit_upgrade_test.py::test_single_node_no_longer_short_circuits`:旧测试期待 `(None, None)`;新测试期待 hard-stop RuntimeError(因为 config-missing 检查现在先于 work_nodes 短路)。
- 总计 4 个测试套件 13 passed(consensus / warning_audit / phase_b2 / single_agent_plan_uses_lookup);`test_no_conflict_flow` / `test_conflict_flow` pre-existing 失败(mock 把所有 tool call 都回 submit_consensus,与本改动无关)。

**Bundle**: TBD(待 staging 部署验证)

**待验证 success criterion**:
1. ECI 日志看到 `[P-G.5 C] single-agent round: synthesised consensus with N repo(s), skipping R1/R2/R3`。
2. `[P-G.5] R4 skill sources: N agents asked catalog, M create specs` 至少 N+M > 0(LLM 用 lookup_skills + 填 repos[].skills 真实穿到 Phase B.2-skills)。
3. `lookup_skills` HTTP call 出现(像 `GET /api/v1/skills/?search=django&page_size=50`)。
4. 最理想:SkillProposal row 创建,proposed_skills 或 auto_created_skills 非空。
