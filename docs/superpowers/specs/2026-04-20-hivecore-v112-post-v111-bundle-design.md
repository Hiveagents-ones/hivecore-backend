# v112 — Post-v111 Bundle Design

**Status**: 由 v110.1 + v111 实测驱动
**Goal**: 突破 project 335 的 45% best 天花板，根治 v110/v111 留下的 4 类结构残留：Scaffold clone 污染、Mock 锁 best、Revert 副作用、LLM scoring 粒度不足
**Scope**: 10 项改动，约 2 周工期，3-agent smoke 目标 best ≥ 60%

---

## 背景（从 v110.1 + v111 实测）

| 轮次 | v110.1 (round 130) | v111 (round 131, 进行中) |
|---|---|---|
| R1 | 0% — Vite CSS 致命 | 7% — MetaTags querySelector 错 + /api/apps 500 |
| R2 | **45%** best (Mock API 锁死) | **39%** best (Mock API 若干) |
| R3 | 15% — global revert 扔掉 R3 6 个真 API 改进 | **44%** best (+5) |
| R4 | 15% — node_modules 脱锁 | 进行中 |
| R5 | 0% — 3 连跌早停 | — |

**4 类结构残留**：

1. **Scaffold clone 污染** — scaffold agent 被分配到主 frontend agent 的 ID，无 `repos` 参数默认 clone all → 主 agent reuse 时继承所有 repo 目录 → 前端在自己 ws-0 写 backend 代码、`pkill node` 试图重启后端，改动因 push pre-receive hook 被拒全部白写（但已烧掉 token + 占用 agent turn 上限）
2. **Mock 锁 best** — LLM acceptance 把 Mock 实现打 100%（"接口能跑通"），真 API 改动若短暂降分就被 revert 回 Mock；45% 成为天花板
3. **Revert 副作用** — regression revert 只回滚 git tracked files，`node_modules` 不同步；R2→R3 改 package.json 后 revert 回 R2 时 node_modules 与 package.json 版本错位 → Vite 构建错误雪崩
4. **LLM scoring 放大错** — 1 个致命文件（SharePopup.css / MetaTags.tsx）挂了 → LLM 将 19-26 个 req 全打 0%（实际是 "blocked by X" 而非 "missing"）→ 过早触发 regression 判定

---

## 设计原则

- **不引入容器级重构**：架构层 per-agent ECI container + ws-{i} volume + pre-receive hook 已足够，不上 bwrap/monorepo
- **prompt 层修复优先**：多数改动落在 orchestrator Python + LLM schema / prompt，不动 container 镜像
- **向后兼容**：单 repo 模式、非 multi-container 模式（sidecar_mode=False）走原路径
- **LLM 协作而非硬判**：112-2/5 都是给 LLM 加字段让它自己识别 Mock / blocked，不搞硬编码规则

---

## Architecture — P0（必做）

### 改动 1 (112-1): Scaffold clone 收紧

**问题**：`container_orchestrator.py:7213-7217` scaffold 阶段从 `scaffold_node.assigned_agent_ids[0]` 取 agent_id。对 multi-agent round（如 project 335），此 id 就是主前端 agent 的 id（Agent-335-1-e0e4f9）。第 7227-7229 `create_agent_clone(agent_id, role)` **无 repos 参数** → `workspace_manager.py:394-395` 默认 `repo_names = list(self._delivery_repos.keys())` → clone all。

主 agent 后续启动时 `workspace_manager.py:402-417` 的 **Reuse existing clone** 路径检测 `commit_count > 1` → 直接 `return agent_root` → **继承了 scaffold 留下的所有 repo 目录**，包括非 owner 的 backend。

**修复** `container_orchestrator.py:7225-7229`：

