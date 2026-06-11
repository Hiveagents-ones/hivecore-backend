# Roadmap 阶段 2 Backend — Follow-up TODO Tracker

**Source spec/plan:**
- spec: `docs/superpowers/specs/2026-05-18-roadmap-stage2-backend-gap-and-apis-design.md`
- plan: `docs/superpowers/plans/2026-05-18-roadmap-stage2-backend-gap-and-apis.md`
- 实施汇总: 5 commits `056fbd80..afc7690d`

阶段 2 后端完成度 ~85%。剩余 15% 都是 3 个明确 TODO,**只要解开就让 stub 升级为生产功能**。每个 TODO 已经把 helper 函数 + 模型 + 调用契约都 ready,只差最后一步真实接入。

---

## TODO #1 — `TODO(eci-launch)` — SkillTestRunner ECI 内部真实执行

### 当前状态(2026-05-18 Phase 1 升级)
- 文件:`backend/orchestration/composer/skill_test_runner.py`
- helper:`run_skill_test_sync(scenario, attempt)` — 正常写 `SkillTestRun` 行 + status 流转
- ✅ **Phase 1**:用 `_run_skill_via_llm()` LLM-emulate skill execution 替代占位字符串 — skill body 作 system prompt + scenario prompt 作 user message → LLM 输出真有意义的 response。Judge LLM downstream 可正常评估。
- ⏳ **Phase 2(本 follow-up 剩余)**:真 ECI 启动 + skill bundle mount + `claude --print` + result 回传
- shell entry 已 ready:`backend/scripts/skill_test_entry.sh`(env vars: `SKILL_OSS_URL`, `SKILL_NAME`, `SCENARIO_PROMPT`, `BACKEND_URL`, `RUN_ID`, `BACKEND_TOKEN`)
- ECI Spec 已定义:`SKILL_TEST_ECI_SPEC`(`cpu=1`, `memory=2Gi`, `lifetime_seconds=600`)

### Phase 1 vs Phase 2 区别
- **fidelity**:Phase 1 跑 LLM 模拟 skill 装载后的 agent 响应;Phase 2 跑真 sidecar agent + claude CLI + 实际 mount skill bundle 到 `~/.claude/skills/`
- **能测的范围**:Phase 1 测 SKILL.md 内容对 LLM 的引导效果(覆盖大多数 knowledge 类 skill);Phase 2 还能测 `scripts/` 子目录的可执行 helper(目前 skill 大多无 scripts)
- **结论**:Phase 1 已 functionally 完整 — Wizard / 创作者评估流程可生产可用;Phase 2 升级保留作为 fidelity 增强,不阻 staging 端到端 demo。

### 升级真实路径(4 步)

```python
# 在 skill_test_runner.run_skill_test_sync 内,替换 stub block:
1. from orchestration.composer.skill_registry import fetch_skill_bundle
   tar_blob, sha = fetch_skill_bundle(name=rel.name, tier='experimental')
   # 上传到 ephemeral OSS path 或直接 base64 mount
   skill_oss_url = upload_ephemeral(tar_blob)
   
2. from orchestration.multi_container import build_skill_test_eci  # 新 helper
   eci = await build_skill_test_eci(
       spec=SKILL_TEST_ECI_SPEC,
       entry_script="/scripts/skill_test_entry.sh",
       env={
           'SKILL_OSS_URL': skill_oss_url,
           'SKILL_NAME': rel.name,
           'SCENARIO_PROMPT': scenario.prompt,
           'BACKEND_URL': settings.BACKEND_PUBLIC_URL,
           'RUN_ID': str(run.id),
           'BACKEND_TOKEN': mint_one_shot_token(run.id),
       },
   )
   run.eci_container_id = eci.container_id
   run.save(update_fields=['eci_container_id'])

3. # ECI 内部 shell 完成后,POST /api/v1/skill-test-runs/<id>/result/
#   需要新 endpoint(在 views_skill_wizard.py 或新文件)接收 {output, error}
#   该 endpoint write run.output / run.error + status=COMPLETED

4. # 此函数本身可以选择 poll 或 webhook 模式
#   POC 推荐 webhook:函数 launch ECI 后立即 return,ECI 自己 POST result 回来
```

### 阻塞 / 依赖
- 需要在 `multi_container.py` 加 `build_skill_test_eci` helper(可复用现有 ECI 创建逻辑,只是 spec 精简 + entry 不同)
- 需要新 endpoint `POST /api/v1/skill-test-runs/<id>/result/`(token-authenticated,one-shot)
- 需要 OSS ephemeral upload 机制(或者 mount skill bundle 到 ECI 别的方式)

### 工程量估算
中等。1-2 个工作日 — 主要工作在 ECI lifecycle + 新结果回传 endpoint。

---

