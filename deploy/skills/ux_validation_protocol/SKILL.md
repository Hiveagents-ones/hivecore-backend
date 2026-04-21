---
name: ux_validation_protocol
description: UX 验收流程强制检查清单，覆盖页面访问、交互流程、网络检查三阶段
tags: [ux, validation, playwright, acceptance, v113]
---

# UX 验收协议（硬约束）

本次 UX 验收必须按以下三阶段执行，**未完成者整轮验收失败（check-ux-coverage.sh 返回非零）**。

## Phase 1 — 页面覆盖

- `browser_navigate` 至少 5 个关键页面（首页 / 详情 / 弹层 / 管理后台登录 / 管理后台列表 / 其他核心 req 对应页面）
- 每页必须调用：
  - `browser_take_screenshot` 截图
  - `browser_console_messages` 检查 console error/warning 数

## Phase 2 — 交互流程

读取 `/workspace/shared/required-flows.json`（若不存在则读 `/opt/skills/ux_validation_protocol/required-flows-default.json`）里定义的流程，**逐个完整跑**。

每个流程至少包含：
- 1 次 `browser_click` 或 `browser_fill_form`
- 1 次 `browser_network_requests`（捕获 API 调用）
- 1 次 `browser_console_messages`（验无 error）

默认通用 5 流程（fallback）：`load_homepage` / `primary_interaction` / `detail_view` / `form_submit` / `network_check`。

## Phase 3 — 自校验（MANDATORY）

验收结束前你必须调用：

```bash
bash /opt/skills/ux_validation_protocol/scripts/check-ux-coverage.sh
```

脚本会检查你的 tool_use 历史是否满足：
- `browser_click` ≥ 5
- `browser_network_requests` ≥ 3
- `browser_fill_form` ≥ 3

若返回非零，必须补做缺失的流程再跑一次 check，直到通过。

**未通过 check 就产出 score 视为违规**，会被 v113 诊断式 cap 判为 `verifier_incomplete`。
