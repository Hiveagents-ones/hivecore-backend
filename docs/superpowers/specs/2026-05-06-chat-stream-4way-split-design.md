# chat-stream 4 路并行 + Reply Cache 复用 Design

**Date**: 2026-05-06
**Scope**: 后端 only(前端将单独大改,本期不动 UI)
**Goal**: 主页需求确认阶段用户阻塞耗时 35-105s → 17-37s,TTFT 9-44s → 4-8s

## 背景

主页"需求确认阶段"现状:`chat-stream` 内部 2 路并行(`_reply_worker` 跑 qwen3.5-flash 出对话气泡 + `_requirement_worker` 跑 qwen3.5-plus 出 `feature_decisions` 整包字段)。

实测瓶颈:

| 指标 | 实测 | 根因 |
|------|------|------|
| TTFT | 9-44s | flash 路用 short REPLY_SYSTEM_PROMPT,DashScope server-side cache 不命中(因为这个 prompt 流量小、孤立) |
| T3(需求确认按钮亮) | 30-90s | plus 路一次输出全部字段(reqs + completeness + metadata + deliverables + decisions),输出 token 多 → 慢 |
| 偶发空输出率 | ~17% | qwen3.5-plus 偶发飘移,一次大 schema 整包失败 → 用户面板全空 |

PoC 实测(3 用例 × 2 次,简单 todo / 中等 AI 服装小程序 / 复杂西语 APK 推广;TTFT 配置 4 配置 × 4 次):

| 配置 | TTFT avg | T3 avg | 容错 |
|------|---------|--------|------|
| 现状 | 9.3s | 30-90s | 偶发整包空输出 ~17% |
| 方案 1(reply 复用 FULL system prompt) | **3.66s** | (不影响 plus) | TTFT -61%,稳定 3.25-4.00s |
| 方案 B(plus 拆 3 路并行) | (不影响 reply) | **17-37s** | 3 路独立采样,整包失败概率 ≈ 0.5% |

本期合并落地。

## 设计目标

1. **降 TTFT**: 让 reply 路命中 DashScope server-side prompt cache,降至 4-8s 稳定
2. **降 T3**: plus 路拆 3 个独立 worker,主路只输出 reqs+decisions,从 30-90s → 17-37s
3. **加复杂度评估**: 现有 `_coupling_estimator` 接进 chat-stream,产出 S/A/B/C 等级 + 解耦引导
4. **向后兼容**: `done` event payload 字段全部保留,前端不改也能跑

## 非目标

- 前端 UI 改动(由"前端大改"专题处理)
- 把原型生成 (`design_prototype_task`) 拉进 chat-stream(它 30-120s,会拖慢主路)
- 删除 `conversation.completeness_assessment` DB 字段(保留旧值,新对话不更新)
- agents 推荐 prefetch(纯前端改动)
- 灰度 / feature flag(本仓库默认不做灰度,直接换实现)

## 架构

### 现状(2 路并行)

```
chat-stream HTTP → Celery chat_stream_task
   └─ _run_parallel_chat (ThreadPoolExecutor max_workers=2)
       ├─ _reply_worker         (flash, REPLY_SYSTEM_PROMPT) → token
       └─ _requirement_worker   (plus, FULL_SYSTEM_PROMPT,
                                 FEATURE_DECISIONS_TOOL 全 8 字段)
              ├─ requirement_start/end (流式)
              └─ done (reqs+deliverables+completeness+metadata+decisions)
   wait all → _post_parallel_chat → publish 'done'
                                  → if generate_prototype: design_prototype_task.delay()
```

### 改后(4 路并行)

```
chat-stream HTTP → Celery chat_stream_task
   └─ _run_parallel_chat (ThreadPoolExecutor max_workers=4)
       ├─ _reply_worker        (flash, system_message + REPLY_RULE)         → token
       │                       [方案 1: 复用 FULL system_message,共享 cache]
       │
       ├─ _requirement_worker  (plus, FULL+REQUIREMENT_RULE,
       │                        save_requirements_and_decisions tool)
       │      ├─ requirement_start/end/token  (流式,复用现有 _ReqStreamParser)
       │      ├─ feature_decisions
       │      ├─ requirements_saved
       │      └─ requirement_done   ← 用户阻塞结束点
       │
       ├─ _blueprint_worker    (plus, FULL+BLUEPRINT_RULE, infer_blueprint tool)
       │      ├─ blueprint
       │      └─ blueprint_done
       │
       └─ _coupling_worker     (调 orchestration._coupling_estimator.estimate_sync)
              ├─ coupling_estimate
              └─ coupling_done
   wait all → _post_parallel_chat → publish 'done'
                                  → if requirement_worker.decisions.generate_prototype:
                                       design_prototype_task.delay()  (异步,不阻塞)
```

