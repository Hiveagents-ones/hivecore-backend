# v116.0 Contract Governance + Agent Coordination Design

**Status**: v115 smoke round 135 实证驱动（R2 58% → R3 Regression revert）
**Goal**: 治 v115 暴露的 5 大类根本问题 — 契约漂移、agent 盲 Mock、Supervisor 早期误报、长跑 disk、task 失败追溯
**Scope**: 11 项改动，分 5 task 组，估 13-15 commits
**Date**: 2026-04-22

## 背景

v115 smoke round 135 运行数据：
- R1 32% → R2 58% (+26pp) 验证 v115 pipeline 改动（port normalize、retry backoff、per_req trigger、token refresh）**全部生效**
- **R3 raw 0.42 低于 R2 → v113-B diagnostic cap 29% → Regression 全 revert**
- R3 失败根因：agent 新加 hardcode URL（`/api/stats/download` 等）与 `api_spec.json` drift → api test 404 → score 崩

此外 v115 运行期间观察到：
- 无 disk full（4h 仍 24% used），但 v114 6.5h 爆盘风险仍在长跑中重演
- Supervisor 早期 probe 误报 18 次 ESCALATED（agent 未起 service 前）
- Agent 跨 agent 状态盲（前端不知后端路由 live 情况 → 回退 Mock）
- Agent 不主动 search（"Google Play 2026 风格"直接脑补）
- prior_failures 字段只有 task_id 没 req 映射

## Scope（11 项 / 5 task 组）

### 115-1 基础设施稳定

**115-1a Disk cleanup**
- **Problem**: v114 `/home/node/` 爆盘在 6.5h；v115 du 实测主凶是 `.npm/` cache (540MB) + workspace 重复（agent-1 有 `/workspace/agent-335-2/` 和 `/workspace/backend/` 双份 67MB × 2）
- **Fix**:
  - `deploy/orchestrator/push_code.sh` 或 bundle `start.sh`: agent startup `npm cache clean --force` + `rm -rf /home/node/.npm/_cacache`（如存在）
  - `orchestration/container_orchestrator.py`: agent workspace 创建时检测重复 symlink/bind mount，消除二重目录（v42 多容器遗留）
- **验证**: pytest 检查 npm cache hook; smoke round 跑 6h 后 `du -sh /home/node/.npm` < 200MB

**115-1b Crash-loop fuse 泛化**
- **Problem**: v115-4c 仅 token 过期触发 (RestartCount ≥ 3 + token 相关)，disk full / port bind / OOM 叠加故障不触发
- **Fix**: `orchestration/tasks.py:_v115_check_crash_loop` 改 trigger 条件：
  - `RestartCount ≥ 3` AND `last_exit_reason != "ExternalStop"`
  - 任何非正常 exit（无论 token/disk/OOM）都熔断
- **验证**: pytest 模拟 exit code 1 + 3 restart → 触发 fuse

### 116-2 契约治理（B+C+spec-first+fatal）⭐核心

**116-2a contract-codegen skill**（B）
- **Problem**: 契约是 consensus 阶段静态产物，agent 手写 fetch 随时绕过；不同语言工具不同，orchestrator 不应预装特定 codegen
- **Fix**: 新建 `deploy/skills/contract-codegen/` (挂到 orchestrator `/opt/skills/`):
  ```
  SKILL.md — 多语言 codegen playbook:
    TS: npx -y @hey-api/openapi-ts -i shared/contracts/api_spec.yaml -o src/generated/
    Python: pip install openapi-python-client && openapi-python-client generate ...
    Go: go install github.com/oapi-codegen/oapi-codegen/... 
    Rust: cargo install utoipa-axum
  scripts/check-codegen-ready.sh — 验证 generated/ 目录 + mtime > spec mtime
  ```
- **关键**: skill 是 prompt 文本，不预装任何工具（符合 CLAUDE.md 通用性原则）