```python
# v112: scaffold clone 只带当前 agent owns 的 repos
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

**效果**：
- 前端 agent ws-0 只有 `frontend/` 子目录，不再有 `/workspace/backend`
- 前端 agent 物理上看不到 backend 代码 → 不会再去 "修" 然后被 push 拒绝
- 后端、UI agent 同理

**测试**：`tests/v112_scaffold_clone_scope_test.py`
- `test_scaffold_clone_respects_repo_layout`: 构造 `_repo_layout={frontend:[A], backend:[B]}`，scaffold agent_id=A，assert scaffold_dir 里只有 `frontend/` 子目录
- `test_scaffold_clone_fallback_no_layout`: `_repo_layout=None`，fallback 到原 `repos=None` 行为

---

### 改动 2 (112-2): Mock 惩罚

**问题**：LLM acceptance 把 Mock 实现（`return [hardcoded]` / `TODO: fetch real API` / 文件名 `apiMock.ts`）打 100%。R2 45% 里 6 个是 Mock 通过。agents 尝试改为真 API → 短暂降分 → regression revert 扔掉改动 → 锁死 Mock 状态。

**修复** `_acceptance.py:3503` `submit_requirements` schema 加字段：

```python
"is_mock_fallback": {
    "type": "boolean",
    "description": (
        "Set true ONLY when the implementation is a stub/mock: "
        "returns hardcoded arrays, reads from apiMock.ts / "
        "mockData.json, or contains TODO/FIXME for 'real API'. "
        "Do NOT mark true just because the data looks simple."
    ),
},
```

`scoring_prompt`（同文件 ~3463）追加判定规则：

```
## Mock 识别（v112）
以下情况必须标 is_mock_fallback=true：
- 接口返回硬编码数组/对象（`return [{id:1,...}, {id:2,...}]`）
- 数据来自 apiMock.ts / mockData.{ts,js,json} / `__mocks__/`
- 代码含 TODO / FIXME 指向 "real API" / "backend endpoint"
- 前端 Vite mock middleware（vite.config 里的 mockApi 插件）
- 后端 route handler 内是写死的 `res.json([...])` 常量
不要仅因数据结构简单就标 true —— 真实业务数据也可能简单。
```

`_acceptance.py:1312` `_post_process_per_requirement` 里重算分：

```python
# v112: Mock 实现分数×0.5（鼓励真 API）
for rid, rdata in per_req.items():
    if rdata.get("is_mock_fallback") and rdata.get("status") == "passed":
        original = rdata.get("score", 1.0)
        rdata["score"] = original * 0.5
        rdata["mock_penalty_applied"] = True
```

**效果**：
- Mock 通过 ≠ 真通过，打分从 1.0 降到 0.5
- best score 不再被 Mock 轻易锁死；改为真 API 的短暂降分在重算后可能仍 > best
- LLM 对 Mock 有明确识别标准（不依赖训练直觉）

**测试**：`tests/v112_mock_penalty_test.py`
- `test_submit_requirements_schema_has_is_mock_fallback`
- `test_scoring_prompt_contains_mock_identification_rules`
- `test_post_process_halves_mock_score`
- `test_non_mock_score_unchanged`

---

### 改动 3 (112-3): Revert 同步依赖

**问题**：`container_orchestrator.py:4820+` regression revert 只回滚 git tracked files（`git checkout best -- .`），`node_modules/` 不在 git → 保持 regression round 的状态。当 `package.json` 在 best-round 与 regression-round 之间变化时，回滚后 src 依赖旧 package.json 但 node_modules 是新 package.json 装的，构建错位。

**v110.1 证据**：R3 → revert → R4 `postcss-import 模块缺失`（因为 R3 装的 postcss-import 不在 R2 的 package.json 里）。

**修复**：在 global revert 和 selective revert 两条路径后都加一个 helper：

新增函数 `container_orchestrator.py`（放在 regression 处理函数附近）：

```python
def _reinstall_if_package_json_changed(
    clone_dir: str, repo_dirs: list[str],
) -> None:
    """v112: revert 后若 package.json 变了自动 npm ci/pnpm install。"""
    import subprocess
    for repo_dir in repo_dirs:
        # Did package.json or lock file change after revert?
        try:
            diff = subprocess.run(
                ["git", "diff", "HEAD@{1}", "--name-only"],
                cwd=repo_dir, capture_output=True, text=True, timeout=10,
            )
            changed = set((diff.stdout or "").strip().split("\n"))
        except Exception:
            changed = set()
        needs_install = any(
            f in changed for f in (
                "package.json", "package-lock.json",
                "pnpm-lock.yaml", "yarn.lock",
            )
        )
        if not needs_install:
            continue
        # Prefer lock file mode
        if os.path.isfile(os.path.join(repo_dir, "pnpm-lock.yaml")):
            cmd = ["pnpm", "install", "--frozen-lockfile"]
        elif os.path.isfile(os.path.join(repo_dir, "package-lock.json")):
            cmd = ["npm", "ci", "--ignore-scripts"]
        else:
            continue
        try:
            subprocess.run(
                cmd, cwd=repo_dir, capture_output=True,
                timeout=180, env={**os.environ, "NPM_CONFIG_REGISTRY":
                    os.environ.get("NPM_CONFIG_REGISTRY", "")},
            )
            logger.info(
                "[v112] Reinstalled deps in %s after revert", repo_dir,
            )
        except Exception as e:
            logger.warning(
                "[v112] Reinstall failed in %s: %s", repo_dir, e,
            )
