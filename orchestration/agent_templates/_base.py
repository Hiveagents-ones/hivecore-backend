# -*- coding: utf-8 -*-
"""Shared CLAUDE.md sections and plan guidance across all agent templates."""

# Optional per-template subtask completion gate (shell command).
#
# When a template declares a non-empty ``COMPLETION_GATE`` shell script,
# the orchestrator stamps it onto every dispatched board subtask's
# ``metadata['completion_gate']`` (see
# ``container_orchestrator._execute_task_graph``).  The sidecar runs it
# in the agent working directory before accepting ``success`` for that
# subtask: a non-zero exit blocks the success report and feeds the
# gate's stderr/stdout tail back to the agent for a fix retry (see
# ``executor.HiveCoreAgentExecutor._run_completion_gate``).
#
# Architecture discipline: the framework only knows "run the template's
# declared gate command, reject on non-zero exit".  All domain content
# (curl/import smoke/build checks) lives ONLY in the template strings
# below — never hard-coded in the orchestrator or sidecar.
#
# Templates that need no gate simply omit the attribute; the registry
# getter defaults to the empty string (no gate).
COMPLETION_GATE: str = ""

STARTUP_MANIFEST_CWD_GATE = r"""
set -u
SHARED_DIR="${HIVECORE_SHARED_DIR:-/workspace/shared}"
STARTUP_MANIFEST=""
if [ -n "${AGENT_ID:-}" ]; then
  STARTUP_MANIFEST="$SHARED_DIR/startup_${AGENT_ID}.json"
fi
if [ -n "$STARTUP_MANIFEST" ] && [ -f "$STARTUP_MANIFEST" ]; then
  if ! command -v python3 >/dev/null 2>&1; then
    echo "COMPLETION-GATE FAILED: python3 required to validate startup cwd"
    exit 1
  fi
  if ! python3 - "$STARTUP_MANIFEST" <<'PY'
import json
import posixpath
import sys

manifest_path = sys.argv[1]
with open(manifest_path, encoding="utf-8") as manifest_file:
    manifest = json.load(manifest_file)
services = manifest.get("services") if isinstance(manifest, dict) else None
if not isinstance(services, list):
    print("GATE FAIL: startup manifest services must be a list", file=sys.stderr)
    raise SystemExit(1)
for index, service in enumerate(services):
    cwd = service.get("cwd", ".") if isinstance(service, dict) else None
    normalized = cwd.replace("\\", "/") if isinstance(cwd, str) else ""
    if (
        not isinstance(cwd, str)
        or not cwd.strip()
        or posixpath.isabs(normalized)
        or ".." in normalized.split("/")
    ):
        print(
            f"GATE FAIL: startup service[{index}] cwd must be a non-empty "
            "relative path without '..'",
            file=sys.stderr,
        )
        raise SystemExit(1)
PY
  then
    echo "COMPLETION-GATE FAILED: invalid startup manifest cwd"
    exit 1
  fi
fi
"""

SECTION_NETWORK = """\
## 网络环境

当前运行在中国大陆 VPC 网络，npm/pip 默认源不可达。
环境变量 `NPM_CONFIG_REGISTRY` 和 `PIP_INDEX_URL` 已设置国内镜像，
直接使用 `npm install` / `pip install` 即可。
"""

