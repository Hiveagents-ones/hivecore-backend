# Skill Bundle Mount + Invocation Tracking — Design Spec

> **Status**: pending user review
> **Date**: 2026-05-18
> **Scope**: 关闭 roadmap 阶段 2 的最后一公里 — `TODO(eci-launch)` Phase 2
> **Author**: pair with user
> **Related**:
> - prior: `docs/superpowers/runbooks/roadmap-stage2-followups.md`
> - prior: `docs/superpowers/specs/2026-05-18-roadmap-stage2-backend-gap-and-apis-design.md`

---

## 1. 问题陈述

阶段 2 后端状态机声称 ~95% 完成,但 Explore 子代理代码核查指出端到端只 ~60% 就绪。关键缺口:

1. **skill bundle 没真挂到 agent 容器** — `eci_launcher.py:179-196` 已通过 env `AGENT_SKILLS_JSON` 把 skill name 列表传进了 sidecar,但 `deploy/agent/start.sh` 没有 fetch + 解压代码。Claude CLI 启动时 `/home/node/.claude/skills/` 是空目录。
2. **adoption 回路只在装配侧写,不在使用侧** — `container_orchestrator.py:6776` 在 round 结束时按 "assignment" 写 `SkillAdoptionRecord(invocation_count=1)`,实际是"装配了"而非"使用了"。`SkillDailyMetric.invocation_count` 永远是装配次数,不是真实调用次数。

阶段 2 真闭环需要这两件事同时做完。

## 2. 设计目标

**Goal (one sentence)**: 让 staging 上一个 round 跑完后,`ls /home/node/.claude/skills/` 真有 skill 目录 + `SkillAdoptionRecord.invocation_count` 真反映 agent 在 transcript 里引用 skill 的次数。

**Non-goals**:
- 不做 skill 沙箱(只 mount + 计数,不做权限隔离)
- 不做按需热加载(round 启动时一次性挂,不动态增删)
- 不做 invocation rate-limit / quota(下一期再说)

## 3. 用户已对齐的关键决策

通过 AskUserQuestion 确认,共 3 条:

1. **URL 分发**: OSS pre-signed URL list — backend 用阿里云 STS 临时签 URL,通过 env 给 sidecar,容器不持 OSS AK/SK
2. **失败回退**: log warning + 继续启动 — 单个 skill 拉失败不阻断 round,跟 `CODE_BUNDLE_URL` 失败行为一致
3. **invocation 计数粒度**: 精确,基于 transcript 真引用次数,不是"装配即 1"

## 4. 架构

```
┌────────────────────────────────────────────────────────────────────┐
│ Backend (orchestration/tasks.py:_build_agent_launch_env)           │
│   - 拿 agent_skill_assignments[agent_id] = [skill_name, ...]      │
│   - 对每个 name 拿 SkillRelease.oss_key                            │
│   - 签 pre-signed URL (复用 CODE_BUNDLE_URL 签名 helper)            │
│   - env: SKILL_BUNDLES_JSON='[{"name":"X","url":"https://..."},..]'│
└────────────────────────────────────────────────────────────────────┘
                              │ ECI API
                              ▼
┌────────────────────────────────────────────────────────────────────┐
│ Sidecar agent (deploy/agent/start.sh)                              │
│   - 新增 fetch_skill_bundles 函数,在 a2a_serve 启动前 invoke       │
│   - 解析 SKILL_BUNDLES_JSON,逐个 curl + tar -xzf 到                │
│     /home/node/.claude/skills/<name>/                              │
│   - 单个失败 log + 跳过,不 exit                                    │
└────────────────────────────────────────────────────────────────────┘
                              │ claude CLI 启动时自动扫
                              ▼
┌────────────────────────────────────────────────────────────────────┐
│ Claude CLI (in container)                                          │
│   - SessionStart: 默认行为(没有改动)                                │
│   - Stop hook (new): /opt/agent/hooks/report-skill-usage.sh        │
│     - 从 stdin 拿 {session_id, transcript_path}                    │
│     - 解析 transcript,匹配 SKILL.md 引用频次                       │
│     - POST backend /api/v1/skill-invocations/                      │
└────────────────────────────────────────────────────────────────────┘
                              │ HTTPS POST
                              ▼
┌────────────────────────────────────────────────────────────────────┐
│ Backend (api/views_skill_invocations.py — new)                     │
│   - POST /api/v1/skill-invocations/ {agent_id, round_id, counts}   │
│   - 用 one-shot token(沿用 CODE_BUNDLE_URL token 机制)             │
│   - 更新 SkillAdoptionRecord.invocation_count (累加,非覆盖)        │
└────────────────────────────────────────────────────────────────────┘
                              │ daily Celery
                              ▼
┌────────────────────────────────────────────────────────────────────┐
│ daily_skill_evaluation_task (orchestration/tasks.py)               │
│   - 按 skill_id 聚合 AdoptionRecord.invocation_count → DailyMetric │
│   - LLM batch judge (已在,不动)                                    │
└────────────────────────────────────────────────────────────────────┘
```