```

在 regression branch 的 selective 和 fallback 路径里，revert 执行后调用：

```python
for aid in self._agent_instances:
    if "mcp" in aid:
        continue
    clone_dir = os.path.join(
        self.workspace.worktree_base, f"agent-{aid}",
    )
    # ...revert 逻辑...
    # v112: 依赖同步
    repo_dirs = list(self.workspace.iter_repo_dirs(clone_dir))
    _reinstall_if_package_json_changed(clone_dir, repo_dirs)
```

**效果**：revert 后 node_modules 自动跟 package.json 对齐，消除 v110.1 R4 类 "postcss-import 丢失" 雪崩。

**风险**：
- npm ci 耗时 30-180s（取决于 cache + mirror），revert 总耗时增加
- 若 mirror 配置缺失可能超时 → 用 `subprocess.run timeout=180` 保护

**测试**：`tests/v112_revert_reinstall_test.py`
- `test_reinstall_triggered_when_package_json_changed`: mock git diff 返回 package.json，assert `npm ci` 被调用
- `test_no_reinstall_when_only_src_changed`: 仅 .tsx 改动，assert 不 npm ci
- `test_prefers_pnpm_when_lock_exists`

---

## Architecture — P1（强烈建议）

### 改动 4 (112-4): Selective revert 无进展保护

**问题**：v111 selective revert 路径 `container_orchestrator.py:4984` 注释 "Don't increment on selective revert"。若 LLM 每轮都标 fatal_files → 每轮 selective → counter 永不增 → 最多跑到 `max_rounds=99`，token 成本爆炸。

**修复**：新增 `_selective_no_progress` 计数器 + 升级逻辑

```python
# 初始化（靠近 _consecutive_regressions 初始化处）
_selective_no_progress = 0

# selective revert 分支里（4820 附近）
if 0 < len(fatal_files) <= 10:
    # ...existing selective revert logic...
    _selective_no_progress += 1
    if _selective_no_progress >= 3:
        logger.warning(
            "[v112] 3 selective reverts without best update — "
            "escalating to global revert"
        )
        # 执行 global revert 同原 fallback 路径
        # ...global checkout best...
        _reinstall_if_package_json_changed(...)
        _consecutive_regressions += 1  # 升级后计入 consecutive
        _selective_no_progress = 0  # 重置
else:
    # 原 fallback 路径
    _consecutive_regressions += 1

# best 更新时重置
if score > _best_score:
    # ...existing best-update logic...
    _consecutive_regressions = 0
    _selective_no_progress = 0  # v112: best 更新也重置
```

**效果**：
- selective 路径最多 3 轮无进展即升级 global，不再无限刷
- 升级后若 global 也 3 轮无进展 → 原 3-consecutive 早停

**测试**：`tests/v112_selective_no_progress_test.py`
- `test_selective_counter_increments_when_best_not_updated`
- `test_selective_counter_resets_on_best_update`
- `test_3_selective_escalates_to_global`

---

### 改动 5 (112-5): Blocked-by-other_req

**问题**：v111 R1 MetaTags 崩溃 → LLM 将 26 个 req 全打 0%（`fail` status + `missing` detail）。实际这 26 个里大部分是"页面白屏无法验证"而非"未实现"。放大后立刻触发 regression 检测。

**修复** `_acceptance.py:3503` `submit_requirements` schema 加字段：

```python
"blocked_by_other_req": {
    "type": "string",
    "description": (
        "When this req's failure is caused by another req's fatal "
        "bug (e.g. white screen from broken component blocks all UI "
        "verification), set this to the blocking req's id. Empty "
        "string when this req's failure is its own fault (not "
        "implemented / implemented wrong)."
    ),
},
```

`scoring_prompt` 追加：

```
## 阻塞识别（v112）
若某 req fail 是因为另一个 req 的致命 bug（页面白屏、接口全 500 等）
阻塞验证路径，将 blocked_by_other_req 设为源头 req 的 id。
这样分数会降半而非归零，避免 1 个致命 bug 放大成 N 个 0%。
仅当确实是自身未实现 / 实现错时留空。
```

`_post_process_per_requirement` 里重算：

```python
for rid, rdata in per_req.items():
    blocker = rdata.get("blocked_by_other_req", "") or ""
    if blocker and blocker in per_req and rdata.get("status") == "failed":
        original = rdata.get("score", 0.0)
        # blocked 的 req 拿 0.5（而非 0），同时标注
        rdata["score"] = max(original, 0.5)
        rdata["blocked_adjustment"] = True