**116-2b Contract drift validator**（C）
- **Problem**: 当前 PreCheck 只 log warning，不扣分
- **Fix**: `orchestration/_acceptance.py` 加 `_validate_contract_drift(spec_path, frontend_dir)`:
  - 读 `api_spec.yaml` 提取所有 paths（OpenAPI 3.0 标准）
  - Grep frontend/src/** 所有 fetch/axios/api.get URL（语言无关正则）
  - Diff: `frontend_calls - spec_paths = drift_set`
- **触发时机**: R2+ acceptance 开始前（`_run_acceptance` 入口）
- **验证**: pytest 喂假 spec + fetch 路径不匹配 → 返回 drift_set 非空

**116-2c PreCheck drift 升级为 fatal**
- **Fix**: `_run_acceptance` 调用 `_validate_contract_drift` 后：
  ```python
  if drift_set:
      acceptance.setdefault("fatal_files", []).append(
          "shared/contracts/api_spec.json"
      )
      logger.warning(
          "[v116-2c] contract drift %d paths → fatal_files",
          len(drift_set),
      )
  ```
- **配合 v111 selective revert**: fatal_files 包含 api_spec.json → 只回退相关前端 fetch 文件 + spec 本身，保留其他有效修改
- **验证**: pytest 模拟 drift → acceptance["fatal_files"] 含 api_spec.json

**116-2d Consensus spec-first directive**
- **Fix**: `orchestration/container_orchestrator.py` consensus LLM prompt 加：
  ```
  ## CRITICAL: 契约先行 (v116-2d)
  
  API 契约 `shared/contracts/api_spec.yaml` 是唯一 source of truth。
  
  **前端禁止 hardcode URL**：必须用 codegen 工具（见 skills/contract-codegen/SKILL.md）
  从 spec 生成 client，然后 import generated method 调用。
  
  **后端禁止添加 spec 外路由**：新端点必先改 spec + commit，再 codegen stub 再实现。
  
  违反 → R+ acceptance 检测到 drift → fatal_files → selective revert 回退违规文件。
  ```

### 116-3 Agent 协作增强

**116-3a Agent live-state broadcast**
- **Problem**: 前端不知后端 API live 状态 → 回退 Mock
- **Fix**: 
  - `orchestration/container_orchestrator.py` main loop 每 30s 扫 agent 的实际 live routes:
    ```python
    # 从 services.json 得 agent → port
    # curl http://<agent-internal-ip>:port/ → 得 listening
    # 从 /workspace/<agent>/backend/routes/*.py 或 src/routes/*.ts grep 得 declared routes
    # 写 /workspace/shared/agent_states.json: {agent_id: {running: bool, port, routes_live: []}}
    ```
  - 每 agent R+ task prompt 注入：
    ```
    ## Backend Live Routes (v116-3a, updated <ts>)
    - Agent-335-2 (port 3001):
      ✓ GET /api/apps (200, 15ms)
      ✓ POST /api/admin/login (200, 20ms)
      ✗ GET /api/shares (not yet implemented)
    
    前端优先调 ✓ 路径；✗ 暂时用 Mock，下轮会实现。
    ```
- **验证**: smoke round R1 后 agent_states.json 存在；R2 前端 prompt 含 live routes 节

**116-3b Exploratory search 强制**
- **Problem**: agent 对"Google Play 2026 风格"等不查证
- **Fix**: `orchestration/container_orchestrator.py` agent system prompt 开头加：
  ```
  ## PHASE 1: 信息搜集（必做）
  
  对任何你不是 100% 确定的 spec（UI 风格规范 / API 协议 / 最佳实践 / 第三方集成），
  use WebSearch 或 mcp__metaso_* 工具搜至少 1 次参考。
  
  记录搜索结果到 /workspace/shared/research/<agent_id>.md。
  
  然后才进入 PHASE 2（实施）。
  ```
  - 同步：consensus 已 prepare 的 `skills_search_queries` 变强制第一条 bash 调用
- **验证**: smoke round R1 agent 首 3 turns 见 WebSearch/metaso tool use

### 116-4 诊断精准化

**116-4a Supervisor startup grace period**
- **Problem**: v115 实测 18 次 ESCALATED 在 agent 未起 service 时
- **Fix**: `container_orchestrator.py:17513 _escalate_post_verify` 加：
  ```python
  ROUND_START_TS = <agent spawn time>
  GRACE_SEC = 300  # 5 min
  if time.time() - ROUND_START_TS < GRACE_SEC:
      logger.debug("[v116-4a] in startup grace period, skip probe")
      return
  ```
- **验证**: pytest 模拟 round 刚起 30s → probe 返回 skip

**116-4b prior_failures 加 req_id 映射**
- **Problem**: v115-2b 的 prior_failures 只有 task_id
- **Fix**: `container_orchestrator.py:_record_task_failure` 加 `affected_req_ids` 字段：
  ```python
  # 从 consensus 存的 task_graph 中反查 task → req
  affected = self._lookup_task_to_req_v116(agent_id, task_id)
  failure["affected_req_ids"] = affected
  ```
  - Next round consensus prompt 展示时:
    ```
    ## Prior Round Failures (v115-2b + v116-4b)
    - Agent-335-1/task-021 affects: req-1553, req-1569
      Error: <last_error>
    ```
- **验证**: pytest 模拟失败 → prior_failures[0].affected_req_ids 非空

### 116-5 边界优化

**116-5a Regression 阈值重校准**
- **Problem**: v111 selective revert 的 regression threshold 固定 "score < best - 0.02"，v114/v115 cap 路径改后可能误触发
- **Fix**: `_check_regression` 增加上下文感知：
  ```python
  # v116-5a: 如果 cap reason 变化（backend_drift → mixed 等），
  # 说明场景改变，不是纯退步，给 5pp 缓冲
  if current_cap_reason != best_cap_reason:
      threshold = 0.05  # 放宽
  else:
      threshold = 0.02  # 原值
  ```
- **验证**: pytest 模拟 cap reason 变 + score 降 3pp → 不触 regression

**116-5b OSS log archive**
- **Problem**: ECI log 12h 滚动，v114 post-mortem 查早期 R1/R2 时 log 已丢
- **Fix**: `orchestration/tasks.py` round 完成/aborted 时:
  ```python
  # 拉 ECI 全 log + gzip + 上 OSS
  log = aliyun.DescribeContainerLog(..., LimitBytes=10_000_000)
  gz = gzip.compress(log.encode())
  oss.put(f"deliveries/.../logs/orchestrator-{round_id}.log.gz", gz)
  ```
- **验证**: round 完成后 OSS 有 .log.gz 文件

## File Structure

```
Modifies:
  orchestration/container_orchestrator.py  # 1a/1b/3a/3b/4a/4b/2d Consensus prompt
  orchestration/_acceptance.py             # 2b/2c validator + fatal
  orchestration/tasks.py                   # 1b fuse + 5b archive
  orchestration/_consensus.py (不存在，也在 container_orchestrator.py) # 2d/3a prompt
  deploy/orchestrator/push_code.sh         # 1a npm cache clean

Creates:
  deploy/skills/contract-codegen/
    SKILL.md                               # 2a 多语言 playbook
    scripts/check-codegen-ready.sh         # 2a readiness check
  tests/v116_contract_drift_test.py        # 2b/2c/2d
  tests/v116_live_state_test.py            # 3a
  tests/v116_exploratory_search_test.py    # 3b
  tests/v116_disk_cleanup_test.py          # 1a
  tests/v116_crash_fuse_generalize_test.py # 1b
  tests/v116_supervisor_grace_test.py      # 4a
  tests/v116_prior_failures_req_test.py    # 4b
  tests/v116_regression_calibration_test.py # 5a
  tests/v116_oss_log_archive_test.py       # 5b
```

## 验证成功指标

ship 后 smoke round 335 新跑 1-2 个 round（v116.0 bundle），目标：
- R3 不再因契约 drift 被 global revert；selective revert 精准回退违规 fetch 文件
- Agent 调真实后端 API 数量 ≥ 10 个（vs v115 R2 的 5 个）
- 首 5min 无 port lied 报错
- 跑 8h 后 `/home/node/` < 2GB
- R2+ new best score 破 70%（v115 R2 58% + 契约不再破坏 = 有望 70-75%）
- Agent 有可见的 WebSearch / metaso 调用（至少 3 次/round）

## Self-Review

**Placeholder scan**: 无 TBD。
**Internal consistency**:
- 116-2a skill + 116-2b validator 互补（skill 教 agent 生成，validator 查 drift）
- 116-2c fatal 依赖 116-2b validator 产 drift_set
- 116-2d prompt 配合让 agent 知道"漂移会扣分"
- 116-3a live-state 注入 prompt 补 116-2d 的"后端是否 ready" 信息
- 116-4a 宽限期与 116-1b 熔断不冲突（grace 只抑制早期报错，crash-loop 不变）

**Ambiguity resolved**:
- 116-3a "扫 agent 状态" 实施细节：用 curl 探 port + grep 源码 routes。双信号合一。
- 116-2b drift validator 的 fetch 正则：支持 `fetch('url')` / `axios.get('url')` / `api.get('url')` 常见模式

## Commit 列表（预估 13 commits）

| Task | Scope | Prefix |
|---|---|---|
| 1a | npm cache cleanup | feat(v116-1a) |
| 1b | crash-loop fuse 泛化 | refactor(v116-1b) |
| 2a | contract-codegen skill | feat(v116-2a) |
| 2b | drift validator | feat(v116-2b) |
| 2c | PreCheck drift fatal | fix(v116-2c) |
| 2d | Consensus spec-first prompt | feat(v116-2d) |
| 3a | Live-state broadcast | feat(v116-3a) |
| 3b | Exploratory search 强制 | feat(v116-3b) |
| 4a | Supervisor startup grace | fix(v116-4a) |
| 4b | prior_failures req_id | feat(v116-4b) |
| 5a | Regression threshold 校准 | fix(v116-5a) |
| 5b | OSS log archive | feat(v116-5b) |

## Deployment

Tasks 1-5 done → `bash deploy/orchestrator/push_code.sh v116.0` → update `/etc/hivecore-celery-extra.env` → restart celery-exec → smoke round 136 并行 v115 #135 观察。
