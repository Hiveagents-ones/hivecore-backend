# v111 — Fatal-aware regression revert Design

**Status**: 由 v110.1 R3 case 驱动
**Goal**: 当回归发生时，只 revert LLM 标记为 "fatal" 的少数文件，保留 round 内其他改进

---

## Root Cause（从 v110.1 R3 实测）

R3 vs R2 数据：
- R2 deterministic = 45%（19 reqs pass）
- R3 deterministic = 15%（6 reqs pass，但**这 6 个在 R2 都 fail** —— R3 改 Mock 为真 API）
- R3 regressed 19 reqs：**全部因为 1 个文件**（`SharePopup.css` default export 错误导致白屏阻塞所有 UI 渲染）

当前 regression handler（`container_orchestrator.py:4820-4847`）：
```python
elif round_num > 1 and score < _best_score:
    logger.warning("Regression: %.0f%% < best %.0f%% ...")
    for aid in self._agent_instances:
        ...
        git checkout best -- .   # ← 全 revert
        git checkout best
```

结果：R3 backend 6 个真实 API 实现也被 revert 回 R2 的 Mock 状态，agent 工作白费。

## 设计原则

- **保留好工作**：分数下降不等于全部改动都坏
- **LLM 知道 fatal 在哪**：白屏 / build error / runtime crash 通常来自少数文件
- **降级安全**：LLM 漏报时 fallback 到全 revert

## Architecture

### 改动 1: acceptance scoring tool schema

`_acceptance.py` 的 `submit_score` tool（lines ~3339-3380 区域）增加字段：

```python
"properties": {
    ...existing fields...,
    "fatal_files": {
        "type": "array",
        "items": {"type": "string"},
        "description": (
            "When score drops sharply due to 1-3 specific files "
            "(e.g. import error blocking page render, build error, "
            "runtime crash), list those file paths. Leave empty "
            "([]) for normal score drops where many files contribute."
        ),
    },
}
```

`scoring_prompt`（行 3463-3483）追加指导：
```
## fatal_files 判定（v111）
如果分数因 1-3 个具体文件而显著下降（import 错误 / build 失败 / 运行时崩溃 / 阻塞页面渲染），
列出这些文件路径到 fatal_files。否则留空 []。
不要列"功能未实现"类的文件 —— 那是要补的内容，不是 fatal。
```

### 改动 2: regression handler 选择性 revert

`container_orchestrator.py:4820` 的 regression branch：

```python
elif round_num > 1 and score < _best_score:
    fatal_files = acceptance.get("fatal_files", []) or []
    # Sanity cap: > 10 files likely means LLM gave up on selectivity
    if 0 < len(fatal_files) <= 10:
        # v111: selective revert
        logger.warning(
            "Regression: %.0f%% < best %.0f%% (round %d). "
            "Selective revert: %d fatal_files",
            score * 100, _best_score * 100, _best_round,
            len(fatal_files),
        )
        for aid in self._agent_instances:
            if "mcp" in aid:
                continue
            clone_dir = os.path.join(
                self.workspace.worktree_base, f"agent-{aid}",
            )
            if os.path.isdir(os.path.join(clone_dir, ".git")):
                for fpath in fatal_files:
                    try:
                        subprocess.run(
                            ["git", "checkout", "best", "--", fpath],
                            cwd=clone_dir,
                            capture_output=True, timeout=10,
                        )
                    except Exception:
                        pass
                logger.info(
                    "[v111] %s reverted %d fatal_files, "
                    "preserving other R%d changes",
                    aid, len(fatal_files), round_num,
                )
        # NO global checkout — preserve other R{n} changes
        # Force-push reverted files to delivery bare repos so
        # clone_for_acceptance gets the corrected state
        if self._use_delivery_repo:
            for aid2 in self._agent_instances:
                if "mcp" in aid2:
                    continue
                clone2 = os.path.join(
                    self.workspace.worktree_base, f"agent-{aid2}",
                )
                for repo_dir in self.workspace.iter_repo_dirs(clone2):
                    try:
                        subprocess.run(
                            ["git", "add", "-A"],
                            cwd=repo_dir, capture_output=True, timeout=10,
                        )
                        subprocess.run(
                            ["git", "commit", "-m",
                             f"v111 selective revert {len(fatal_files)} fatal_files"],
                            cwd=repo_dir, capture_output=True, timeout=10,
                        )
                        subprocess.run(
                            ["git", "push", "--force",
                             "origin", "HEAD:main"],
                            cwd=repo_dir, capture_output=True, timeout=15,
                        )
                    except Exception:
                        pass
        # Don't increment _consecutive_regressions on selective revert
        # (it's a partial recovery, not a full reset)
    else:
        # Fallback: empty fatal_files OR > 10 → original behavior
        # (existing code unchanged)
        logger.warning(
            "Regression: %.0f%% < best %.0f%% (round %d). "
            "Reverting to best checkpoint (fatal_files=%d, "
            "fallback to global revert).",
            score * 100, _best_score * 100, _best_round,
            len(fatal_files),
        )
        # ...existing global revert code...
        _consecutive_regressions += 1
        if _consecutive_regressions >= 3:
            ...existing early stop code...
```

**关键决策**：
- `1 ≤ len(fatal_files) ≤ 10` → selective
- empty 或 > 10 → fallback 全 revert（safety）
- selective revert **不**增加 `_consecutive_regressions`（partial recovery）

### 非目标

- 不改变 best-round checkpoint 逻辑（`Checkpoint: new best score` 仍由 score > _best_score 触发）
- 不改 PreCheck / Acceptance 其他评分维度
- 不实现 per-agent best snapshot 或 cherry-pick（更复杂的 v112 候选）

## Tests

`tests/v111_fatal_aware_revert_test.py`:

1. **test_submit_score_schema_has_fatal_files**: tool schema includes `fatal_files: array of string`
2. **test_scoring_prompt_mentions_fatal_files**: scoring_prompt 文本包含 "fatal_files" 和"少数文件"指导
3. **test_selective_revert_when_fatal_files_set**: source-level 检查 `git checkout best -- {fpath}` 出现
4. **test_global_revert_fallback_when_empty**: source-level 检查存在 `else: ... 全 revert` 分支
5. **test_global_revert_fallback_when_over_10**: source-level 检查 `len(fatal_files) > 10` 分支
6. **test_selective_revert_logs_v111_marker**: 检查 `[v111]` log 标记存在

## Risk

| Risk | Mitigation |
|---|---|
| LLM 漏报 fatal_files | empty list → fallback 全 revert |
| LLM 滥列（10+ files）| sanity cap → fallback 全 revert |
| Selective revert 后仍残留问题 | 下轮 acceptance 会再评分；若 score 再降，仍触发 |
| LLM cost 多了 fatal_files 字段 | 单字段开销可忽略 |
