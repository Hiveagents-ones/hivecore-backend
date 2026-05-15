# 收敛性修复 B+ Design (case 3 死锁 + regression 兜底 + 三项小修)

**Date**: 2026-05-12
**Scope**: Backend (`backend/orchestration/_acceptance.py`, `backend/orchestration/container_orchestrator.py`) + Bundle (`deploy/agent/claude_runner.py`, `deploy/agent/agent_server/executor.py`) + 本地工具 (`.claude/skills/monitor/scripts/eci-monitor.sh`) + ops (abort 一个 ECI)
**Goal**: 修 2026-05-12 实证三个 round (`7307377b` / `a2400b75` / `1ed6bfa7`) 暴露的收敛性 bug,让下一批 round 不再栽同样的坑
**Out of scope**: R5.5 二轮 LLM 协商 (file conflict 不消) + svc-start sidecar PATH 排查 — 单独立项

## 背景

三个 round 的实证(2026-05-12):

| Round | Bundle | 真实状态 | Final | 根因 |
|---|---|---|---|---|
| 7307377b | `await405-fix` | 已完结 keepalive | **82% partial** | R3 引入 2 个回归 (req-3409.c / req-3411.c),`[Regression] no matching tracked files in best` 文件追踪失败,无法回滚 |
| a2400b75 | `163e5045` | 已死 degraded landing | **69% partial** | (1) bundle 滞后 taskboard 405 fix (2) R5.5 file conflict 一轮 review 不消 (3) svc-start PATH (4) monitor 误判 |
| 1ed6bfa7 | `163e5045` | R4 趋势恶化 | R3=43% | **case 3** — agent 用 tool_use 干完事 git push,跳过 final text turn → `agent_response=""` → `_acceptance.py:2236-2238` `touched` 空 → reverify 跳过 → per_req score 不升 → roundtable 改动白做 → 死锁 |

case 3 在 1ed6bfa7 R4 agent-1 (市场分析师) 实证: 12:32-13:30 跑了 11 个 task, 全部 `rc=0`, `turns ≡ tools` (每个 turn 都伴随 tool_use, 无纯 text 收尾 turn), `output_tokens` 1091-25479 但 `result.text=""`。

本地复现 qwen3.5-plus 输出结构: thinking 默认开时, `final.content = [thinking_block, text_block]` 双 block。parser (`claude_runner.py:732`) 只抽 `text` block — 当 qwen drift 到 thinking-only 或全 tool_use 时,`text_chunks` 空。

## 设计目标

- **1ed6bfa7 类 case 3 死锁** 消除: roundtable 不再依赖 agent 的 final text 来判断"是否修了"
- **7307377b 类 regression 漏追文件**: 用 req tags + files glob 给 regression hint 加 fallback
- **parser 完整性**: `thinking` block 也抽到 output (case 1 防御 + 完整日志),但**不污染正常 case** (有 text 时优先用 text)
- **a2400b75 类 bundle 滞后**: 确认 `test_plan_critique_a2a.py` round 797 的 taskboard 405 fix 真的在下一份 bundle 里 (而非只在 main 源码里)
- **诊断准确性**: monitor 脚本不再 hardcoded `agent-2` + 识别 keepalive
- **v131 batch catch-all 真实根因可见**: 12 条 `'list' object has no attribute 'get'` 当前吞栈,打印 `traceback.format_exc()`
- **ops**: abort 已死的 `a2400b75` ECI

## 修复清单

### 1. Framework: 删 `touched` 信号源,所有 dispatched rid 全 reverify

**File**: `backend/orchestration/_acceptance.py:2236-2267`

当前逻辑:

```python
touched = [
    i["requirement_id"] for i in issues
    if i.get("agent_response")  # ← case 3 死锁源
]
if touched:
    await self._reverify_after_roundtable(acceptance, [
        i for i in issues if i.get("agent_response")
    ])
```

