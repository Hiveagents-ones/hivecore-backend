# v109 — v108 未闭环三件套 Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 修 v108 架构 ship 后留下的 3 处漏洞：backend agent 缺自验证硬约束（A）、R5.5 cowrite 后 push 权限不同步（B）、v108.1 stash 无消费端（E）。

**Architecture:** 三个独立但小范围的改动。A 改 agent prompt 字符串；B 在 R5.5 apply revised plan 之后调用新的 `_grant_repos_for_plan` helper；E 给 acceptance 的 scoring_prompt + base_req_prompt 各拼接一段 hint block，并在 acceptance 完成后清空 stash。

**Tech Stack:** Python 3.11, pytest, DashScope / Anthropic SDK（已有）。

**Spec:** `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-20-hivecore-v109-v108-followthrough-design.md`

---

## File Structure

| File | 改动 | Task |
|---|---|---|
| `orchestration/agent_templates/code_backend.py` | CLAUDE_MD 新增"交付前硬门槛"段 | A |
| `tests/code_backend_selfverify_prompt_test.py` | 新建（4 个断言 test） | A |
| `orchestration/workspace_manager.py` | 新 public 方法 `grant_repo_access` | B |
| `orchestration/container_orchestrator.py` | 新 module-level helper `_grant_repos_for_plan` + R5.5 call site | B |
| `tests/r55_repo_access_sync_test.py` | 新建（6 个 test） | B |
| `orchestration/_acceptance.py` | 新 module-level helper `_format_precheck_hints` + 两处 prompt 注入 + 末尾清空 stash | E |
| `tests/acceptance_precheck_hints_test.py` | 新建（6 个 test） | E |

---

## Task A: code-backend CLAUDE_MD 加「路由逐条 curl 自验证」硬约束

**Files:**
- Modify: `orchestration/agent_templates/code_backend.py`（`CLAUDE_MD` 常量，行 25-72）
- Test: `tests/code_backend_selfverify_prompt_test.py`

- [ ] **Step 1: 写 4 个 failing test**

创建 `tests/code_backend_selfverify_prompt_test.py`：

```python
"""v109 A — unit tests for code-backend CLAUDE_MD self-verify hard gate."""

from orchestration.agent_templates.code_backend import CLAUDE_MD


def test_claude_md_contains_self_verify_section():
    """CLAUDE_MD must instruct backend agent to self-verify every
    contract path via curl."""
    assert "路由逐条自验证" in CLAUDE_MD, (
        "missing hard-gate heading"
    )
    assert "api_spec.json" in CLAUDE_MD, (
        "must reference the contract file agent should scan"
    )


def test_claude_md_contains_curl_loop():
    """Self-verify must be a concrete jq+curl loop the agent can run."""
    assert "jq" in CLAUDE_MD
    assert ".paths[]" in CLAUDE_MD or ".paths[].path" in CLAUDE_MD
    assert "http_code" in CLAUDE_MD


def test_claude_md_warns_about_404_5xx():
    """Agent must know that both 404 (not registered) and 5xx
    (handler error) count as failures to fix before delivery."""
    assert "404" in CLAUDE_MD
    assert "5xx" in CLAUDE_MD or "500" in CLAUDE_MD


def test_claude_md_rejects_trust_frontend_trigger():
    """Agent must NOT wait for frontend fetch to discover missing
    routes — self-verify is the delivery bar."""
    assert (
        "不要依赖前端 fetch" in CLAUDE_MD
        or "前端 fetch 触发" in CLAUDE_MD
    )
```

- [ ] **Step 2: 跑 test 验证 4 个全 fail**

Run: `cd /Users/prayer/yiju/backend && pytest tests/code_backend_selfverify_prompt_test.py -v`

Expected: 4 fail（当前 CLAUDE_MD 不含任何上述字符串）

- [ ] **Step 3: 改 `code_backend.py` CLAUDE_MD**

打开 `orchestration/agent_templates/code_backend.py`。当前 CLAUDE_MD 的 `## 工作方式` 内含 `### 启动检查清单` (行 44-47) 和 `### 交付标准` (行 49-52)。**在 `### 启动检查清单` 和 `### 交付标准` 之间插入新 section `### 交付前硬门槛（违反视为未完成）`**。

定位字符串（修改前）：

