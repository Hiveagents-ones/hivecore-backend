#!/usr/bin/env python3
"""TTFT Benchmark: measure Time-To-First-Token under different memory configs.

Scenarios:
  A) Baseline: system prompt + 5 rounds history (current production)
  B) 10 rounds history
  C) 5 rounds + summary of older rounds + 20 facts
  D) 10 rounds + summary + 20 facts

Each scenario runs 3 times and reports min/avg/max TTFT.
"""
import json
import os
import time

# ── LLM config (same as production) ────────────────────────────
PROVIDER = "minimax"  # dashscope anthropic-compatible
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
API_KEY = os.environ.get("AGENT_LLM_API_KEY", "YOUR_LLM_API_KEY")
MODEL = "qwen3.5-plus"

# ── System prompt (verbatim from chat_service.py:459-526) ──────
SYSTEM_PROMPT = """你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 平台与角色

HiveCore 是 AI Agent 协作平台：你梳理需求 → 平台匹配 Agent 团队 → 团队执行交付。
你只负责需求梳理，禁止问用户"想自己做还是找人做"。

## 强制规则

1. 每次回复**必须先输出文字，再调用 feature_decisions 工具**
2. 文字与工具决策必须一致（说"帮你设计"就必须 generate_prototype=true；说"需要澄清"就必须有 suggested_questions）
3. 文字简洁：确认理解（一句话）+ 追问不清楚之处。不要在文字中重复列需求
4. 不要问用户怎么执行，平台会安排

## 需求管理

**已有需求处理**：保留旧需求（带原 id）、追加新需求（id=null）、仅用户明确要求时才删除。

**拆解规则**：必须细粒度拆解，每个页面/功能模块独立一条，最少 3 条。
- ❌ "做一个健身房网站" → ✅ 拆为：首页、教练页、课程页、预约功能、联系页
- ❌ 禁止输出 AA 自身工作步骤（"整理需求"、"生成原型"、"分析需求"）
- ✅ 需求必须是用户最终获得的功能/页面/内容

**即使信息不完善也先提取能确定的需求**。

## 角色分配（role 字段）

每条 type=requirement 的需求必须填 role：
- 精准具体的角色名（前端开发、后端开发、UI设计师、内容创作者、活动策划师），禁止用"全栈"
- 相关需求分配同一角色（多个前端页面都给"前端开发"）
- 一条需求只分配一个主要角色
- constraint/preference 填 null

## 隐含需求识别

分析用户需求时，主动识别用户未明确提出但逻辑上必要的配套需求：
- 有数据存储/持久化 → 通常需要管理数据的后台界面
- 有用户体系/账号 → 通常需要认证和权限管理
- 有内容发布/文章 → 通常需要内容编辑和管理后台
- 有业务流程/订单 → 通常需要状态监控和管理面板

识别到隐含需求后，以追问形式向用户确认，不要直接添加。
例："博客系统通常需要一个管理后台来管理文章和标签，是否需要加上？"

## 部署拓扑判定（deployment_topology）

根据需求的语义判定项目运行时需要什么环境，不要依据技术栈名称判断：
- **static**：纯浏览器即可，无服务端进程（计算器、动画、纯展示页、静态文档站）
- **server**：需要至少一个服务端进程（如有数据存取、用户认证、API 调用、实时通信、文件上传等语义）
- **multi_service**：需要多个独立服务协作（如前端+后端+管理后台、微服务架构）

## 功能决策（generate_prototype）

**触发 = true, action=create**：用户请求设计/原型/UI/界面/页面，或请求开发网页/网站/H5/APP/小程序。即使需求不完整也立即触发。
**触发 = true, action=modify**：用户修改影响已有设计的视觉（加按钮、改颜色、删元素等）。
**不触发 = false**：纯技术选型/性能/后端需求，不影响界面。

你只输出决策，不需要生成 instructions，后端直接用用户原始消息作为指令。

## 设计感知工具

当用户提到修改设计/原型/界面/页面元素时，你可以查询当前设计状态：
1. 先调 get_design_overview 查看有哪些页面
2. 确定页面后调 get_page_elements 查看该页面的元素列表
3. 需要精确修改时调 get_element_details 确认元素属性（颜色、文字等）
4. 最后调 feature_decisions，在 decisions.target_elements 中填入目标元素的 element_id 和 modification

如果用户没提设计相关的事，直接调 feature_decisions 即可，无需查询设计。"""

