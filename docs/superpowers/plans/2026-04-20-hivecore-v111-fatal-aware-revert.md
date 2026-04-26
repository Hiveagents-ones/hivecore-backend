# v111 Fatal-aware Regression Revert Plan

> **For agentic workers:** REQUIRED SUB-SKILL: superpowers:subagent-driven-development. 单 task TDD.

**Goal**: 让 regression handler 在 LLM 标记 `fatal_files` 时只 revert 那些文件，保留其他改进。

**Architecture**: 加 `fatal_files` 到 submit_score schema + scoring prompt 指导 + container_orchestrator 选择性 revert 分支。

**Spec**: `/Users/prayer/yiju/backend/docs/superpowers/specs/2026-04-20-hivecore-v111-fatal-aware-revert-design.md`

---

### Task 1: fatal_files schema + prompt + selective revert

**Files**:
- Modify: `orchestration/_acceptance.py`（submit_score tool schema 行 ~3339-3380；scoring_prompt 行 3463-3483）
- Modify: `orchestration/container_orchestrator.py`（regression branch 行 ~4820-4847）
- Create: `tests/v111_fatal_aware_revert_test.py`

- [ ] **Step 1: 写 6 个 failing test**

```python
# -*- coding: utf-8 -*-
"""v111 — fatal-aware regression revert tests."""
import inspect

from orchestration import _acceptance, container_orchestrator as co


def test_submit_score_schema_has_fatal_files():
    """submit_score tool schema must include fatal_files: array."""
    src = inspect.getsource(_acceptance)
    # The submit_score tool definition lives near 'name': 'submit_score'
    pos = src.find('"name": "submit_score"')
    assert pos > 0, "submit_score tool not found"
    # Within ~3000 chars after submit_score declaration, fatal_files
    # should be defined as a property.
    chunk = src[pos:pos + 3000]
    assert '"fatal_files"' in chunk, (
        "v111: submit_score schema must add fatal_files property"
    )
    assert '"type": "array"' in chunk, (
        "v111: fatal_files must be array type"
    )


def test_scoring_prompt_mentions_fatal_files():
    """scoring_prompt must instruct LLM about fatal_files semantics."""
    src = inspect.getsource(_acceptance)
    # scoring_prompt = ( ... ) lives around line 3463
    pos = src.find("scoring_prompt = (")
    assert pos > 0
    # Look forward up to 4000 chars for the fatal_files guide
    chunk = src[pos:pos + 4000]
    assert "fatal_files" in chunk, (
        "v111: scoring_prompt missing fatal_files guidance"
    )
    # Should warn about not over-listing
    assert ("少数文件" in chunk or "1-3" in chunk), (
        "v111: scoring_prompt missing 'few files' guidance"
    )


def test_selective_revert_when_fatal_files_set():
    """container_orchestrator regression branch must check fatal_files."""
    src = inspect.getsource(co)
    # The new selective branch should iterate fatal_files and call
    # `git checkout best -- {fpath}` (templated string)
    assert 'fatal_files = acceptance.get("fatal_files"' in src, (
        "v111: regression handler must read fatal_files"
    )
    # Per-file checkout uses fpath variable (template arg of subprocess)
    assert '"git", "checkout", "best", "--", fpath' in src, (
        "v111: per-file revert via git checkout best -- fpath missing"
    )


def test_global_revert_fallback_when_empty():
    """When fatal_files is empty/missing, must fall back to global revert."""
    src = inspect.getsource(co)
    # Original 'git checkout best -- .' (the dot, full revert) must still
    # exist in the fallback branch
    assert '"git", "checkout", "best", "--", "."' in src, (
        "v111: full-revert fallback (checkout best -- .) must remain"
    )


def test_sanity_cap_branch_present():
    """The selective branch must guard against fatal_files > 10."""
    src = inspect.getsource(co)
    # Either a `len(fatal_files) <= 10` or `> 10` check must be present
    assert ("len(fatal_files) <= 10" in src
            or "len(fatal_files) > 10" in src), (
        "v111: missing sanity cap on fatal_files length"
    )


def test_selective_revert_logs_v111_marker():
    """Selective revert must log a [v111] marker for observability."""
    src = inspect.getsource(co)
    assert "[v111]" in src, (
        "v111: selective revert path missing [v111] log marker"
    )
```

