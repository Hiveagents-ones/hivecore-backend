# 验收阶段实时演播厅 设计文档

**Status**: Draft for review
**Date**: 2026-05-24
**Scope**: backend + frontend (single workspace: yisui-staging beta)

## Goal

把"验收阶段"从静态报告升级为**实时演播厅**:用户在会议室里以"纯观众"角色看后端 LLM 裁判过程实时发生,产生"我做的东西真的在跑"的参与感。覆盖首轮 + 增量轮 + 中途刷新 backfill。

## Architecture

- **容器**: 复用现有 `RoundTableMeeting` 页面,新增**下抽屉**(横全占 + 纵 90vh)在 `phase=accepting` 时自动 slide-up 展开
- **叙事**: 5 幕剧(prep → code+api 并行 → ux → scoring → report),每幕对应后端真实阶段
- **数据**: SSE (Centrifugo) 推增量 + REST 提供 backfill 快照(Redis history list 已有,小改即可)
- **演进**: v1.5 范围(文字解说 + 真截图大屏 + final 一次出分),不含 LLM partial verdict 流式

**Tech Stack**:
- Frontend: React 18 + TypeScript + Vite + Ant Design + react-markdown
- Backend: Django + DRF + Centrifugo + Redis + S3 (test-hives bucket on staging)
- Existing: `ContainerOrchestrator` SSE bridge, `_acceptance.py` two-phase pipeline

**Workspace 边界**:
- 改动落在 staging beta 分支(backend + frontend 各自 git repo)
- **不**部署到生产 aliyun 分支,也**不**SSH 到 `aliyun-hivecore`

## 用户流程

```
① 进会议室 /round/:roundId
② 走完 R1-R5 → 自动跳工作页 /workSpace/:roundId
③ 工作页执行任务,SSE 推执行进度
④ 执行 done → phase=accepting → 自动跳回会议室 + 下抽屉自动 slide-up
⑤ 演播厅 5 幕剧实时播放
⑥ 第 5 幕 final 出报告 → "查看完整报告"按钮跳 /desk/:roundId
⑦ 失败/低分 → 容器自动开下一轮 (phase=consensus_r1 且 inner_round > 1)
   → 抽屉 slide-down 收起,会议室回到模式 ①(增量轮会议,顶部 prior_failures 黄条)
```

## 整体架构 — 会议室的 3 种模式

| 模式 | 触发条件 (phase) | UI 表现 |
|---|---|---|
| ① 会议模式 | `consensus_r1..r5` | 现状,R1-R5 stage strip + Manager 卡 + 团队侧栏 |
| ② 验收模式 | `accepting` | R1-R5 区域降透明度(opacity 0.55),下抽屉 fullwidth × 90vh 展开 |
| ③ 增量轮会议 | `consensus_r1` 且 `inner_round > 1` | 抽屉 slide-down 收起,顶部 prior_failures 黄条,R1-R5 重置 |

**下抽屉规则**:
- **尺寸**: 横向 100% width,纵向 90vh(保留顶部 10vh 给 stage strip,维持"还在会议室"上下文感)
- **开合时机**:
  - phase=accepting → 自动展开(SSE 一来就开,无动画延迟)
  - 验收结束 → 抽屉保持展开,显示第 5 幕"闭幕"画面 + final score + 跳 Desk 按钮
  - phase=consensus_r1 且 inner_round 增加 → 自动 slide-down 合上,清空 5 幕状态
- **手动控制**: 抽屉顶部 pull-tab 可手动折叠/展开(SSE 不自动重开手动折叠的抽屉,直到下一次 phase=accepting)

**历史档案**: 跨 inner round 的验收历史**留在办公桌 /desk/:roundId**,会议室不显示历史轮次 sidebar。

## 5 幕剧叙事

后端真实阶段折叠为 5 个 UI 幕,顶部 5-dot ProgressDots 一直可见:

| 幕 | 名称 | 后端阶段 (phase 字段) | 大屏内容 | 时长占比 |
|---|---|---|---|---|
| 1 | 开场 · 准备 | `acceptance_prep` | "搬器材"清单 (playwright ✓ / service ✓ / files ✓) | ~10% |
| 2 | 双线作战 | `acceptance_code` + `acceptance_api` (并行) | 左右 split,两路 typewriter | ~30% |
| 3 | UX 真人秀 | `acceptance_ux` | BigScreen 截图轮播 + 当前操作 chip + 解说 typewriter | ~40% |
| 4 | 合议庭 · 评分 | `acceptance_scoring` | 评分中占位 → Scoreboard count-up 动画 + per_requirement 逐条 fade-in | ~10% |
| 5 | 闭幕 · 报告 | `acceptance_done` | final score 大字 + "→ 查看完整报告" CTA | ~10% |