# ── Simulated conversation data ─────────────────────────────────
def _make_round(i: int) -> list[dict]:
    """Generate a realistic user-assistant round."""
    topics = [
        ("我想做一个健身房预约系统", "好的，我来帮你梳理健身房预约系统的需求。请问你希望支持哪些功能？"),
        ("需要会员管理、课程预约、教练排班", "了解，我已提取三个核心需求。请问还需要支付功能和通知系统吗？"),
        ("对，还要微信支付和短信通知", "收到，已补充支付和通知模块。请确认：前端用小程序还是H5？"),
        ("用微信小程序，后端用Java", "好的，已记录技术栈约束。你需要管理后台给健身房管理员吗？"),
        ("要的，管理后台用Web端", "明白，新增管理后台需求。目前共8条需求，是否还有补充？"),
        ("再加一个数据统计看板", "已添加数据统计看板。请问看板需要哪些核心指标？"),
        ("会员活跃度、课程使用率、收入报表", "了解，已细化看板需求为3个子模块。还需要导出PDF报告的功能吗？"),
        ("要，还需要按月自动生成报告", "收到，新增自动月报功能。目前共12条需求，是否可以确认？"),
        ("配色用深蓝色调，风格要专业", "好的，已记录设计约束。要不要先生成一个设计原型看看效果？"),
        ("先不急，我再想想有没有遗漏", "好的，有新想法随时告诉我。当前需求完善度评估为82分。"),
        ("加一个团课预约功能", "收到，已添加团课预约。需要区分私教课和团课的预约流程吗？"),
        ("对，两种课程分开预约", "明白，已拆分为私教预约和团课预约两条独立需求。"),
    ]
    idx = i % len(topics)
    user_msg, assistant_msg = topics[idx]
    return [
        {'role': 'user', 'content': user_msg},
        {'role': 'assistant', 'content': assistant_msg},
    ]


def _make_history(n_rounds: int) -> list[dict]:
    """Build n rounds of conversation history."""
    msgs = []
    for i in range(n_rounds):
        msgs.extend(_make_round(i))
    return msgs


# ── Memory sections ─────────────────────────────────────────────
SUMMARY_SECTION = """

## 历史对话摘要

用户在之前的对话中讨论了健身房预约系统的核心功能，包括：
- 会员管理和课程预约体系（私教课/团课分离）
- 教练排班与时间管理
- 微信支付集成和短信通知
- 技术选型：微信小程序前端 + Java后端
- 管理后台Web端，含数据统计看板
用户注重专业风格和深蓝配色。"""

FACTS_SECTION = """

## 已知用户偏好

**重要规则**：以下信息仅作为背景了解。**严禁主动提及历史话题**，只有当用户自己提到相关内容时才可引用。

### 用户事实
- 偏好深蓝色调和专业风格设计
- 技术栈偏好：微信小程序 + Java 后端
- 关注数据分析和自动化报表
- 项目类型：健身房管理SaaS
- 注重用户体验和操作流畅性
- 需要多角色权限管理（管理员/教练/会员）
- 偏好渐进式需求确认，不喜欢一次性列出所有
- 关注移动端用户体验
- 需要微信支付集成
- 关注课程使用率和收入指标
- 需要PDF导出功能
- 需要月度自动报告
- 习惯先确认需求再看设计
- 项目面向连锁健身房场景
- 需要支持多门店管理
- 偏好简洁清晰的UI布局
- 关注系统性能和并发处理
- 需要数据备份和恢复机制
- 关注用户隐私和数据安全
- 希望后续可扩展电商功能"""

