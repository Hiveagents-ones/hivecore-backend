# Sidecar 结构性修复 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修复 sidecar 模式的 4 个结构性问题 — SSR 框架选型、端口孤儿进程、agent_error 误报、init task 偷跑

**Architecture:** 4 个独立修复打入同一个 bundle(v42.40)。修改 3 个文件:frontend template、agent executor、orchestrator。每个 fix 可独立验证。

**Tech Stack:** Python (orchestrator + agent executor), shell (fuser/pkill)

---

### Task 1: 禁止 SSR 框架 — code-frontend template

**Files:**
- Modify: `orchestration/agent_templates/code_frontend.py:9-17` (PLAN_GUIDANCE)
- Modify: `orchestration/agent_templates/code_frontend.py:34-41` (CLAUDE_MD 职责段)

- [ ] **Step 1: 在 PLAN_GUIDANCE 末尾追加技术栈约束**

```python
# code_frontend.py — PLAN_GUIDANCE 末尾 (line 16 "先用 mock 数据开发" 之后追加)
PLAN_GUIDANCE = """\
你是前端项目的主要构建者。规划时注意：
- 你的子任务应从项目初始化开始（框架、构建工具、目录结构、路由）
- 如果有设计师 Agent 共享仓库，你先完成组件结构和业务逻辑，
  设计师后续在你的代码上优化样式
- 保持组件文件职责单一，方便其他人修改
- dependencies_on_others: 如果需要后端 API，声明非阻塞依赖（blocking=false），
  先用 mock 数据开发

## 技术栈约束

容器是一次性执行环境，不支持 SSR 长驻服务。
- 必须使用纯客户端 SPA 框架：React + Vite 或 Vue + Vite
- 禁止 Next.js / Nuxt / Remix / SvelteKit 等 SSR/SSG 框架
- 原因：SSR 需要 Node 服务端渲染，容器没有 process manager，
  pages router 和 app router 共存会导致 build 失败
"""
```

- [ ] **Step 2: 在 CLAUDE_MD 的职责段前插入框架约束**

在 `## 你的职责` 之前插入:

```python
# code_frontend.py — CLAUDE_MD, line 34 "## 你的职责" 前
## ⚠️ 框架约束（硬性规则）

容器是一次性执行环境，禁止使用 SSR 框架。
- ✅ 允许：React + Vite、Vue + Vite
- ❌ 禁止：Next.js、Nuxt、Remix、SvelteKit
- 原因：容器没有 process manager，SSR 长驻服务不可靠
```

- [ ] **Step 3: 语法检查**

Run: `python3 -c "import ast; ast.parse(open('orchestration/agent_templates/code_frontend.py').read()); print('OK')"`

Expected: `OK`

- [ ] **Step 4: Commit**

```bash
git add orchestration/agent_templates/code_frontend.py
git commit -m "feat(template): 禁止 SSR 框架(Next.js/Nuxt)，强制 React+Vite SPA"
```

---

### Task 2: Board task 间进程清理

**Files:**
- Modify: `deploy/agent/agent_server/executor.py:567-571` (board loop task 完成处)

- [ ] **Step 1: 添加 `_cleanup_between_tasks` 方法**

在 `HiveCoreAgentExecutor` class 中(约 line 660 `_wait_for_wake` 前)添加:

```python
async def _cleanup_between_tasks(self) -> None:
    """Kill orphan background servers between board tasks.

    Claude Code runs may leave background servers (nohup uvicorn,
    npm run dev, etc.) that occupy ports needed by the next task.
    """
    import subprocess

    for port in [3000, 3050, 5173, 8000, 8080, 9000]:
        try:
            subprocess.run(
                ["fuser", "-k", f"{port}/tcp"],
                capture_output=True, timeout=5,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
    for pattern in ["app.main:app", "app/main.py", "next dev", "npm run dev"]:
        try:
            subprocess.run(
                ["pkill", "-f", pattern],
                capture_output=True, timeout=5,
            )
        except (subprocess.TimeoutExpired, FileNotFoundError):
            pass
    logger.info("[%s] Cleanup: killed orphan processes on dev ports", self.role)
```

- [ ] **Step 2: 在 board loop 的 task 完成后调用清理**