## TODO #2 — `TODO(daily-judge)` — Daily Celery LLM batch judge

### 当前状态
- 文件:`backend/orchestration/tasks.py:3786`
- task:`daily_skill_evaluation_task(target_date=None)` — Celery beat 03:00 跑(`backend/backend/settings.py CELERY_BEAT_SCHEDULE`)
- **当前**:只聚合 `invocation_count` + `helpful_count` 到 `SkillDailyMetric`
- **stub**:`llm_quality_score` + `common_failure_modes` **不写**(NULL / 空 list)

### 升级真实路径

```python
# 在 daily_skill_evaluation_task 循环里,聚合后追加:

for skill_id, records in adoption_by_skill.items():
    invocation_count = sum(r.invocation_count for r in records)
    helpful_count = sum(1 for r in records if r.was_helpful)
    
    # NEW: LLM batch judge
    # 1. 抽样 N=5 个 records 的 round 输出(需要从 round_result 拿 final agent message)
    sampled_outputs = sample_round_outputs_for_skill(skill_id, records, n=5)
    # 2. 调 LLM 批判
    from orchestration.composer.skill_judge import run_batch_judge_sync  # 新 helper
    judge_result = run_batch_judge_sync(
        skill=SkillRelease.objects.get(id=skill_id),
        sampled_outputs=sampled_outputs,
    )
    # judge_result: {'overall_score': float, 'failure_modes': [str, ...]}
    
    SkillDailyMetric.objects.update_or_create(
        skill_release_id=skill_id, date=target,
        defaults={
            'invocation_count': invocation_count,
            'helpful_count': helpful_count,
            'llm_quality_score': judge_result['overall_score'],
            'common_failure_modes': judge_result['failure_modes'],
        },
    )
```

### 阻塞 / 依赖
- `sample_round_outputs_for_skill(skill_id, records, n)` — 新 helper,需要从 `Round` 模型或 round result JSON 拿对应 agent 的 final output
- `run_batch_judge_sync(skill, sampled_outputs)` — 新 helper,在 `skill_judge.py` 加 第三个 LLM-as-judge prompt(已有 dedup judge + quality judge)
- LLM token 成本:每 skill 每天 1 次 batch judge(N=5 samples,~$0.005)— 100 个 active skills 每月 ~$15,可接受

### 工程量估算
小-中。0.5-1 个工作日。

---

## TODO #3 — `TODO(adoption-hook)` — round 结束写 SkillAdoptionRecord

### 当前状态
- helper:`backend/orchestration/composer/skill_adoption.py:write_adoption_records` 完整 + 单元测试通过(3 个)
- 调用点:**未接入** — `container_orchestrator.py:6767` 标了 TODO 注释
- 后果:`SkillDailyMetric` 永远只有 0 行(因为没有 adoption 数据可聚合)→ TODO #2 也跑空

### 升级真实路径

```python
# backend/orchestration/container_orchestrator.py 约 line 6767,
# `on_round_completed` SSE emit 之后,插入:

try:
    from orchestration.composer.skill_adoption import write_adoption_records
    # 从 round 状态机里抓 agent-skill mapping
    # 实际字段名取决于 orchestrator 内部状态 — 可能是:
    #   self._agent_skill_assignments  (per round 重置)
    #   或 round_result.get('agent_skills', {})
    #   或 self._final_skills_per_agent
    agent_skill_assignments = self._agent_skill_assignments or {}
    write_adoption_records(
        project_id=self.config['project_id'],
        round_seq=round_seq,
        agent_skill_assignments=agent_skill_assignments,
    )
except Exception as exc:  # noqa: BLE001
    logger.warning('[skill-adoption] failed: %s', exc)
```

### 阻塞 / 依赖
- 需要找清楚 `agent_skill_assignments` 在 orchestrator 实际怎么存
- grep 候选:`final_skills`, `agent_skills`, `_skill_install_report`, `consensus_plans` 里的 `repos[].skills`
- P-G.5 `_split_skill_sources` 返回的 `catalog_by_agent` 是 source-of-truth(`{agent_id: [skill_name, ...]}`)— 直接复用

### 工程量估算
小。0.5 个工作日 — 主要工作在 grep + verify mapping shape。

---

## 此外的 known issues(非 follow-up,但影响测试 CI)

### `tests/orchestration/__init__.py` namespace shadowing

- 文件:`backend/tests/orchestration/__init__.py`(空文件,Phase B Task 15 时被创建)
- 副作用:pytest 把 `tests/` 加 sys.path → `tests.orchestration` 包遮蔽真正的 `backend/orchestration`
- 现象:`tests/orchestration/test_evaluate_skill_task.py` 和 `tests/orchestration/test_daily_skill_evaluation.py` collection 失败
- 修法:
  - (a) 删 `tests/orchestration/__init__.py` + 测试改为 flat layout(跟 `tests/test_skill_release_model.py` 一样)
  - (b) 给 `tests/` 加 conftest.py 用 `rootdir` 设置 + `--import-mode=importlib`
  - (c) 重命名 `tests/orchestration/` → `tests/orchestration_unit/`