- [ ] **Step 2: 跑 test 验证全 fail**

```bash
cd /Users/prayer/yiju/backend && pytest tests/v111_fatal_aware_revert_test.py -v
```

Expected: 6 fail（schema/prompt/source 都没有 fatal_files 相关）

- [ ] **Step 3: 改 `_acceptance.py` 加 fatal_files schema**

定位 `_acceptance.py:3339-3380` 的 `submit_score` tool 定义。`properties` 字典里追加：

```python
            "fatal_files": {
                "type": "array",
                "items": {"type": "string"},
                "description": (
                    "When score drops sharply due to 1-3 specific "
                    "files (e.g. import error blocking page render, "
                    "build error, runtime crash), list those file "
                    "paths. Leave empty ([]) for normal score drops "
                    "where many files contribute."
                ),
            },
```

注意：放在 `properties` 内部任何 sibling 位置都可以；不要改 `required` 列表（fatal_files 是可选的）。

- [ ] **Step 4: 改 `_acceptance.py` 在 scoring_prompt 加指导**

定位 `scoring_prompt = (` 起始行（约 3463）。在闭合 `)` 之前的 `"...based on pass rate.\n"` 之后追加：

```python
            "\n## fatal_files 判定（v111）\n"
            "如果分数因 1-3 个具体文件而显著下降（import 错误 / "
            "build 失败 / 运行时崩溃 / 阻塞页面渲染），列出这些"
            "文件路径到 fatal_files。否则留空 []。\n"
            "不要列\"功能未实现\"类的文件 —— 那是要补的内容，"
            "不是 fatal。\n"
```

（保持 scoring_prompt 是单一的 Python 字符串拼接表达式，加在结尾即可。）

- [ ] **Step 5: 改 `container_orchestrator.py` regression 分支为 if/else**

定位 `container_orchestrator.py:4820`：

```python
elif round_num > 1 and score < _best_score:
    # Regressed — revert agent clones to best tag
    logger.warning(
        "Regression: %.0f%% < best %.0f%% (round %d). "
        "Reverting to best checkpoint.",
        score * 100, _best_score * 100, _best_round,
    )
    for aid, inst in self._agent_instances.items():
        if "mcp" in aid:
            continue
        clone_dir = os.path.join(...)
        if os.path.isdir(os.path.join(clone_dir, ".git")):
            try:
                subprocess.run(
                    ["git", "checkout", "best", "--", "."],
                    cwd=clone_dir, ...
                )
                subprocess.run(
                    ["git", "checkout", "best"],
                    cwd=clone_dir, ...
                )
            except Exception:
                pass
    # ...force-push code...
    _consecutive_regressions += 1
    if _consecutive_regressions >= 3:
        ...
```

替换为（**保留原 fallback 全 revert 代码**，只在前面加 if-selective 分支）：

