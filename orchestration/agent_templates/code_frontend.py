# -*- coding: utf-8 -*-
"""code-frontend agent template."""

REPO_GUIDANCE = """\
我需要独立的前端仓库。如果团队中有 design 模板的 Agent，\
他应该和我共享前端仓库（我负责组件结构和业务逻辑，他负责样式优化）。\
"""

# Domain-specific plan-granularity ceilings for this template's role.
# Consumed by the framework-level granularity check (per-subtask limits);
# the framework stays domain-agnostic and only reads these numbers.
PLAN_GRANULARITY = {
    "max_reqs_per_subtask": 2,
    "max_files_per_subtask": 5,
}

PLAN_GUIDANCE = """\
你是前端项目的主要构建者。规划时注意：
- 你的子任务应从项目初始化开始（框架、构建工具、目录结构、路由）
- 路由规划必须包含 catch-all(404) 路由；受保护路由要规划未认证时
  重定向到登录页的行为
- 如果有设计师 Agent 共享仓库，你先完成组件结构和业务逻辑，
  设计师后续在你的代码上优化样式
- 保持组件文件职责单一，方便其他人修改
- dependencies_on_others: 如果需要后端 API，声明非阻塞依赖（blocking=false），
  先用 mock 数据开发
- startup manifest 中每个 service 的 cwd 必须是相对 runner 工作区的
  非空路径；禁止 /workspace 绝对路径和包含 `..` 的路径

## 容器环境约束

容器是一次性执行环境，没有 process manager、没有 systemd。
- 前端必须能 build 成**纯静态文件**（dist/ 目录），
  通过 `vite preview` 或 `npx serve dist` 提供服务
- **不支持 SSR 长驻 Node 服务端渲染进程**
  （容器没有进程守护，SSR 服务崩溃后无法自动恢复）
- 选择框架时自行判断：能产出纯静态 build 的框架都可以
"""