### 4 路职责对照

| 路 | worker | 模型 | system | tool | 实测时长 | 阻塞? | 失败影响 |
|----|--------|------|--------|------|---------|------|---------|
| 对话回复 | `_reply_worker` | flash | FULL + REPLY_RULE | 无 | TTFT 4s, total 5-15s | 否(流式) | 显示占位文案 |
| 需求拆解 | `_requirement_worker` | plus | FULL + REQUIREMENT_RULE | save_requirements_and_decisions | 15-37s | **是 ★ 主路** | 整流程失败,done 带 error |
| 项目蓝图 | `_blueprint_worker` | plus | FULL + BLUEPRINT_RULE | infer_blueprint | 10-13s | 否(并行) | fallback:项目名"未命名" / web / static |
| 复杂度评估 | `_coupling_worker` | plus(estimator 内) | (estimator prompt) | emit_estimate | 9-12s | 否(并行) | 跳过,不发 coupling_estimate 事件 |
| 原型生成 | `design_prototype_task` | plus + 图 | (design engine) | — | 30-120s | 否(独立 task) | 发 design_error |

### 用户阻塞时间

| 项目复杂度 | 现状 T3 | 改后 T3 | 降幅 |
|----------|---------|---------|------|
| 简单(todo CRUD) | 30s | ~17s | **-43%** |
| 中等(AI 服装小程序) | 40-46s | ~25s | **-40%** |
| 复杂(西语 APK 推广) | 41-43s | ~35s | **-15%** |
| TTFT(任意) | 9-44s | **4-8s** | **-60%** |

## 后端实现细节

### 1. `api/chat_service.py`

#### 新增 tool schema(在 `FEATURE_DECISIONS_TOOL` 之后)

```python
SAVE_REQS_AND_DECISIONS_TOOL = {
    "name": "save_requirements_and_decisions",
    "description": "拆解用户需求为可独立验收项 + 决定是否触发原型生成。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirement_operations":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["requirement_operations"],
            "decisions":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["decisions"],
        },
        "required": ["requirement_operations", "decisions"],
    },
}

INFER_BLUEPRINT_TOOL = {
    "name": "infer_blueprint",
    "description": "推断项目蓝图:类型 + 部署拓扑 + 文件清单。",
    "input_schema": {
        "type": "object",
        "properties": {
            "project_name":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["project_name"],
            "artifact_type":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["artifact_type"],
            "deployment_topology":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["deployment_topology"],
            "deliverables":
                FEATURE_DECISIONS_TOOL["input_schema"]["properties"]["deliverables"],
        },
        "required": ["project_name", "artifact_type",
                     "deployment_topology", "deliverables"],
    },
}
```

#### 新增 AAChatService 类属性(在 `SYSTEM_PROMPT` 后)

```python
REQUIREMENT_RULE = """## 你的职责

仅负责 (1) 把对话拆解为可独立验收的需求 (2) 决定是否触发原型生成。

直接调用 save_requirements_and_decisions 工具,不要输出文字。

每个需求必须有可验证的 delivery_standards;
不要把 AA 工作步骤当成需求。"""

BLUEPRINT_RULE = """## 你的职责

仅负责推断项目蓝图:项目名 + artifact_type + deployment_topology + deliverables。

直接调用 infer_blueprint 工具,不要输出文字。

deliverables 数量与项目复杂度匹配,每个含 name(文件名)/format/description(10-30字)。"""
```

#### 新增 streaming methods