```python
elif round_num > 1 and score < _best_score:
    # v111: prefer selective revert when LLM marks specific
    # fatal_files; fall back to global revert otherwise.
    fatal_files = acceptance.get("fatal_files", []) or []
    if 0 < len(fatal_files) <= 10:
        logger.warning(
            "Regression: %.0f%% < best %.0f%% (round %d). "
            "Selective revert: %d fatal_files",
            score * 100, _best_score * 100, _best_round,
            len(fatal_files),
        )
        for aid, inst in self._agent_instances.items():
            if "mcp" in aid:
                continue
            clone_dir = os.path.join(
                self.workspace.worktree_base,
                f"agent-{aid}",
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
        # Force-commit + push the reverted files so delivery bare
        # repos receive the corrected state for next round's
        # clone_for_acceptance.
        if self._use_delivery_repo:
            for aid2, _ in self._agent_instances.items():
                if "mcp" in aid2:
                    continue
                clone2 = os.path.join(
                    self.workspace.worktree_base,
                    f"agent-{aid2}",
                )
                for repo_dir in (
                    self.workspace.iter_repo_dirs(clone2)
                ):
                    try:
                        subprocess.run(
                            ["git", "add", "-A"],
                            cwd=repo_dir,
                            capture_output=True, timeout=10,
                        )
                        subprocess.run(
                            ["git", "commit", "-m",
                             f"v111 selective revert "
                             f"{len(fatal_files)} fatal_files"],
                            cwd=repo_dir,
                            capture_output=True, timeout=10,
                        )
                        subprocess.run(
                            ["git", "push", "--force",
                             "origin", "HEAD:main"],
                            cwd=repo_dir,
                            capture_output=True, timeout=15,
                        )
                    except Exception:
                        pass
        # Selective revert is partial recovery — do NOT bump
        # _consecutive_regressions counter.
    else:
        # Fallback: empty fatal_files OR > 10 → original global
        # revert behavior unchanged.
        logger.warning(
            "Regression: %.0f%% < best %.0f%% (round %d). "
            "Reverting to best checkpoint (fatal_files=%d, "
            "fallback to global revert).",
            score * 100, _best_score * 100, _best_round,
            len(fatal_files),
        )
        for aid, inst in self._agent_instances.items():
            if "mcp" in aid:
                continue
            clone_dir = os.path.join(
                self.workspace.worktree_base,
                f"agent-{aid}",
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
        # Force-push reverted state to delivery bare repos
        # (existing logic, unchanged)
        if self._use_delivery_repo:
            for aid2, _ in self._agent_instances.items():
                if "mcp" in aid2:
                    continue
                clone2 = os.path.join(
                    self.workspace.worktree_base,
                    f"agent-{aid2}",
                )
                for repo_dir in (
                    self.workspace.iter_repo_dirs(clone2)
                ):
                    try:
                        subprocess.run(
                            ["git", "push", "--force",
                             "origin", "HEAD:main"],
                            cwd=repo_dir,
                            capture_output=True, timeout=15,
                        )
                    except Exception:
                        pass
            logger.info(
                "Delivery bare repos reverted to best"
            )
        # Early exit on consecutive regressions (fallback path
        # only — selective revert doesn't increment)
        _consecutive_regressions += 1
        if _consecutive_regressions >= 3:
            logger.warning(
                "3 consecutive regressions — stopping "
                "early. Delivering best round %d (%.0f%%)",
                _best_round, _best_score * 100,
            )
            if _best_result:
                deliver = _best_result
                deliver_score = _best_score
                is_deliverable = deliver_score >= 0.5
                final_result.update({
                    "success": is_deliverable,
                    **deliver,
                })
            break
```

- [ ] **Step 6: 跑全测试通过**

```bash
cd /Users/prayer/yiju/backend && pytest tests/v111_fatal_aware_revert_test.py -v
```

Expected: 6 pass

```bash
pytest tests/v111_fatal_aware_revert_test.py \
       tests/v110_no_env_failed_test.py \
       tests/v110_1_supervisor_post_verify_test.py \
       tests/acceptance_precheck_hints_test.py -v
```

Expected: 全 pass（无回归）

- [ ] **Step 7: Commit**

```bash
cd /Users/prayer/yiju/backend
git add orchestration/_acceptance.py orchestration/container_orchestrator.py tests/v111_fatal_aware_revert_test.py
git commit -m "feat(v111): fatal-aware regression revert preserves non-fatal changes

v110.1 R3 case: backend agent改 6 个 Mock API 为真实现 (improvement)
但前端 SharePopup.css default export bug 导致白屏阻塞 19 reqs 评分。
全 revert 把 R3 backend 真改进也回退了。

Add fatal_files: array to submit_score tool schema. Scoring prompt
instructs LLM to list 1-3 specific blocker files (import error /
build error / runtime crash) when score drops sharply.

Regression handler: if 0 < len(fatal_files) <= 10, only revert those
files via 'git checkout best -- <file>', preserving other round
changes. Otherwise fallback to original global revert. Selective
revert does not bump _consecutive_regressions counter."
```

8. Do NOT push.

## Self-review

Spec coverage: ✅ schema / prompt / selective branch / fallback / sanity cap / log marker 全 6 项 test 都有
Placeholder scan: ✅ 无 TBD
Type consistency: ✅ `fatal_files` 命名贯穿