## 数据流

### SSE 事件 → 幕路由

| event_type | 来源 | 路由到 |
|---|---|---|
| `agent_started` | state=working 首次 | 推进 currentAct 到 phase 对应幕 |
| `agent_thinking_delta` | 每个 LLM text block (`_acceptance.py:5287`) | 累积到 phase 对应幕的 typewriter buffer |
| `tool_called` | tool_call,如 `browser_click` (`_acceptance.py:5313`) | UX 幕的 "当前操作" chip |
| `tool_result` | tool_result ok/error (`_acceptance.py:5342`) | UX 幕的"上次结果" |
| `screenshot_captured` (**新增**) | `browser_take_screenshot` result image 解析后 | UX 幕的 BigScreen 截图轮播,LRU 5 张 |
| `round_completed` (已有) | `container_orchestrator.py:2521` | 触发幕 4→5 切换,Scoreboard 动画 + report CTA |
| `agent_status` state=failed | `_acceptance.py:1972` | 当前幕红色"验收异常",抽屉保持展开 |

**幕推进规则**: 用 `data.phase` 字段(不靠 message 文字),`useAcceptanceData` hook 维护 currentAct 游标,只允许**向后推进**不能后退;首次匹配到新 phase 时切换并记录开始时间戳。

### Channel & filter

- **Channel**: `makeChannel("execution", roundId)` → e.g. `staging.execution:abc-123`(已有,frontend `realtime.ts:48`,backend `centrifugo.py:39`)
- **Filter**: `useAcceptanceData` 订阅该 channel 后,**只处理 `msg.data.node_id === 'accept-main'` 的消息**(隔离 consensus/execution 事件)

### Backfill

**机制**: 复用现有 Redis history list `stream_events:{round_id}`(`container_orchestrator.py:1933-1939`,`_HISTORY_MAX=2000`, TTL 自动过期)

**改动**: `_HISTORY_SKIP_TYPES` 当前包含 `agent_thinking_delta` 和 `collaboration_message`(高频跳过)。**增加 special-case**: 当 `data.node_id == 'accept-main'` 时,**不**跳过 thinking_delta(验收 typewriter 需要 backfill)。

**REST endpoint**: 新增 `GET /api/v1/rounds/{round_id}/acceptance-events?inner_round={N}`
- 读 Redis `stream_events:{round_id}`
- 过滤 `data.node_id == 'accept-main'`
- 过滤 `data.inner_round_number == inner_round`
- 返回 `{events: [...]}`,按时间戳排序

**前端 hydration**: `useAcceptanceData` mount 时先 await REST,把 events 按 phase 分桶 replay 到状态机,然后再 subscribe SSE 接增量。SSE 与 REST 的事件 shape 一致,处理路径统一。

## 组件分解

### 文件结构(新增)

```
frontend/src/pages/RoundTableMeeting/
├── RoundTableMeeting.tsx              (改 — 渲染 AcceptanceDrawer)
└── components/
    └── AcceptanceDrawer/              (新)
        ├── AcceptanceDrawer.tsx       — 容器,90vh slide-up
        ├── AcceptanceDrawer.module.css
        ├── useAcceptanceData.ts       — hook: backfill + SSE
        ├── phaseMap.ts                — phase→act 静态映射
        ├── acts/
        │   ├── ActPrep.tsx
        │   ├── ActParallel.tsx        — code + api split
        │   ├── ActUX.tsx
        │   ├── ActScoring.tsx
        │   └── ActReport.tsx
        └── shared/
            ├── ProgressDots.tsx       — 顶部 5 点
            ├── TypewriterStream.tsx   — 累积 thinking
            ├── BigScreen.tsx          — 截图轮播 + 操作描述
            └── Scoreboard.tsx         — count-up + per_req
```

### 组件职责

