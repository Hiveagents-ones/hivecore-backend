# v112 Post-v111 Bundle Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Ship 9 改动突破 project 335 的 45% best 天花板；根治 v110/v111 留下的 Scaffold clone 污染、Mock 锁 best、Revert 副作用、LLM scoring 粒度不足。

**Architecture:** 多数改动落在 `container_orchestrator.py` + `_acceptance.py`，prompt 层修复优先，向后兼容。每个 task 独立可 ship，TDD，源码级断言为主。

**Tech Stack:** Python 3.11, pytest, anthropic SDK (tool_use schema), subprocess.run (npm ci / git)

**Spec:** `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-20-hivecore-v112-post-v111-bundle-design.md`

---

## File Structure

**Modifies:**
- `orchestration/container_orchestrator.py` — tasks 1, 3, 4, 6, 7, 9
- `orchestration/_acceptance.py` — tasks 2, 5
- `orchestration/workspace_manager.py` — task 3（仅工具方法）

**Creates (tests only):**
- `tests/v112_scaffold_clone_scope_test.py`
- `tests/v112_mock_penalty_test.py`
- `tests/v112_revert_reinstall_test.py`
- `tests/v112_selective_no_progress_test.py`
- `tests/v112_blocked_by_other_test.py`
- `tests/v112_r55_full_path_conflict_test.py`
- `tests/v112_r55_hard_arbitration_test.py`
- `tests/v112_spec_checkpoint_split_test.py`
- `tests/v112_ascii_package_name_test.py`

