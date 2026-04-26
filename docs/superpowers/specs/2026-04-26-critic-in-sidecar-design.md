# Critic-in-Sidecar Design

## 背景

R2 fix round 的 plan-critique（v126 T6 引入）跑在 **orchestrator 容器**内，`container_orchestrator.py:404-426` 直接 `from claude_runner import ClaudeRunner; critic_runner = ClaudeRunner(sse=sse)` 在 orchestrator 进程 spawn 一个 ClaudeRunner subprocess，cwd fallback 到 `/workspace` 根。

worker agent（Planner / 执行 plan 的 agent）跑在自己的 sidecar 容器，cwd = `/workspace/agent-Agent-{id}/agent-{id_lower}/`（双层目录嵌套，因 mount path 用 `agent-{agent_id}` 时 agent_id 已含 `Agent-` 前缀，加上 agent 自己 git init 又 mkdir 了一层 short_id 子目录）。

两者视角错位：
- **Worker / Planner**: 自己 cwd 内能 read 的文件
- **Critic**: `/workspace` 根，看到所有 agent mount + `delivery/` + `shared/` + `agent-{lower}` 错路径全部不存在

实测 round 141 / 项目 323 R2：plan-critique 11 subtask × cap=5 iter = 25-55 critic call，每次 critic 反复发现 path 错（"实际目录是 agent-Agent-... 而不是 agent-..."），但 planner prompt 里 subtask description 写死了错路径 → planner 改不到 → 同一 counterexample → cap 耗尽 → `force_pass` → critic verdict 全部丢弃 → 总耗时 30-50 min 浪费。

## 目标

critic 跟 worker agent 同视角（同 cwd、同文件可见性），通过 **a2a synthetic task** 推到 worker sidecar 跑（与 `_invoke_agent_for_plan` 同通道），cross-agent 信息（fix_strategy 摘要、contracts 摘要、passed_reqs、playbook）由 orchestrator 在 critic prompt 里**显式注入**。

## 非目标（本次不做）

- **重构 agent_id 命名约定**（4 种形式并存的根本问题）— 视角对齐后命名差异自动屏蔽
- **去掉双层目录嵌套** — 同上，视角一致后不影响
- **跨 agent 文件直读** — critic 不再 read 其他 agent 代码，跨 agent 信息走 prompt
- **CLI 选项 / 配置开关** — 全量切换，无 feature flag

## 架构

```
当前（错）:
  orchestrator container
  └── _run_plan_critique_for_subtask
      └── ClaudeRunner subprocess (cwd=/workspace)
          ├── 看到所有 agent mount
          └── prose Read /workspace/agent-X/... → 找不到错路径 → counterexample

修复后（对）:
  orchestrator container
  └── _run_plan_critique_for_subtask
      └── A2ACriticRunner.run(prompt) [adapter, 同 ClaudeRunner.run 接口]
          └── _invoke_agent_for_critic(agent_id, prompt) [a2a invoker]
              └── push synthetic task (metadata.type="plan_critique_critic")
                  └── worker sidecar (port 4800N)
                      └── _handle_critic_query
                          └── ClaudeRunner subprocess (cwd=worker working_dir)
                              ├── 只看自己 cwd 内文件（与 worker 同视角）
                              └── prose Read 相对路径 → 100% 一致
```

关键点：
1. **critic 物理位置** = worker sidecar 容器内
2. **critic cwd** = worker `working_dir`（具体值由 sidecar 启动时设定，与 worker 自己跑代码时完全相同）
3. **跨 agent 信息**由 orchestrator 在 build_critic_prompt 阶段注入到 prompt（不靠 critic 自己 read）
4. **接口稳定**: `_plan_critique.run_critic` 不变（仍调 `runner.run()`），通过 adapter 切换底层

## 组件

### 1. A2ACriticRunner adapter（新增）

`backend/orchestration/_plan_critique_a2a.py`（新文件）

提供与 `ClaudeRunner` 兼容的 `.run()` 接口，但实际通过 invoker 调用 a2a：

