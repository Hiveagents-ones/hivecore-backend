# v109 — v108 未闭环三件套 Design

**Status**: approved scope A+B+E
**Parent**: v108.1 解除 PreCheck 死循环后仍有 3 处未闭环
**Goal**: 修 v108 架构 ship 后的 3 个漏洞：backend 自验证缺失（A）、R5.5 cowrite 后 push 权限不同步（B）、v108.1 stash 无消费端（E）

---

## Root Cause 总览

- **A** — `orchestration/agent_templates/code_backend.py`：CLAUDE_MD 只说"API 可用 / health 200"，没写"contracts 里每条 path 必须 curl 自验证"。backend agent 反复写出未注册路由 / handler 500，因为 prompt 没要求他自查
- **B** — `container_orchestrator.py:11410` R5.5 apply revised plans 时改 `agent_plans_data[_aid]["subtasks"]`，但 `workspace_manager._update_repo_access` 只在 `create_agent_clone` 时调一次（441 行），R5.5 把 css 从前端 agent 转给 UI designer 后，UI designer 的 `allowed_agents` 没更新 → push 被 `pre-receive` hook REJECTED
- **E** — v108 T3 把 drift stash 到 `self._pending_precheck_drift`，v108.1 把 api_errors stash 到 `self._pending_precheck_api_errors`。两个 attr 都**没有消费端** → LLM Acceptance prompt 看不到 drift / api_error 信息 → 评分盲人摸象

---

## 非目标

- **不动 T1 integration-verify subtask 位置（C）** — v108.1 R1 先观察 `integration-verify-frontend` subtask 是否真被 dispatch；若被正确执行，C 不需要做
- **不做 Supervisor post-verify（D）** — A 让 agent 自己 verify 后，D 的必要性降低；v110 再决策
- **不扩大 R5.5 逻辑** — 只加 access sync，不改 cowrite/split 决策

---

## Task A: code-backend CLAUDE_MD 加路由自验证硬约束

**File**: `orchestration/agent_templates/code_backend.py`

**改动**（在 `## 工作方式` 的「交付标准」前新增一段「**交付前硬门槛**」）：

```
### 交付前硬门槛（违反视为未完成）

**路由逐条自验证**——在宣告 subtask 完成前必须做：
1. svc-start backend $MY_SERVICE_PORT <cwd> <cmd> --port $MY_SERVICE_PORT
2. 扫 /workspace/shared/contracts/api_spec.json 的 paths，每条 curl：
   for p in $(jq -r '.paths[].path' /workspace/shared/contracts/api_spec.json); do
     rc=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:$MY_SERVICE_PORT$p)
     echo "$p → $rc"
     [ "$rc" = "404" ] && echo "FAIL: 路由未注册 $p"
   done
3. 任何 404 / 5xx → grep app.use / router.get 补注册 → 重跑 curl，直到全 2xx/4xx（明确业务码而非 5xx）
4. **不要**依赖前端 fetch 触发才发现路由缺漏 —— 那是 PreCheck 的兜底，不是你的交付标准
```

加在现有「交付标准」section 之前。

**Tests**: `tests/code_backend_selfverify_prompt_test.py`
1. `test_claude_md_contains_self_verify_section`: `CLAUDE_MD` 字符串包含 "路由逐条自验证" 和 "api_spec.json"
2. `test_claude_md_contains_curl_loop`: 包含 `jq -r '.paths[].path'` 和 `http_code`
3. `test_claude_md_warns_about_404_5xx`: 包含 "404" 和 "5xx"
4. `test_claude_md_rejects_trust_frontend_trigger`: 包含"不要依赖前端 fetch 触发"或等价意思

---

## Task B: R5.5 revised plans 后同步 push 权限

**Files**:
- `orchestration/container_orchestrator.py:11380-11430` （R5.5 apply revised plans 循环）
- `orchestration/workspace_manager.py:318-335` （`_update_repo_access`，方法已存在，改 public 或加 public wrapper）

**Architecture**:

在 R5.5 循环内，每次 `agent_plans_data[_aid]["subtasks"] = clean` 之后，解析 revised plan 涉及的 repo（从 `estimated_files` 的路径前缀），调用 workspace manager 给 agent 添加对应 repo 的 push 权限。

**改动 1**：`workspace_manager.py` 给 `_update_repo_access` 加 public alias 或直接 rename：

```python
def grant_repo_access(self, repo_name: str, agent_id: str) -> None:
    """Public wrapper for pre-receive hook allowed_agents list."""
    self._update_repo_access(repo_name, agent_id)
```

**改动 2**：`container_orchestrator.py:11415` 新增 helper：

```python
def _grant_repos_for_plan(
    self, agent_id: str, estimated_files: list[str],
) -> None:
    """After R5.5 revises a plan, ensure the agent can push to every
    repo whose files it now touches.  Solves UI designer REJECTED by
    pre-receive hook when R5.5 reassigns CSS to them post-clone."""
    repos = set()
    for path in estimated_files or []:
        # First path component is the repo name
        if "/" in path:
            repos.add(path.split("/", 1)[0])
    wm = getattr(self, "workspace", None)
    for repo in repos:
        if wm and hasattr(wm, "grant_repo_access"):
            wm.grant_repo_access(repo, agent_id)
            logger.info(
                "[R5.5 access] granted %s push to %s", agent_id, repo,
            )
```

call site 插在 11415（`revised_count += 1` 下一行）：