## 5. 组件细节

### 5.1 Backend: skill bundle URL signing

**File**: `backend/orchestration/tasks.py:_build_agent_launch_env`(扩展现有函数)

伪代码:
```python
# 现有 env_pairs 已有 AGENT_SKILLS_JSON (line ~1067 附近)
# 新增 SKILL_BUNDLES_JSON:
skill_names = json.loads(env_dict.get('AGENT_SKILLS_JSON', '[]'))
bundles = []
for name in skill_names:
    rel = SkillRelease.objects.filter(name=name, is_current=True).first()
    if not rel:
        continue
    signed = _oss_sign_get_url(rel.oss_key, expires=3600)  # 复用已有 helper
    bundles.append({'name': name, 'url': signed, 'sha': rel.sha256})
env_pairs.append(('SKILL_BUNDLES_JSON', json.dumps(bundles)))
```

签名 helper 优先复用 `_sign_code_bundle_url` 已有逻辑(`tasks.py:1040-1061`),抽取通用 `_oss_sign_get_url(key, expires)`。

### 5.2 Sidecar: bootstrap fetch + extract

**File**: `deploy/agent/start.sh`(新增函数,在 `python3 /opt/agent/a2a_serve.py` 之前调)

伪代码(bash):
```bash
fetch_skill_bundles() {
    local json="${SKILL_BUNDLES_JSON:-}"
    [ -z "$json" ] && return 0
    mkdir -p /home/node/.claude/skills/
    local n
    n=$(echo "$json" | python3 -c "import sys,json; print(len(json.load(sys.stdin)))" 2>/dev/null) || return 0
    for i in $(seq 0 $((n-1))); do
        local name url
        name=$(echo "$json" | python3 -c "import sys,json; print(json.load(sys.stdin)[$i]['name'])")
        url=$(echo "$json" | python3 -c "import sys,json; print(json.load(sys.stdin)[$i]['url'])")
        echo "[skill-bootstrap] fetching $name"
        local tmp=/tmp/_skill_${name}.tar.gz
        if curl -fsSL -o "$tmp" "$url"; then
            mkdir -p "/home/node/.claude/skills/$name"
            if tar -xzf "$tmp" -C "/home/node/.claude/skills/$name" --strip-components=1; then
                echo "[skill-bootstrap] mounted $name"
            else
                echo "[skill-bootstrap] WARN tar failed for $name; skipping" >&2
            fi
            rm -f "$tmp"
        else
            echo "[skill-bootstrap] WARN fetch failed for $name; skipping" >&2
        fi
    done
}

# 在 a2a_serve 启动循环之前调
fetch_skill_bundles
```

**前置**: backend 的 oss bundle layout 假定每个 skill 是 `<name>/SKILL.md + ...` 的 tar.gz。如果实际是 flat layout 没有顶层目录,`--strip-components=1` 要改成 `0`。spec phase 内先按 strip=1 假设,plan 阶段确认 `composer.skill_registry.install_skill_bundle` 的打包格式。

### 5.3 Stop hook: invocation tracking

**File (new)**: `deploy/orchestrator/agent-config/hooks/report-skill-usage.sh`

行为:
1. stdin 拿 `{session_id, transcript_path, stop_hook_active}` JSON(Claude Code Stop hook 协议)
2. 读 `transcript_path` 文件(JSONL,每行一条 message)
3. 解析每条 message 的 content,grep `$AGENT_SKILLS_JSON` 里每个 skill name 在 system/user/assistant content 里的出现次数
4. POST backend:
   ```json
   POST /api/v1/skill-invocations/
   Headers: Authorization: Bearer <ONE_SHOT_TOKEN>
   Body: {
     "agent_id": "<from env>",
     "round_seq": <from env>,
     "project_id": "<from env>",
     "skill_invocations": {"skill-A": 3, "skill-B": 1}
   }
   ```
5. 失败静默(hook 不能阻断 Stop)

**Counting heuristic**: 在 assistant message content 里匹配 skill name 出现次数 — 因为 SKILL.md 是 system prompt 的一部分,只在 assistant 输出里 grep 才能区分"挂载"vs"使用"。若一个 skill name 不在 assistant content 任何位置出现,记 `count=0`(skill loaded but unused);≥1 计入 invocation。

> 注意:这是一个 **lossy heuristic** — 比如 agent 用了 skill 的方法但没说出 skill name 也不算 invocation。准确版需要 Claude 在用 skill 时主动 emit marker,这要改 SKILL.md 模板,本期不做。当前精度足够区分 "完全没用" vs "在用",可见即可信。