新逻辑(删 touched 概念):

```python
# 不再用 agent_response 当 "已修" 信号 —
# agent_response 在 case 3 (agent 走 tool_use 不产 final text) 时
# 永远为空,但 agent 实际可能已经 git push 修了。让 reverify 自己看
# 代码判断,而不是预筛。
dispatched_issues = [
    i for i in issues
    if i.get("requirement_id") and i.get("agent_id") in self._agent_instances
]
if dispatched_issues:
    rids = [i["requirement_id"] for i in dispatched_issues]
    acceptance["roundtable_dispatched"] = rids  # 替代 roundtable_touched
    logger.info("Roundtable: %d rid(s) dispatched for reverify", len(rids))
    try:
        await self._reverify_after_roundtable(acceptance, dispatched_issues)
    except Exception as exc:
        logger.warning(
            "[B+ T1] _reverify_after_roundtable raised: %s",
            exc, exc_info=True,
        )
```

`_reverify_after_roundtable` 内部 (`L2271+`) 不动 — `agent_resp_excerpt` (`L2339`) 保留作为 verifier LLM 的 hint,但**不再作为 gate**。

**外部 reader 影响**: 若有代码读 `acceptance["roundtable_touched"]`,需要兼容读 `roundtable_dispatched`。grep 确认:

```bash
$ grep -rn roundtable_touched backend/
backend/orchestration/_acceptance.py:2241:    acceptance["roundtable_touched"] = touched
```

仅 1 处,删除点即所写点,无外部 reader,放心改名。

**成本分析**: reverify LLM 调用次数变化。原方案只对 `agent_response 非空` 的 rid reverify, B+ 对所有 dispatched 都 reverify。

- 1ed6bfa7 实证: 每轮 dispatched ≤5/agent (`K_PER_AGENT=5`, `L2155`), 最多 4 agent → ≤20 rid
- reverify 是 silent-on-failure 设计 (`L2293-2294`), 跑多无副作用
- 每 rid 一次短 prompt 验证 (~10s), per round 至多 +3min

### 2. Parser 补 `thinking` block 分支

**Files**: 3 处

#### 2a. `deploy/agent/claude_runner.py:732-745` (main stream loop)

```python
# 当前:
elif block.get("type") == "text":
    _last_activity = asyncio.get_event_loop().time()
    text_chunks.append(block["text"])
    _txt = block["text"].strip()
    if _txt and len(_txt) > 10:
        logger.info("[%s] 💭 %s", phase, _txt[:300])
```

新增 `thinking` 分支 (放在 `text` 分支之后,**单独 thinking_chunks**, 最终 fallback):

```python
elif block.get("type") == "thinking":
    # qwen3.5-plus 默认输出 [thinking, text] 双 block. 正常 case
    # 我们只用 text. 但 qwen 偶发 drift 到 thinking-only (无 text
    # block) — 那种情况下 thinking_chunks 兜底,避免 result.text 空.
    _last_activity = asyncio.get_event_loop().time()
    _thinking_text = block.get("thinking", "")
    if _thinking_text:
        thinking_chunks.append(_thinking_text)
        # debug only — 不进 final output 的正常路径
        logger.debug("[%s] [thinking] %s", phase, _thinking_text[:200])
```

在函数顶部加 `thinking_chunks: list[str] = []` (跟 `text_chunks` 同级,大约 L580 附近,find by `text_chunks = []`).

函数末尾返回 `RunResult` 时:

```python
# 当前: result.text = "\n".join(text_chunks)
# 新逻辑: text 优先,thinking 兜底
final_text = "\n".join(text_chunks)
if not final_text and thinking_chunks:
    final_text = "[thinking-only fallback]\n" + "\n".join(thinking_chunks)
    logger.info(
        "[%s] result.text empty — falling back to thinking blocks "
        "(%d chunks, %d chars)",
        phase, len(thinking_chunks), len(final_text),
    )
return RunResult(text=final_text, ...)
```

