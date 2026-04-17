---
name: anti-regression
description:
  Fix round 防回归工作流。当你在 fix round 收到 PASSED/REGRESSION feedback 时，
  必须使用此 skill 保护已通过 req 的代码不被重写。
  触发场景：系统提示"PASSED requirements (DO NOT BREAK)"、收到 REGRESSION 警告、任何 fix round 开始时。
---

# Anti-Regression Workflow

修复轮次防止已通过 req 回归。原则：**只改未通过 req 相关代码，保护已通过 req 实现**。

## 何时使用

- Fix round 开始（feedback 含 "PASSED requirements (DO NOT BREAK)"）
- 收到 REGRESSION 警告
- orchestrator 已自动 revert 部分文件（feedback 含 "auto-reverted matching files"）

## 必须执行的工作流

### 1. 进入 fix round 后，**第一件事**：查看相对 best checkpoint 的变更

```bash
bash "$CLAUDE_SKILL_DIR/scripts/check-diff.sh"
```

输出：
- `[OK]` 无未预期变更 → 可继续
- `[WARN] N protected file(s) changed` → 必须先 revert

### 2. 如有保护文件被改 → auto-revert

```bash
bash "$CLAUDE_SKILL_DIR/scripts/auto-revert.sh"
```

这会把所有 `best` 和当前 HEAD 有差异的、且涉及 passed req 关键词的文件恢复到 best。

### 3. 只对 failed req 做增量 patch

- 禁止 `rm`、禁止整文件重写
- 必须用 Edit tool（不是 Write）对已存在文件做最小修改
- 新增文件可以，但不得覆盖已通过 req 文件

### 4. 完成后验证没有破坏

```bash
bash "$CLAUDE_SKILL_DIR/scripts/check-diff.sh" --final
```

若报告中有 passed req 文件在 diff 里，必须先 revert 再交付。

## 关键规则

| ✅ 允许 | ❌ 禁止 |
|---------|---------|
| Edit 已存在文件（最小修改）| Write 覆盖整个文件 |
| 新增 failed req 相关的文件 | rm/mv 已通过 req 实现文件 |
| 给已通过路由添加字段 | 重命名/删除已通过的路由 |
| `git checkout best -- <file>` 恢复 | `git reset --hard` 丢所有 |

## 脚本说明

- `check-diff.sh` — 对比 best..HEAD，标注哪些改动涉及 passed req
- `auto-revert.sh` — 恢复所有被改动的 passed-req 文件到 best
- `list-protected.sh` — 列出当前所有保护文件（passed reqs 的实现）
- `revert.sh <file>` — 单文件恢复到 best

## 环境变量

- `PASSED_REQS` — 逗号分隔的已通过 req id（orchestrator 注入）
- `PASSED_HINTS` — 逗号分隔的端点/文件 hints（从 prev 验收报告提取）