| 组件 | 输入 props | 渲染 | 用到的子组件 |
|---|---|---|---|
| `AcceptanceDrawer` | `roundId, innerRound, open` | slide-up panel (90vh × 100%),pull-tab + ProgressDots,中部按 currentAct 渲染对应 Act | `ProgressDots` |
| `ActPrep` | `prepEvents[]` | "搬器材"清单 3 项 ✓ | — |
| `ActParallel` | `codeStream, apiStream` | 左右 split,各一个独立 buffer 的 TypewriterStream | `TypewriterStream × 2` |
| `ActUX` | `uxStream, uxScreenshots[], currentTool` | BigScreen 居中,当前操作 chip 在下,解说在底 | `BigScreen, TypewriterStream` |
| `ActScoring` | `scoringStream, finalScore?, perRequirement[]?` | 未出分:"⟳ 评分中" + scoringStream;出分:Scoreboard 动画 | `Scoreboard, TypewriterStream` |
| `ActReport` | `finalScore, reportS3Key, status` | "验收 {status} · {score} 分"大字 + 跳 Desk CTA | — |

### 共享子组件

| 组件 | 实现要点 |
|---|---|
| `ProgressDots` | 5 圆点,1..currentAct-1=done(绿),currentAct=active(蓝脉冲),之后=pending(灰) |
| `TypewriterStream` | props.text 由 hook 维护;只渲染 + 末尾光标闪烁;`maxChars=2000` FIFO 截断 |
| `BigScreen` | img 轮播 LRU 5 张,1.5s 自动轮换;顶栏"📍 url · ● REC" + 当前 tool_call chip;无截图时"🖥️ 等待截图..." |
| `Scoreboard` | 大分数 count-up (0→final, 1.2s easeOut);per_req 列表逐条 fade-in (stagger 150ms) |

### useAcceptanceData hook 签名

```ts
export function useAcceptanceData(
  roundId: string,
  innerRound: number
): AcceptanceState {
  // 1. backfill — mount 时先 GET /api/v1/rounds/{roundId}/acceptance-events?inner_round={N}
  // 2. subscribe SSE channel makeChannel("execution", roundId)
  //    filter: msg.data.node_id === 'accept-main'
  // 3. 路由每个 event 按 data.phase 写入对应 act 的 buffer (只能向后推进)
  // 4. round_completed → finalScore + perRequirement 落定 + 推进到幕 5
  return {
    currentAct: 1 | 2 | 3 | 4 | 5,
    prepEvents: PrepEvent[],
    codeStream: string, apiStream: string,
    uxStream: string, uxScreenshots: Screenshot[], currentTool: ToolCall | null,
    scoringStream: string,
    finalScore: number | null, perRequirement: PerReq[] | null,
    reportS3Key: string | null,
    status: 'running' | 'passed' | 'failed' | 'error',
    backfillReady: boolean, // false 时 UI 显示 "加载历史中..."
  };
}
```

**关键设计**:
- **状态机不在组件里 — 在 hook 里**:phaseMap.ts 是纯函数,hook 维护 currentAct cursor 只向后推进
- **backfill 走 REST,不走"事件重放"**:后端聚合好快照返回,前端 setState
- **REST 与 SSE state shape 一致**:initial fetch → hydrate state,subscribe → reduce 增量
- **innerRound 是 prop,不是 hook 内部推**:不同 inner round 用 `key={innerRound}` 强制 remount

## 后端改动 (3 点,共 ~1.5 天)

### 改动 4.1 — phase 字段 (0.5 天)

**触点**: `orchestration/sse_bridge.py:66` + `orchestration/container_orchestrator.py:2047` + `orchestration/_acceptance.py` 全部 sse 调用点

**签名扩展**(additive,不破坏现有调用):

```python
def on_agent_status(
    self, node_id, agent_role, state, message="",
    phase: str = "",  # NEW
) -> None:
    ...
    self._publish("agent_thinking_delta", {
        ...,
        "phase": phase or "",  # NEW
    })

def on_tool_event(
    self, node_id, agent_role, tool_name, desc,
    subtype="tool_call", success=True,
    phase: str = "",  # NEW
) -> None:
    ...
```

**`_acceptance.py` 调用点显式传 phase**:

| 调用点 | phase 值 |
|---|---|
| `_run_prep_phase` 起点 (`_acceptance.py:2681`) | `acceptance_prep` |
| `_run_code_validation` 起点 (`_acceptance.py:3437`) | `acceptance_code` |
| `_run_api_validation` 起点 (`_acceptance.py:3539`) | `acceptance_api` |
| `_run_ux_validation` 起点 (`_acceptance.py:3679, 3879`) | `acceptance_ux` |
| `_score_via_tool_call` 起点 (`_acceptance.py:4323+`) | `acceptance_scoring` |
| `_parse_stream_event` 内部 thinking/tool emit (`_acceptance.py:5287, 5302, 5313, 5342`) | 通过参数从调用方继承 |
| 完成 (`_acceptance.py:1968`) | `acceptance_done` |
| 失败 (`_acceptance.py:1972`) | `acceptance_error` |

