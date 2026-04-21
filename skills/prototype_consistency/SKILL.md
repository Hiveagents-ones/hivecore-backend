---
name: prototype_consistency
description: 前端/UI agent R1 必读 prototype 规范 + 按模板 supplement 未设计页面
tags: [prototype, consistency, frontend, ui-design, v113]
---

# Prototype Consistency（硬约束）

## R1 必读

若你是 **前端 / UI 设计师 / design** 角色 agent：
- consensus 阶段**必须 Read** `/workspace/shared/prototypes/*.md`
- 每个 subtask 若涉及 UI 页面/组件，必须在 `subtask.parent_prototypes` 字段
  标记对应的 prototype page 名（来自 `prototypes/design_*.md` 的 Pages 列表）

## Supplement 任务

若你被分配到 `st-prototype-supplement-*` 开头的 subtask：
- 读取 supplement-template.md 了解格式
- 为任务指定的 req 页面生成 text-based wireframe 到
  `/workspace/shared/prototypes/supplement_{req_id}.md`
- 至少包含：Layout / Components / Colors / Interactions / Acceptance 5 段
- 无需画图；参照设计系统（tailwind / design-tokens.css）
- 若 prototype 缺关键 req 页面设计，此 supplement 是前端实施的 fallback 规范

## Coverage 检查

Plan 提交后 orchestrator 会运行：

```bash
bash ~/.claude/skills/*/prototype_consistency/scripts/check-prototype-coverage.sh <plan.json>
```

未覆盖的 prototype page → warning（不 block）记到
`/workspace/shared/prototype-gap.log`。