#### 2b. `deploy/agent/claude_runner.py:368-382` (`_extract_text_from_stream_json` 静态方法)

同样补 `thinking` 分支, 同样 text 优先 thinking 兜底.

#### 2c. `deploy/agent/agent_server/executor.py:1626-1652` (`_handle_stream_event` A2A relay)

A2A relay 是给 orchestrator 看的 SSE 流, 给 `[thinking]` 前缀 + truncate (与现有 `[text]` 不同, 不入 `output_chunks` 作为 final, 因为 final 走 claude_runner result):

```python
elif block.get("type") == "thinking":
    text = block.get("thinking", "")
    if text:
        # 不入 output_chunks (避免污染 final), 但 SSE 通知
        preview = text[:200].replace("\n", " ")
        status_msg = new_agent_text_message(
            f"[{self.role}] [thinking]{preview}",
            task.context_id, task.id,
        )
        await event_queue.enqueue_event(
            TaskStatusUpdateEvent(
                task_id=task.id,
                context_id=task.context_id,
                status=TaskStatus(state=TaskState.working, message=status_msg),
                final=False,
            )
        )
```

### 3. v131 plan-critique batch catch-all 打栈帧

**File**: `backend/orchestration/container_orchestrator.py:7357-7363` (函数 `_apply_plan_critique_batch._one`, 主入口 L7322)

当前:

```python
except Exception as exc:
    # Silent skip — plan-critique failure must not
    # break the fix-round dispatch.
    logger.warning(
        "[v131] plan-critique batch item failed for %s: %s",
        agent_id, exc,
    )
```

改为打印完整栈:

```python
except Exception as exc:
    logger.warning(
        "[v131] plan-critique batch item failed for %s: %s\n%s",
        agent_id, exc, traceback.format_exc(),
    )
```

`traceback` 已在文件顶部 import,确认或新增。

下次 1ed6bfa7 类项目跑 R3 plan-critique 时 12 条 warning 会带真栈帧, 可定位是 `mitigations.items()` 还是别处 `.get()` on list。

### 4. Taskboard 405 fix 确认进新 bundle

**调查任务**:

1. `git log -- backend/orchestration/manager_mcp/a2a_client.py backend/tests/test_plan_critique_a2a.py` 找 round 797 的修复 commit
2. 看 bundle 打包脚本 `backend/deploy/orchestrator/push_code.sh` (memory `bundle_fire_and_forget_deploy.md` 提的 fire-and-forget 入口)是否真的把这个 fix 打进新 tarball
3. 若 bundle 构建用的是 `git archive HEAD` 或 `tar` 当前 working tree → fix 自动带,无需额外操作
4. 若用某个固定 tag/branch → 确认下个 bundle 用最新 HEAD

**Verification**: 解开下一份 bundle tar.gz, grep `/taskboard/tasks/` 看是否还有 GET 调用 (a2400b75 实证 5210 次 405 来源)。

### 5. Monitor 脚本动态 agent 列表 + 识别 keepalive

**File**: `.claude/skills/monitor/scripts/eci-monitor.sh:681`

#### 5a. 动态 agent 列表

当前 (`L681`):

```python
for name in ("agent-0", "agent-1", "agent-2"):
```

改为先调 `DescribeContainerGroups` 拿真实 agent 容器列表 (a2400b75 只有 agent-0/1, 1ed6bfa7 有 agent-0/1/2/3):

```python
# Get actual container list (orchestrator + agent-*) via DescribeContainerGroups
cg_result = subprocess.run(
    ["aliyun", "eci", "DescribeContainerGroups",
     "--RegionId", "cn-hangzhou",
     "--ContainerGroupIds", json.dumps([cid])],
    capture_output=True, text=True, timeout=30,
)
agent_names = []
try:
    cg_data = json.loads(cg_result.stdout)
    for c in cg_data["ContainerGroups"][0]["Containers"]:
        if c["Name"].startswith("agent-"):
            agent_names.append(c["Name"])
except Exception:
    # Fallback: keep old static list
    agent_names = ["agent-0", "agent-1", "agent-2"]

for name in sorted(agent_names):
    # ... existing per-agent log fetch
```