`_parse_stream_event` 需要在签名上加 `phase: str = ""` 参数,从调用方一路传入(`_run_code_validation` 等会先有 phase,然后给 ClaudeRunner 用,_parse_stream_event 透传出去)。

### 改动 4.2 — screenshot pipeline (1 天)

**触点**: `_acceptance.py:5279` (`_parse_stream_event`) + S3 工具(已有,复用 ExecutionArtifact 上传机制)

**核心代码**:

```python
# _parse_stream_event 当前 "user" event 里处理 tool_result, 只取文本
elif evt_type == "user" and evt.get("message"):
    content = evt["message"].get("content", [])
    for block in content:
        if isinstance(block, dict) and block.get("type") == "tool_result":
            tr_content = block.get("content", "")
            # NEW: 提取 image 块 (base64) → S3 → 发新事件
            if isinstance(tr_content, list):
                for b in tr_content:
                    if isinstance(b, dict) and b.get("type") == "image":
                        src = b.get("source", {})
                        if src.get("type") == "base64":
                            data = base64.b64decode(src["data"])
                            key = _make_screenshot_key(
                                round_id, inner_round,
                            )
                            url = _upload_to_s3(
                                key, data, content_type="image/png",
                            )
                            self.sse._publish("screenshot_captured", {
                                "url": url,
                                "phase": "acceptance_ux",
                                "node_id": self._ACCEPT_NODE,
                                "inner_round_number": inner_round,
                                "ts": time.time(),
                            })
```

**约束**:
- **S3 key 格式**: `acceptance/{round_id}/inner_{N}/screenshot_{ts}.png`
- **bucket**: `test-hives`(staging,与 frontend 同 bucket)
- **新事件类型**: `screenshot_captured` — 不在 `_HISTORY_SKIP_TYPES`,自动进 Redis history(backfill 免费获得)
- **S3 上传是 fire-and-forget**: 失败只 log,不阻塞验收流程

### 改动 4.3 — backfill REST + history 例外 (0.5 天)

**`container_orchestrator.py:1933` 修改写 history 的判断**:

```python
event_type = message["type"]
data = message["data"]
if event_type not in self._HISTORY_SKIP_TYPES:
    write_history = True
elif data.get("node_id") == "accept-main":
    # 验收阶段的 thinking_delta / tool_called 仍记入 history
    write_history = True
else:
    write_history = False

if write_history:
    history_key = f"stream_events:{self.execution_round_id}"
    pipe = client.pipeline(transaction=False)
    pipe.rpush(history_key, payload)
    pipe.ltrim(history_key, -self._HISTORY_MAX, -1)
    pipe.expire(history_key, self._HISTORY_TTL)
    pipe.execute()
```

**新 view** (`api/views.py`):

```python
class AcceptanceEventsView(APIView):
    def get(self, request, round_id):
        inner_round = int(request.query_params.get("inner_round", "1"))
        client = get_redis_client()
        raw = client.lrange(f"stream_events:{round_id}", 0, -1)
        events = []
        for payload in raw:
            msg = json.loads(payload)
            data = msg.get("data", {})
            if data.get("node_id") != "accept-main":
                continue
            if data.get("inner_round_number", 1) != inner_round:
                continue
            events.append(msg)
        return Response({"events": events})
```

**URL** (`api/urls.py`):

```python
path("rounds/<str:round_id>/acceptance-events/",
     AcceptanceEventsView.as_view()),
```

**inner_round_number 注入**: `_publish` 写入的 data 当前不一定带 `inner_round_number`,导致 backfill 接口无法按 inner_round 过滤。`ContainerOrchestrator._current_round`(`container_orchestrator.py:16161` 等处使用)是权威 inner_round 字段,但 `AcceptanceValidator`(`_acceptance.py:1218` 独立类)目前不持有它。修正:`AcceptanceValidator.__init__` 增加 `current_inner_round: int` 参数(ContainerOrchestrator 实例化时把 `self._current_round` 传入);AcceptanceValidator 调用 sse 方法时通过新增的 `inner_round: int = 0` 参数(与 phase 独立但同批改)传到 `_publish`,写进 data dict。**这是 4.1 的伴生改动**,不重复计工。