```python
revised_count += 1
self._grant_repos_for_plan(
    _aid, _revised.get("estimated_files") or [],
)
```

**Tests**: `tests/r55_repo_access_sync_test.py`
1. `test_grant_parses_repo_prefix`: `estimated_files=["frontend/src/x.css", "frontend/src/y.tsx"]` → 调用 `grant_repo_access("frontend", agent_id)` 一次
2. `test_grant_dedupes_multi_files_per_repo`: 同一个 repo 多个文件只调一次
3. `test_grant_multi_repo_plan`: `["frontend/x", "backend/y"]` → 两个 repo 各一次
4. `test_grant_skips_paths_without_slash`: `["README.md"]` → 不调用
5. `test_grant_skips_empty_list`: `[]` → 不调用
6. `test_grant_repo_access_public_wrapper_exists`: `hasattr(WorkspaceManager, "grant_repo_access") == True`

---

## Task E: LLM Acceptance 消费 drift + api_errors stash

**Files**:
- `orchestration/_acceptance.py` —— acceptance prompt builder
- `orchestration/container_orchestrator.py` —— 调 acceptance 前把 stash 塞入 context

**Architecture**:

acceptance 调用入口（`_run_acceptance` 或等价路径）把 orchestrator instance 上的 stash 透传给 acceptance 模块。最简：acceptance prompt builder 接受一个可选 `precheck_hints` 参数，如非空则在 prompt 里追加一个 `## PreCheck 已知信号（供参考）` 段落。

**改动 1**：`_acceptance.py` 有两个 LLM prompt 需要注入 hints：

- `scoring_prompt`（行 3463-3483）：驱动 `submit_score` 给整体打分
- `base_req_prompt`（行 3596-3613）：驱动 `submit_requirements` 给每个 requirement 打通过/失败 + owner

在两者的 `try:` 块之前（3484 前 / 3595 前）构造 `hint_block` 字符串并追加到 prompt 尾部（在 `## Browser Evidence` / `## Required fields` section 之后）。

```python
def _build_acceptance_prompt(
    ...,
    precheck_hints: dict | None = None,
) -> str:
    ...
    base_prompt = build_normal_prompt(...)
    if precheck_hints:
        drift_list = precheck_hints.get("drift") or []
        api_errs = precheck_hints.get("api_errors") or []
        if drift_list or api_errs:
            hint_block = _format_precheck_hints(drift_list, api_errs)
            base_prompt += "\n\n" + hint_block
    return base_prompt


def _format_precheck_hints(
    drift: list[dict], api_errs: list[dict],
) -> str:
    lines = ["## PreCheck 已知信号（评分时请参考）"]
    if drift:
        lines.append("### 前端 fetch 未声明（contract drift）:")
        for d in drift[:20]:  # cap at 20 entries
            lines.append(f"- {d.get('message', d)}")
    if api_errs:
        lines.append("### 后端路由返回错误（api_unreachable）:")
        for e in api_errs[:20]:
            lines.append(f"- {e.get('message', e)}")
    lines.append(
        "\n这些不是环境问题，是 code 层问题；在 per_requirement "
        "评分时把相关 requirement 扣分并写入 action_items。",
    )
    return "\n".join(lines)
```

**改动 2**：`container_orchestrator.py` 调 acceptance 的位置传递 stash：

```python
precheck_hints = {
    "drift": getattr(self, "_pending_precheck_drift", []),
    "api_errors": getattr(
        self, "_pending_precheck_api_errors", [],
    ),
}
# pass precheck_hints into _acceptance_roundtable kwargs
```

acceptance 完成后清空 stash（避免下一轮重复注入）：

```python
self._pending_precheck_drift = []
self._pending_precheck_api_errors = []
```

**Tests**: `tests/acceptance_precheck_hints_test.py`
1. `test_empty_hints_no_block_added`: `precheck_hints=None` 或 `{"drift":[], "api_errors":[]}` → prompt 不变
2. `test_drift_only_appended`: drift 有 3 条 api_errors 空 → prompt 含 "contract drift" + 3 条 message
3. `test_api_errors_only_appended`: 反之
4. `test_both_appended_with_cap_20`: 各 25 条 → prompt 各只含 20 条
5. `test_hint_block_has_scoring_directive`: 含"扣分"和"action_items"关键字
6. `test_format_helper_signature`: `_format_precheck_hints(drift, api_errs)` 可调用

---

## Bundle & Deploy

- 打 `orchestrator-v109.0.tar.gz`，推 OSS
- SSH aliyun：改 `/etc/hivecore-celery-extra.env` 到 v109.0，restart celery-exec
- smoke round on 项目 335（同 v108.1 流程）

---

## Risk & Mitigation

| Risk | Mitigation |
|------|-----------|
| A 的 prompt 加长可能让 agent 超 token budget | 加 ~10 行，当前 CLAUDE_MD ~3KB；token 影响 <1% |
| B 的路径解析若遇到 `shared/...` 这类非 repo 前缀会误调 | `grant_repo_access` 内部查 `self._delivery_repos.get(repo_name)`，不存在就 `return`（已有逻辑） |
| E 的 stash 清空时机如果放错位置会影响 fix round 回归检测 | 在 acceptance 完成且 action_items 已生成 **之后**清空，确保 R1→R2 传递链不丢 |
| A 让 backend agent 花时间自验证，R1 execution 时间变长 | 比每轮 env_failed 再 micro-fix 再 re-try 省 — ~3-5 min overhead vs 每轮 ~30 min 损失 |