```python
@dataclass
class _A2AResult:
    """RunResult-shaped object so run_critic doesn't need to change."""
    text: str
    return_code: int = 0
    turn_count: int = 0
    tool_count: int = 0
    elapsed: float = 0.0
    @property
    def success(self) -> bool: return self.return_code == 0
    @property
    def loop_detected(self) -> bool: return False
    @property
    def idle_timeout(self) -> bool: return False

class A2ACriticRunner:
    def __init__(self, invoker):  # invoker: async (prompt: str) -> str
        self._invoker = invoker

    async def run(self, prompt, **kwargs) -> _A2AResult:
        text = await self._invoker(prompt) or ""
        rc = 0 if text else -1  # 空响应视为 idle_timeout（兼容现有 critic 兜底）
        return _A2AResult(text=text, return_code=rc)
```

### 2. `_invoke_agent_for_critic`（新增）

`backend/orchestration/container_orchestrator.py` 在 `_invoke_agent_for_plan` (line 3291) 之后加一个并列方法。形态与 `_invoke_agent_for_plan` 90% 重复，仅 metadata.type 不同：

```python
async def _invoke_agent_for_critic(self, agent_id, critic_prompt, timeout=300.0):
    """Push critic synthetic task via a2a, poll reply (mirrors _invoke_agent_for_plan)."""
    inst = self._agent_instances.get(agent_id)
    if not inst:
        return ""
    synthetic_task = {
        "task_id": f"plan-critique-critic-{agent_id}-{int(time.monotonic()*1000)}",
        "description": critic_prompt,
        "status": "pending",
        "metadata": {
            "plan_critique_critic": "true",   # ← 区别于 plan_critique_plan_only
            "skip_plan_critique": "true",     # 防递归
        },
    }
    # ... rest mirrors _invoke_agent_for_plan
```

### 3. Sidecar critic 处理（新增）

`deploy/agent/agent_server/executor.py` 的 `execute()` 入口已检测 `_is_peer_query` (line 133)。新增 `_is_critic_query` 检测 + `_handle_critic_query` 处理。

critic prompt 已是完整的"评 plan + 找 counterexample"指令（由 `build_critic_prompt` 生成），sidecar 只需直接交给 `_run_claude_code` 跑，cwd 自然 = sidecar 的 `working_dir`。

```python
def _is_critic_query(message):
    if not message or not message.metadata: return False
    return message.metadata.get("plan_critique_critic") == "true"

async def _handle_critic_query(self, prompt, event_queue, task, updater):
    result = await self._run_claude_code(prompt, event_queue, task)
    answer = result.get("output", "") or ""
    msg = new_agent_text_message(answer, task.context_id, task.id)
    await (updater.complete if result.get("success") else updater.failed)(msg)
```

### 4. `_run_plan_critique_for_subtask` 改造

`container_orchestrator.py:404-426`：

```python
# 替换：
# from claude_runner import ClaudeRunner
# critic_runner = ClaudeRunner(sse=sse)

# 为：
from orchestration._plan_critique_a2a import A2ACriticRunner
async def critic_invoker(prompt: str) -> str:
    return await orchestrator_self._invoke_agent_for_critic(
        agent_id=agent_id, critic_prompt=prompt,
    )
critic_runner = A2ACriticRunner(critic_invoker)
```

`run_adversarial_loop` 调用不变（仍传 `critic_runner=critic_runner`，仍传 `cwd=agent_repo_path`）。`cwd` 参数现在被 sidecar critic 忽略（critic 在 sidecar 内 cwd 自动是 `working_dir`），但保留以兼容签名。

### 5. Cross-agent 信息注入

检查 `_plan_critique.py:build_critic_prompt`（line 待查），确认这些字段已传给 critic prompt（不再依赖 critic 自己 read）：
- `passed_reqs_snapshot` ✓ 已有
- `regression_playbook` ✓ 已有
- **`fix_strategy_summary`**: 新加，从 `fix_strategy.json` 摘出当前 subtask 涉及的 repos / contracts / fine deps（不含其他 agent 完整 plan）
- **`contracts_summary`**: 新加，从 `shared/contracts/api_spec.json` 摘出当前 subtask 相关的 endpoint schema（最长 1500 字符）

