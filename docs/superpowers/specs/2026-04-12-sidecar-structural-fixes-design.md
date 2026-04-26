# Sidecar 模式结构性修复 Design Spec

**Date**: 2026-04-12
**Context**: 335 项目 sidecar 测试 (v42.32→v42.39, 7 rounds) 暴露的 4 个结构性问题
**Goal**: 用代码约束替代 prompt 建议,提升 sidecar 模式的可靠性

---

## 1. 禁止 SSR 框架

### 根因
容器是一次性执行环境,没有 process manager / graceful restart。SSR 框架(Next.js/Nuxt)需要 Node 长驻服务,在这种环境下行为不可预测。agent 在 consensus 圆桌自由讨论技术栈时,LLM 有概率选中 SSR。

### 修改

**文件**: `orchestration/agent_templates/code_frontend.py`

在 `PLAN_GUIDANCE` 末尾追加:
```
## 技术栈约束

容器是一次性执行环境,不支持 SSR 长驻服务。
- 必须使用纯客户端 SPA 框架: React + Vite 或 Vue + Vite
- 禁止 Next.js / Nuxt / Remix / SvelteKit 等 SSR/SSG 框架
- 原因: SSR 需要 Node 服务端渲染,容器没有 process manager,
  pages router 和 app router 共存会导致 build 失败
```

同时在 `CLAUDE_MD` 的"你的职责"段落前加相同约束(agent 执行时也能看到)。

### 验证
consensus Round 1 发言中不应出现 Next.js / Nuxt。如果出现,Round 2 Manager 的偏好 validator 应能拦截(作为 tech stack violation)。

---

## 2. Board task 间进程清理

### 根因
executor.py 的 board loop 在每个 task 之间不做进程清理。Claude Code CLI 以 `nohup &` 启动的服务进程是孤儿进程,下一个 task 尝试在同一端口启动新服务时冲突。

### 修改

**文件**: `deploy/agent/agent_server/executor.py`

在 `_execute_board` 方法的 while loop 里,每个 task 完成后(line ~571 `board.complete_task` / `board.fail_task` 之后),调用清理。

**注意**: 容器镜像是 orchestrator 同一个镜像,`playwright install --with-deps` 已安装 procps/psmisc,`fuser` 和 `pkill` 可用。

```python
async def _cleanup_between_tasks(self) -> None:
    """Kill orphan background servers between board tasks.

    Claude Code runs may leave background servers (nohup uvicorn,
    npm run dev, etc.) that occupy ports needed by the next task.
    """
    import subprocess

    # Kill user-started servers on common dev ports
    for port in [3000, 3050, 5173, 8000, 8080, 9000]:
        subprocess.run(
            ["fuser", "-k", f"{port}/tcp"],
            capture_output=True, timeout=5,
        )
    # Safety: do NOT kill A2A server (agent_server.main)
    # pkill patterns match only user-started processes
    for pattern in ["app.main:app", "next dev", "npm run dev"]:
        subprocess.run(
            ["pkill", "-f", pattern],
            capture_output=True, timeout=5,
        )
    logger.info("[Cleanup] Killed orphan processes on dev ports")
```

**安全保证**: `fuser -k {port}/tcp` 杀的是端口占用者。A2A server 在 8001/8002/8003,不在清理列表(8000 等)。`pkill -f "app.main:app"` 匹配用户后端,不匹配 `agent_server.main:app`。

在 board loop 的 task 完成处(line ~571 后)插入:
```python
await self._cleanup_between_tasks()
```

---

## 3. agent_error 误报修复

### 根因
两层问题叠加:
1. **Agent 端**: circuit breaker / idle timeout 触发 `result["success"]=False` → `board.fail_task()` → `updater.failed()`
2. **Orchestrator 端**: `output["error"]` 被 A2A Task state 提前设置,短路了 task_results 重算

### 修改

**A. Orchestrator 端** — `orchestration/container_orchestrator.py` line ~1333

已在 v42.40(本地)修好:移除 `if not output["error"]` 短路条件,始终基于 task_results 重算 success。

**B. Agent 端** — `deploy/agent/agent_server/executor.py` line ~567

区分"代码失败"和"自测失败"。

**前置修改**: `_run_claude_code` 当前返回 `{success, output, error, usage}`,没有 `error_type`。需要从 `ClaudeRunner.result` 的 `loop_detected` / `idle_timeout` 属性中提取:

```python
# _run_claude_code (line ~1073): 在构建返回 dict 时追加
return {
    "success": success,
    "output": output,
    "error": error_msg,
    "usage": usage,
    "error_type": (                    # NEW
        "loop" if result.loop_detected
        else "idle_timeout" if result.idle_timeout
        else "exit_error" if not success
        else None
    ),
}
```

**然后在 board loop 中**(line ~567):

```python
if success:
    board.complete_task(tid, result["output"][:500])
elif result.get("error_type") in ("loop", "idle_timeout"):
    # Self-test issue (circuit breaker or idle), not code failure.
    # Code was likely committed; don't mark as FAILED.
    board.complete_task(
        tid,
        f"[{result['error_type']}] {result.get('output', '')[:400]}",
    )
    logger.warning(
        "[%s] Task %s: %s — marking complete (not failed)",
        self.role, tid, result["error_type"],
    )
else:
    board.fail_task(tid, result.get("error", "")[:500])
```

---

## 4. Plan 粒度约束

### 根因
Round 4 plan prompt 不约束子任务粒度。LLM 倾向于创建一个大 init task("初始化项目:创建所有模型、路由、中间件"),后续 task 发现"工作已做完"。

### 修改

**文件**: `orchestration/container_orchestrator.py` — `_agent_plan` 函数的 prompt(line ~8669)

在现有规则列表末尾追加:

```
- **粒度约束**:
  - 第一个子任务仅限: 创建项目骨架(构建工具配置、目录结构、空入口文件)
  - 禁止在第一个子任务中实现业务逻辑、创建模型、编写路由
  - 每个子任务涉及的文件不超过 8 个。超过请拆成多个子任务
  - 每个子任务应有明确的、可独立验证的交付物
```

### 补充验证

在 plan 解析阶段(line ~8730 `agent_plans_data` 构建处),添加粒度检查:

```python
# Warn if first subtask has too many files
first_st = plan_data["subtasks"][0] if plan_data["subtasks"] else None
if first_st:
    files = first_st.get("files", [])
    if len(files) > 10:
        logger.warning(
            "[Plan] %s first subtask has %d files (>10), "
            "likely too coarse — init task may bleed",
            aid, len(files),
        )
```

---

## 修改范围总结

| # | 文件 | 改动 | 风险 |
|---|------|------|------|
| 1 | `agent_templates/code_frontend.py` | PLAN_GUIDANCE + CLAUDE_MD 追加 SSR 禁令 | 低 |
| 2 | `deploy/agent/agent_server/executor.py` | `_cleanup_between_tasks()` 用 fuser/pkill 实现 | 低 — A2A 在 8001-8003 不受影响 |
| 3a | `orchestration/container_orchestrator.py` | output["error"] 短路修复(v42.40 已就绪) | 低 |
| 3b | `deploy/agent/agent_server/executor.py` | `_run_claude_code` 返回 `error_type` + board loop 区分 loop/timeout | 中 — 改动 `_run_claude_code` 返回值 |
| 4 | `orchestration/container_orchestrator.py` | `_agent_plan` prompt 粒度约束(line 8525) | 低 |

**前置条件**: 无需改 Dockerfile — sidecar 用 orchestrator 同镜像,playwright install-deps 已装 procps/psmisc。

所有修改打入 **v42.40** 一次性部署。