```

**效果**：
- 1 个致命 bug 影响下，blocked reqs 打 0.5 不再打 0
- regression 检测（`_regressed_reqs` 逻辑在 `_acceptance.py:5007+`）不再过载
- v110.1 R3 的"19 reqs 全回归"症状消失

**测试**：`tests/v112_blocked_by_other_test.py`
- `test_submit_requirements_schema_has_blocked_by_other_req`
- `test_scoring_prompt_contains_blocking_rule`
- `test_blocked_req_score_raised_to_half`
- `test_unblocked_req_score_unchanged`

---

### 改动 6a (112-6a): R5.5 conflict detection 用 full path

**问题**：`container_orchestrator.py:11281-11298` 遍历 `plan.subtasks[].files`，`f` 字段是 agent plan 生成的字符串，多数情况 agents 写 bare filename（`package.json`）而非 full path（`frontend/package.json`）。multi-repo 项目里两 agents 改**不同 repo 的同名文件** 被误判为冲突。

**v111 证据**：R5.5 log `('package.json', ['Agent-335-1-e0e4f9', 'Agent-335-2-6cda2e'])` — 实际是 frontend/package.json + backend/package.json，没真冲突。

**修复**：在遍历前给每个 f 按 subtask 的 agent owner 补 repo prefix

```python
# v112: 按 subtask owner 补 repo prefix，消除 bare filename 假冲突
def _qualify_file_path(aid: str, f: str) -> str:
    """把 bare filename 按 agent_id 映射到 repo_layout 里的 repo
    prefix；若 f 已含 '/' 前缀则不动。"""
    if "/" in f and not f.startswith("/"):
        return f  # 已带路径
    # 查 agent owns 的 repo（第一个）
    if self._repo_layout:
        for repo_name, roles in self._repo_layout.items():
            if aid in roles:
                return f"{repo_name}/{f}"
    return f  # 无 layout 时保持原样

# 替换原循环
for aid, plan in agent_plans_data.items():
    for st in plan.get("subtasks", []):
        for f in st.get("files", []):
            qf = _qualify_file_path(aid, f)
            all_plan_files.setdefault(qf, []).append(aid)
```

**效果**：`frontend/package.json` 和 `backend/package.json` 分别 bucket，不再误报冲突。

**测试**：`tests/v112_r55_full_path_conflict_test.py`
- `test_bare_filename_qualified_by_agent_repo`
- `test_already_prefixed_path_unchanged`
- `test_cross_repo_same_filename_no_longer_conflicts`

---

### 改动 6b (112-6b): R5.5 硬仲裁兜底

**问题**：6a 处理完仍可能有真冲突（两 agent 都要改 `frontend/src/styles/index.css`）。现有 R5.5 review 流程（LLM 让 agents 协商）不一定收敛。

**修复**：R5.5 review 后 2 轮仍有冲突 → orchestrator 硬判归 repo owner。`container_orchestrator.py:11629+` post-R5.5 处理：

```python
if file_conflicts and review_round >= 2:
    logger.warning(
        "[v112] 2 rounds of R5.5 review failed to resolve %d "
        "conflict(s) — hard arbitration by repo owner",
        len(file_conflicts),
    )
    for f, contenders in list(file_conflicts.items()):
        # Strip repo prefix to find owner repo
        repo_name = f.split("/", 1)[0] if "/" in f else None
        owner_agents = (
            self._repo_layout.get(repo_name, [])
            if repo_name and self._repo_layout else []
        )
        if owner_agents:
            winner = owner_agents[0]
            logger.info(
                "[v112] conflict on %s → winner=%s (repo=%s owner)",
                f, winner, repo_name,
            )
            # Remove the file from non-winner plans
            for aid in contenders:
                if aid == winner:
                    continue
                for st in agent_plans_data[aid].get("subtasks", []):
                    st["files"] = [
                        x for x in st.get("files", [])
                        if _qualify_file_path(aid, x) != f
                    ]