### 5.4 Backend: invocation endpoint

**File (new)**: `backend/api/views_skill_invocations.py`

```python
class SkillInvocationView(APIView):
    authentication_classes = [OneShotTokenAuthentication]  # 复用 CODE_BUNDLE token

    def post(self, request):
        agent_id = request.data['agent_id']
        round_seq = int(request.data['round_seq'])
        project_id = request.data['project_id']
        invocations: dict[str, int] = request.data.get('skill_invocations', {})
        for skill_name, count in invocations.items():
            rec, _ = SkillAdoptionRecord.objects.get_or_create(
                project_id=project_id,
                round_seq=round_seq,
                agent_id=agent_id,
                skill_name=skill_name,
                defaults={'invocation_count': 0, 'was_helpful': False},
            )
            rec.invocation_count = F('invocation_count') + count
            rec.save(update_fields=['invocation_count'])
        return Response({'updated': len(invocations)})
```

**Auth**: one-shot token 在 orchestrator 启动 ECI 时 mint,挂在 env `BACKEND_SKILL_INVOCATION_TOKEN`,过期时间 = round lifetime + 10 分钟。

**Semantics change**: `SkillAdoptionRecord.invocation_count` 从"装配次数"(原 wire 写 1)变成"transcript 引用次数"(累加)。原 Batch 5 写入逻辑(`container_orchestrator.py:6776`)改为:**只创建 record 占位,invocation_count=0**;真实计数由 hook 上报。

## 6. 数据模型变更

无新表。`SkillAdoptionRecord` 已有 `invocation_count: IntegerField(default=0)`,语义变更(见 5.4 末),但 schema 不变。

新增 `SkillAdoptionRecord.unique_together = ('project_id','round_seq','agent_id','skill_name')` 确保 get_or_create 是幂等的 — 若已有,plan 阶段先 grep 验证。

## 7. 失败模式

| 失败 | 行为 | 验证 |
|---|---|---|
| OSS 签名失败(STS 故障) | backend 不写 SKILL_BUNDLES_JSON;sidecar 看到空 env,skip mount;round 继续,agent 无 skill | grep `[skill-bootstrap]` 日志缺失 |
| 单个 skill curl 404 | sidecar log + skip;其他 skill 继续挂 | `mounted X` 部分输出 |
| tar 解压失败 | sidecar log + skip(目录可能半成品,但不影响其他) | `WARN tar failed` |
| hook 上报失败 | hook 静默退出,Stop 仍成功 | SkillAdoptionRecord.invocation_count = 0(占位记录),DailyMetric 跑空 |
| transcript 解析失败 | hook 静默退出 | 同上 |
| backend endpoint 500 | hook 不重试(简单起见) | 同上 |

**所有失败都不阻断 round** — 阶段 2 最低要求是不让 skill 链路引入新的 round 失败模式。

## 8. 验证标准(staging 端到端)

跑一次 round,prompt 设计要让 LLM 真用 catalog skill(例:`django-orm-basics`)而非全 create。Round 结束后:

1. SSH staging,看 `~/.claude/skills/django-orm-basics/SKILL.md` 是否存在(`aliyun eci ExecContainerCommand`)
2. round 结束日志包含 `[skill-bootstrap] mounted django-orm-basics`
3. `SkillAdoptionRecord.objects.filter(round_seq=R, skill_name='django-orm-basics').invocation_count >= 1`
4. 跑 daily_skill_evaluation_task,`SkillDailyMetric.objects.filter(date=today).invocation_count >= 1`(非空)

任一项失败 = 阶段 2 仍未闭环。

## 9. Scope check / 自审

**Placeholder scan**: ✅ 无 TBD/TODO
**内部一致**: ✅ 5.4 invocation_count 语义变更跟 §6 一致
**Scope**: ✅ 单一独立闭环,不拆分
**Ambiguity**: ✅ 没看到双解
**Decomposition**: ✅ 4 个组件互相弱耦合,可一个 plan 内并行实施

## 10. 工作量估算

- 5.1 backend env: 0.25 天(签名 helper 抽取 + env 注入)
- 5.2 sidecar bootstrap: 0.5 天(start.sh 改 + image rebuild + 推 OSS)
- 5.3 hook 脚本: 0.5 天(transcript parser + POST 客户端)
- 5.4 backend endpoint + auth: 0.5 天
- staging 验证: 0.5 天

**合计**: ~2.25 天(对齐 follow-up tracker 原估 1-2 天偏长,因为 plan 把 hook 那块独立做了)

## 11. 下一步

用户审完此 spec → 调 `superpowers:writing-plans` 把 §5 拆成 bite-sized tasks → 用 `superpowers:subagent-driven-development` 执行。