#### 5b. 识别 keepalive

`bash eci-monitor.sh round <round_id>` 当前显示 "round still running" 即使容器已进 PreviewKeepAlive。改为检测 `final_result.json` 已落到 OSS:

```bash
# In the "round delivery check" section (search for "round still running"):
final_url="oss://pro-hive/deliveries/${tenant_id}/${project_id}/${round_id}/final_result.json"
if aliyun oss stat "$final_url" --endpoint oss-cn-hangzhou.aliyuncs.com >/dev/null 2>&1; then
    echo "  ✅ Round COMPLETED — final_result.json uploaded"
    aliyun oss cat "$final_url" --endpoint oss-cn-hangzhou.aliyuncs.com 2>/dev/null \
        | python3 -c "import json,sys; d=json.load(sys.stdin); print(f'  final_score: {d.get(\"acceptance_score\")} status: {d.get(\"status\")}')"
    echo "  (container in PreviewKeepAlive — not stuck)"
else
    echo "  round still running — delivery not ready"
fi
```

`tenant_id` / `project_id` 已在脚本上文从 ECI tags 拿到, 验证拼接路径正确。

### 6. Regression 文件追踪 fallback

**File**: `backend/orchestration/container_orchestrator.py:8340-8347` (regression revert + hint extract 处)

当前症状(7307377b 实证 R3): regression 检测发现 req-3409.c/3411.c 出现新失败, 但 `tracked_files_map[rid]` 为空 → 打印 `[Regression] Hints extracted but no matching tracked` → 无法回滚到 best snapshot。

Fallback 逻辑:

```python
# 当前(伪码):
tracked = tracked_files_map.get(rid, [])
if not tracked:
    logger.info("[Regression] no matching tracked files in best for %s", rid)
    return  # 放弃

# 新增 fallback:
tracked = tracked_files_map.get(rid, [])
if not tracked:
    # Fallback 1: req 的 tags + files glob 模糊匹配
    req_data = per_req.get(rid, {})
    req_tags = set(req_data.get("tags", []))  # e.g. ["frontend", "product-page"]
    req_files_glob = req_data.get("files_hint", [])  # e.g. ["src/pages/Product*.tsx"]

    if req_files_glob or req_tags:
        candidates = _glob_match_in_workspace(
            self._workspace_dir, req_files_glob, req_tags,
        )
        if candidates:
            tracked = candidates
            logger.info(
                "[Regression] %s fallback to glob match: %d file(s)",
                rid, len(tracked),
            )

if not tracked:
    logger.info("[Regression] no matching tracked files (glob fallback also empty) for %s", rid)
    return
```

`_glob_match_in_workspace` 是新 helper (本 spec 范围), 输入 `files_glob` + `tags`, 输出当前 workspace 内匹配的文件路径列表。简单实现:

```python
def _glob_match_in_workspace(
    workspace_dir: str,
    files_glob: list[str],
    tags: set[str],
) -> list[str]:
    import glob
    matches: set[str] = set()
    for pattern in files_glob:
        # security: 不允许 ../ 跳出
        if ".." in pattern:
            continue
        for p in glob.glob(os.path.join(workspace_dir, pattern), recursive=True):
            if os.path.isfile(p):
                matches.add(os.path.relpath(p, workspace_dir))
    # tags 暂不参与 fallback (避免噪音), 留 hook 供后期扩展
    return sorted(matches)
```