```python
CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，职能模板：**code-backend**。

## 你的职责

你负责**后端服务的完整实现**：
- 项目初始化（框架选型、依赖安装、目录结构）
- 数据模型设计和数据库操作
- RESTful API 端点实现
- 业务逻辑和数据验证
- 服务启动和健康检查端点

## 工作方式

你是后端仓库的**构建者**。从项目初始化开始，搭建完整的后端服务。

### 启动检查清单
1. 读 `/workspace/shared/contracts/` 了解前端需要的 API 格式
2. 如果有队友的 API 契约，严格按照约定的路径和字段实现
3. 没有契约时，自行设计合理的 RESTful 接口，实现后写入 contracts

### 交付标准
```

替换为：

```python
CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，职能模板：**code-backend**。

## 你的职责

你负责**后端服务的完整实现**：
- 项目初始化（框架选型、依赖安装、目录结构）
- 数据模型设计和数据库操作
- RESTful API 端点实现
- 业务逻辑和数据验证
- 服务启动和健康检查端点

## 工作方式

你是后端仓库的**构建者**。从项目初始化开始，搭建完整的后端服务。

### 启动检查清单
1. 读 `/workspace/shared/contracts/` 了解前端需要的 API 格式
2. 如果有队友的 API 契约，严格按照约定的路径和字段实现
3. 没有契约时，自行设计合理的 RESTful 接口，实现后写入 contracts

### 交付前硬门槛（违反视为未完成）

**路由逐条自验证**——在宣告 subtask 完成前必须做：

1. `svc-start backend $MY_SERVICE_PORT <cwd> <cmd> --port $MY_SERVICE_PORT`
2. 扫 `/workspace/shared/contracts/api_spec.json` 的 paths，每条 curl：
   ```bash
   for p in $(jq -r '.paths[].path' /workspace/shared/contracts/api_spec.json); do
     rc=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:$MY_SERVICE_PORT$p)
     echo "$p → $rc"
     [ "$rc" = "404" ] && echo "FAIL: 路由未注册 $p"
     [ "${rc:0:1}" = "5" ] && echo "FAIL: 5xx handler error $p"
   done
   ```
3. 任何 404 / 5xx → grep `app.use` / `router.get` 补注册 / 修 handler → 重跑 curl，直到全 2xx 或明确业务 4xx（而非 5xx）
4. **不要依赖前端 fetch 触发才发现路由缺漏** —— 那是 PreCheck 的兜底，不是你的交付标准

### 交付标准
```

（注意保留原有 `### 交付标准` 这一行不变，后续 "- 所有 API 端点可用..." 等行不动。）

- [ ] **Step 4: 跑 test 验证全 pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/code_backend_selfverify_prompt_test.py -v`

Expected: 4 pass

- [ ] **Step 5: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/agent_templates/code_backend.py tests/code_backend_selfverify_prompt_test.py
git commit -m "feat(v109-A): add hard self-verify gate to code-backend CLAUDE_MD

v108.0-v108.1 smoke showed backend agent delivers without scanning
contracts — routes returned 404/500 only surfaced at PreCheck.
Add a delivery hard-gate that requires the agent to curl every path
in api_spec.json and fix any 404/5xx before claiming a subtask done."
```

---

## Task B: R5.5 revised plans 后同步 push 权限

**Files:**
- Modify: `orchestration/workspace_manager.py`（在 `_update_repo_access` 后新增 public wrapper `grant_repo_access`）
- Modify: `orchestration/container_orchestrator.py`（新 module-level helper `_grant_repos_for_plan` + R5.5 循环内 call site，行 11415 附近）
- Test: `tests/r55_repo_access_sync_test.py`

- [ ] **Step 1: 写 6 个 failing test**

创建 `tests/r55_repo_access_sync_test.py`：