```python
def reqs_decisions_streaming(
    self,
    system_message: str,
    api_messages: list[dict],
    conversation_id: int | None = None,
    on_req_event: Any | None = None,
) -> dict:
    """需求拆解 + 原型决策路.

    保留 design query agentic loop(_MAX_LOOPS=6),因为 modify 场景需查现有原型
    才能填 decisions.target_elements。

    Returns:
        dict: {
            'requirement_operations': [...],
            'decisions': {...},
            'tool_use_id': str,
            'tool_use_input': {...},
        }
    """
    # 复用 requirement_generate_streaming 主体逻辑,只是
    #   - tool 替换为 SAVE_REQS_AND_DECISIONS_TOOL
    #   - system 拼接 system_message + REQUIREMENT_RULE
    #   - 返回值 dict 不再含 completeness/metadata/deliverables
    ...

def blueprint_streaming(
    self,
    system_message: str,
    api_messages: list[dict],
) -> dict:
    """项目蓝图路(无 design query loop,无流式 partial 推送).

    Returns:
        dict: {
            'project_name': str,
            'artifact_type': str,
            'deployment_topology': str,
            'deliverables': [...],
        }
    """
    # 单次 client.messages.create(tools=[INFER_BLUEPRINT_TOOL])
    # max_tokens=2048(输出短,提早结束)
    ...
```

#### 保留(向后兼容,本期不删)

- `FEATURE_DECISIONS_TOOL` — 其他路径(`chat_sync` views.py:820 → `chat()` line 1361 → `requirement_generate` line 2450)还在用整 tool,不动
- `REPLY_SYSTEM_PROMPT` — `_reply_worker` 内拼到 system_message 末尾使用,继续保留
- `_ReqStreamParser` 类(line 28-164)— 被新 `reqs_decisions_streaming` 复用
- `_DESIGN_QUERY_TOOLS` / `_DESIGN_QUERY_TOOL_NAMES`(line 325-366)— 被新 `reqs_decisions_streaming` 复用(modify 场景查现有原型)
- `_execute_design_query_tool` 方法 — 同上
- `_repair_json` 函数(line 623)— 多处复用,不动

#### 删除(本期清理)

**`requirement_generate_streaming`(line 2599-2823, 约 225 行)**

##### 它现状的 8 个职责

| # | 职责 | 输出字段 / 行为 |
|---|------|---------------|
| 1 | 调 LLM(plus, tools=FEATURE_DECISIONS_TOOL + 3 个 _DESIGN_QUERY_TOOLS) | LLM 一次性出全字段 |
| 2 | 流式接 partial_json + `_ReqStreamParser` 推送 | `requirement_start/end/token` 事件 |
| 3 | Agentic loop(_MAX_LOOPS=6):LLM 调 design query tool 时执行查询、回送、再调 | modify 场景查原型 |
| 4 | 输出 `requirement_operations`(含每条 req 内嵌 delivery_standards) | reqs |
| 5 | 输出 `decisions` | 是否触发原型 |
| 6 | 输出 `project_name / artifact_type / deployment_topology / deliverables` | 项目蓝图 |
| 7 | 输出 `completeness_assessment` | 5 维度评分 + 追问问题 |
| 8 | JSON repair + fallback emit_events | LLM 畸形输出时兜底 |

##### 替代关系(逐项)

| 原职责 | 新替代 | 备注 |
|-------|-------|------|
| 1 LLM 调用(单次,出全字段) | `reqs_decisions_streaming` + `blueprint_streaming` 各自调 LLM | 1 → 2 路并行 |
| 2 流式推送 | `reqs_decisions_streaming` 内复用 `_ReqStreamParser` | tool 换成 SAVE_REQS_AND_DECISIONS_TOOL |
| 3 design query loop | `reqs_decisions_streaming` 复用 | 完整迁移 |
| 4 requirement_operations | `reqs_decisions_streaming` 输出 | 字段不变 |
| 5 decisions | `reqs_decisions_streaming` 输出 | 字段不变 |
| 6 项目蓝图字段 | `blueprint_streaming` 输出 | 字段不变 |
| 7 completeness_assessment | **本期主动废弃**(前端 grep 0 hits,详见下) | 字段从 LLM 输出移除 |
| 8 JSON repair + fallback | `reqs_decisions_streaming` 复用(代码复制) | 逻辑不变 |

8 个职责中:6 个完整迁移、1 个复用模式不变(2)、1 个主动废弃(7)。

##### 职责 7(completeness_assessment)废弃依据

```
$ grep -rn "completeness_assessment\|completenessAssessment\|ready_to_proceed\|suggested_questions" frontend/src/
(0 hits)
```