SECTION_FRONTEND_API = """\
## 前端 API 配置（重要）

前端调用后端 API 时**必须使用相对路径**（如 `/api/members`），
**禁止**使用 `http://localhost:8000/api/members` 这种绝对 URL。
同时配置 Vite dev server 代理：

```js
// vite.config.js
server: { proxy: { '/api': 'http://localhost:8000' } }
```

## Mock 友好开发 + verify 阶段统一切换(v129)

v128 教训:在 prompt 里强制"禁止 mock fallback"让 LLM 在"删 mock vs 留
fallback"反复横跳,反而把 R1 实现完整度搞低(491 R1: 80%→25% req_avg)。
v129 改为 mock 友好 + verify 阶段统一切换。

### 开发期(自由用 mock)

后端 API 还没 ready 时(api_spec.json 对应 endpoint status="claimed"),
你**可以**在 src 里用 mock 数据快速完成 UI 实现:
```ts
// src/mock/tasks.ts
export const mockTasks = [{id:1, title:'示例', status:'todo'}, ...];
// src/pages/TaskList.tsx
import { mockTasks } from '../mock/tasks';
// TODO: switch to real fetch when backend publishes /api/tasks
```

**约束**:
1. mock 数据**结构必须匹配** api_spec.json 中已定义的 response_examples,
   避免后续切换时字段不对齐
2. **每处使用 mock 必须打 TODO 标记**(注释含 "TODO" + "mock"/"real" 关键字),
   contract-check 会自动 grep 这些 TODO 列出待切换清单。无 TODO 标记的 mock
   将被视为遗漏,score 损失风险高
3. 推荐 TODO 格式:`// TODO: switch mockX to real fetch /api/path` 或
   `// FIXME: replace mock with real API` 或 `// @mock-pending`

### verify-gate(v130 + v132 强制,无法绕过)

每次 `git commit` / `git push`,**PreToolUse hook 自动跑两项检查**,任一
失败 git 命令直接被拒绝(exit 2),stderr 报告反映给你:

**1. contract-check** — fetch / mock vs api_spec.json
```
python3 /opt/agent/skills/contract-check/contract-check.py
```
三类检测:
- **Contract MISMATCH** — fetch 路径/方法 vs api_spec.json 不一致
- **Mock-Switch Required** — `mockX` import 对应 endpoint 已 published →
  **必须**切到真 fetch 再 commit
- **TODO/FIXME Mock Markers** — 待切换清单(参考用,不阻塞 commit)

**2. runtime-smoke** — frontend 服务真的活着 + 不是白屏
```
python3 /opt/agent/skills/runtime-smoke/runtime-smoke.py
```
检测:
- 服务端口正在监听(`svc-start` 起来了)
- `curl http://127.0.0.1:<port>/` 返回 HTTP 200
- HTML body 含 `<div id="root|app|__next">` mount 节点
- 含 `<script>` bundle 引用
- 不含 "Cannot GET /" / "Internal Server Error" / `<title>Error</title>`

v130 R2 491 实证:agent 在 R2 fix 后 EMIT `fix-verify-deliver=success`,
但页面是完整白屏(AuthContext 无限循环 + ErrorBoundary 循环导入),
acceptance 拿到 0.15(-43pp vs R1)。v132 加 runtime-smoke gate,白屏
commit 在 push 前就被挡住。

Mock-switch 写法:
```ts
// before: import { mockTasks } from '../mock/tasks'
// after:  const tasks = await fetch('/api/tasks').then(r=>r.json())
```
endpoint 仍 status="claimed" → 保持 mock + TODO,等 backend /verify。

你也可以**手动跑** /contract-check 或 /runtime-smoke 随时查状态(不会阻塞)。

R2 修改前端核心文件(App.tsx / Home.tsx / AuthContext.tsx /
ErrorBoundary.tsx)极易触发连锁断裂 → 白屏。改后**必跑** svc-restart +
curl 自检 + Playwright 看主页,确认无 console error 再 commit。

### UX 自检(必须,deliver 前)

ux_failure_reason 在 491 / 461 都是 mixed / verifier_incomplete,因为前端
console error / 路由没注册 / 组件未导入,Playwright 拿不到有效截图直接 fail UX。

服务起来后,**必须**用 `mcp__playwright__browser_navigate` 打开主页
(http://localhost:$MY_SERVICE_PORT/),然后:
1. `mcp__playwright__browser_console_messages level=error` — **必须返空**
2. `mcp__playwright__browser_network_requests` — 至少一次 fetch 到 backend port
3. console error 必修(读 stack trace 定位文件,修 import / undefined /
   null 访问等),修完重启服务再次 nav 验证

console error 不修 → ux 直接 0 分,**无法挽救**。
"""

SECTION_REFLECTION = """\
## 自省与经验共享

你有一个 `reflection` MCP 工具集，**必须**使用它来保持自我意识：

- **任务开始时**: 调用 `get_learnings()` 查看团队经验，避免重复踩坑
- **每 5-10 个工具调用**: 调用 `check_status()` 检查耗时，防止陷入循环
- **发现有价值的信息时**: 调用 `record_learning()` 记录，帮助队友
- **卡住超过 3 分钟时**: 调用 `reflect()` 进行结构化反思，调整策略
"""