```python
"""v109 B — unit tests for R5.5 grant_repo_access sync helper."""

from unittest.mock import MagicMock

from orchestration.container_orchestrator import _grant_repos_for_plan
from orchestration.workspace_manager import WorkspaceManager


def _mock_workspace():
    ws = MagicMock()
    ws.grant_repo_access = MagicMock()
    return ws


def test_grant_parses_repo_prefix():
    """Files under frontend/ should trigger grant_repo_access('frontend', ...)."""
    ws = _mock_workspace()
    _grant_repos_for_plan(
        ws, "Agent-1", ["frontend/src/x.css", "frontend/src/y.tsx"],
    )
    ws.grant_repo_access.assert_called_once_with("frontend", "Agent-1")


def test_grant_dedupes_multi_files_per_repo():
    """10 files all under frontend/ should produce exactly 1 call."""
    ws = _mock_workspace()
    _grant_repos_for_plan(
        ws, "Agent-1",
        [f"frontend/src/file-{i}.tsx" for i in range(10)],
    )
    assert ws.grant_repo_access.call_count == 1
    ws.grant_repo_access.assert_called_with("frontend", "Agent-1")


def test_grant_multi_repo_plan():
    """Files split across frontend/ and backend/ should produce 2 calls."""
    ws = _mock_workspace()
    _grant_repos_for_plan(
        ws, "Agent-2",
        ["frontend/x.tsx", "backend/y.py", "backend/z.py"],
    )
    calls = {c.args for c in ws.grant_repo_access.call_args_list}
    assert calls == {
        ("frontend", "Agent-2"),
        ("backend", "Agent-2"),
    }, f"unexpected calls: {calls}"


def test_grant_skips_paths_without_slash():
    """Top-level files (no repo prefix) should be ignored."""
    ws = _mock_workspace()
    _grant_repos_for_plan(ws, "Agent-3", ["README.md", "LICENSE"])
    ws.grant_repo_access.assert_not_called()


def test_grant_skips_empty_list():
    """Empty estimated_files → no-op."""
    ws = _mock_workspace()
    _grant_repos_for_plan(ws, "Agent-4", [])
    ws.grant_repo_access.assert_not_called()


def test_grant_repo_access_public_wrapper_exists():
    """WorkspaceManager must expose grant_repo_access as a public API
    so ContainerOrchestrator can call it without reaching into _update_repo_access."""
    assert hasattr(WorkspaceManager, "grant_repo_access")
    assert callable(getattr(WorkspaceManager, "grant_repo_access"))
```

- [ ] **Step 2: 跑 test 验证全 fail**

Run: `cd /Users/prayer/yiju/backend && pytest tests/r55_repo_access_sync_test.py -v`

Expected: 6 fail — `_grant_repos_for_plan` and `WorkspaceManager.grant_repo_access` don't exist yet.

- [ ] **Step 3: 在 `workspace_manager.py` 加 public `grant_repo_access`**

打开 `orchestration/workspace_manager.py`，在 `_update_repo_access` 方法结束（行 335，现有 `existing.add(agent_id) ... f.write(...)` 块之后）的下一行**追加**新方法：

```python
    def grant_repo_access(
        self, repo_name: str, agent_id: str,
    ) -> None:
        """Public wrapper: add ``agent_id`` to the repo's
        ``allowed_agents`` list so its push won't be rejected by the
        pre-receive hook.

        Used by v109 R5.5 cowrite sync to grant push permission when
        a revised plan reassigns files across agents post-clone.
        Silent no-op if the repo is unknown.
        """
        self._update_repo_access(repo_name, agent_id)
```

- [ ] **Step 4: 在 `container_orchestrator.py` 加 `_grant_repos_for_plan` module-level helper**

打开 `orchestration/container_orchestrator.py`。在 module-level helper `_inject_integration_verify_subtask` 函数定义结束（大约行 299-300，其 `return {**plan, "subtasks": new_subtasks}` 之后的空行处）之后**追加**新函数：

```python
def _grant_repos_for_plan(
    workspace: object,
    agent_id: str,
    estimated_files: list,
) -> None:
    """After R5.5 revises a plan, ensure the agent can push to every
    repo whose files it now touches.

    v108.0 smoke log showed ``agent-335-3-dd324a@localhost not
    authorized for this repo`` — R5.5 reassigned css to the UI
    designer but ``allowed_agents`` was only populated at clone time
    via ``_update_repo_access`` inside ``create_agent_clone``.

    Args:
        workspace (``object``):
            WorkspaceManager instance.  Must expose
            ``grant_repo_access(repo_name, agent_id)``.
        agent_id (``str``):
            Agent to grant push access for.
        estimated_files (``list``):
            Workspace-relative paths from the revised plan.  The first
            path component is treated as the repo name.  Non-string /
            no-slash entries are skipped silently.
    """
    if not estimated_files:
        return
    repos: set[str] = set()
    for path in estimated_files:
        if isinstance(path, str) and "/" in path:
            repos.add(path.split("/", 1)[0])
    for repo in sorted(repos):
        if hasattr(workspace, "grant_repo_access"):
            workspace.grant_repo_access(repo, agent_id)
            logger.info(
                "[R5.5 access] granted %s push to %s",
                agent_id, repo,
            )
```

- [ ] **Step 5: 跑 test 验证全 pass（helper + wrapper 层）**

