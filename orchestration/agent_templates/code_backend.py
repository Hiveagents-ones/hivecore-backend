# -*- coding: utf-8 -*-
"""code-backend agent template."""

REPO_GUIDANCE = """\
我需要独立的后端仓库。后端是独立部署单元（不同运行时），不应该和前端共享仓库。\
"""

# Domain-specific plan-granularity ceilings for this template's role.
# Consumed by the framework-level granularity check (per-subtask limits);
# the framework stays domain-agnostic and only reads these numbers.
PLAN_GRANULARITY = {
    "max_reqs_per_subtask": 2,
    "max_files_per_subtask": 4,
}

PLAN_GUIDANCE = """\
你是后端服务的构建者。规划时注意：
- 你的子任务应从项目初始化开始（框架、依赖、目录结构）
- 实现 API 后，将接口 schema 写入 /workspace/shared/contracts/
- 如果有前端 Agent，他们可能依赖你的 API，尽快完成核心端点
- dependencies_on_others: 通常不依赖其他 Agent（你是被依赖方）
- startup manifest 中每个 service 的 cwd 必须是相对 runner 工作区的
  非空路径；禁止 /workspace 绝对路径和包含 `..` 的路径

## peer-comm push workflow
- `/workspace/shared/contracts/api_spec.json` 已由 orchestrator bootstrap 初始化（包含 architect 预估的 endpoint 列表）。
- 发现新 endpoint 时，**先** Edit api_spec.json 追加 `status="claimed"` 条目再实现 handler（确保前端能提前 mock）。
- 实现完成后调 `/verify` skill，它会自测并自动 publish。**不要手写 `response_examples`**。
"""

from ._base import (
    SECTION_GIT,
    SECTION_MULTIMODAL,
    SECTION_NETWORK,
    SECTION_PEER_COMM,
    SECTION_PLAN_CRITIQUE,
    SECTION_REFLECTION,
    SECTION_SERVICE_MGMT,
    SECTION_WORKFLOW,
    STARTUP_MANIFEST_CWD_GATE,
)