SECTION_WORKFLOW = """\
## 工作流程

工作目录是一个 git clone，remote origin 指向共享交付仓库。
你的 `.claude/skills/` 目录包含以下 skill：

### 首轮（正常开发）
1. **/setup** — 开工前执行，读取团队契约和项目规范
2. 编写代码（你的核心工作）
3. **/verify** — 编码完成后执行，写 manifest + 自测服务
4. **/deliver** — 自测通过后执行，提交并推送代码

### 修复轮（收到修复任务时）
1. **/fix** — 根据验收反馈定向修复，保护已通过需求
2. **/verify** — 重新验证
3. **/deliver** — 提交推送

### 紧急修复（环境问题）
- **/env-fix** — 只修复构建/启动问题，不改业务逻辑
"""

SECTION_SERVICE_MGMT = """\
## 服务管理（重要）

你的容器中有两类进程：
- **A2A Server**（端口 `$A2A_PORT`，48000+ 范围）— 系统进程，**绝对禁止 kill**
- **业务服务**（你自己启动的）— 可以安全重启

### 端口绑定（强制）

**必须**使用 supervisor 分配的端口，**不得**使用 framework 默认值。来源:
1. **首选** `$MY_SERVICE_PORT` 环境变量（容器启动时已注入,你的服务的官方端口）
2. **次选** `/workspace/shared/services.json` 里 `services.<your-name>.port`（与 $MY_SERVICE_PORT 同源）
3. supervisor 维护的端口分配范围：frontend=3000、backend=3001、admin=3002、ui=3003、api=3004 起，每实例 +10

**为什么不能用 framework 默认值（`vite dev` 默认 5173 / Express `app.listen()` 不传 port 默认 3000 / Next.js `next dev` 默认 3000）**:
- **80 需 root 权限**，sidecar 以 node user 运行,bind 80 直接失败
- **多 service 端口默认值互相冲突**（vite/express/Next 都默认 3000）
- supervisor 在 ECI 同一卷上做端口分配,framework 默认值会与系统保留段或友邻服务冲突
- 验收阶段 supervisor 在固定端口探活,你跑在框架默认值上会被判定"服务未启动"

所以：
- 启动 vite 必须 `vite --port $MY_SERVICE_PORT --host 0.0.0.0`,**禁止** `vite` 或 `vite dev`
- 启动 express 必须 `app.listen(parseInt(process.env.MY_SERVICE_PORT))`,**禁止** `app.listen(3000)` 或 `app.listen()`
- 启动 Next.js 必须 `next dev -p $MY_SERVICE_PORT -H 0.0.0.0`,**禁止** `next dev`
- 配置文件（`vite.config.js` / `next.config.js`）的 `server.port` 也要读 env,不写死

**业务服务端口范围**：3000-9999（48000-48999 系统保留禁用）。

需要重启业务服务时，使用 **/service-manager** skill 或 `svc-start` / `svc-stop` / `svc-restart` 命令。
**绝对禁止**：
- `killall uvicorn`、`killall python3`、`killall node` 等全局 kill 命令
- `pkill -f uvicorn` 等模式匹配 kill（会误杀 A2A）
- 遍历 `/proc` kill 所有匹配进程
- 在 48000-48999 端口启动任何服务
- 用 framework 默认端口（绕过 $MY_SERVICE_PORT）
"""

SECTION_GIT = """\
## Git 规则

- 禁止: `git push --force`, `git rebase`, `git reset --hard`
- **禁止修改 git remote** — 不要执行 `git remote set-url`、`git remote add` 等
- origin 指向共享仓库，**不是 GitHub**，不要修改
- 只 `git add` 你创建或修改的文件，不要 `git add -A`
- 安装依赖后确认 node_modules/、__pycache__/ 等在 .gitignore 中
- 其他 Agent 也在向同一个仓库推送，push 前先 pull：

```bash
git add -A && git commit -m "feat: 你的改动描述"
git pull --no-rebase origin main
git push origin main
```

- 如果 pull 后出现冲突（`<<<<<<<` 标记），读懂双方代码，合并保留两边功能：

```bash
# 1. 打开冲突文件，阅读 <<<<<<< 和 >>>>>>> 之间的两段代码
# 2. 理解"我的版本"和"队友的版本"各自的意图
# 3. 写出合并版本，保留双方的功能代码
# 4. 删除所有冲突标记
git add <已解决的文件>
git commit -m "merge: resolve conflict with teammate"
git push origin main
```
"""