```

**效果**：R5.5 review 卡死的冲突强制归 repo 主 owner；避免同一文件被两 agent 同时改造成 merge 冲突。

**测试**：`tests/v112_r55_hard_arbitration_test.py`
- `test_hard_arbitration_assigns_to_repo_owner`
- `test_no_arbitration_when_no_repo_layout`
- `test_non_winner_plan_stripped_of_conflict_file`

---

## Architecture — P2（随 P0/P1 一起上）

### 改动 7 (112-7): Req checkpoint 拆分

**问题**：单个 req 如 `req-1553` 包含多个 delivery_standards（"100% 还原 Google Play 2026 风格; 响应式适配手机竖屏; 卡片支持热/新标签; 页面加载≤1.5 秒"）。LLM acceptance 只整体打 0/部分/100 → 粒度损失，SLA 维度（加载时间、样式还原度）从不参考。

**修复**：不改 acceptance schema，在 **AA spec 生成阶段** 把 delivery_standards 拆成多条 sub-req。

`_spec.py`（具体位置需定位 collect_spec 里 requirements 构造处）LLM prompt 加：

```
## 粒度拆分（v112）
当某 requirement 的 delivery standards 包含多个独立验证维度
（样式/性能/响应式/特定交互）时，将其拆为多条子需求：
输入："req-1553 delivery_standards: 100% 还原 X 风格; 页面加载≤1.5s"
拆为:
  - id: "req-1553.a", notes: "...", delivery_standards: "100% 还原 X 风格"
  - id: "req-1553.b", notes: "...", delivery_standards: "页面加载≤1.5s"
保持语义完整（不要拆出"xxxx 和 xxxx"这种成对条件）；
每条子需求独立可验证；原 id 作为前缀便于溯源。
```

**效果**：
- 26 reqs → 可能拆到 60-80 reqs
- LLM acceptance 逐条打分，SLA 维度（性能、样式还原）有了独立分
- acceptance schema 零改动（`id: "req-1553.a"` 是 string，现有代码都兼容）
- v110.1 R3 的"1 个文件挂→19 reqs 0%" 放大效应被 112-5 的 blocked 机制吸收；拆分后进一步提升可诊断性

**风险**：
- reqs 数量翻倍 → acceptance LLM 输出变长，token 成本上升 20-30%
- 拆分质量取决于 LLM；过度拆可能产生"伪 checkpoint"（拆成"按钮颜色 / 按钮位置"等琐碎条目）→ prompt 里 "独立可验证" 约束要严

**测试**：`tests/v112_spec_checkpoint_split_test.py`
- `test_spec_prompt_contains_split_rule`
- `test_multi_standard_req_split_into_sub_ids`（mock LLM）
- `test_single_standard_req_not_split`
- `test_parent_req_id_preserved_as_prefix`

---

## Architecture — P3（小修，1 天）

### 改动 8 (112-8): Orphan rescue 类型保护

**问题**：v98 observation "1953 行 `skip non-dict subtask entry: 'X'`" — 某处迭代 `for v in subtasks` 时 `subtasks` 是 str 而非 list，按字符迭代。

**修复**：需要 grep 定位具体代码位置，加 `isinstance(subtasks, list)` guard：

```python
if not isinstance(subtasks, list):
    logger.warning(
        "[v112] orphan rescue: subtasks is %s not list, skipping",
        type(subtasks).__name__,
    )
    return