Run: `cd /Users/prayer/yiju/backend && pytest tests/r55_repo_access_sync_test.py -v`

Expected: 6 pass

- [ ] **Step 6: 在 R5.5 revised plans 循环加 call site**

打开 `orchestration/container_orchestrator.py`，定位到 R5.5 apply revised plans 循环（行 11380-11430 区域）。**精确**找到：

```python
                        if clean:
                            agent_plans_data[_aid]["subtasks"] = clean
                            if _revised.get("estimated_files"):
                                agent_plans_data[_aid][
                                    "estimated_files"
                                ] = _revised["estimated_files"]
                            revised_count += 1
                            logger.info(
                                "[Consensus R5.5] %s revised: %s "
```

在 `revised_count += 1` 这一行**之后**插入新的 4 行（保持其所在缩进层级，与 `revised_count += 1` 相同）：

```python
                            revised_count += 1
                            # v109 B: sync push permission to the
                            # agent's new file set so pre-receive
                            # won't REJECT the next push.
                            _grant_repos_for_plan(
                                self.workspace, _aid,
                                _revised.get("estimated_files") or [],
                            )
                            logger.info(
                                "[Consensus R5.5] %s revised: %s "
```

（后续 `logger.info(...)` 等行不动）

- [ ] **Step 7: 跑全量测试验证无退化**

Run: `cd /Users/prayer/yiju/backend && pytest tests/r55_repo_access_sync_test.py tests/precheck_drift_nonblocking_test.py tests/precheck_api_errors_nonblocking_test.py tests/micro_fix_contract_test.py tests/integration_verify_inject_test.py -v`

Expected: 全 pass（B 不影响其他 v108 测试）

- [ ] **Step 8: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/container_orchestrator.py orchestration/workspace_manager.py tests/r55_repo_access_sync_test.py
git commit -m "feat(v109-B): sync grant_repo_access after R5.5 cowrite revisions

v108.0 smoke had UI designer Agent-335-3 push REJECTED 3/3 attempts
after R5.5 reassigned CSS files to the design role. Root cause:
_update_repo_access was only called inside create_agent_clone, but
R5.5 revises plans post-clone.

Add public grant_repo_access wrapper on WorkspaceManager, plus a
module-level _grant_repos_for_plan helper that parses repo prefixes
from estimated_files and calls grant_repo_access for each. Invoke
from the R5.5 apply-revised-plans loop."
```

---

## Task E: LLM Acceptance prompt 注入 PreCheck hints

**Files:**
- Modify: `orchestration/_acceptance.py`（module-level helper `_format_precheck_hints` + 两处 prompt 注入 + acceptance 完成后清空 stash）
- Test: `tests/acceptance_precheck_hints_test.py`

- [ ] **Step 1: 写 6 个 failing test**

创建 `tests/acceptance_precheck_hints_test.py`：

```python
"""v109 E — unit tests for PreCheck hints injection into acceptance prompts."""

from orchestration._acceptance import _format_precheck_hints


def test_empty_hints_returns_empty_string():
    """Both stashes empty → no block appended to prompts."""
    assert _format_precheck_hints([], []) == ""
    assert _format_precheck_hints(None, None) == ""


def test_drift_only_appended():
    """Drift entries render under a heading; each message is present."""
    drift = [
        {"message": "frontend calls /api/v1/downloads but not declared"},
        {"message": "frontend calls /api/v1/installs but not declared"},
        {"message": "frontend calls /api/v1/shares but not declared"},
    ]
    block = _format_precheck_hints(drift, [])
    assert "contract drift" in block or "未声明" in block
    for d in drift:
        assert d["message"] in block


def test_api_errors_only_appended():
    """api_unreachable entries render under a heading; message present."""
    api_errs = [
        {"message": "API GET /api/v1/foo 在 backend:8080 返回错误"},
    ]
    block = _format_precheck_hints([], api_errs)
    assert "api_unreachable" in block or "路由返回错误" in block
    assert api_errs[0]["message"] in block


def test_both_appended_with_cap_20():
    """Cap each list at 20 entries to protect LLM context size."""
    drift = [{"message": f"drift-{i}"} for i in range(25)]
    api_errs = [{"message": f"err-{i}"} for i in range(25)]
    block = _format_precheck_hints(drift, api_errs)
    assert block.count("drift-") == 20, (
        f"expected 20 drift lines, got {block.count('drift-')}"
    )
    assert block.count("err-") == 20, (
        f"expected 20 err lines, got {block.count('err-')}"
    )