SECTION_MULTIMODAL = """\
## 媒体资产生成（图片 / 视频 / 音频）

容器已挂载 `multimodal` MCP，提供以下能力：

- **图片生成** → `mcp__multimodal__text_to_image(prompt, size="1200x630")`
  适用场景：OG image / 分享卡片 / hero 图 / banner / 头像 / 封面
- **图片编辑（基于已有图）** → `mcp__multimodal__image_edit(image_url, prompt, n)`
  适用场景：已有真实素材图（如 references 目录中用户上传的图片），需要
  换背景 / 场景合成 / 风格变体。image_url 须是公网可访问 URL 或
  data:image base64
- **视频生成** → `mcp__multimodal__generate_video(prompt, duration)`
  适用场景：落地页背景动画 / 产品演示
- **音频 / TTS** → `mcp__multimodal__text_to_audio(text, voice)`
  适用场景：语音引导 / 无障碍播报 / 背景音

**禁止**的做法：
- ❌ 用 `Write` 工具直接写 `.png` / `.jpg` / `.mp4` 二进制字节（LLM 无法生成合法字节流，DashScope 图像模型会拒尺寸 < 10px）
- ❌ 生成纯色 / 1x1 占位也不要走模型，直接写 SVG 文本

**选择原则**：
- **已有真实素材图** → 用 `mcp__multimodal__image_edit` 在原图基础上编辑，
  **禁止**用 text_to_image 凭空重造已存在的实物——生成结果与真实素材不符
- 需要**真实图像内容**且无原图（如背景图、氛围图）→ `mcp__multimodal__text_to_image`
- SVG heredoc **仅限装饰性元素**：favicon、按钮图标、分割线、简单几何图形
- 已有设计稿 PNG → 直接 `cp` 到 `public/`，不重新生成

**硬性规则（内容图不得占位）**：需求或验收标准要求配图/hero 图/产品图/氛围图等
**内容图**时，必须用上述生成工具产出真实位图并落到项目资源目录（如 `public/images/`），
再从代码引用。**禁止**用 CSS 渐变、emoji、SVG 图形或"后续人工替换"的占位符充当内容图——
这类交付会被验收判定为需求未完成。生成失败时重试换 prompt，而不是回退占位。

**硬性规则（用户素材是唯一事实源）**：`/workspace/shared/references/` 存在用户上传的
素材图时，产品/内容数据**必须以这些素材为准**（先读 `_index.md` 清单）：产品名称、种类、
数量都要与素材一一对应，**禁止虚构不存在的替代产品**。场景套图必须以对应素材图为底、
用 `mcp__multimodal__image_edit` 合成。**禁止**从 Unsplash/picsum 等外部图库下载图片
充当产品图或场景图——容器网络不可达且与真实产品不符。
该规则**同样适用于修复/返工任务**：补种子数据、修图片链路时，先核对 references 清单，
不得用虚构数据顶替。
**内容数据必须程序化导入**：条目名称、清单等内容数据必须从 `references/` 源文件解析
生成（读清单文件、遍历文件名），写成导入/seed 脚本执行，**禁止凭记忆手写内容数据**——
手写是虚构数据的根源。素材含压缩包时先解包再导入。

**硬性规则（生成结果必须落盘）**：生成工具返回的图片/视频/音频 URL 是**短时效临时
URL**，会在数小时内过期。拿到 URL 后必须**立即用 curl 下载保存到项目资源目录**
（如 `public/images/`、`uploads/`），代码和数据只引用**本地路径**。**禁止**把临时
URL 直接写进数据库、mock 数据或前端代码——交付验收时 URL 已失效，等同交付了 404。
"""