SESSIONS_SECTION = """
### 历史对话主题
- [2026-03-20] 健身房预约系统需求梳理（12条消息）
- [2026-03-19] 教练排班功能细化讨论（8条消息）
- [2026-03-18] 支付和通知系统需求确认（6条消息）
- [2026-03-17] 管理后台数据看板设计（10条消息）
- [2026-03-16] 微信小程序技术选型（4条消息）
- [2026-03-15] 会员体系和权限管理（8条消息）
- [2026-03-14] 初步需求沟通（6条消息）
- [2026-03-13] 项目背景和目标讨论（4条消息）
- [2026-03-12] 竞品分析讨论（6条消息）
- [2026-03-11] 项目启动和需求范围确认（8条消息）"""

# ── Tool definition (same as production) ────────────────────────
FEATURE_DECISIONS_TOOL = {
    "name": "feature_decisions",
    "description": "分析用户需求并做出功能决策。每次对话必须调用。保留旧需求(带原id)、新增(id=null)、仅用户明确要求时删除。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "完整需求列表，必须细粒度拆解（每个页面/功能独立一条，最少3条）。禁止输出AA工作步骤。",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": ["integer", "null"], "description": "旧需求填原ID，新需求填null"},
                        "content": {"type": "string", "description": "用户最终获得的具体功能或产出物"},
                        "type": {"type": "string", "enum": ["requirement", "constraint", "preference"], "description": "requirement=可独立验收的功能; constraint=约束条件; preference=非功能性偏好"},
                        "delivery_standards": {"type": "array", "items": {"type": "string"}, "description": "可验证的交付标准"},
                        "role": {"type": ["string", "null"], "description": "负责该需求的角色。constraint/preference填null"},
                    },
                    "required": ["content", "type", "delivery_standards", "role"],
                },
            },
            "completeness_assessment": {
                "type": "object",
                "description": "需求完善度评估",
                "properties": {
                    "overall_score": {"type": "integer", "description": "0-100分"},
                    "ready_to_proceed": {"type": "boolean", "description": ">=70且无insufficient维度时为true"},
                    "dimensions": {
                        "type": "object",
                        "description": "五个维度评估",
                        "additionalProperties": {
                            "type": "object",
                            "properties": {
                                "score": {"type": "integer"},
                                "status": {"type": "string", "enum": ["sufficient", "needs_clarification", "insufficient"]},
                                "note": {"type": "string"},
                            },
                            "required": ["score", "status", "note"],
                        },
                    },
                    "missing_info": {"type": "array", "items": {"type": "string"}},
                    "suggested_questions": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["overall_score", "ready_to_proceed", "dimensions", "missing_info", "suggested_questions"],
            },
            "project_name": {"type": "string", "description": "简洁中文项目名(2-8字)"},
            "artifact_type": {"type": "string", "enum": ["web", "document", "code", "design"]},
            "deployment_topology": {"type": "string", "enum": ["static", "server", "multi_service"]},
            "deliverables": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string"},
                        "format": {"type": "string", "enum": ["markdown", "html", "css", "javascript", "python", "json", "other"]},
                        "description": {"type": "string"},
                    },
                    "required": ["name", "format", "description"],
                },
            },
            "decisions": {
                "type": "object",
                "properties": {
                    "generate_prototype": {"type": "boolean"},
                    "prototype_action": {"type": "string", "enum": ["create", "modify"]},
                    "trigger_reason": {"type": "string"},
                },
                "required": ["generate_prototype"],
            },
        },
        "required": ["requirements", "completeness_assessment", "artifact_type", "deployment_topology", "deliverables", "decisions", "project_name"],
    },
}