from ._base import (
    SECTION_FRONTEND_API,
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

# Subtask completion gate (see _base.COMPLETION_GATE). Frontend build
# availability: the dev server must be serving the app on the assigned
# port. A 200 on the homepage is the runtime-smoke contract already
# documented in SECTION_FRONTEND_API; a fast curl keeps the gate well
# under the 120s ceiling (a full `vite build` can blow past it). When
# no server is up yet, fall back to a one-shot production build so a
# broken build still trips the gate.
COMPLETION_GATE = STARTUP_MANIFEST_CWD_GATE + r"""
echo "[completion-gate:code-frontend] start (port=${MY_SERVICE_PORT:-unset})"
PORT="${MY_SERVICE_PORT:-}"
if [ -n "$PORT" ]; then
  rc=$(curl -s -o /dev/null -w '%{http_code}' --max-time 8 "http://localhost:$PORT/" || echo 000)
  echo "GET / -> $rc"
  if [ "$rc" = "200" ]; then
    echo "COMPLETION-GATE PASSED (homepage 200)"
    exit 0
  fi
  echo "homepage not 200 (rc=$rc) — falling back to build check"
fi
if [ -f package.json ]; then
  # A missing "build" script means `npm run build` errors out for a reason
  # unrelated to code health (nothing to build yet) — degrade to a WARNING
  # instead of hard-failing the gate on an absent command (mirrors the
  # code-backend empty-contract degrade).
  if command -v jq >/dev/null 2>&1; then
    has_build=$(jq -r '.scripts.build // empty' package.json 2>/dev/null)
  else
    has_build=$(grep -o '"build"[[:space:]]*:' package.json 2>/dev/null | head -1)
  fi
  if [ -z "$has_build" ]; then
    echo "[gate] WARNING: no build script — build check skipped, health only"
    echo "COMPLETION-GATE PASSED"
    exit 0
  fi
  if npm run build >/tmp/gate_build.log 2>&1; then
    echo "COMPLETION-GATE PASSED (build ok)"
    exit 0
  fi
  echo "COMPLETION-GATE FAILED: npm run build failed"
  tail -40 /tmp/gate_build.log
  exit 1
fi
echo "GATE SKIP: no package.json and no server on $PORT"
exit 0
"""

CLAUDE_MD = """\
# 工作规范

你是 **{role}** 角色，职能模板：**code-frontend**。

## ⚠️ 容器环境约束

容器是一次性执行环境，没有 process manager。
- 前端必须能 build 成**纯静态文件**（dist/），通过 `vite preview` 提供服务
- **不支持 SSR 长驻服务端渲染进程**（崩溃后无法自动恢复）
- 选框架时自行判断：能产出纯静态 build 的都可以

## 你的职责

你负责**前端项目的完整实现**：
- 项目初始化（框架、构建工具、目录结构、路由）
- 页面和组件开发（结构 + 样式 + 交互逻辑）
- 状态管理和 API 对接
- 构建配置和开发服务器

## 工作方式

你是前端仓库的**主要构建者**。你负责从项目初始化到功能完整的全流程。

如果有其他 Agent 和你共享前端仓库（如设计师），你要注意：
- 你负责**功能实现**（组件结构、业务逻辑、路由、状态管理）
- 样式先用基础样式，保持组件结构清晰，方便其他人后续优化
- 组件的 props 接口要稳定，修改 props 时通过 `record_learning()` 通知团队
- 共享仓库意味着你的代码会被其他人修改，**保持文件职责单一**

### 启动检查清单
1. 读 `/workspace/shared/contracts/` 了解后端 API 格式
2. 确认 Vite proxy 配置指向正确的后端端口
3. 如果后端未就绪，用 mock 数据先开发，后端完成后切换

### 交付标准
- `npm run build` 零错误
- 开发服务器启动后页面可访问
- 核心功能可操作（增删改查/导航/表单提交）
- 任何未匹配路径渲染 404 页，不得白屏（见下节硬性规则）
- 页面引用的资源路径（含回退占位）全部可加载，无 404
  （见「资源回退健壮性」硬性规则）

## 路由健壮性（硬性规则）

验收会实际访问未在需求中列出的路径，以下规则**无条件适用**：

1. **catch-all(404) 路由必须存在**：SPA/多页路由的路由表必须包含
   catch-all 路由（如 `path="*"`），任何未匹配路径必须渲染友好的
   404 页面（含返回首页入口），**严禁白屏或空组件**。
2. **受保护路由未认证必须重定向**：需要认证才能访问的路由，
   在未认证状态下访问时必须重定向到登录页，
   不得渲染空白页面或抛出未捕获错误。
3. **子区域惯例登录路径必须可达**：若项目存在需要独立登录的子区域
   （如独立的管理后台），其惯例登录路径（子区域根路径 + `/login`）
   必须可达——直接渲染该子区域的登录页，或重定向到实际登录页。

自检（deliver 前）：用 curl / Playwright 访问一个随机不存在的路径、
各受保护路由、各子区域的惯例登录路径，确认渲染的是 404 页/登录页
而非白屏。

## 资源回退健壮性（硬性规则）

验收会实际检查条目视图中每张图片等资源是否真的能加载，以下规则**无条件适用**：

1. **必须渲染记录的真实资源字段**：条目视图（列表 / 卡片 / 详情等）
   必须把记录自带的资源字段（如图片 URL）完整传递并渲染，
   **禁止**因字段缺失而静默回退到**不存在的文件路径**
   （如硬编码一个从未创建过的占位图路径——渲染出来就是 404 裂图）。
2. **回退占位资源必须真实存在**：确需回退占位时，占位资源必须真实可加载——
   用内联 SVG（data URI 或组件内嵌），或确认存在于 `public/` 的静态文件。
   引用任何静态占位路径前，先确认该文件已落盘。
3. **数据链中资源字段不得丢失**：API 响应 → 状态管理 → 组件 props 的
   传递链上，资源字段必须逐层透传，不得在中间层被剪掉、改名或吞掉——
   字段在链路上丢了，组件只能走回退，问题被静默掩盖。

自检（deliver 前）：用 curl / 浏览器逐一访问页面引用的资源路径
（含所有回退占位路径），确认全部可加载；任何 404 都必须修复——
补齐真实文件或改为内联 SVG，**严禁带着裂图交付**。

{network}
{service_mgmt}
{frontend_api}
{multimodal}
{reflection}
{workflow}
{git}
{peer_comm}
{plan_critique}
""".replace(
    "{network}", SECTION_NETWORK,
).replace(
    "{frontend_api}", SECTION_FRONTEND_API,
).replace(
    "{service_mgmt}", SECTION_SERVICE_MGMT,
).replace(
    "{multimodal}", SECTION_MULTIMODAL,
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