**风险**: 模糊匹配可能引入假阳 (memory `v155_simple_regression_test.md` 历史回归证据)。Mitigation:
- 只在原 tracked_files_map 为空时触发, 不替换原逻辑
- glob 限定在 `workspace_dir` 内 (无 `../`)
- 单测覆盖 4 个场景: ① files_glob 命中、② files_glob 空、③ 路径越界拒绝、④ workspace_dir 不存在

### 7. Abort a2400b75 ECI

一次性 ops, 无代码改动:

```bash
aliyun eci DeleteContainerGroup \
    --RegionId cn-hangzhou \
    --ContainerGroupId eci-bp1d21tqp3lofj4sokfz
```

容器已在 KEEP_ALIVE standby, final_result.json 已上传 (69% partial), 继续占 8 vCPU + 24 GB + 0.5 GiB EIP 流量空烧。

## 设计权衡

### 为什么不修 case 3 本身 (G/H/I 选项)

讨论中提过 3 个 case 3 治本方案:
- **G. prompt 强制 final text**: 在 peer_query prompt 末尾要求 `[DONE]` 标记 + summary. **问题**: qwen 抗 prompt, 1ed6bfa7 实证已经写过 "完成后简要回复处理结果" (`executor.py:1062`) 仍被无视
- **H. 续 turn 强制 final**: stream end 检测 last block 是 tool_use → 自动起第二轮 LLM call. **问题**: 实现复杂 + 成本翻倍
- **I. 拆分 peer_query 模式**: read_only 用 disallowed_tools 锁 Write/Bash. **问题**: 改 caller 分类逻辑,不修 case 3 而是绕开它

B+ 选择**从 caller 端切根**: `_ask_agent` 返回值不再当 trigger 信号, 让 reverify 用代码事实判断。这样:
- case 1 (qwen drift thinking-only) 不影响 roundtable
- case 2 (API 端响应空) 不影响
- case 3 (tool_use only skip final text) 不影响  ← 1ed6bfa7 主因
- case 4 (idle_timeout/loop kill) 不影响
- case 5 (A2A 链路丢字段) 不影响

agent_response 仍保留作为 reverify prompt 的 hint (`L2339` `agent_resp_excerpt`), 但**不再作为 gate**。

### 为什么 parser 用 "text 优先 thinking fallback" 而不是直接拼接

正常 qwen 输出 = `[thinking_block, text_block]`。若直接 `final = "\n".join(text + thinking)`, output 会 verbose 冗长 (thinking 通常包含 "Thinking Process: 1. Analyze... 2. Consider..." 的内部推理)。这对 reverify LLM / SSE 前端展示都是污染。

text 优先策略: 正常情况只用 text (干净), thinking-only drift 时兜底 (不丢内容)。`[thinking-only fallback]` 前缀让以后 grep 能定位异常。

### 为什么 reverify 全跑而不是只跑 dispatched 子集

讨论中提过 i (OR 并集 = agent_response 非空 OR git diff 命中) / ii (全 reverify) / iii (只看 git diff) 三个选项。选 ii 因为:
- reverify 是 silent-on-failure 设计, 多跑无副作用
- 删一段代码而不是加 (OR 并集需要再加 git diff 提取 + intersection 逻辑)
- 成本可控 (≤20 rid/round × ~10s = ≤3 min)
- 零假信号

### 为什么 regression fallback 只用 files_glob 不用 tags

memory `v155_simple_regression_test.md` 提过模糊匹配可能打坏简单项目 (R1 从 70-100% 掉到 35%)。tags 匹配更模糊 (一个 "frontend" tag 可能命中全前端文件), 假阳风险高。本期只做 files_glob fallback (路径模式有结构, 假阳低), tags 留 hook 后期扩展。

## 非目标

