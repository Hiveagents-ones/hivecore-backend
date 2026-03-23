#!/usr/bin/env python3
"""Test parallel chat: reply_stream (Flash) + requirement_generate (Plus).

Directly tests the two new AAChatService methods without Django/Celery.

Usage:
    AGENT_LLM_API_KEY=sk-xxx python tests/stress/test_parallel_chat.py
"""
from __future__ import annotations

import concurrent.futures
import json
import os
import time


# ── Config ────────────────────────────────────────────────────────
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
API_KEY = os.environ.get("AGENT_LLM_API_KEY", "YOUR_LLM_API_KEY")
PLUS_MODEL = "qwen3.5-plus"
FLASH_MODEL = "qwen3.5-flash"

# ── Minimal tool definition ──────────────────────────────────────
FEATURE_DECISIONS_TOOL = {
    "name": "feature_decisions",
    "description": "分析用户需求并做出功能决策。每次对话必须调用。",
    "input_schema": {
        "type": "object",
        "properties": {
            "requirements": {
                "type": "array",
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
                    "missing_info": {"type": "array", "items": {"type": "string"}},
                    "suggested_questions": {"type": "array", "items": {"type": "string"}},
                },
            },
            "project_name": {"type": "string"},
            "artifact_type": {"type": "string", "enum": ["web", "document", "code", "design"]},
            "deployment_topology": {"type": "string", "enum": ["static", "server", "multi_service"]},
            "deliverables": {"type": "array", "items": {"type": "object"}},
            "decisions": {
                "type": "object",
                "properties": {
                    "generate_prototype": {"type": "boolean"},
                },
                "required": ["generate_prototype"],
            },
        },
        "required": ["requirements", "completeness_assessment", "artifact_type", "deployment_topology", "decisions", "project_name"],
    },
}

# ── System prompts ────────────────────────────────────────────────
REPLY_SYSTEM = """你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 回复规则
1. 简洁确认你理解的内容（一两句话）
2. 追问不清楚之处
3. 不要列出需求清单（系统会自动处理）
4. 不要问用户怎么执行，平台会安排"""

REQUIREMENT_SYSTEM = """你是 HiveCore AA 智能助手，帮用户梳理任务需求。

## 需求管理
必须细粒度拆解，每个页面/功能模块独立一条，最少 3 条。
即使信息不完善也先提取能确定的需求。

## 角色分配
每条需求必须填 role（前端开发、后端开发、UI设计师等），禁止用"全栈"。

## 重要：直接调用工具
不需要输出任何文字，直接调用 feature_decisions 工具即可。"""

MESSAGES = [{"role": "user", "content": "我想做一个在线教育平台，需要视频课程、直播教学、学生作业提交和支付系统"}]


def test_serial():
    """Baseline: single Plus call with text + tool_use."""
    from anthropic import Anthropic

    client = Anthropic(auth_token=API_KEY, base_url=BASE_URL)

    print("\n" + "=" * 60)
    print("串行模式 (Plus, text + tool_use)")
    print("=" * 60)

    t0 = time.monotonic()
    resp = client.messages.create(
        model=PLUS_MODEL,
        system=REQUIREMENT_SYSTEM.replace("直接调用工具\n不需要输出任何文字，", ""),
        messages=MESSAGES,
        max_tokens=4096,
        tools=[FEATURE_DECISIONS_TOOL],
    )
    t_total = time.monotonic() - t0

    text = ""
    reqs = []
    for block in resp.content:
        if block.type == "text":
            text = block.text
        elif block.type == "tool_use":
            reqs = block.input.get("requirements", [])

    print(f"\n  延迟: {t_total:.1f}s")
    print(f"  文字: {text[:150]}{'...' if len(text) > 150 else ''}")
    print(f"  需求数: {len(reqs)}")
    for r in reqs[:5]:
        print(f"    - [{r.get('role', '?')}] {r.get('content', '')[:60]}")

    return t_total


def test_parallel():
    """Parallel: Flash reply + Plus requirement."""
    from anthropic import Anthropic

    client = Anthropic(auth_token=API_KEY, base_url=BASE_URL)

    print("\n" + "=" * 60)
    print("并行模式 (Flash reply + Plus requirement)")
    print("=" * 60)

    reply_text_parts = []
    reply_ttft = None
    req_result = {}
    t0 = time.monotonic()

    def reply_worker():
        nonlocal reply_ttft
        t_start = time.monotonic()
        with client.messages.stream(
            model=FLASH_MODEL,
            system=REPLY_SYSTEM,
            messages=MESSAGES,
            max_tokens=1024,
        ) as stream:
            for text in stream.text_stream:
                if reply_ttft is None:
                    reply_ttft = time.monotonic() - t_start
                reply_text_parts.append(text)

    def requirement_worker():
        nonlocal req_result
        resp = client.messages.create(
            model=PLUS_MODEL,
            system=REQUIREMENT_SYSTEM,
            messages=MESSAGES,
            max_tokens=4096,
            tools=[FEATURE_DECISIONS_TOOL],
        )
        for block in resp.content:
            if block.type == "tool_use" and block.name == "feature_decisions":
                req_result = block.input

    with concurrent.futures.ThreadPoolExecutor(max_workers=2) as pool:
        f1 = pool.submit(reply_worker)
        f2 = pool.submit(requirement_worker)
        concurrent.futures.wait([f1, f2])

    t_total = time.monotonic() - t0
    reply_text = "".join(reply_text_parts)
    reqs = req_result.get("requirements", [])

    print(f"\n  总延迟: {t_total:.1f}s")
    print(f"  TTFT:   {reply_ttft:.2f}s" if reply_ttft else "  TTFT:   N/A")
    print(f"  文字: {reply_text[:150]}{'...' if len(reply_text) > 150 else ''}")
    print(f"  需求数: {len(reqs)}")
    for r in reqs[:5]:
        print(f"    - [{r.get('role', '?')}] {r.get('content', '')[:60]}")

    assessment = req_result.get("completeness_assessment", {})
    print(f"  完善度: {assessment.get('overall_score', '?')}/100")
    print(f"  项目名: {req_result.get('project_name', 'N/A')}")

    return t_total, reply_ttft


def main():
    print("=" * 60)
    print("并行 Chat 架构验证测试")
    print(f"  Plus model:  {PLUS_MODEL}")
    print(f"  Flash model: {FLASH_MODEL}")
    print(f"  Endpoint:    {BASE_URL}")
    print("=" * 60)

    # Run parallel first (more interesting)
    t_parallel, ttft = test_parallel()

    # Then serial for comparison
    t_serial = test_serial()

    # Summary
    print(f"\n{'=' * 60}")
    print(f"对比结果")
    print(f"{'=' * 60}")
    print(f"  串行总延迟: {t_serial:.1f}s (用户等全部完成才看到回复)")
    print(f"  并行总延迟: {t_parallel:.1f}s")
    print(f"  并行 TTFT:  {ttft:.2f}s (用户几秒就看到回复)")
    if ttft:
        print(f"\n  ✅ 用户体感提升: {t_serial / ttft:.0f}x 更快看到首字")


if __name__ == "__main__":
    main()