前端无消费方。E2E 测的"反问澄清"行为是 `_reply_worker`(flash + REPLY_SYSTEM_PROMPT)自己生成,跟此字段无关。

后端 DB(`conversation.completeness_assessment` 字段)保留,新对话此字段保持上次值或 None,旧值不动,DB schema 不迁移。

##### 为什么是死代码

```
$ grep -rn "requirement_generate_streaming" backend/ --include="*.py" | grep -v ".worktrees"
api/tasks/chat_tasks.py:286: req_result = chat_service.requirement_generate_streaming(...)  ← 唯一调用方
api/chat_service.py:2599: def requirement_generate_streaming(...)                            ← 定义
```

本期 `chat_tasks.py:286` 改调 `reqs_decisions_streaming + blueprint_streaming` 后,**整个 codebase 无任何调用方**。

跟其他 3 个"全字段"实现的对比:

| 函数 | 现状调用方 | 本期后调用方 | 状态 |
|------|----------|------------|------|
| `chat_sync` | views.py:820 | 不动 | 活的 |
| `chat` | chat_sync 内部 | 不动 | 活的 |
| `requirement_generate`(非流式) | `chat()` 内部某些 fallback 分支 | 不动 | 活的 |
| **`requirement_generate_streaming`** | chat_tasks.py:286 | **无** | **死代码** |

不留死代码符合 `feedback_no_grayscale.md` 精神。

##### 回退路径(不依赖保留死代码)

紧急回退选项,按风险升序:
1. **改一行**:`chat_tasks.py:286` 改调 `chat_service.requirement_generate(...)`(非流式版,本期不动,LLM 行为相同),即可拿到全字段一次输出
2. **git revert**:整个改动 revert,函数本身随之恢复

不需要为快速回退而保留死代码。

### 2. `api/tasks/chat_tasks.py`

#### `_run_parallel_chat`(line 195-313)改造

**reply_worker(方案 1)**:把 `reply_system` 计算改为复用 `system_message`:

```python
# 方案 1: reply 复用 FULL system_message,共享 DashScope server-side cache
# 替换 line 240-252 的拼接逻辑
reply_system = (
    system_message
    + "\n\n## 回复风格补充\n"
    + chat_service.REPLY_SYSTEM_PROMPT
)
```

注:`system_message` 末尾会包含 "## 当前对话已有的需求列表" 等下游内容(对 reply 路并非必需),
但保留这些段落不会影响 reply 输出质量,且利于 cache 完全命中(prefix 与 _requirement_worker /
_blueprint_worker 完全一致 → 单一 cache key)。

**删除 `_requirement_worker`**(line 281-299)。

**新增 3 个 worker**:

```python
req_result = {}
req_error = None
blueprint_result = {}
blueprint_error = None
coupling_result = {}
coupling_error = None

def _requirement_worker():
    nonlocal req_result, req_error
    try:
        pub('status', {'phase': 'extracting', 'message': '正在提取需求...'})
        req_result = chat_service.reqs_decisions_streaming(
            system_message, api_messages,
            conversation_id=conversation_id,
            on_req_event=lambda et, ed: pub(et, ed),
        )
        pub('requirement_done', {})
    except Exception as e:
        logger.error("[parallel_chat] requirement_worker error: %s", e)
        req_error = e

def _blueprint_worker():
    nonlocal blueprint_result, blueprint_error
    try:
        blueprint_result = chat_service.blueprint_streaming(
            system_message, api_messages,
        )
        pub('blueprint', {
            'project_name': blueprint_result.get('project_name'),
            'artifact_type': blueprint_result.get('artifact_type'),
            'deployment_topology': blueprint_result.get('deployment_topology'),
            'deliverables': blueprint_result.get('deliverables', []),
        })
        pub('blueprint_done', {})
    except Exception as e:
        logger.error("[parallel_chat] blueprint_worker error: %s", e)
        blueprint_error = e

def _coupling_worker():
    nonlocal coupling_result, coupling_error
    try:
        from orchestration._coupling_estimator import estimate_sync
        coupling_result = estimate_sync(content)
        pub('coupling_estimate', {
            'tier': coupling_result['tier'],
            'archetype': coupling_result['project_archetype'],
            'expected_convergence': coupling_result['expected_convergence'],
            'tcc_count': len(coupling_result.get('true_conflict_centrals', [])),
            'reasoning': coupling_result.get('reasoning', ''),
            'split_recommendations': coupling_result.get('split_recommendations', []),
            'require_user_confirmation': coupling_result['tier'] == 'C',
        })
        pub('coupling_done', {})
    except Exception as e:
        logger.error("[parallel_chat] coupling_worker error: %s", e)
        coupling_error = e
```