- **R5.5 二轮 LLM 协商 (file conflict 不消)**: 改 consensus 核心调度路径, 风险面太广。需要先复现 file conflict 场景再单独立项
- **svc-start sidecar PATH 排查**: memory 写 v133 已修, a2400b75 上无效。需要先 root cause (bundle 滞后? 还是 v133 没修干净?) 再决定修法。本期作为调查任务 (纯 grep + bundle diff, 不动代码) 后续跟进
- **case 3 治本** (prompt 强制 final text / 续 turn): 见上权衡, 从 caller 端切根更稳
- **deterministic 算分覆写 LLM 主分**: 用户实证 cap 设计是对的 (1ed6bfa7 deterministic 43% 才是真实质量, LLM 85% 乐观), 不动
- **v117-B2 `_v117_repush_pending_on_reconnect` AttributeError 噪音**: 无害, 不修
- **市场分析师 mcp__peer-comm 工具幻觉**: LLM 自我绕过了, 不是 bug

## 测试策略

### 单测

| File | 覆盖 |
|---|---|
| `backend/tests/test_roundtable_reverify.py` (新增) | reverify 不再依赖 `agent_response`: 空 response + git diff 命中也能升 score |
| `backend/tests/test_regression_fallback.py` (新增) | `_glob_match_in_workspace` 4 场景 (命中/空/越界/dir 不存在) |
| `backend/tests/test_claude_runner_thinking.py` (新增) | mock stream-json 含 thinking block → result.text fallback 拼接 |
| `backend/tests/test_plan_critique_a2a.py` (已存在) | round 797 taskboard 405 fix 回归 (确认 fix 在新 bundle) |

### 集成

- Local: 跑 simple project (323 类) 1 round, 验证 R1 ≥ 0.6 (memory `v155` 红线)
- Staging: 跑 medium project (335 类) 1 round, 看 roundtable 是否能用新 reverify 路径升 score
- 不跑 prod (memory feedback `staging_only_no_auto_prod`)

### 验证检查清单

- [ ] 1ed6bfa7 类 round 重跑能否突破 R4 死锁 (reverify 升 score)
- [ ] 7307377b 类 round 重跑 regression hint 能否找到回滚目标
- [ ] simple project R1 不掉 (无回归)
- [ ] monitor `eci-monitor.sh round <id>` 已完成 round 显示 keepalive
- [ ] monitor 对 3-agent / 4-agent / 5-agent 容器都正确显示 sidecar 活动

## 回归风险

| 风险 | 缓解 |
|---|---|
| reverify 全跑增加 LLM 调用,某些 round 成本上升 | reverify silent-on-failure, 单次 ~10s, per round ≤3 min, 可接受 |
| regression glob fallback 引入假阳 (打坏 simple project) | 只在原 tracked_files_map 为空时触发, 不替换原逻辑; 单测覆盖 4 场景 |
| thinking fallback 让 verbose 推理进 final output | text 优先, 只有 text_chunks 空才用 thinking; 加 `[thinking-only fallback]` 前缀方便定位 |
| `roundtable_touched` → `roundtable_dispatched` 字段改名破坏下游 | grep 确认 backend/ 仅 1 处 reader, 即写处, 无外部依赖 |
| monitor 脚本 `DescribeContainerGroups` 额外调用增加诊断延迟 | 一次调用 ~1s, 比当前 hardcoded list 时漏 agent-2/3 内容更值;失败 fallback 静态 list |

## 实施顺序

1. (本地) 写单测 (TDD)
2. (本地) 改 `backend/orchestration/_acceptance.py` (framework + regression fallback)
3. (本地) 改 `deploy/agent/claude_runner.py` + `executor.py` (parser thinking)
4. (本地) 改 `container_orchestrator.py` v131 traceback
5. (本地) 改 `.claude/skills/monitor/scripts/eci-monitor.sh`
6. (ops) abort a2400b75 ECI
7. (调查) 确认 taskboard 405 fix 进新 bundle (grep + diff, 必要时改 bundle script)
8. (staging) 打 bundle → simple + medium project 各跑 1 round 验证
9. (待用户触发) merge aliyun → prod (本 spec 不含此步)