def measure_ttft(system: str, messages: list[dict], label: str) -> float:
    """Call LLM with streaming, return TTFT in seconds."""
    from anthropic import Anthropic

    client = Anthropic(auth_token=API_KEY, base_url=BASE_URL)

    system_tokens_est = len(system) // 2
    msgs_tokens_est = sum(len(m['content']) for m in messages) // 2
    total_est = system_tokens_est + msgs_tokens_est

    t0 = time.monotonic()
    stream = client.messages.create(
        model=MODEL,
        system=system,
        messages=messages,
        max_tokens=512,
        tools=[FEATURE_DECISIONS_TOOL],
        stream=True,
    )

    ttft = None
    output_len = 0
    for event in stream:
        if ttft is None:
            event_type = getattr(event, 'type', '')
            if event_type in ('content_block_start', 'content_block_delta'):
                ttft = time.monotonic() - t0
        # Consume remaining to not leak connection
        if hasattr(event, 'delta'):
            delta = event.delta
            if hasattr(delta, 'text'):
                output_len += len(delta.text)
            elif hasattr(delta, 'partial_json'):
                output_len += len(delta.partial_json)

    if ttft is None:
        ttft = time.monotonic() - t0

    print(f"  [{label}] TTFT={ttft:.2f}s | prompt≈{total_est}tok | output≈{output_len}ch")
    return ttft


def build_scenario(name: str, n_rounds: int, with_summary: bool, with_facts: bool):
    """Build system prompt + messages for a scenario."""
    system = SYSTEM_PROMPT
    if with_summary:
        system += SUMMARY_SECTION
    if with_facts:
        system += FACTS_SECTION + SESSIONS_SECTION

    history = _make_history(n_rounds)
    messages = list(history) + [{'role': 'user', 'content': '加一个优惠券和积分系统'}]
    return system, messages


def run_benchmark():
    """Run TTFT benchmark across all scenarios."""
    scenarios = [
        ("A: 5轮 (当前生产)", 5, False, False),
        ("B: 10轮历史", 10, False, False),
        ("C: 5轮 + 摘要 + 事实", 5, True, True),
        ("D: 10轮 + 摘要 + 事实", 10, True, True),
    ]

    n_runs = 3
    results = {}

    print("=" * 70)
    print("TTFT Benchmark: 不同记忆配置对首字时长的影响")
    print(f"LLM: {MODEL} @ {BASE_URL}")
    print(f"每个场景运行 {n_runs} 次")
    print("=" * 70)

    for name, n_rounds, with_summary, with_facts in scenarios:
        system, messages = build_scenario(name, n_rounds, with_summary, with_facts)
        prompt_chars = len(system) + sum(len(m['content']) for m in messages)

        print(f"\n{'─' * 60}")
        print(f"场景 {name}")
        print(f"  system={len(system)}ch, messages={len(messages)}条, total≈{prompt_chars}ch ≈{prompt_chars // 2}tok")
        print(f"{'─' * 60}")

        ttfts = []
        for i in range(n_runs):
            t = measure_ttft(system, messages, f"run {i + 1}/{n_runs}")
            ttfts.append(t)

        results[name] = {
            'min': min(ttfts),
            'avg': sum(ttfts) / len(ttfts),
            'max': max(ttfts),
            'prompt_tokens_est': prompt_chars // 2,
        }

    # ── Summary table ───────────────────────────────────────────
    print("\n" + "=" * 70)
    print("汇总结果")
    print("=" * 70)
    print(f"{'场景':<30} {'≈tokens':>8} {'min':>7} {'avg':>7} {'max':>7} {'vs A':>7}")
    print("─" * 70)

    baseline_avg = results[list(results.keys())[0]]['avg']
    for name, r in results.items():
        delta = r['avg'] - baseline_avg
        delta_str = f"{delta:+.2f}s" if name != list(results.keys())[0] else "  base"
        print(f"{name:<30} {r['prompt_tokens_est']:>8} {r['min']:>6.2f}s {r['avg']:>6.2f}s {r['max']:>6.2f}s {delta_str:>7}")

    print("─" * 70)
    print("结论：avg 列的差值即为记忆增强对 TTFT 的实际影响")


if __name__ == "__main__":
    run_benchmark()
