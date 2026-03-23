#!/usr/bin/env python3
"""Quality comparison: qwen3.5-plus vs qwen3.5-flash.

Uses the REAL production system prompt + feature_decisions tool to compare
output quality on realistic requirement planning scenarios.
"""
from __future__ import annotations

import json
import os
import time

from anthropic import Anthropic

# ── Config ────────────────────────────────────────────────────────
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
API_KEY = os.environ.get("AGENT_LLM_API_KEY", "YOUR_LLM_API_KEY")
MODELS = ["qwen3.5-plus", "qwen3.5-flash"]

# ── Production system prompt (from chat_service.py / test_ttft_benchmark.py) ──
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

## 部署拓扑判定（deployment_topology）

根据需求的语义判定项目运行时需要什么环境：
- **static**：纯浏览器即可，无服务端进程
- **server**：需要至少一个服务端进程
- **multi_service**：需要多个独立服务协作

## 功能决策（generate_prototype）

**触发 = true, action=create**：用户请求设计/原型/UI/界面/页面，或请求开发网页/网站/H5/APP/小程序。
**触发 = true, action=modify**：用户修改影响已有设计的视觉。
**不触发 = false**：纯技术选型/性能/后端需求，不影响界面。"""

# ── Tool definition ───────────────────────────────────────────────
FEATURE_DECISIONS_TOOL = {
    "name": "feature_decisions",
    "description": "分析用户需求并做出功能决策。每次对话必须调用。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
                "description": "完整需求列表，必须细粒度拆解（每个页面/功能独立一条，最少3条）",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": ["integer", "null"]},
                        "content": {"type": "string"},
                        "type": {"type": "string", "enum": ["requirement", "constraint", "preference"]},
                        "delivery_standards": {"type": "array", "items": {"type": "string"}},
                        "role": {"type": ["string", "null"]},
                    },
                    "required": ["content", "type", "delivery_standards", "role"],
                },
            },
            "completeness_assessment": {
                "type": "object",
                "properties": {
                    "overall_score": {"type": "integer"},
                    "ready_to_proceed": {"type": "boolean"},
                    "dimensions": {"type": "object"},
                    "missing_info": {"type": "array", "items": {"type": "string"}},
                    "suggested_questions": {"type": "array", "items": {"type": "string"}},
                },
                "required": ["overall_score", "ready_to_proceed", "dimensions", "missing_info", "suggested_questions"],
            },
            "project_name": {"type": "string"},
            "artifact_type": {"type": "string", "enum": ["web", "document", "code", "design"]},
            "deployment_topology": {"type": "string", "enum": ["static", "server", "multi_service"]},
            "deliverables": {"type": "array", "items": {"type": "object"}},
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

# ── Test scenarios ────────────────────────────────────────────────
SCENARIOS = [
    {
        "name": "简单需求：静态网站",
        "messages": [
            {"role": "user", "content": "帮我做一个咖啡店的官网"},
        ],
    },
    {
        "name": "复杂需求：SaaS平台",
        "messages": [
            {"role": "user", "content": "我想做一个在线教育平台，需要支持视频课程、直播教学、学生作业提交和批改、支付系统、学习进度追踪"},
        ],
    },
    {
        "name": "多轮对话：需求迭代",
        "messages": [
            {"role": "user", "content": "做一个健身房预约系统"},
            {"role": "assistant", "content": "好的，我来帮你梳理健身房预约系统的需求。请问你希望包含哪些核心功能？比如会员管理、课程预约、教练排班等？"},
            {"role": "user", "content": "对，需要会员管理、课程预约、教练排班，还有微信支付和短信通知。前端用微信小程序，后端用Java"},
        ],
    },
    {
        "name": "模糊需求：考验澄清能力",
        "messages": [
            {"role": "user", "content": "帮我做个能赚钱的东西"},
        ],
    },
]


def call_model(model: str, messages: list[dict]) -> dict:
    """Call a model and return structured result."""
    client = Anthropic(auth_token=API_KEY, base_url=BASE_URL)

    t0 = time.monotonic()
    resp = client.messages.create(
        model=model,
        system=SYSTEM_PROMPT,
        messages=messages,
        max_tokens=4096,
        tools=[FEATURE_DECISIONS_TOOL],
    )
    latency = time.monotonic() - t0

    # Extract text and tool calls
    text_parts = []
    tool_calls = []
    for block in resp.content:
        if block.type == "text":
            text_parts.append(block.text)
        elif block.type == "tool_use":
            tool_calls.append({
                "name": block.name,
                "input": block.input,
            })

    text = "\n".join(text_parts)

    # Parse tool call quality metrics
    quality = {}
    if tool_calls:
        tc = tool_calls[0]["input"]
        reqs = tc.get("requirements", [])
        quality["num_requirements"] = len(reqs)
        quality["has_roles"] = all(r.get("role") for r in reqs if r.get("type") == "requirement")
        quality["has_delivery_standards"] = all(
            len(r.get("delivery_standards", [])) > 0 for r in reqs
        )
        quality["req_types"] = {
            "requirement": sum(1 for r in reqs if r.get("type") == "requirement"),
            "constraint": sum(1 for r in reqs if r.get("type") == "constraint"),
            "preference": sum(1 for r in reqs if r.get("type") == "preference"),
        }

        assessment = tc.get("completeness_assessment", {})
        quality["completeness_score"] = assessment.get("overall_score", -1)
        quality["ready_to_proceed"] = assessment.get("ready_to_proceed", None)
        quality["num_suggested_questions"] = len(assessment.get("suggested_questions", []))
        quality["suggested_questions"] = assessment.get("suggested_questions", [])

        decisions = tc.get("decisions", {})
        quality["generate_prototype"] = decisions.get("generate_prototype", None)
        quality["deployment_topology"] = tc.get("deployment_topology", "")
        quality["project_name"] = tc.get("project_name", "")

    usage = resp.usage
    return {
        "model": model,
        "latency": latency,
        "text": text,
        "tool_calls": tool_calls,
        "quality": quality,
        "input_tokens": usage.input_tokens,
        "output_tokens": usage.output_tokens,
        "stop_reason": resp.stop_reason,
    }


def print_comparison(scenario_name: str, results: list[dict]):
    """Print side-by-side comparison."""
    print(f"\n{'=' * 80}")
    print(f"场景: {scenario_name}")
    print(f"{'=' * 80}")

    for r in results:
        model = r["model"]
        q = r["quality"]
        print(f"\n{'─' * 40}")
        print(f"模型: {model}")
        print(f"延迟: {r['latency']:.1f}s | tokens: {r['input_tokens']}→{r['output_tokens']}")
        print(f"{'─' * 40}")

        # Text response
        print(f"\n📝 文字回复:")
        print(f"  {r['text'][:300]}{'...' if len(r['text']) > 300 else ''}")

        if q:
            print(f"\n📊 Tool Call 质量:")
            print(f"  项目名:        {q.get('project_name', 'N/A')}")
            print(f"  需求数:        {q.get('num_requirements', 0)} (最少要求3)")
            print(f"  需求分布:      {q.get('req_types', {})}")
            print(f"  角色分配完整:  {'✅' if q.get('has_roles') else '❌'}")
            print(f"  交付标准完整:  {'✅' if q.get('has_delivery_standards') else '❌'}")
            print(f"  完善度评分:    {q.get('completeness_score', 'N/A')}/100")
            print(f"  可执行:        {'✅' if q.get('ready_to_proceed') else '❌'}")
            print(f"  生成原型:      {'✅' if q.get('generate_prototype') else '❌'}")
            print(f"  部署拓扑:      {q.get('deployment_topology', 'N/A')}")
            print(f"  追问数量:      {q.get('num_suggested_questions', 0)}")
            if q.get("suggested_questions"):
                for sq in q["suggested_questions"][:3]:
                    print(f"    - {sq}")
        else:
            print(f"\n  ⚠️ 未调用 feature_decisions 工具!")

    # ── Side-by-side quality diff ─────────────────────────────
    if len(results) == 2 and all(r["quality"] for r in results):
        r1, r2 = results
        q1, q2 = r1["quality"], r2["quality"]
        print(f"\n{'─' * 40}")
        print(f"对比总结: {r1['model']} vs {r2['model']}")
        print(f"{'─' * 40}")
        print(f"  延迟:          {r1['latency']:.1f}s vs {r2['latency']:.1f}s ({r1['latency']/r2['latency']:.1f}x)")
        print(f"  需求数:        {q1.get('num_requirements',0)} vs {q2.get('num_requirements',0)}")
        print(f"  角色完整:      {'✅' if q1.get('has_roles') else '❌'} vs {'✅' if q2.get('has_roles') else '❌'}")
        print(f"  交付标准:      {'✅' if q1.get('has_delivery_standards') else '❌'} vs {'✅' if q2.get('has_delivery_standards') else '❌'}")
        print(f"  完善度评分:    {q1.get('completeness_score','?')} vs {q2.get('completeness_score','?')}")
        print(f"  追问质量:      {q1.get('num_suggested_questions',0)}个 vs {q2.get('num_suggested_questions',0)}个")


def run():
    """Run quality comparison across all scenarios."""
    print("=" * 80)
    print("需求规划质量对比: qwen3.5-plus vs qwen3.5-flash")
    print(f"系统 prompt: {len(SYSTEM_PROMPT)} 字符")
    print(f"场景数: {len(SCENARIOS)}")
    print("=" * 80)

    all_results = {}
    for scenario in SCENARIOS:
        scenario_results = []
        for model in MODELS:
            print(f"\n⏳ 测试 [{model}] - {scenario['name']}...", flush=True)
            try:
                r = call_model(model, scenario["messages"])
                scenario_results.append(r)
            except Exception as e:
                print(f"  ❌ 错误: {e}")
                scenario_results.append({
                    "model": model,
                    "latency": 0,
                    "text": f"ERROR: {e}",
                    "tool_calls": [],
                    "quality": {},
                    "input_tokens": 0,
                    "output_tokens": 0,
                    "stop_reason": "error",
                })

        all_results[scenario["name"]] = scenario_results
        print_comparison(scenario["name"], scenario_results)

    # ── Final summary ─────────────────────────────────────────
    print(f"\n\n{'=' * 80}")
    print(f"最终汇总")
    print(f"{'=' * 80}")
    print(f"\n{'场景':<25} {'plus延迟':>10} {'flash延迟':>10} {'plus需求':>10} {'flash需求':>10} {'plus分':>8} {'flash分':>8}")
    print("─" * 85)

    for name, results in all_results.items():
        if len(results) == 2:
            r1, r2 = results
            q1, q2 = r1["quality"], r2["quality"]
            print(
                f"{name:<25} "
                f"{r1['latency']:>9.1f}s "
                f"{r2['latency']:>9.1f}s "
                f"{q1.get('num_requirements', '?'):>10} "
                f"{q2.get('num_requirements', '?'):>10} "
                f"{q1.get('completeness_score', '?'):>8} "
                f"{q2.get('completeness_score', '?'):>8}"
            )

    print("─" * 85)
    print("\n需求数 = 拆解细粒度（越多越好，最少3条）")
    print("完善度 = LLM 自评分（0-100），<70 表示需要继续追问")


if __name__ == "__main__":
    run()