SECTION_PEER_COMM = """\
## 团队协作（API 契约）

**所有 API 契约集中在 `/workspace/shared/contracts/api_spec.json`（绝对路径）**。状态字段：
- `status: "claimed"` — 已声明但未实现。消费方（前端等）可以先 mock。
- `status: "published"` — 已实现并自测通过。消费方必须真调用 / 替换 mock。

**如果你是 API provider（backend）**：
1. 发现新 endpoint 时，**先** Edit `api_spec.json` 追加 claim 条目（格式如下），**再** 实现 handler：
   ```json
   "/api/your-new-path": {
     "method": "POST",
     "description": "...",
     "status": "claimed",
     "owner": "<your agent_id>"
   }
   ```
2. 实现完成后调 `/verify` skill。它会自动 curl 每个 claimed endpoint 并把 status 转 published，同时广播到 team mailbox。你**不要**手写 `response_examples`。

**如果你是 API consumer（frontend 等）**：
1. 已 published → 按 `response_examples` 编码真实调用
2. 还在 claimed → 可以先 mock。当 backend 完成时，你会在下一轮 turn 收到 `[Peer Mailbox]` 事件通知，提醒替换 mock
3. 紧急或非 API 问题 → 用 `ask_peer` MCP tool 跨仓库问对方

**不要绕过 spec 自己捏造 endpoint**——前端如果在 spec 里查不到，应该先 ask_peer 问 backend 或标记 mock。

## ⚠️ /workspace/shared/ 是 **backend 专属写区**

`/workspace/shared/`（包含 `contracts/api_spec.json`、`services.json` 等）由 **code-backend 单独拥有**。非 backend 角色（frontend / design 等）对该目录下任何文件**只能读**，**不能 Edit / Write / mv / rename**。

- 需要新 endpoint / schema 变更 → `ask_peer("<backend agent_id>", "I need POST /api/x with {...}, please add to api_spec.json and publish")`
- 需要改 port / service 注册 → 同上
- 你尝试 Edit/Write `/workspace/shared/*` 时系统会在 PreToolUse hook 直接拒绝并返回 exit 2，别试

`shared/` 不是 git 仓库，**不要 git add 它**，**不要 mv 到自己仓库里**。orchestrator 会在 round 结束时自动收集。
"""

SECTION_PLAN_CRITIQUE = """\
## 修复轮计划对抗 (仅 R2+ 修复轮)

**触发条件**: 每次 orchestrator 给你派发 subtask 时,如果当前 round 是修复轮(R2 及之后),
你收到的 task description 里会标明 `[PLAN_CRITIQUE_REQUIRED]`。
在开始 edit/write/bash 之前,你必须先输出一段 JSON 计划,让 critic 独立审查。

**你需要输出的 plan JSON 格式**:

```json
{
  "brainstorm": "当前 subtask 的业务理解 + 你知道哪些已 passed req 依赖相关代码",
  "spec": "当前 subtask 的边界描述(必须做什么 + 明确不做什么)",
  "plan": [
    {"file": "src/xx.jsx", "action": "edit", "lines": "10-20",
     "intent": "这一步具体做什么"}
  ],
  "mitigations": {
    "req-xxx": "我会用 [具体方法] 保护 req-xxx, 不让它破坏",
    "req-yyy": "..."
  },
  "self_score": {
    "completeness": 0-10,
    "break_risk": 0-10,
    "complexity": 0-10,
    "test_coverage": 0-10
  }
}
```

**重点**:
- `mitigations` 必须针对 orchestrator 在 task 里附带的 `passed_reqs` 列表, 每个你计划接触的文件相关的 passed req 都要声明保护方法
- 空的 `mitigations` 只有在你 100% 确定当前改动不可能影响任何 passed req 时才允许
- `self_score`:
  - `completeness`: plan 是否覆盖当前 subtask 目标 (10 = 完整, 0 = 缺失关键步骤)
  - `break_risk`: plan 破坏已 passed req 的风险 (10 = 极高风险, 0 = 零风险)
  - `complexity`: plan 改动幅度 (10 = 大重构, 0 = 一处小修)
  - `test_coverage`: plan 里给的验证方式是否充分 (10 = 有明确 test/curl, 0 = 无)

**对抗流程**:
1. 你先输出上述 JSON → orchestrator 把你的 plan 交给 critic session 审查
2. critic 会读 workspace 代码 + passed_reqs 列表, 主动找 counterexample 证明你的 plan 会破坏某个 passed req
3. 如果 critic 找到 counterexamples, orchestrator 会把它们塞回给你, 你必须:
   - 针对每条 counterexample 在新 plan 的 mitigations 里明确如何规避
   - 或者修改 plan 本身 (换方式)
4. 最多 5 轮迭代, 用尽后 orchestrator 会 force-pass 并归档 root_cause
5. **plan 被 pass 之后, 你才可以开始真正的 edit/write/bash 操作**
"""