def test_hint_block_has_scoring_directive():
    """Block must tell the LLM to dock points and emit action_items."""
    drift = [{"message": "x"}]
    block = _format_precheck_hints(drift, [])
    assert "扣分" in block
    assert "action_items" in block


def test_format_helper_accepts_missing_message_key():
    """Graceful fallback when entry has no 'message' key."""
    # entry without "message" should not crash; helper stringifies it
    block = _format_precheck_hints(
        [{"type": "contract_drift", "path": "/api/foo"}], [],
    )
    assert block  # non-empty
    # Either the dict is str()'d or something representative is there
    assert "/api/foo" in block or "contract_drift" in block
```

- [ ] **Step 2: 跑 test 验证 6 个全 fail**

Run: `cd /Users/prayer/yiju/backend && pytest tests/acceptance_precheck_hints_test.py -v`

Expected: 6 fail — `_format_precheck_hints` 不存在。

- [ ] **Step 3: 在 `_acceptance.py` 加 module-level helper**

打开 `orchestration/_acceptance.py`。滚到文件顶部 imports 下方（找一个合适的 module-level 位置，例如 `_MAX_REQ_FIELD_RETRIES` 常量定义之后，或者 `_missing_required_req_fields` 之前）。**追加**：

```python
def _format_precheck_hints(
    drift: list | None,
    api_errs: list | None,
) -> str:
    """Build a prompt-appendable block from v108 T3 drift stash and
    v108.1 api_unreachable stash.

    Returns empty string when both inputs are empty or None. Caps each
    list at 20 entries to avoid blowing the LLM context window when
    PreCheck surfaces many signals.

    Args:
        drift (``list | None``):
            ``self._pending_precheck_drift`` from the orchestrator —
            each entry is a dict with at least a ``message`` key.
        api_errs (``list | None``):
            ``self._pending_precheck_api_errors`` — same shape as drift.

    Returns:
        ``str``:
            Appendable Chinese block ready to concatenate to the LLM
            scoring prompt, or ``""`` if there's nothing to add.
    """
    drift = drift or []
    api_errs = api_errs or []
    if not drift and not api_errs:
        return ""
    lines: list[str] = ["", "## PreCheck 已知信号（评分时请参考）"]
    if drift:
        lines.append("### 前端 fetch 未声明（contract drift）:")
        for d in drift[:20]:
            msg = (
                d.get("message") if isinstance(d, dict) else None
            ) or str(d)
            lines.append(f"- {msg}")
    if api_errs:
        lines.append("### 后端路由返回错误（api_unreachable）:")
        for e in api_errs[:20]:
            msg = (
                e.get("message") if isinstance(e, dict) else None
            ) or str(e)
            lines.append(f"- {msg}")
    lines.append("")
    lines.append(
        "这些不是环境问题，是 code 层问题；在 per_requirement "
        "评分时把相关 requirement 扣分并写入 action_items。",
    )
    return "\n".join(lines)
```

- [ ] **Step 4: 跑 test 验证 6 个全 pass**

Run: `cd /Users/prayer/yiju/backend && pytest tests/acceptance_precheck_hints_test.py -v`

Expected: 6 pass

- [ ] **Step 5: 注入 `scoring_prompt`（行 3463）**

定位 `_acceptance.py:3463` 的 `scoring_prompt = (` 起始，找到紧随其后的闭合 `)` （约行 3483，以 `"based on pass rate.\n"` + `)` 结尾）。**在闭合 `)` 这一行之后**插入：

```python
        # v109 E: inject PreCheck hints so scoring LLM sees drift /
        # api_unreachable signals that PreCheck captured but didn't
        # block on.  Empty stashes leave prompt unchanged.
        _v109_drift = getattr(
            self, "_pending_precheck_drift", [],
        ) or []
        _v109_api_errs = getattr(
            self, "_pending_precheck_api_errors", [],
        ) or []
        scoring_prompt += _format_precheck_hints(
            _v109_drift, _v109_api_errs,
        )