**Excluded (already done):**
- 112-8 orphan rescue 类型保护 — 已在 `container_orchestrator.py:11820-11826` (v103 #5) + `tests/orphan_rescue_test.py` 齐全，**跳过**

---

### Task 1 (112-1): Scaffold Clone 收紧

**Files:**
- Modify: `orchestration/container_orchestrator.py:7225-7229`
- Create: `tests/v112_scaffold_clone_scope_test.py`

**Context:** 当前 scaffold 阶段用主 agent 的 id 调 `create_agent_clone` 但未传 `repos` 参数，`workspace_manager.py:394-395` 默认 clone all repos。主 agent 启动时 reuse scaffold clone → 继承所有 repo 目录 → 前端在自己 ws 里写 backend 代码，push 被拒白烧 token。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_scaffold_clone_scope_test.py
"""v112 #1: scaffold clone 必须按 _repo_layout 限制到 owner repo。"""
import inspect

from orchestration import container_orchestrator as co


def test_scaffold_call_passes_repos_by_layout():
    """scaffold 的 create_agent_clone 必须传 repos 参数，按 layout 过滤。"""
    src = inspect.getsource(co)
    # Locate the scaffold_dir assignment near 7225-7229
    pos = src.find("# Start scaffold agent")
    assert pos > 0, "scaffold agent start section not found"
    chunk = src[pos:pos + 1500]
    assert "scaffold_repos" in chunk, (
        "v112: scaffold_repos variable must be computed from _repo_layout"
    )
    assert "repos=scaffold_repos" in chunk, (
        "v112: create_agent_clone must be called with repos=scaffold_repos"
    )


def test_scaffold_repos_respects_layout():
    """scaffold_repos 计算必须同时检查 role in roles 和 agent_id in roles。"""
    src = inspect.getsource(co)
    pos = src.find("# Start scaffold agent")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    assert "self._repo_layout" in chunk, (
        "v112: scaffold_repos must reference self._repo_layout"
    )
    # Same filter semantics as the main agent clone path
    assert (
        "in roles or agent_id in roles" in chunk
        or "or not roles" in chunk
    ), (
        "v112: scaffold_repos must reuse the role/aid matching semantics"
    )


def test_scaffold_fallback_when_no_layout():
    """_repo_layout 为 None 时 scaffold_repos 保持 None（单 repo 模式）。"""
    src = inspect.getsource(co)
    pos = src.find("# Start scaffold agent")
    chunk = src[pos:pos + 1500]
    # A None fallback must exist so single-repo mode continues to work
    assert "scaffold_repos = None" in chunk, (
        "v112: scaffold_repos must default to None for single-repo mode"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
cd /Users/prayer/yiju/backend
pytest tests/v112_scaffold_clone_scope_test.py -v
```

Expected: FAIL with "scaffold_repos variable must be computed..." (none of the 3 tests pass — `scaffold_repos` not yet in code).

- [ ] **Step 3: Implement the fix**

Edit `orchestration/container_orchestrator.py:7225-7229`. Current code:

```python
# Start scaffold agent
if self._use_delivery_repo:
    scaffold_dir = self.workspace.create_agent_clone(
        agent_id, cfg.get("role", "scaffold"),
    )
```

Replace with:

```python
# Start scaffold agent
if self._use_delivery_repo:
    # v112: scaffold clone 只带 owner repos，避免污染主 agent reuse
    scaffold_repos = None
    if self._repo_layout:
        _role = cfg.get("role")
        scaffold_repos = [
            name for name, roles in self._repo_layout.items()
            if _role in roles or agent_id in roles or not roles
        ] or None
    scaffold_dir = self.workspace.create_agent_clone(
        agent_id, cfg.get("role", "scaffold"),
        repos=scaffold_repos,
    )
```

- [ ] **Step 4: Run test to verify it passes**

```bash
pytest tests/v112_scaffold_clone_scope_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_scaffold_clone_scope_test.py
git commit -m "feat(v112): scaffold clone respects _repo_layout

避免 scaffold 给主 agent 留下非 owner repo 目录，消灭前端越界
在自己 ws 改 backend 代码的 token 浪费。"
```

---

### Task 2 (112-2): Mock 惩罚

**Files:**
- Modify: `orchestration/_acceptance.py` (submit_requirements schema ~3503; scoring_prompt ~3463; _post_process_per_requirement ~1312)
- Create: `tests/v112_mock_penalty_test.py`

**Context:** LLM acceptance 当前把 Mock 实现（硬编码数据/apiMock.ts/TODO）打 100%。project 335 R2 45% best 里 6 个 req 是 Mock → agents 改真 API 短暂降分立刻被 revert 回 Mock，锁死天花板。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_mock_penalty_test.py
"""v112 #2: Mock 实现在 scoring 中扣半分。"""
import inspect

from orchestration import _acceptance


def test_submit_requirements_schema_has_is_mock_fallback():
    """submit_requirements schema 必须包含 is_mock_fallback: boolean。"""
    src = inspect.getsource(_acceptance)
    pos = src.find('"name": "submit_requirements"')
    assert pos > 0, "submit_requirements tool not found"
    chunk = src[pos:pos + 6000]
    assert '"is_mock_fallback"' in chunk, (
        "v112: submit_requirements schema must add is_mock_fallback property"
    )
    assert '"type": "boolean"' in chunk, (
        "v112: is_mock_fallback must be boolean type"
    )


def test_scoring_prompt_contains_mock_identification_rules():
    """scoring_prompt 必须指导 LLM 识别 Mock 的判定规则。"""
    src = inspect.getsource(_acceptance)
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 5000]
    assert "is_mock_fallback" in chunk, (
        "v112: scoring_prompt must mention is_mock_fallback"
    )
    # Must include at least 2 of the Mock signals
    signals = ["apiMock", "硬编码", "TODO", "mockData", "mock"]
    hits = sum(1 for s in signals if s in chunk)
    assert hits >= 2, (
        f"v112: scoring_prompt must list Mock identification signals "
        f"(got {hits} of {signals})"
    )


def test_post_process_halves_mock_score():
    """_post_process_per_requirement 里 Mock 分数 × 0.5。"""
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    assert pos > 0
    # Find the function body
    chunk = src[pos:pos + 6000]
    assert "is_mock_fallback" in chunk, (
        "v112: post_process must read is_mock_fallback field"
    )
    assert ("* 0.5" in chunk or "0.5" in chunk), (
        "v112: post_process must apply 0.5 penalty to mock scores"
    )
    assert "mock_penalty_applied" in chunk, (
        "v112: post_process must set mock_penalty_applied audit flag"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_mock_penalty_test.py -v
```

Expected: FAIL — 3/3 fail (no is_mock_fallback yet).

- [ ] **Step 3: Add schema field**

Edit `orchestration/_acceptance.py` submit_requirements schema (near line 3503). Locate `"properties": {` inside `"name": "submit_requirements"` block and add:

```python
"is_mock_fallback": {
    "type": "boolean",
    "description": (
        "v112: Set true ONLY when the implementation is a stub/mock: "
        "returns hardcoded arrays, reads from apiMock.ts / "
        "mockData.json, or contains TODO/FIXME pointing to a 'real "
        "API'. Do NOT mark true just because the data looks simple."
    ),
},
```

- [ ] **Step 4: Add scoring_prompt guidance**

In `_acceptance.py` find `scoring_prompt = (` (around line 3463) and append before the closing paren:

```python
scoring_prompt = (
    # ... existing content ...
    "\n\n## Mock 识别（v112）\n"
    "以下情况必须将 is_mock_fallback=true：\n"
    "- 接口返回硬编码数组/对象（`return [{id:1,...}, {id:2,...}]`）\n"
    "- 数据来自 apiMock.ts / mockData.{ts,js,json} / `__mocks__/`\n"
    "- 代码含 TODO / FIXME 指向 'real API' / 'backend endpoint'\n"
    "- 前端 Vite mock middleware（vite.config 的 mockApi 插件）\n"
    "- 后端 route handler 内写死的 `res.json([...])` 常量\n"
    "不要仅因数据结构简单就标 true —— 真实业务数据也可能简单。\n"
)
```

- [ ] **Step 5: Add post-process penalty**

Find `_post_process_per_requirement` in `_acceptance.py` (around line 1312). In the body that iterates `per_req`, add after existing processing:

```python
# v112: Mock 实现分数×0.5（鼓励 agents 改真 API）
for rid, rdata in per_req.items():
    if not isinstance(rdata, dict):
        continue
    if rdata.get("is_mock_fallback") and rdata.get("status") == "passed":
        original = rdata.get("score", 1.0)
        rdata["score"] = original * 0.5
        rdata["mock_penalty_applied"] = True
```

- [ ] **Step 6: Run test to verify it passes**

```bash
pytest tests/v112_mock_penalty_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 7: Commit**

```bash
git add orchestration/_acceptance.py tests/v112_mock_penalty_test.py
git commit -m "feat(v112): Mock 实现评分扣半，打破 best 锁死

submit_requirements 加 is_mock_fallback 字段；scoring_prompt 给
出 Mock 识别规则；_post_process 对 mock passed req 扣分到 0.5。"
```

---

### Task 3 (112-3): Revert 同步依赖

**Files:**
- Modify: `orchestration/container_orchestrator.py` (add helper near regression branch ~4820)
- Create: `tests/v112_revert_reinstall_test.py`

**Context:** regression revert 只回滚 git tracked files，node_modules 不跟随。v110.1 R3→R4 postcss-import 丢失就因为 revert 回 R2 的 package.json 但 node_modules 是 R3 的。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_revert_reinstall_test.py
"""v112 #3: revert 后 package.json 变更自动 npm ci / pnpm install。"""
import inspect

from orchestration import container_orchestrator as co


def test_reinstall_helper_exists():
    """新增 _reinstall_if_package_json_changed helper 必须存在。"""
    src = inspect.getsource(co)
    assert "_reinstall_if_package_json_changed" in src, (
        "v112: must define _reinstall_if_package_json_changed helper"
    )


def test_helper_checks_package_json_diff():
    """helper 必须用 git diff 检查 package.json / lock file 是否变化。"""
    src = inspect.getsource(co)
    pos = src.find("_reinstall_if_package_json_changed")
    pos_body = src.find("def _reinstall_if_package_json_changed", pos)
    if pos_body == -1:
        # class method possibly
        pos_body = src.find("def _reinstall_if_package_json_changed", 0)
    assert pos_body > 0
    chunk = src[pos_body:pos_body + 2500]
    assert 'package.json' in chunk, (
        "v112: helper must check package.json"
    )
    # Must inspect at least one lock file type
    assert (
        "package-lock.json" in chunk
        or "pnpm-lock.yaml" in chunk
    ), "v112: helper must check lock files"
    assert "git" in chunk and "diff" in chunk, (
        "v112: helper must use git diff to detect changes"
    )


def test_helper_runs_npm_or_pnpm_install():
    """helper 必须调用 npm ci 或 pnpm install。"""
    src = inspect.getsource(co)
    pos = src.find("def _reinstall_if_package_json_changed", 0)
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert 'npm' in chunk and 'ci' in chunk, (
        "v112: helper must call npm ci"
    )
    assert 'pnpm' in chunk, (
        "v112: helper must support pnpm install"
    )


def test_regression_branch_calls_reinstall():
    """regression branch 的 selective 和 fallback 两条路径都要调 helper。"""
    src = inspect.getsource(co)
    # Locate regression handler
    pos = src.find("elif round_num > 1 and score < _best_score")
    assert pos > 0, "regression branch not found"
    # Look forward up to 8000 chars for helper invocation
    chunk = src[pos:pos + 8000]
    calls = chunk.count("_reinstall_if_package_json_changed(")
    assert calls >= 2, (
        f"v112: regression branch must call helper in selective + "
        f"fallback paths (found {calls})"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_revert_reinstall_test.py -v
```

Expected: FAIL — helper not defined.

- [ ] **Step 3: Add helper function**

Edit `orchestration/container_orchestrator.py`. Find the regression branch (around line 4820, starts with `elif round_num > 1 and score < _best_score`). **Before** that `elif`, add a module-level helper near other module-level helpers. Pick a location near top of the regression/revert helpers area:

```python
def _reinstall_if_package_json_changed(
    repo_dirs: list[str],
) -> None:
    """v112: revert 后若 package.json / lock file 变了自动 npm ci。

    Checks ``git diff HEAD@{1} --name-only`` — the pre-revert checkout
    point — and runs ``npm ci`` or ``pnpm install`` inside each repo
    where the lockfile diverged.  Failures are logged but do not abort.
    """
    import subprocess
    for repo_dir in repo_dirs:
        try:
            diff = subprocess.run(
                ["git", "diff", "HEAD@{1}", "--name-only"],
                cwd=repo_dir, capture_output=True, text=True, timeout=10,
            )
            changed = set((diff.stdout or "").strip().split("\n"))
        except Exception as e:
            logger.warning(
                "[v112] git diff failed in %s: %s", repo_dir, e,
            )
            continue
        needs_install = any(
            f in changed for f in (
                "package.json", "package-lock.json",
                "pnpm-lock.yaml", "yarn.lock",
            )
        )
        if not needs_install:
            continue
        if os.path.isfile(os.path.join(repo_dir, "pnpm-lock.yaml")):
            cmd = ["pnpm", "install", "--frozen-lockfile"]
        elif os.path.isfile(os.path.join(repo_dir, "package-lock.json")):
            cmd = ["npm", "ci", "--ignore-scripts"]
        else:
            continue
        try:
            subprocess.run(
                cmd, cwd=repo_dir, capture_output=True,
                timeout=180,
            )
            logger.info(
                "[v112] Reinstalled deps in %s after revert", repo_dir,
            )
        except Exception as e:
            logger.warning(
                "[v112] Reinstall failed in %s: %s", repo_dir, e,
            )
```

- [ ] **Step 4: Call helper in regression branch**

In the regression branch (`elif round_num > 1 and score < _best_score:`) find the two paths (selective revert `if 0 < len(fatal_files) <= 10:` and fallback `else:`). After each path's `git checkout best -- ...` logic, add:

**Selective path** (inside the `for aid in self._agent_instances:` loop, after per-file checkout):

```python
# v112: 依赖同步
repo_dirs = list(self.workspace.iter_repo_dirs(clone_dir))
_reinstall_if_package_json_changed(repo_dirs)
```

**Fallback path** (after `git checkout best` global revert):

```python
# v112: 依赖同步
repo_dirs = list(self.workspace.iter_repo_dirs(clone_dir))
_reinstall_if_package_json_changed(repo_dirs)
```

- [ ] **Step 5: Run test to verify it passes**

```bash
pytest tests/v112_revert_reinstall_test.py -v
```

Expected: 4/4 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_revert_reinstall_test.py
git commit -m "feat(v112): revert 后自动同步 node_modules

消除 v110.1 R4 'postcss-import 丢失' 雪崩：revert 检测 package.json
变更后 npm ci / pnpm install。selective + fallback 两条路径都加。"
```

---

### Task 4 (112-4): Selective Revert 无进展保护

**Files:**
- Modify: `orchestration/container_orchestrator.py` (regression branch ~4820-5000, best-update ~4786-4798)
- Create: `tests/v112_selective_no_progress_test.py`

**Context:** v111 selective revert 路径不增 `_consecutive_regressions`（partial recovery 设计）。若 LLM 每轮都标 fatal_files 但分数不升，counter 永不增 → 跑到 max_rounds=99 浪费 token。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_selective_no_progress_test.py
"""v112 #4: selective revert 无进展保护。"""
import inspect

from orchestration import container_orchestrator as co


def test_selective_no_progress_counter_declared():
    """_selective_no_progress 计数器必须初始化。"""
    src = inspect.getsource(co)
    assert "_selective_no_progress" in src, (
        "v112: _selective_no_progress counter must be declared"
    )


def test_selective_branch_increments_counter():
    """selective revert 分支必须递增 _selective_no_progress。"""
    src = inspect.getsource(co)
    pos = src.find("0 < len(fatal_files) <= 10")
    assert pos > 0
    chunk = src[pos:pos + 3500]
    assert "_selective_no_progress += 1" in chunk, (
        "v112: selective branch must increment _selective_no_progress"
    )


def test_selective_escalates_after_3_rounds():
    """selective 连续 3 轮无进展 → 升级 global revert。"""
    src = inspect.getsource(co)
    pos = src.find("_selective_no_progress >= 3")
    assert pos > 0, (
        "v112: missing threshold check '_selective_no_progress >= 3'"
    )
    # Within the escalation block, must log + trigger global revert
    chunk = src[pos:pos + 2000]
    assert "[v112]" in chunk, (
        "v112: escalation must log with [v112] marker"
    )
    assert "escalat" in chunk.lower(), (
        "v112: escalation must mention 'escalate' in message"
    )


def test_best_update_resets_counter():
    """best 更新时必须重置 _selective_no_progress。"""
    src = inspect.getsource(co)
    # Find the monotonic checkpoint block
    pos = src.find("_best_score = score")
    assert pos > 0
    chunk = src[pos:pos + 1500]
    assert "_selective_no_progress = 0" in chunk, (
        "v112: best-update path must reset _selective_no_progress"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_selective_no_progress_test.py -v
```

Expected: FAIL — counter not defined.

- [ ] **Step 3: Implement counter init**

Find initialization of `_consecutive_regressions = 0` (around line 4695) and add after it:

```python
_consecutive_regressions = 0
# v112: selective revert 无进展保护
_selective_no_progress = 0
```

- [ ] **Step 4: Implement counter increment + escalation**

In the selective revert branch (`if 0 < len(fatal_files) <= 10:`), after the per-file checkout + reinstall logic, add:

```python
# v112: selective 无进展保护
_selective_no_progress += 1
if _selective_no_progress >= 3:
    logger.warning(
        "[v112] 3 consecutive selective reverts without best update "
        "— escalating to global revert"
    )
    # Global revert as fallback
    for aid in self._agent_instances:
        if "mcp" in aid:
            continue
        clone_dir = os.path.join(
            self.workspace.worktree_base, f"agent-{aid}",
        )
        if os.path.isdir(os.path.join(clone_dir, ".git")):
            try:
                subprocess.run(
                    ["git", "checkout", "best", "--", "."],
                    cwd=clone_dir,
                    capture_output=True, timeout=10,
                )
                subprocess.run(
                    ["git", "checkout", "best"],
                    cwd=clone_dir,
                    capture_output=True, timeout=10,
                )
            except Exception:
                pass
        repo_dirs = list(self.workspace.iter_repo_dirs(clone_dir))
        _reinstall_if_package_json_changed(repo_dirs)
    _consecutive_regressions += 1
    _selective_no_progress = 0
```

- [ ] **Step 5: Reset counter on best update**

Find the best-update block (`if score > _best_score:` around line 4786). After `_consecutive_regressions = 0` add:

```python
_consecutive_regressions = 0
# v112: best 更新同时重置 selective 计数
_selective_no_progress = 0
```

- [ ] **Step 6: Run test to verify it passes**

```bash
pytest tests/v112_selective_no_progress_test.py -v
```

Expected: 4/4 PASS.

- [ ] **Step 7: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_selective_no_progress_test.py
git commit -m "feat(v112): selective revert 无进展保护

防 v111 selective 路径无限循环：连 3 轮 best 不升则升级 global
revert 并计入 _consecutive_regressions。best 更新时同时重置。"
```

---

### Task 5 (112-5): Blocked-by-other_req

**Files:**
- Modify: `orchestration/_acceptance.py` (schema ~3503, scoring_prompt ~3463, _post_process ~1312)
- Create: `tests/v112_blocked_by_other_test.py`

**Context:** 1 个致命文件挂 → LLM 把 26 reqs 全打 0%（`fail` + `missing`）。实际这些 req 是 "blocked by X" 不是 "missing"。放大后触发 regression 误判。加字段让 LLM 区分，blocked 权重 0.5。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_blocked_by_other_test.py
"""v112 #5: blocked_by_other_req 字段 + 权重 0.5。"""
import inspect

from orchestration import _acceptance


def test_submit_requirements_schema_has_blocked_by_other_req():
    src = inspect.getsource(_acceptance)
    pos = src.find('"name": "submit_requirements"')
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert '"blocked_by_other_req"' in chunk, (
        "v112: submit_requirements must add blocked_by_other_req"
    )
    # Field must be string (referencing another req id)
    b_pos = chunk.find('"blocked_by_other_req"')
    b_chunk = chunk[b_pos:b_pos + 500]
    assert '"type": "string"' in b_chunk, (
        "v112: blocked_by_other_req must be string type"
    )


def test_scoring_prompt_explains_blocked_rule():
    src = inspect.getsource(_acceptance)
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert "blocked_by_other_req" in chunk, (
        "v112: scoring_prompt must mention blocked_by_other_req"
    )
    assert (
        "白屏" in chunk or "blocked" in chunk.lower()
        or "阻塞" in chunk
    ), (
        "v112: scoring_prompt must describe when a req is blocked"
    )


def test_post_process_adjusts_blocked_scores():
    src = inspect.getsource(_acceptance)
    pos = src.find("_post_process_per_requirement")
    assert pos > 0
    chunk = src[pos:pos + 6000]
    assert "blocked_by_other_req" in chunk, (
        "v112: post_process must read blocked_by_other_req"
    )
    assert "blocked_adjustment" in chunk, (
        "v112: post_process must set blocked_adjustment audit flag"
    )
    assert "0.5" in chunk, (
        "v112: post_process must lift blocked scores to at least 0.5"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_blocked_by_other_test.py -v
```

Expected: FAIL.

- [ ] **Step 3: Add schema field**

Edit `_acceptance.py` submit_requirements schema (same location as Task 2). Add another property:

```python
"blocked_by_other_req": {
    "type": "string",
    "description": (
        "v112: When this req's failure is caused by another req's "
        "fatal bug (e.g. white screen from broken component blocks "
        "all UI verification), set this to the blocking req's id. "
        "Empty string when this req's failure is its own fault "
        "(not implemented / implemented wrong)."
    ),
},
```

- [ ] **Step 4: Add scoring_prompt guidance**

In `scoring_prompt = (` append:

```python
"\n\n## 阻塞识别（v112）\n"
"若某 req fail 是因为另一个 req 的致命 bug（页面白屏、接口全 500 等）\n"
"阻塞验证路径，将 blocked_by_other_req 设为源头 req 的 id。这样分数\n"
"会降半而非归零，避免 1 个致命 bug 放大成 N 个 0%。\n"
"仅当确实是自身未实现 / 实现错时留空。\n"
```

- [ ] **Step 5: Add post-process adjustment**

In `_post_process_per_requirement`, add after the Mock penalty block from Task 2:

```python
# v112: blocked reqs 拿 0.5（不是 0），避免放大
for rid, rdata in per_req.items():
    if not isinstance(rdata, dict):
        continue
    blocker = rdata.get("blocked_by_other_req", "") or ""
    if (
        blocker
        and blocker in per_req
        and rdata.get("status") == "failed"
    ):
        original = rdata.get("score", 0.0)
        rdata["score"] = max(original, 0.5)
        rdata["blocked_adjustment"] = True
```

- [ ] **Step 6: Run test to verify it passes**

```bash
pytest tests/v112_blocked_by_other_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 7: Commit**

```bash
git add orchestration/_acceptance.py tests/v112_blocked_by_other_test.py
git commit -m "feat(v112): blocked_by_other_req 消除放大效应

1 个致命 bug 不再把 26 reqs 全打 0%；blocked 的 req 分数上调到 0.5
避免误触发 regression 检测。"
```

---

### Task 6 (112-6a): R5.5 Conflict Detection 用 Full Path

**Files:**
- Modify: `orchestration/container_orchestrator.py:11281-11298`
- Create: `tests/v112_r55_full_path_conflict_test.py`

**Context:** R5.5 冲突检测遍历 `plan.subtasks[].files`，agents 常写 bare filename（`package.json`）。multi-repo 项目 `frontend/package.json` 和 `backend/package.json` 被当同一个文件误判冲突。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_r55_full_path_conflict_test.py
"""v112 #6a: R5.5 conflict detection 用 full path。"""
import inspect

from orchestration import container_orchestrator as co


def test_qualify_file_path_exists():
    """必须有 _qualify_file_path helper 把 bare filename 补上 repo prefix。"""
    src = inspect.getsource(co)
    assert "_qualify_file_path" in src, (
        "v112: must define _qualify_file_path helper"
    )


def test_qualify_adds_repo_prefix_for_bare_filename():
    """_qualify_file_path 对无 '/' 的 filename 补 repo prefix。"""
    src = inspect.getsource(co)
    pos = src.find("def _qualify_file_path")
    assert pos > 0
    chunk = src[pos:pos + 1200]
    assert '"/" in' in chunk or "'/' in" in chunk, (
        "v112: _qualify_file_path must check for '/' in the filename"
    )
    assert "_repo_layout" in chunk, (
        "v112: _qualify_file_path must use self._repo_layout to resolve"
    )


def test_conflict_detection_uses_qualified_path():
    """all_plan_files 必须以 qualified path 作 key。"""
    src = inspect.getsource(co)
    pos = src.find("all_plan_files: dict[str, list[str]] = {}")
    assert pos > 0
    chunk = src[pos:pos + 800]
    assert "_qualify_file_path" in chunk, (
        "v112: conflict detection must call _qualify_file_path"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_r55_full_path_conflict_test.py -v
```

Expected: FAIL.

- [ ] **Step 3: Add helper method**

In `container_orchestrator.py`, inside the class (the orchestrator class that owns `_repo_layout`), add a helper. Place it before `_init_repos_from_consensus`:

```python
def _qualify_file_path(self, aid: str, f: str) -> str:
    """v112: 把 bare filename 按 agent's repo 补 prefix。

    Multi-repo 项目里 `frontend/package.json` 和
    `backend/package.json` 是不同文件；但 agent 的 plan 常只写
    `package.json`。用 _repo_layout 找到该 agent 的 owner repo 作
    prefix。已带 '/' 的路径不动；无 layout 时保持原样。
    """
    if "/" in f and not f.startswith("/"):
        return f
    if self._repo_layout:
        for repo_name, roles in self._repo_layout.items():
            if aid in roles:
                return f"{repo_name}/{f}"
    return f
```

- [ ] **Step 4: Patch conflict detection loop**

Edit `container_orchestrator.py:11281-11298`. Current:

```python
all_plan_files: dict[str, list[str]] = {}
covered_reqs: set[str] = set()
for aid, plan in agent_plans_data.items():
    for st in plan.get("subtasks", []):
        for f in st.get("files", []):
            all_plan_files.setdefault(f, []).append(aid)
        for pr in st.get("parent_requirements", []):
            covered_reqs.add(pr)
```

Replace:

```python
all_plan_files: dict[str, list[str]] = {}
covered_reqs: set[str] = set()
for aid, plan in agent_plans_data.items():
    for st in plan.get("subtasks", []):
        for f in st.get("files", []):
            # v112: bare filename → full path by owner repo
            qf = self._qualify_file_path(aid, f)
            all_plan_files.setdefault(qf, []).append(aid)
        for pr in st.get("parent_requirements", []):
            covered_reqs.add(pr)
```

- [ ] **Step 5: Run test to verify it passes**

```bash
pytest tests/v112_r55_full_path_conflict_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_r55_full_path_conflict_test.py
git commit -m "fix(v112): R5.5 conflict detection 用 full path

消除 frontend/package.json 和 backend/package.json 的假冲突。"
```

---

### Task 7 (112-6b): R5.5 硬仲裁兜底

**Files:**
- Modify: `orchestration/container_orchestrator.py` (post-R5.5 review check ~11629+)
- Create: `tests/v112_r55_hard_arbitration_test.py`

**Context:** 即使 Task 6 做完，R5.5 review 后仍可能有真冲突（两 agent 都想改 `frontend/src/styles/index.css`）。现有流程让 agents 协商，可能卡住。兜底策略：按 repo owner 强制归属。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_r55_hard_arbitration_test.py
"""v112 #6b: R5.5 硬仲裁兜底。"""
import inspect

from orchestration import container_orchestrator as co


def test_hard_arbitration_branch_exists():
    """R5.5 post-review 必须有硬仲裁分支，在冲突未解时按 repo owner 强制。"""
    src = inspect.getsource(co)
    assert "hard arbitration" in src.lower() or "硬仲裁" in src, (
        "v112: hard arbitration branch missing from R5.5 post-review"
    )


def test_arbitration_uses_repo_layout_owner():
    src = inspect.getsource(co)
    # Find the arbitration block
    pos = max(
        src.find("hard arbitration"),
        src.find("硬仲裁"),
    )
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert "_repo_layout" in chunk, (
        "v112: arbitration must consult _repo_layout for the owner"
    )
    assert "winner" in chunk.lower(), (
        "v112: arbitration must assign a winner agent"
    )


def test_non_winner_plan_stripped():
    """非 winner 的 plan 必须移除冲突 file。"""
    src = inspect.getsource(co)
    pos = max(
        src.find("hard arbitration"),
        src.find("硬仲裁"),
    )
    assert pos > 0
    chunk = src[pos:pos + 2500]
    assert ("st[\"files\"] =" in chunk or 'st["files"]' in chunk), (
        "v112: arbitration must rewrite non-winner plan files"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_r55_hard_arbitration_test.py -v
```

Expected: FAIL.

- [ ] **Step 3: Add arbitration branch**

Edit `container_orchestrator.py` around line 11629 (the post-R5.5 conflict-remain check). Locate:

```python
# C3: post-R5.5 check — recompute conflicts; if any remain...
```

After the existing logging of remaining conflicts and before the fallback to `_decide_file_conflict_strategy`, add:

```python
# v112: hard arbitration — 2nd review still has conflicts, assign to repo owner
# (review_round counted starting from R5.5 first pass; if code tracks the
# iteration in a different variable, use that.  Fallback: unconditional
# arbitration on the post-review remaining conflicts.)
if file_conflicts and self._repo_layout:
    logger.warning(
        "[v112] R5.5 硬仲裁: %d conflict(s) still remain after "
        "review — assigning by repo owner",
        len(file_conflicts),
    )
    for f, contenders in list(file_conflicts.items()):
        repo_name = f.split("/", 1)[0] if "/" in f else None
        owner_agents = (
            self._repo_layout.get(repo_name, [])
            if repo_name else []
        )
        if not owner_agents:
            continue
        winner = owner_agents[0]
        logger.info(
            "[v112] hard arbitration: %s winner=%s (repo=%s)",
            f, winner, repo_name,
        )
        for aid in contenders:
            if aid == winner:
                continue
            plan = agent_plans_data.get(aid, {})
            for st in plan.get("subtasks", []):
                st["files"] = [
                    x for x in st.get("files", [])
                    if self._qualify_file_path(aid, x) != f
                ]
        # Remove from conflict set now that ownership is resolved
        file_conflicts.pop(f, None)
```

- [ ] **Step 4: Run test to verify it passes**

```bash
pytest tests/v112_r55_hard_arbitration_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 5: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_r55_hard_arbitration_test.py
git commit -m "feat(v112): R5.5 硬仲裁兜底

R5.5 review 后仍有冲突时按 repo owner 强制归属，非 winner 的 plan
移除该文件。消除 v111 观察到的 package.json/tsconfig.json 长期残留。"
```

---

### Task 8 (112-7): Req Checkpoint 拆分

**Files:**
- Modify: `orchestration/container_orchestrator.py:2810-2835` (HiveCoreRequirement 组装处)
- Create: `tests/v112_spec_checkpoint_split_test.py`

**Context:** 单 req 如 `req-1553` 含多条 delivery_standards（"Google Play 风格; 响应式; 页面加载≤1.5s"）→ LLM 只整体打 0/50/100。拆成 `req-1553.a/b/c` 让 acceptance 逐条打分。

**拆分规则**：在 orchestrator 组装 HiveCoreRequirement 时把 standards list 拆成多个 sub-req。acceptance schema 无需改（id 是 string）。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_spec_checkpoint_split_test.py
"""v112 #7: req 按 delivery_standards 拆成 sub-req。"""
import inspect

from orchestration import container_orchestrator as co


def test_checkpoint_split_helper_exists():
    src = inspect.getsource(co)
    assert "_split_req_by_standards" in src, (
        "v112: _split_req_by_standards helper must exist"
    )


def test_split_generates_sub_ids_when_multiple_standards():
    """多条 standards → req-X.a, req-X.b, req-X.c 子 id。"""
    src = inspect.getsource(co)
    pos = src.find("def _split_req_by_standards")
    assert pos > 0
    chunk = src[pos:pos + 2500]
    # Must produce sub-ids like "req-X.a"
    assert ('"."' in chunk or "'.'" in chunk), (
        "v112: split must use '.' separator for sub-ids"
    )
    # Common suffix pattern a/b/c/d
    assert ("abcd" in chunk or "chr(" in chunk or "string.ascii" in chunk), (
        "v112: split must generate alphabetic suffixes"
    )


def test_split_preserves_single_standard_id():
    """单条 standard 不拆，保持原 id。"""
    src = inspect.getsource(co)
    pos = src.find("def _split_req_by_standards")
    chunk = src[pos:pos + 2500]
    # Must have a branch where len(standards) <= 1 returns original
    assert ("len(standards) <= 1" in chunk
            or "len(standards) < 2" in chunk
            or "not standards" in chunk), (
        "v112: split must handle single-standard case without splitting"
    )


def test_hivecore_requirement_loop_uses_split():
    """主组装循环必须调用拆分 helper。"""
    src = inspect.getsource(co)
    # Locate the HiveCoreRequirement assembly (around line 2827)
    pos = src.find("hc_req = HiveCoreRequirement(")
    assert pos > 0
    # Look backward 2000 chars for the for-loop containing this block
    chunk = src[max(0, pos - 3000):pos + 500]
    assert "_split_req_by_standards" in chunk, (
        "v112: assembly loop must call _split_req_by_standards"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_spec_checkpoint_split_test.py -v
```

Expected: FAIL.

- [ ] **Step 3: Add split helper**

Add a module-level helper in `container_orchestrator.py` near other helpers:

```python
def _split_req_by_standards(
    req_id: str, content: str, standards: list,
) -> list[tuple[str, str, str]]:
    """v112: 将一条 req + N 条 delivery_standards 拆成 N 条 sub-req。

    Returns list of (sub_id, sub_content, sub_standard_text) tuples.
    - 若 standards 少于 2 条 → 返回单条 (req_id, content, joined_text)
    - 若 standards ≥ 2 条 → 拆为 req_id.a / req_id.b / ... 每条带一条 standard
    - 超过 26 条时退化为 req_id.1 / req_id.2 / ... 数字后缀

    Sub-ids 保留原 req_id 作前缀（便于 fix graph 溯源到 parent req）。
    """
    if not standards:
        return [(req_id, content, "")]
    # Flatten dict entries ({content: ...}) to plain text
    std_texts = [
        s.get("content", "") if isinstance(s, dict) else str(s)
        for s in standards
    ]
    std_texts = [s for s in std_texts if s.strip()]
    if len(std_texts) <= 1:
        joined = "; ".join(std_texts)
        return [(req_id, content, joined)]
    # Multi-standard split
    out: list[tuple[str, str, str]] = []
    for i, std_text in enumerate(std_texts):
        if i < 26:
            suffix = chr(ord("a") + i)  # a, b, c, ...
        else:
            suffix = str(i - 25)  # 1, 2, ... after z
        sub_id = f"{req_id}.{suffix}"
        out.append((sub_id, content, std_text))
    return out
```

- [ ] **Step 4: Patch the HiveCoreRequirement assembly loop**

Edit `container_orchestrator.py:2810-2835`. Current:

```python
for i, req in enumerate(actionable):
    req_id = f"req-{req['id']}"
    content = req.get("content", "")
    utterance_parts.append(f"{i + 1}. {content}")

    # Build delivery standards text
    standards = req.get("delivery_standards", [])
    standards_text = ""
    if standards:
        std_items = [
            s.get("content", "") if isinstance(s, dict) else str(s)
            for s in standards
        ]
        standards_text = "; ".join(std_items)

    hc_req = HiveCoreRequirement(
        tags=self._infer_tags(content, artifact_type),
        domains=[],
        notes=content + (
            f"\n\nDelivery standards: {standards_text}"
            if standards_text else ""
        ),
    )
    requirements[req_id] = hc_req
```

Replace:

```python
for i, req in enumerate(actionable):
    req_id = f"req-{req['id']}"
    content = req.get("content", "")
    utterance_parts.append(f"{i + 1}. {content}")

    # v112: 按 delivery_standards 拆成 sub-req
    standards = req.get("delivery_standards", [])
    split_reqs = _split_req_by_standards(req_id, content, standards)

    for sub_id, sub_content, sub_std_text in split_reqs:
        hc_req = HiveCoreRequirement(
            tags=self._infer_tags(sub_content, artifact_type),
            domains=[],
            notes=sub_content + (
                f"\n\nDelivery standards: {sub_std_text}"
                if sub_std_text else ""
            ),
        )
        requirements[sub_id] = hc_req
```

- [ ] **Step 5: Run test to verify it passes**

```bash
pytest tests/v112_spec_checkpoint_split_test.py -v
```

Expected: 4/4 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_spec_checkpoint_split_test.py
git commit -m "feat(v112): req 按 delivery_standards 拆成 sub-req

单 req 含多条 standards → req-X.a/b/c 子 id，让 LLM acceptance 逐条
打分。acceptance schema 无需改（id 是 string）。"
```

---

### Task 9 (112-9): 包名 ASCII 约束

**Files:**
- Modify: `orchestration/container_orchestrator.py` (consensus prompt — grep 定位)
- Create: `tests/v112_ascii_package_name_test.py`

**Context:** v98 观察到 `com.loan超市.BackendApplication` → `mvn compile` 致死。consensus 阶段要硬约束包名字符。

**Prerequisite grep**（implementer 先做）：

```bash
grep -n "consensus.*prompt\|consensus_prompt\|consensus_system\|system_prompt.*consensus" orchestration/container_orchestrator.py | head -10
# 并搜索 R1 consensus phase 的 prompt 构造入口
grep -n "async def _run_consensus\|_build_consensus_prompt\|consensus_round_1" orchestration/container_orchestrator.py | head
```

定位 consensus phase 给 agent 发的 system prompt 或 instruction 构造位置。v103 的 "Tech stack lock injected" 位于 `container_orchestrator.py:9642-9653`，此处附近应该有 consensus prompt 组装可插入 ASCII 约束。

- [ ] **Step 1: Write failing test**

```python
# tests/v112_ascii_package_name_test.py
"""v112 #9: consensus prompt 加包名 ASCII 约束。"""
import inspect

from orchestration import container_orchestrator as co


def test_consensus_prompt_mentions_ascii_constraint():
    src = inspect.getsource(co)
    # At least one occurrence of the v112 ASCII rule text
    assert "ASCII" in src or "ascii" in src, (
        "v112: consensus prompt must mention ASCII package name rule"
    )
    # Must call out Java + Node package name constraints
    assert "Java" in src or "java" in src
    assert "Node" in src or "npm" in src or "package.json" in src


def test_consensus_prompt_specifies_allowed_charset():
    src = inspect.getsource(co)
    # At least one occurrence of the allowed character class
    allowed_patterns = [
        "[a-z0-9_-]",
        "[a-z0-9_.]",
        "lowercase",
        "小写",
    ]
    found = any(p in src for p in allowed_patterns)
    assert found, (
        f"v112: consensus prompt must specify allowed charset "
        f"(one of {allowed_patterns})"
    )


def test_ascii_rule_marked_v112():
    src = inspect.getsource(co)
    # Find the ASCII block and confirm it's tagged v112
    for marker in ("v112", "[v112]"):
        pos = src.find(marker)
        if pos > 0:
            chunk = src[pos:pos + 500]
            if "ASCII" in chunk or "ascii" in chunk:
                return
    raise AssertionError(
        "v112: ASCII rule text must be tagged with v112 marker"
    )
```

- [ ] **Step 2: Run test to verify it fails**

```bash
pytest tests/v112_ascii_package_name_test.py -v
```

Expected: FAIL — no ASCII/v112 constraint yet.

- [ ] **Step 3: Locate consensus prompt build site**

Run the grep commands above to find the consensus prompt construction point. Most likely near line 9640-9655 where tech_stack_lock is injected. The pattern to find is the line that returns / appends the final consensus system prompt. Note the exact variable name and insertion point.

- [ ] **Step 4: Inject ASCII constraint**

At the consensus prompt build site (the same region where `_compose_stack_lock_prompt` is called, near `container_orchestrator.py:9645`), append or prepend the ASCII rule. Example insertion after the tech_stack_lock block:

```python
# v112: 包名 ASCII 硬约束（防 com.loan超市 类致死错）
_ascii_pkg_rule = (
    "\n\n【包名字符约束 (v112)】\n"
    "- Java package 路径: 仅 [a-z0-9_.]（不允许中文 / unicode / 空格 / 大写）\n"
    "- Node package.json `name` 字段: 仅 [a-z0-9_-]\n"
    "- 目录结构与包路径一致 (com.example.project → "
    "src/main/java/com/example/project/)\n"
    "- 违反视为不可构建 —— 生成前必须校验。\n"
)
# Append to whatever variable holds the final system_prompt for consensus
# (e.g. if the construction is `full_prompt = identity + base + lock_prompt`,
# extend to `full_prompt = identity + base + lock_prompt + _ascii_pkg_rule`)
```

**Exact integration**: the implementer must read the surrounding 50 lines after locating the consensus prompt assembly to know the variable name. Insertion pattern: concatenate `_ascii_pkg_rule` onto the prompt string **after** the tech_stack_lock injection and **before** the prompt is passed to the agent.

- [ ] **Step 5: Run test to verify it passes**

```bash
pytest tests/v112_ascii_package_name_test.py -v
```

Expected: 3/3 PASS.

- [ ] **Step 6: Commit**

```bash
git add orchestration/container_orchestrator.py tests/v112_ascii_package_name_test.py
git commit -m "feat(v112): consensus prompt 加包名 ASCII 约束

防 com.loan超市 类 Java 包名 unicode 致死错；Node package.json name
也限制小写 ASCII。"
```

---

## Integration Test (运行所有 v112 tests)

After all 9 tasks complete:

```bash
cd /Users/prayer/yiju/backend
pytest tests/v112_*.py -v
```

Expected: **all passing** (testing each改动的源码级断言).

Regression check against existing tests:

```bash
pytest tests/orphan_rescue_test.py tests/v111_fatal_aware_revert_test.py \
  tests/r55_repo_access_sync_test.py tests/acceptance_precheck_hints_test.py \
  tests/code_backend_selfverify_prompt_test.py -v
```

Expected: all passing (no v112 改动破坏了 v109/v110/v111 机制).

---

## Self-Review Checklist

**Spec coverage check**：

| Spec task | Plan task | 状态 |
|---|---|---|
| 112-1 Scaffold clone 收紧 | Task 1 | ✅ |
| 112-2 Mock 惩罚 | Task 2 | ✅ |
| 112-3 Revert 同步依赖 | Task 3 | ✅ |
| 112-4 Selective 无进展保护 | Task 4 | ✅ |
| 112-5 Blocked-by-other | Task 5 | ✅ |
| 112-6a R5.5 full-path | Task 6 | ✅ |
| 112-6b R5.5 硬仲裁 | Task 7 | ✅ |
| 112-7 Req checkpoint 拆分 | Task 8 | ✅ |
| 112-8 orphan rescue 类型 | — | ⏭ 已在 v103 修复 |
| 112-9 包名 ASCII | Task 9 | ✅ |

**Type consistency**：
- `_reinstall_if_package_json_changed(repo_dirs: list[str])` — Task 3 定义、Task 4 升级路径复用 ✅
- `_qualify_file_path(self, aid, f)` — Task 6 定义、Task 7 硬仲裁复用 ✅
- `_selective_no_progress` counter — Task 4 定义、Task 4 重置点自洽 ✅
- `_split_req_by_standards(req_id, content, standards)` — Task 8 定义，调用点与返回类型一致 ✅

**Placeholder scan**：仅 Task 9 有 "先 grep 定位"（consensus prompt 构造点），这是必要的定位步骤，不是占位符。其他所有 step 都有完整代码。

---

## Commit Summary

共产生 **9 个独立 commits**，每个对应一个 task，遵循 `feat(v112): …` / `fix(v112): …` conventional format。

每 commit 包含：1 个 test 文件 (`tests/v112_*_test.py`) + 1-2 处源码修改。

所有 commits 落在当前工作目录 `/Users/prayer/yiju/backend`，分支 `aliyun`。