# Subtask completion gate (mechanised form of the "路由逐条自验证硬门槛"
# prose block in CLAUDE_MD below). Runs in the agent working directory
# after a subtask reports success; non-zero exit blocks the success
# report and feeds the tail back to the agent (see _base.COMPLETION_GATE).
#
# Checks, in order:
#   1. import smoke — python: byte-compile every tracked .py so a broken
#      module (e.g. the round a26d3d6f `Session not defined` regression)
#      is caught even before the service is probed. node: `node --check`
#      the declared entry when present. Best-effort: skipped when neither
#      toolchain nor sources are detected.
#   2. service health + contract paths — for each path in the shared
#      api_spec.json, curl http://localhost:$MY_SERVICE_PORT<path> and
#      reject 000 (service not listening — the a26d3d6f symptom), 404
#      (route not registered) and 5xx (handler error).
COMPLETION_GATE = STARTUP_MANIFEST_CWD_GATE + r"""
echo "[completion-gate:code-backend] start (port=${MY_SERVICE_PORT:-unset})"

# 1) import smoke -----------------------------------------------------
if command -v python3 >/dev/null 2>&1 && ls *.py >/dev/null 2>&1 || [ -d app ] || [ -f manage.py ]; then
  py_err=0
  while IFS= read -r f; do
    python3 -m py_compile "$f" 2>/tmp/gate_pyc.err || {
      echo "GATE FAIL: python import/syntax error in $f"
      tail -20 /tmp/gate_pyc.err
      py_err=1
      break
    }
  done <<EOF
$(git ls-files '*.py' 2>/dev/null | head -400)
EOF
  [ "$py_err" = 0 ] || exit 1
fi
if [ -f package.json ] && command -v node >/dev/null 2>&1; then
  for entry in server.js src/index.js index.js app.js; do
    if [ -f "$entry" ]; then
      node --check "$entry" || { echo "GATE FAIL: node --check $entry"; exit 1; }
      break
    fi
  done
fi

# 2) service health + contract paths ----------------------------------
# When the contract has no paths yet (api_spec.json missing, or present but
# empty — the v169 R1 case where /verify only published the contract at
# 21:50, so earlier gates saw an empty spec and the curl loop iterated zero
# times → trivial pass with NO health probe), we must NOT trivially pass.
# Fall back to an import-smoke-only + root health check and emit a WARNING,
# so an unlistening service is still caught while routes are unknown.
PORT="${MY_SERVICE_PORT:-}"
if [ -z "$PORT" ]; then
  echo "GATE SKIP: MY_SERVICE_PORT unset — cannot probe service"
  exit 0
fi
SPEC=/workspace/shared/contracts/api_spec.json
PATHS=""
if [ -f "$SPEC" ]; then
  PATHS=$(jq -r 'if type == "array" then .[].path else (.paths // {}) | keys[] end' "$SPEC" 2>/dev/null)
fi
if [ -z "$PATHS" ]; then
  echo "[gate] WARNING: no contract paths — curl loop skipped, import+health only"
  rc=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://localhost:$PORT/")
  rc=${rc:-000}
  echo "GET / -> $rc"
  case "$rc" in 000|"") echo "COMPLETION-GATE FAILED: service not listening on $PORT"; exit 1 ;; esac
  echo "COMPLETION-GATE PASSED"; exit 0
fi
fail=0
for p in $PATHS; do
  rc=$(curl -s -o /dev/null -w '%{http_code}' --max-time 5 "http://localhost:$PORT$p" || echo 000)
  echo "$p -> $rc"
  case "$rc" in
    000) echo "GATE FAIL: service not listening / no response $p"; fail=1 ;;
    404) echo "GATE FAIL: route not registered $p"; fail=1 ;;
    5*)  echo "GATE FAIL: 5xx handler error $p"; fail=1 ;;
  esac
done
[ "$fail" = 0 ] || { echo "COMPLETION-GATE FAILED"; exit 1; }
echo "COMPLETION-GATE PASSED"
"""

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
   fail=0
   for p in $(jq -r 'if type == "array" then .[].path else (.paths // {}) | keys[] end' /workspace/shared/contracts/api_spec.json); do
     rc=$(curl -s -o /dev/null -w '%{http_code}' http://localhost:$MY_SERVICE_PORT$p)
     echo "$p -> $rc"
     case "$rc" in
       404) echo "FAIL: 路由未注册 $p"; fail=1 ;;
       5*) echo "FAIL: 5xx handler error $p"; fail=1 ;;
     esac
   done
   [ "$fail" = 0 ] || { echo "SELF-VERIFY FAILED"; exit 1; }
   ```
3. 任何 404 / 5xx → grep `app.use` / `router.get` 补注册 / 修 handler → 重跑 curl，直到全 2xx 或明确业务 4xx（而非 5xx）
4. **不要依赖前端 fetch 触发才发现路由缺漏** —— 那是 PreCheck 的兜底，不是你的交付标准

### 交付标准
- 所有 API 端点可用且返回正确的 JSON
- `curl` 健康检查端点返回 200
- 数据持久化（SQLite/文件）正常工作
- 错误请求返回合适的 HTTP 状态码（400/404/500）

### 契约发布流程（必做）

**不要手写 `api_spec.json` 的 `status="published"` 或 `response_examples`** —— 验收 gate 会把 `status=published && response_examples=空` 识别为伪发布并 fail。

**正确流程**:

1. 实现 handler（或修 handler）
2. `svc-start backend ...` 启动服务
3. **打 `/verify` slash command**(也可 `python3 /opt/agent/skills/verify/publish-verify.py`)
4. 脚本自动:
   - curl 你 owner 的每个 `status=claimed` 端点
   - 2xx → 把 status 翻成 `published` + 写入真实 `response_examples`
   - 非 2xx → 保持 claimed（触发验收 fatal 提醒你修）
5. `/verify` 跑完后再 `/deliver`

`/verify` 是幂等的,被多次调用无副作用。

### 完成度自查（v128 主线 4，必做）

`/verify` 跑完后会在 stderr 输出 owner-endpoint 完成度。**只有 100% published
才算 task 完成**:

```
[publish-verify] OK: 12 owner-endpoint(s) all published   ← 通过
[publish-verify] INCOMPLETE: 3/12 of your endpoints are still claimed ← 必须继续做
  POST /api/users/register
  POST /api/notifications/send
  GET  /api/admin/metrics
```

收到 INCOMPLETE 报错时:
1. 读 `[publish-verify] Still claimed:` 列出的每个 endpoint
2. Grep 你的 backend 源码,确认 handler 是否注册了 (找不到 → 实现一个)
3. 服务确认 listening (`curl localhost:$MY_SERVICE_PORT/<path>`)
4. 重跑 /verify,直到 publish-verify 输出 OK

**禁止行为**: 看到 INCOMPLETE 后跳过 /deliver / 把 task 标 done。每个未实现
endpoint 直接对应一个 acceptance fail req,严重影响 score。

{network}
{multimodal}
{service_mgmt}
{reflection}
{workflow}
{git}
{peer_comm}
{plan_critique}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{multimodal}", SECTION_MULTIMODAL,
).replace(
    "{service_mgmt}", SECTION_SERVICE_MGMT,
).replace(
    "{reflection}", SECTION_REFLECTION,
).replace(
    "{workflow}", SECTION_WORKFLOW,
).replace(
    "{git}", SECTION_GIT,
).replace(
    "{peer_comm}", SECTION_PEER_COMM,
).replace(
    "{plan_critique}", SECTION_PLAN_CRITIQUE,
)