## 错误处理

| 错误情景 | 触发条件 | UI 处理 |
|---|---|---|
| 验收异常 | event_type=`agent_status`, state=`failed`, node_id=`accept-main` (`_acceptance.py:1972`) | 当前幕显示红色"❌ 验收异常: {message}";抽屉保持展开;**无重试按钮**(容器自动开下一轮触发,前端只观察) |
| SSE 断线 | Centrifugo websocket disconnect | 顶栏黄条"重连中...";Centrifugo 自动重连(已有);**重连后**立即重 GET backfill + 重新订阅;typewriter dedupe key=`{phase}:{ts}:{offset}`,重复 event 不会双写 |
| backfill 5xx | GET `/acceptance-events` 5xx/超时 | 不阻塞抽屉展开;仍订阅 SSE;顶栏黄条"历史无法加载, 仅显示新事件" |
| screenshot URL 失败 | S3 URL 返回 404/403 | BigScreen 该张显示"🚫 截图加载失败"占位,继续轮播其他张;不阻塞 UX 幕 |

## 测试覆盖

| 层 | 测试文件 | 覆盖点 |
|---|---|---|
| 后端单元 | `tests/test_acceptance_sse.py`(新) | ① `on_agent_status(phase="...")` 透传到 _publish ② `_parse_stream_event` 遇 base64 image block 时上传 S3 + 发 screenshot_captured ③ `_publish` 对 `node_id=accept-main` 的 thinking_delta 写 history |
| 后端单元 | `tests/test_acceptance_events_view.py`(新) | `AcceptanceEventsView` GET 过滤 node_id + inner_round 正确;mock Redis 返回多事件,验证响应 shape |
| 前端单元 | `useAcceptanceData.test.ts`(新) | ① backfill replay 后状态正确 ② SSE 增量后状态累积 ③ phase 字段路由到对应 act ④ inner_round 切换强制 remount |
| 前端组件 | 各 `Act*.test.tsx` | 每个 Act 给定 props 渲染正确;Scoreboard count-up 动画完成态(`jest.useFakeTimers`) |
| E2E | Playwright · staging 触发一次完整 round | ① 进会议室 → R1-R5 走完 → 跳工作页 → 回会议室 + 抽屉自动展开 ② 5 幕逐个 active ③ 中途刷新页能 backfill 看到已发生的内容 ④ 最后跳 Desk 看完整报告 ⑤ 失败轮次能进入下一轮共识 |

## 工程量估算

| 项 | 估时 | 文件触点 |
|---|---|---|
| 后端 4.1: phase 字段 | 0.5 天 | `sse_bridge.py`, `container_orchestrator.py:2047`, `_acceptance.py` × 8 调用点 |
| 后端 4.2: screenshot pipeline | 1 天 | `_acceptance.py:5279` (`_parse_stream_event`),S3 工具复用 |
| 后端 4.3: backfill REST + HISTORY special-case | 0.5 天 | `container_orchestrator.py:1933`, `api/views.py`, `api/urls.py` |
| 前端: AcceptanceDrawer + 5 幕 + 4 子组件 + hook | 3.5 天 | 新目录 `RoundTableMeeting/components/AcceptanceDrawer/` |
| **总计** | **5.5 天** | |

## 范围 (v1.5)

**包含**:
- ✅ 5 幕剧 + 90vh 下抽屉
- ✅ phase 字段稳定切幕(替代文字匹配)
- ✅ backfill 中途刷新可还原
- ✅ 截图大屏(BigScreen 真截图轮播)
- ✅ final 一次出分 + Scoreboard count-up 动画

**不包含**(未来 v2):
- ❌ LLM partial verdict 流式(per_requirement 实时逐条点亮)
- ❌ 用户参与功能(投票、批注、推翻 verdict)
- ❌ playwright 真直播流(VNC/WebRTC)
- ❌ 演播厅以外的视觉隐喻(法庭式 / 文档同写式)

## 部署

- **staging 验证**: 通过 `bash /Users/prayer/yiju/backend/scripts/staging-services.sh deploy` 部署后端 beta 到 testapi.yisuitec.com,前端通过 `aliyun oss sync dist/ oss://test-hives/` 部署到 bittest.yisuitec.com
- **生产 promotion**: spec 落实施完毕、staging E2E 通过后,通过明确的用户审批,从 prod workspace 做 beta → aliyun merge(本 spec **不**承担 promotion 责任)