注入由 orchestrator 在 `_run_plan_critique_for_subtask` 调 `run_adversarial_loop` 之前装填到 `regression_playbook` 末尾或新参数。MVP 选**简单方案**：把 fix_strategy + contracts 摘要追加到 `regression_playbook`，不改 `run_adversarial_loop` 签名。

## 数据流（成功路径）

```
1. orchestrator: collect_passed_reqs + fix_strategy + contracts → critic_prompt
2. orchestrator: A2ACriticRunner.run(critic_prompt)
3. A2ACriticRunner: invoker(critic_prompt)
4. invoker: push synthetic task to sidecar at port 48001 (or 48002)
5. sidecar: detect metadata.plan_critique_critic == "true"
6. sidecar: _handle_critic_query(prompt, ...)
7. sidecar: _run_claude_code(prompt) [cwd = sidecar working_dir]
8. sidecar ClaudeRunner: spawn `claude` subprocess, prose mode, no Edit/Write/Bash
9. sidecar: return result.text via a2a Task.status.message
10. orchestrator invoker: poll taskboard until status=success → return text
11. A2ACriticRunner: wrap text in _A2AResult → run_critic Pass 1 done
12. run_critic Pass 2: anthropic formatter (orchestrator-side) → JSON
13. arbiter: pass / fail / force_pass
14. iter loop until cap=5 or pass
```

## 错误处理

- **sidecar 超时（300s）**: invoker 返回 ""，A2ACriticRunner 返回 rc=-1 → run_critic 视为失败 → 走现有 critic_failed 兜底（counterexamples=[]，arbiter 用 planner self_score）
- **synthetic task push 失败**: invoker 返回 ""，同上
- **sidecar 内 claude subprocess 死掉**: result.success=False，answer="" → updater.failed → invoker 收到空 → 同上
- **递归触发**: synthetic_task.metadata.skip_plan_critique="true" 已防

## 验证方式

### Unit test
- `A2ACriticRunner` mock invoker，验证 `.run()` 返回正确 text/rc
- `_is_critic_query` 检测正确
- `_handle_critic_query` 走 `_run_claude_code` 路径

### 集成 smoke
- 在项目 323 上跑一轮（5 reqs）
- pass 标准：
  1. plan-critique-prose 在 sidecar 容器内（不在 orchestrator）
  2. critic counterexample 不再含 "path 不存在" / "目录是 agent-Agent-..." 类话术
  3. plan-critique 总耗时 < 5 min（vs 当前 30-50 min）
  4. 至少一个 subtask 不走 force_pass（即真有 verdict=pass）
- baseline 对比 v140 round 141：plan-critique entries 1763 → 应降到 < 200

## 兼容性 / 回退

- **HIVECORE_CRITIC_IN_SIDECAR=0** 环境变量回退到 orchestrator-spawn ClaudeRunner（保留旧分支代码 30 天）
- **bundle 热更新**: orchestrator + sidecar 都需要更新（sidecar 有新 handler），bundle 一并打包
- **A2A 协议层不变**：仍走 push_tasks_to_agent + poll，没新增 endpoint

## 性能预期

- **critic LLM call 次数**: 不变（仍按 cap=5 控）
- **每次 call 延迟**: 不变（同 LLM 同 prompt）
- **总耗时**: critic-replan-loop 收敛快了（counterexample 真实可消除），预计 cap 不会跑满 → **从 30-50 min 降到 5-10 min**
- **sidecar 资源占用**: 每个 sidecar 多跑一个 critic ClaudeRunner（短生命周期，与 worker LLM 串行不并发，因 sidecar 单 task 处理）

## 工作量估算

- A2ACriticRunner adapter: 30 行 + 单测 → 1h
- `_invoke_agent_for_critic`: 复制 `_invoke_agent_for_plan` + 改 metadata → 30min
- Sidecar handler: 复制 `_handle_peer_query` 模式 + 检测 → 1h
- `_run_plan_critique_for_subtask` 改造: 替换 4 行 → 15min
- Cross-agent prompt 注入（playbook 追加摘要）: 30min
- 单测: 1h
- Bundle + smoke: 1h

总计 **~5h**。