在 `executor.py` line 571 (`board.fail_task(...)`) 之后,line 573 (`# Emit per-task artifact`) 之前插入:

```python
            # Clean up orphan background servers before next task
            await self._cleanup_between_tasks()
```

- [ ] **Step 3: 语法检查**

Run: `python3 -c "import ast; ast.parse(open('deploy/agent/agent_server/executor.py').read()); print('OK')"`

Expected: `OK`

- [ ] **Step 4: Commit**

```bash
git add deploy/agent/agent_server/executor.py
git commit -m "fix(executor): kill orphan background servers between board tasks"
```

---

### Task 3: agent_error 误报 — Agent 端 error_type

**Files:**
- Modify: `deploy/agent/agent_server/executor.py:1100-1115` (_run_claude_code 返回值)
- Modify: `deploy/agent/agent_server/executor.py:567-571` (board loop 失败分类)

- [ ] **Step 1: 给 _run_claude_code 的两个 return 路径添加 error_type**

在 `executor.py` line 1100-1106(loop_detected 分支):

```python
            if result.loop_detected:
                return {
                    "success": False,
                    "output": result.text,
                    "error": f"Loop detected: {result.loop_reason}",
                    "usage": usage_data,
                    "error_type": "loop",
                }
```

在 line 1108-1115(正常返回):

```python
            return {
                "success": result.success,
                "output": result.text,
                "error": "" if result.success else (
                    f"CLI exited with rc={result.return_code}"
                ),
                "usage": usage_data,
                "error_type": (
                    None if result.success
                    else "idle_timeout" if result.idle_timeout
                    else "exit_error"
                ),
            }
```

在 line 1117-1124(exception 分支):

```python
        except Exception as exc:
            logger.exception("[%s] Claude Code execution error", self.role)
            return {
                "success": False,
                "output": "",
                "error": str(exc),
                "usage": {},
                "error_type": "exception",
            }
```

- [ ] **Step 2: 修改 board loop 中的失败分类**

将 executor.py line 567-571 从:

```python
            if success:
                board.complete_task(tid, result["output"][:500])
            else:
                board.fail_task(tid, result.get("error", "")[:500])
```

改为:

```python
            if success:
                board.complete_task(tid, result["output"][:500])
            elif result.get("error_type") in ("loop", "idle_timeout"):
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

- [ ] **Step 3: 语法检查**

Run: `python3 -c "import ast; ast.parse(open('deploy/agent/agent_server/executor.py').read()); print('OK')"`

Expected: `OK`

- [ ] **Step 4: Commit**

```bash
git add deploy/agent/agent_server/executor.py
git commit -m "fix(executor): circuit breaker/idle timeout 不标记为 FAILED"
```

---

### Task 4: agent_error 误报 — Orchestrator 端短路修复

**Files:**
- Modify: `orchestration/container_orchestrator.py:~1333` (output["error"] 短路)

- [ ] **Step 1: 确认 v42.40 本地修复已就位**

读取 container_orchestrator.py 约 line 1333,确认已改为:

```python
            if output["task_results"]:
                explicit_failures = [
                    r for r in output["task_results"]
                    if r.get("success") is False
                ]
                if (
                    len(explicit_failures) == 0
                    and len(output["task_results"]) > 0
                ):
                    output["success"] = True
                    output["error"] = ""
```

如果不是这段代码,按上述内容替换。

- [ ] **Step 2: 语法检查**

Run: `python3 -c "import ast; ast.parse(open('orchestration/container_orchestrator.py').read()); print('OK')"`

Expected: `OK`

- [ ] **Step 3: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "fix(orchestrator): 基于 task_results 重算 success，不被 output.error 短路"
```

---

### Task 5: Plan 粒度约束

**Files:**
- Modify: `orchestration/container_orchestrator.py:~8525` (_agent_plan prompt 规则列表)
- Modify: `orchestration/container_orchestrator.py:~8730` (plan 解析粒度检查)

- [ ] **Step 1: 在 _agent_plan prompt 的规则列表追加粒度约束**

找到 `_scaffold_hint +` 与 `"- 最后一个子任务必须是自验证：\n"` 之间,插入:

```python
                "- **粒度约束**：\n"
                "  - 第一个子任务仅限：创建项目骨架"
                "（构建工具配置、目录结构、空入口文件）\n"
                "  - 禁止在第一个子任务中实现业务逻辑、"
                "创建模型、编写路由\n"
                "  - 每个子任务涉及的文件不超过 8 个。"
                "超过请拆成多个子任务\n"
                "  - 每个子任务应有明确的、可独立验证的交付物\n"
```

- [ ] **Step 2: 在 plan 解析处添加粒度 warning**

在 `agent_plans_data[aid] = plan_data` 赋值之后(约 line 8732),`logger.info("[Consensus] %s (%s) plan:` 之前,插入:

```python
            first_st = plan_data["subtasks"][0] if plan_data["subtasks"] else None
            if first_st:
                _first_files = first_st.get("files", [])
                if len(_first_files) > 10:
                    logger.warning(
                        "[Plan] %s first subtask has %d files (>10), "
                        "likely too coarse — init task may bleed",
                        aid, len(_first_files),
                    )
```

- [ ] **Step 3: 语法检查**

Run: `python3 -c "import ast; ast.parse(open('orchestration/container_orchestrator.py').read()); print('OK')"`

Expected: `OK`

- [ ] **Step 4: Commit**

```bash
git add orchestration/container_orchestrator.py
git commit -m "feat(consensus): plan 粒度约束 — 限制 init task 范围 + 文件数检查"
```

---

### Task 6: Build + Deploy v42.40

**Files:**
- All changes from Task 1-5

- [ ] **Step 1: 全量语法检查**

```bash
python3 -c "import ast; ast.parse(open('orchestration/container_orchestrator.py').read()); print('orchestrator OK')"
python3 -c "import ast; ast.parse(open('orchestration/agent_templates/code_frontend.py').read()); print('template OK')"
python3 -c "import ast; ast.parse(open('deploy/agent/agent_server/executor.py').read()); print('executor OK')"
```

Expected: 3 个 OK

- [ ] **Step 2: 同步到服务器 + build v42.40**

```bash
rsync -az -e "ssh -i ~/.ssh/aliyun-hivecore.pem" \
  /Users/prayer/yiju/backend/orchestration/container_orchestrator.py \
  root@<REDACTED_SERVER_IP>:/opt/hivecore-backend/orchestration/container_orchestrator.py

rsync -az -e "ssh -i ~/.ssh/aliyun-hivecore.pem" \
  /Users/prayer/yiju/backend/orchestration/agent_templates/code_frontend.py \
  root@<REDACTED_SERVER_IP>:/opt/hivecore-backend/orchestration/agent_templates/code_frontend.py

ssh -i ~/.ssh/aliyun-hivecore.pem root@<REDACTED_SERVER_IP> \
  "cd /opt/hivecore-backend && bash deploy/orchestrator/push_code.sh v42.40"
```

- [ ] **Step 3: Upload to OSS + update env**

```bash
ssh -i ~/.ssh/aliyun-hivecore.pem root@<REDACTED_SERVER_IP> "
  cd /opt/hivecore-backend && source activate_env.sh &&
  python3 -c \"
import django, os
os.environ.setdefault('DJANGO_SETTINGS_MODULE','backend.settings')
django.setup()
import oss2
from django.conf import settings
auth = oss2.Auth(settings.OSS_ACCESS_KEY_ID, settings.OSS_ACCESS_KEY_SECRET)
bucket = oss2.Bucket(auth, 'https://oss-cn-hangzhou.aliyuncs.com', 'pro-hive')
bucket.put_object_from_file('code-bundles/orchestrator-v42.40.tar.gz', '/tmp/orchestrator-v42.40.tar.gz')
print('uploaded')
\" &&
  sed -i 's|v42.39|v42.40|' .env activate_env.sh &&
  systemctl restart hivecore-celery-exec.service hivecore-celery.service
"
```

- [ ] **Step 4: 验证 bundle 包含 executor.py 变更**

```bash
ssh -i ~/.ssh/aliyun-hivecore.pem root@<REDACTED_SERVER_IP> \
  "tar tzf /tmp/orchestrator-v42.40.tar.gz | grep -E 'executor|code_frontend'"
```

Expected: 应看到 `agent/agent_server/executor.py` 和 `orchestrator/orchestration/agent_templates/code_frontend.py`