- 影响范围:不影响 staging deploy(staging 跑的是真代码不是测试);只 CI / 本地开发体验

---

## 一句话总结

| TODO | 工作量 | 状态 |
|---|---|---|
| #3 adoption-hook | 0.5 天 | ✅ **2026-05-18 已完成** — round 结束写 SkillAdoptionRecord(commit `94b21d4f` 左右)|
| #2 daily-judge | 0.5-1 天 | ✅ **2026-05-18 已完成** — `run_batch_judge_sync` 接入 daily Celery |
| #1 eci-launch | Phase 1: 已完成 / Phase 2: 1-2 天 | ✅ **Phase 1 已完成**(LLM emulate); Phase 2 真 ECI launch 留作 fidelity 增强 |

**所有 3 个 TODO 的 functional 升级已完成**,roadmap 阶段 2 后端完成度从 ~85% 提升到 **~95%**。剩余 5% = TODO #1 Phase 2 真 ECI(本 followup 保留,作为非阻塞性 fidelity 增强)。

---

## 2026-05-18 update — invocation tracking infrastructure (partial)

A follow-on push delivered the **invocation tracking** half end-to-end on the backend side, gated behind a future image rebuild:

- `POST /api/v1/skill-invocations/` endpoint live (commit `7cf91b33`); accepts HMAC-bearer + accumulates `SkillAdoptionRecord.invocation_count` (T4+T5).
- `SkillAdoptionRecord.invocation_count` semantics shifted to **placeholder=0** with `unique_together` added (`4a12468f`, `131e5487`, migration `0031`). Real counts now arrive via the endpoint, not via the assembly write.
- Orchestrator writes per-agent `skill_invocation_meta.json` into the shared agent-home volume after `prepare_agent_home` finishes (`e6157da4`). The file carries `{token, url, project_id, round_seq, agent_id, skill_names}`.
- Stop hook + transcript parser shipped to `deploy/orchestrator/agent-config/hooks/` (`c600287`) — the files are in the container image's code-bundle but **NOT registered** in `settings.json` yet. Registering requires a 12-line edit to `deploy/orchestrator/start.sh` (was prepared at `fd397b1`, then reverted at `691a94a` to avoid the image-rebuild risk window).

**Net effect**:
- Skill mount path (existing, since P-G.5) keeps working unchanged.
- `SkillAdoptionRecord` rows now record `invocation_count=0` placeholders at assembly time.
- Future image rebuild needs to (a) re-apply the start.sh hook-binding change and (b) push a fresh staging bundle. After that, the Stop hook starts firing and invocation counts populate.

Plan + spec for this work: `docs/superpowers/plans/2026-05-18-skill-bundle-mount-and-invocation-tracking.md` (see two Revision sections at the top).

---

## 2026-05-18 follow-on — skill-test ECI Phase 2 (TODO(eci-launch))

Closed the `TODO(eci-launch)` Phase 2 marker on the backend side (no image rebuild needed):

- `api/_skill_test_run_auth.py` — per-`run_id`-scoped HMAC bearer (`b0ad3e9f`)
- `api/views_skill_test_runs.py` — `POST /api/v1/skill-test-runs/<run_id>/result/` accepts the ephemeral container's callback, idempotent (`b0ad3e9f`)
- `orchestration/skill_test_eci_launcher.py` — `build_and_launch_skill_test_eci(...)` creates a one-shot ECI ContainerGroup with **inline command override** (no image-baked script dependency) (`5c86df11`)
- `orchestration/composer/skill_test_runner.py` — `SKILL_TEST_USE_REAL_ECI=1` flag gates real-ECI vs LLM-emulate path. Default off, so today's behavior is unchanged. (`5c86df11`)
- Obsolete stub-era test removed (`566fb732`)

**Net effect** (deployed to staging at `e6157da4..566fb732`):
- All new modules import on staging; new endpoint `/api/v1/skill-test-runs/<run_id>/result/` returns 401 unauthenticated as expected.
- `SKILL_TEST_USE_REAL_ECI` flag stays unset → Skill Wizard `trigger_test` continues using LLM emulate. To activate real ECI testing: set the flag in `/etc/hivecore-celery-extra.env` on staging ECS, restart celery, then trigger a wizard test.
- Phase 2 fully ready in code; activation is a config flip.

Earlier ⚠️ on TODO(eci-launch) Phase 2 → ✅ closed (code-side). Stage 2 backend feature completeness now genuinely ~95% (Stop hook activation is the remaining 5%, locked behind image rebuild).