**ThreadPoolExecutor**(line 304):

```python
with concurrent.futures.ThreadPoolExecutor(max_workers=4) as pool:
    reply_future = pool.submit(_reply_worker)
    req_future = pool.submit(_requirement_worker)
    blueprint_future = pool.submit(_blueprint_worker)
    coupling_future = pool.submit(_coupling_worker)
    concurrent.futures.wait([
        reply_future, req_future, blueprint_future, coupling_future,
    ])
```

#### `_post_parallel_chat`(line 354)改造

`req_result` 现在只含 reqs + decisions。merge `blueprint_result` 字段进来,以保持下游代码不动:

```python
# Merge blueprint fields into req_result for backward compatibility with
# downstream code (project.name update, conversation.completeness_assessment, etc.)
for k in ('project_name', 'artifact_type', 'deployment_topology', 'deliverables'):
    if blueprint_result.get(k) is not None:
        req_result[k] = blueprint_result[k]
```

failure 处理:

| worker 失败 | 处理位置 | 行为 |
|-----------|---------|------|
| `req_error is not None` | `_post_parallel_chat` 入口检查 | 提前 return,publish `done` 带 `error: 'Requirement generation failed'`,**整流程失败**(用户面板将看到 reqs 为空 + 错误提示) |
| `blueprint_error is not None` | `_post_parallel_chat` merge 阶段 | `blueprint_result` 为空 dict,merge 跳过 → 下游 line 479-491 的 `if project_name` / `if artifact_type` / `if deployment_topology` 守卫自然不进入,project 字段不更新 |
| `coupling_error is not None` | `_coupling_worker` 内 catch | 不 publish `coupling_estimate` 事件,前端默认隐藏,不影响主流程 |
| `reply_error is not None` | `_reply_worker` 内 catch | reply_content 用占位文案"收到您的需求,正在分析中..."(现状已有) |

#### `done` event payload(向后兼容)

字段全部保留:

```python
pub('done', {
    'user_message': {'id': user_message.id, 'type': 'user', 'content': content},
    'assistant_message': {'id': assistant_message.id, 'type': 'assistant',
                          'content': reply_content},
    'requirements_created': requirements_created,
    'requirements_updated': requirements_updated,
    'completeness_assessment': completeness_assessment,  # 现在为 None(本期 LLM 不再生成)
    'project_name': project_name,                        # 来自 blueprint_result
    'deliverables': deliverables,                        # 来自 blueprint_result
})
```

`completeness_assessment` 字段保留为 None 而不是删 — 前端可能仍在 `done.completeness_assessment` 上有分支判断,改成 None 不破坏 schema。

### 3. `orchestration/_coupling_estimator.py`

`_PROMPT`(line 37-139)在 STEP 4 后追加 STEP 5:

```python
_PROMPT = """...

## STEP 5: 解耦引导(tier=B/C 时必须填 split_recommendations)

当 tier ∈ {B, C} 时,split_recommendations 必填 2-5 条具体可执行的拆分建议。

每条建议明确指出:
- 哪些 req 属于"主期"(可独立交付)
- 哪些 req 应该推迟为"次期"或拆出独立项目
- 中枢冲突文件(TCC)如何解开,例如"App.tsx 中央路由用 file-based router 替代"

示例(tier=C 大型 loan H5,79 reqs):
✅ "把'管理后台 4 项需求'拆为独立项目第二期,本期只保留前端 H5"
✅ "App.tsx 用 Next.js file-based router 替代,降低中枢冲突"
✅ "数据看板与基础下载追踪解耦:本期只做下载追踪,看板放第二期"
❌ "需求拆分一下"(太抽象)
❌ "解耦组件"(没说怎么解)

tier ∈ {S, A} 时 split_recommendations 可为空数组。

## 项目需求
...
```

`_TOOL.input_schema.required` 不变(`split_recommendations` 仍非必填,只是在 prompt 中要求 B/C 必填)。