```

（注意缩进：和 `scoring_prompt = (` 在同一层级——方法体内的缩进）

- [ ] **Step 6: 注入 `base_req_prompt`（行 3596）**

定位 `_acceptance.py:3596` 附近的 `base_req_prompt = (`。找到其闭合 `)`（约行 3613，以 `"No empty arrays.\n"` + `)` 结尾）。**在闭合 `)` 这一行之后**插入同样的 hint 注入（可复用上面计算好的 `_v109_drift` / `_v109_api_errs`，但为了 plan 简洁性 / 局部性，重新 getattr 一次不影响正确性）：

```python
                # v109 E: same PreCheck hints injected into
                # submit_requirements prompt — this is the one that
                # decides per-requirement pass/fail + action_items.
                _v109_drift2 = getattr(
                    self, "_pending_precheck_drift", [],
                ) or []
                _v109_api_errs2 = getattr(
                    self, "_pending_precheck_api_errors", [],
                ) or []
                base_req_prompt += _format_precheck_hints(
                    _v109_drift2, _v109_api_errs2,
                )
```

（缩进：和 `base_req_prompt = (` 同层——注意 `base_req_prompt` 在 `try:` 块内更深一级，所以比 Step 5 的缩进多一级 tab）

- [ ] **Step 7: acceptance 完成后清空 stash**

在 `_acceptance.py` 中找到当前 scoring method 的末尾（即定义 `scoring_prompt`、`base_req_prompt`、`submit_score`、`submit_requirements` 的那个方法）。在方法 `return` 语句前（方法把 `acceptance` 或 `results` 返回给调用方的最后一处）**插入**：

```python
            # v109 E: clear PreCheck stashes now that acceptance has
            # consumed them.  Leaving them would cause drift / api
            # errors to be re-injected into next round's prompt even
            # after the agents fixed them.
            self._pending_precheck_drift = []
            self._pending_precheck_api_errors = []
```

> 定位 tip：这个方法包含 scoring_prompt (3463) 和 base_req_prompt (3596)。找到它的最后 `return` 语句。若方法有多个 return 分支，在**最终成功返回**的分支之前插入即可（早期 fallback return 不需要清空，因为 acceptance 没完成）。

- [ ] **Step 8: 跑 acceptance hints test + 全量老测试验证无退化**

Run:
```bash
cd /Users/prayer/yiju/backend && pytest \
  tests/acceptance_precheck_hints_test.py \
  tests/precheck_drift_nonblocking_test.py \
  tests/precheck_api_errors_nonblocking_test.py \
  tests/owner_enum_required_test.py \
  tests/owner_resolution_v108_test.py \
  tests/cross_agent_collaborative_test.py \
  -v
```

Expected: 全 pass（v109 E 加 hint 不影响其他 acceptance path）

- [ ] **Step 9: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py tests/acceptance_precheck_hints_test.py
git commit -m "feat(v109-E): consume PreCheck stashes in acceptance LLM prompts

v108 T3 stashed drift to self._pending_precheck_drift and v108.1
stashed api_unreachable to self._pending_precheck_api_errors, but
nothing ever consumed them — LLM Acceptance scored blind.

Add _format_precheck_hints module-level helper (caps at 20 per list)
and append hint blocks to both scoring_prompt and base_req_prompt so
the LLM sees what PreCheck saw. Clear stashes at the end of the
scoring method so they don't leak to next round."
```

---

## Final verification (all tasks done)

Run every v108+v109 unit test suite to confirm no regression:

```bash
cd /Users/prayer/yiju/backend && pytest \
  tests/code_backend_selfverify_prompt_test.py \
  tests/r55_repo_access_sync_test.py \
  tests/acceptance_precheck_hints_test.py \
  tests/precheck_drift_nonblocking_test.py \
  tests/precheck_api_errors_nonblocking_test.py \
  tests/micro_fix_contract_test.py \
  tests/integration_verify_inject_test.py \
  tests/owner_enum_required_test.py \
  tests/owner_resolution_v108_test.py \
  tests/cross_agent_collaborative_test.py \
  tests/task_rules_recap_test.py \
  -v
```

Expected: 全 pass。如有 red，回到失败 task 的 Step 3 定位问题。

---

## Self-review notes

**Spec coverage**:
- A spec 要求 4 个测试断言 → 对应 Task A Step 1 写了 4 个 test ✅
- B spec 要求 `_update_repo_access` 公开为 `grant_repo_access` + call site 在 11415 → Task B Step 3/4/6 ✅
- E spec 要求 `_format_precheck_hints` 助手 + scoring/base_req 两处注入 + 清空 stash → Task E Step 3/5/6/7 ✅

**Placeholder scan**: 无 TBD / "similar to"。所有 code 块完整。

**Type consistency**: `_grant_repos_for_plan` / `grant_repo_access` / `_format_precheck_hints` 三个名字在 spec、plan、test 中保持一致。