```

**测试**：`tests/v112_orphan_rescue_type_test.py` — 传 str / dict / None，assert 不按字符迭代。

### 改动 9 (112-9): 包路径 ASCII 约束

**问题**：v98 `com.loan超市.BackendApplication` → `mvn compile` 必死。类似风险在 Node `package.json` 的 `name` 字段。

**修复**：consensus 阶段注入约束：

`_consensus.py`（具体位置需定位）在 LLM prompt 里加：

```
## 包名约束（v112）
- Java package: 仅 [a-z0-9_.]（不允许中文、unicode）
- Node package name: 仅 [a-z0-9_-]
- 包路径与 repo 结构一致（com.example.project → src/main/java/com/example/project/）
违反视为不可构建。
```

**测试**：`tests/v112_ascii_package_name_test.py` — consensus prompt 包含约束文本。

---

## 非目标（v112 不做）

- ❌ bwrap / nsjail / mount namespace — 架构层已 per-agent ECI container + ws-{i} volume + pre-receive hook 三重隔离
- ❌ Monorepo 改造 — 下游交付流程改动太大
- ❌ user-in-the-loop / 人工审阅 — 破坏自动化定位
- ❌ API 401 refresh + retry — 无实测证据（之前误报 v110.1 R6 crash）
- ❌ tech_stack flip-flop 硬约束 — v103 已 ship，v111 R2/R3 验证稳定
- ❌ T5 owner enum — v108 已 ship（`{backend, frontend, ui, contract}` + fullstack→None + 3 次重试）
- ❌ PreCheck vs CollectURLs 检测统一 — v108.1 + v110 已缓解症状，根因修复推 v113
- ❌ per-agent best snapshot / cherry-pick — v111 selective 够用，更复杂留 v113
- ❌ Domain brief (AA 自动生成) — 112-7 checkpoint 拆分先跑一轮观察效果；若 LLM 仍用不好 delivery_standards 再 v113 补

---

## Tests 总览

每项改动配一个测试文件，合计 9 个：

```
tests/v112_scaffold_clone_scope_test.py        # 112-1
tests/v112_mock_penalty_test.py                 # 112-2
tests/v112_revert_reinstall_test.py             # 112-3
tests/v112_selective_no_progress_test.py        # 112-4
tests/v112_blocked_by_other_test.py             # 112-5
tests/v112_r55_full_path_conflict_test.py       # 112-6a
tests/v112_r55_hard_arbitration_test.py         # 112-6b
tests/v112_spec_checkpoint_split_test.py        # 112-7
tests/v112_orphan_rescue_type_test.py           # 112-8
tests/v112_ascii_package_name_test.py           # 112-9
```

**源码级测试策略**：多数断言只读代码（schema 字段存在、prompt 文本包含、分支条件存在），不跑真实 LLM —— 和 v109/v110/v111 一致，保持快速。

---

## 风险 × 缓解

| 风险 | 缓解 |
|---|---|
| 112-1 scaffold 限 repo 后，agent 看不到其他 repo 的 API 契约无法对齐 | 契约放 `/shared/contracts/` 全 agent 都能读；如有跨 repo 依赖走 `/shared/messages/ACTION_REQUEST.md` |
| 112-2 Mock 识别误报（把简单真实现当 Mock 扣分） | prompt 明确"不要仅因数据简单就标"；加 `mock_penalty_applied` 字段便于事后审计 |
| 112-3 npm ci 超时 | `timeout=180`；失败降级为 warning 不 abort revert |
| 112-4 selective 升级 global 后 node_modules 同 112-3 一起处理 | 升级分支复用 `_reinstall_if_package_json_changed` |
| 112-5 LLM 滥用 blocked_by_other_req（所有 fail 都说 blocked） | prompt "仅当确实是自身未实现留空"；加 `blocked_adjustment` 字段审计 |
| 112-6b 硬仲裁剥夺某 agent 的 subtask 导致缺口 | 仲裁后 orchestrator 必须给 loser agent 发 ACTION_REQUEST，请求 winner 实现 loser 依赖的部分 |
| 112-7 拆分后 req 数翻倍，token 成本上升 | "最多拆 4 条"软约束；observability 监控 token delta |

---

## 成功标准

| 指标 | 基线 (v111) | 目标 (v112 smoke) |
|---|---|---|
| project 335 best score | 44% (R3 观察) / 预估终态 ~50% | **≥ 60%** |
| Round token 成本 | baseline | **↓ 15-25%**（112-1 减 clone + ws 写入开销） |
| R3+ 极低分 (≤10%) 发生率 | v110.1 R3/R5 命中 | **0%**（112-3 + 112-4 + 112-5 三重保护） |
| Action items owner=fullstack 条目 | 已 0（v108 ship） | 维持 0 |
| v111 selective revert 被使用但不触发 3 连升级 | 未测试（v111 未触发 selective） | 如果触发，验证升级逻辑正常 |

---

## 实施顺序

```
day 1-2: 112-1 (scaffold clone) + 112-8 (orphan type) + 112-9 (ASCII) 一起 ship
day 3-5: 112-2 (mock) + 112-5 (blocked) 同批（都改 acceptance schema + post_process）
day 6-7: 112-3 (revert reinstall) + 112-4 (selective no-progress) 同批（都改 regression 分支）
day 8-9: 112-6a (full-path) + 112-6b (hard arbitration) 同批（都改 R5.5 conflict）
day 10-11: 112-7 (spec checkpoint 拆分) 单项（改 AA _spec.py，较独立）
day 12-14: 集成 smoke project 335，观察收敛到 60%+，回归现有 project
```

**共 ~2 周**。各 task 顺序内独立，允许 TDD + frequent commits + 每项独立 PR。