### 4. 测试

#### 新增 `tests/chat_split_tools_test.py`

```python
def test_reqs_decisions_streaming_returns_only_reqs_and_decisions():
    # mock LLM 返回 SAVE_REQS_AND_DECISIONS_TOOL 输出
    # 断言:result 只含 requirement_operations + decisions,不含 metadata/completeness

def test_blueprint_streaming_returns_metadata_and_deliverables():
    # mock LLM 返回 INFER_BLUEPRINT_TOOL 输出
    # 断言:result 4 字段齐全

def test_blueprint_failure_uses_fallback_in_post_processing():
    # 模拟 blueprint_worker 抛异常,_post_parallel_chat 应跳过 project 字段更新
```

#### 扩 `tests/coupling_estimator_test.py`

```python
def test_split_recommendations_required_for_tier_b_c():
    # mock 返回 tier=C, split_recommendations=[]  → estimator 应不报错(prompt 指示而非 schema 强制)
    # 但 tier=B/C 实际生产场景应有 ≥2 条建议(集成测试,可标 skip)

def test_split_recommendations_empty_ok_for_s_a():
    # mock tier=S, split_recommendations=[] → 通过
```

#### 改 `tests/test_parallel_chat.py`

ThreadPoolExecutor mock 4 worker,验证 done payload 字段齐全,验证 4 路 publish 事件次序(可乱序但都到达)。

### 5. 监控埋点(可选,推荐做)

在每个 worker 加 `time.monotonic()` 埋点,日志格式延续现状 `[parallel_chat][perf]`:

```python
[parallel_chat][perf] reply_TTFT: %.2fs (conv=%d)
[parallel_chat][perf] requirement done: %.2fs, reqs=%d (conv=%d)
[parallel_chat][perf] blueprint done: %.2fs, deliverables=%d (conv=%d)
[parallel_chat][perf] coupling done: %.2fs, tier=%s (conv=%d)
[parallel_chat][perf] PARALLEL_TOTAL: %.2fs (conv=%d)
```

便于 staging 测后对比 production baseline。

## Centrifugo 事件契约(完整列表)

### 现有事件(全部保留,字段不变)

- `status` { phase, message }
- `token` { content }
- `requirement_start` { index, is_implicit }
- `requirement_token` { content, index }
- `requirement_end` { index, is_implicit }
- `requirements_saved` { requirements_created, requirements_updated, requirements_deleted }
- `feature_decisions` { decisions }
- `done` { user_message, assistant_message, requirements_created, requirements_updated, completeness_assessment, project_name, deliverables }
- `design_start` / `design_session_ready` / `design_resuming` / `design_progress` / `design_done` / `design_error`(原型生成,异步)

### 新增事件(前端可不消费)

- `requirement_done` { } — 主路完成信号
- `blueprint` { project_name, artifact_type, deployment_topology, deliverables }
- `blueprint_done` { }
- `coupling_estimate` { tier, archetype, expected_convergence, tcc_count, reasoning, split_recommendations, require_user_confirmation }
- `coupling_done` { }

## 向后兼容清单

| 担忧点 | 保障 |
|------|------|
| 前端依赖 done 事件关流 | done 事件保留,字段不删 |
| 前端从 done.completeness_assessment 取值 | 字段保留为 None(LLM 不再生成,旧 DB 值仍读) |
| 前端从 done.project_name / deliverables 取值 | 保留,从 blueprint_result merge 进 req_result |
| 前端从 feature_decisions 事件触发原型 UI | 该事件保留(在 _post_parallel_chat 中 publish) |
| 前端流式渲染需求卡片 | requirement_start/end/token 事件保留 |
| `chat_sync`(views.py:820)用 FEATURE_DECISIONS_TOOL | 不动,继续用整 tool |
| `requirement_generate_streaming` 函数 | 删除(无外部调用方,完整 8 项职责由新函数替代或废弃,详见后端实现细节) |
| `REPLY_SYSTEM_PROMPT` 类属性 | 保留,在 reply_system 拼接时使用 |
| `conversation.completeness_assessment` DB 字段 | 不动,新对话不写,旧值保留 |
| 测试 `tests/test_parallel_chat.py`(现有) | 改成 mock 4 worker,断言 done payload 不变 |

## 落地节奏

按 `feedback_no_grayscale.md` — 不做灰度 / feature flag,直接换实现:

1. **本地实现**: 改 chat_service.py + chat_tasks.py + _coupling_estimator.py + 单测
2. **本地测试**: pytest 全过 + 本地手测 chat-stream 逻辑(mock LLM 或真实 DashScope)
3. **Staging 部署**: push 到 aliyun 分支 → `STAGING_IP=<REDACTED_SERVER_IP> bash scripts/staging-services.sh deploy`
4. **Staging E2E**: Playwright `/test-e2e simple` + medium + complex,记录 TTFT / T3 / token 用量,与 production baseline 对比
5. **Production promote**:
   ```bash
   ssh aliyun-hivecore "cd /opt/hivecore-backend && git pull origin aliyun && \
     sudo systemctl restart hivecore-celery-chat"
   ```
6. **回滚预案**: 如果 staging 出现回归,直接 `git revert` + 重启;如果 production 出问题,同样 revert + restart。无需特殊回滚脚本。

## 风险与缓解

| 风险 | 概率 | 缓解 |
|------|-----|------|
| 4 路并行下 reqs 数与 deliverables 数轻微不匹配(LLM 心理预期不同步) | 中 | deliverables 是预估,精度本来不严格;PoC 实测差异 ≤2 个文件 |
| design query agentic loop 在 modify 场景下 _requirement_worker 可能多 round → 拖长主路时间 | 低 | 现状本来就有此 loop,不变;首轮无现有原型,几乎无 loop 触发 |
| coupling estimator 失败概率(qwen3.5-plus 偶发) | ~5% | coupling_worker 失败不阻塞主流程,前端隐藏 / 用默认 |
| DashScope server-side cache 命中率不如预期 | 低 | PoC 实测 4 次稳定 3.25-4.00s,且高峰期波动小 |
| Celery worker 4 路并发 → CPU/内存超出 | 低 | 都是 I/O bound(等 LLM),CPU 占用极小 |
| 部分对话历史超大(AA memory)会让 system_message 大幅膨胀 | 低 | 现状即如此,不变;cache 命中后处理时间增量小 |

## 后续(本期不做)

### TODO:第 5 路 `_team_worker`(团队组建预拉,后续拓展入口)

**当前**: 用户点"需求确认"→ 跳 TeamFormTree 页 → 同步调 agents 推荐接口拉取(5-15s 阻塞)。

**未来扩展**: 把 agents 推荐放进 chat-stream 第 5 个 worker,跟现有 4 路并行预拉,用户跳页时数据已就绪:

```
chat-stream → ThreadPoolExecutor max_workers=5
   ├─ _reply_worker
   ├─ _requirement_worker
   ├─ _blueprint_worker
   ├─ _coupling_worker
   └─ _team_worker          ← 新增
          ├─ team_recommendation { agents, score_breakdown }
          └─ team_done
```

**预留接口**:

- chat_tasks.py:`_run_parallel_chat` 里 ThreadPoolExecutor max_workers 从 4 → 5,加 `_team_worker` 入口
- Centrifugo 事件名预留:`team_recommendation` / `team_done`
- 数据源:复用 TeamFormTree 页面现用的 agents 推荐 API(具体路径在拓展时补)
- 启动时机:可在 `_requirement_worker` 流式输出第一条 req 时立刻起 worker(更早预拉),或等 `_requirement_worker` 完成再起(更准确,因为 reqs 全后再推荐 agents 更合理)。本期不决策,留待拓展时定。

**为何本期不做**:
- TeamFormTree 页面前端逻辑要配合调整(从同步拉取改为消费 SSE 事件),属于"前端大改"专题范围
- agents 推荐接口当前依赖 reqs 完整,启动时机决策不简单(早起 = 不准,晚起 = 收益小)

### 其他后续

- 前端 UI 大改(独立专题): CouplingCard / SplitGuidanceCard / ComplexityWarningModal / requirement_done 早亮按钮 / blueprint 增量渲染 / agents prefetch UI
- 删除 `conversation.completeness_assessment` DB 字段(等所有读端清理后做迁移)
- 把 deliverables 从一次性输出改流式增量推送(收益小,改造量大)
- 拆 `_requirement_worker` 进一步:reqs 和 decisions 各自一路(收益微小,reqs 是 worker 的输出大头,decisions 字段小)
