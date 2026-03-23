#!/usr/bin/env python3
"""Local test for acceptance scoring via Anthropic tool_use.

Tests only Phase 3 (_score_via_tool_call) without needing Claude CLI
or container infrastructure.

Usage:
    cd backend && python test_acceptance_scoring.py
"""
import asyncio
import json
import sys
import os

# Add backend to path
sys.path.insert(0, os.path.dirname(__file__))


# -- Config (from Aliyun .env) --
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
API_KEY = os.environ.get(
    "ACCEPTANCE_LLM_API_KEY",
    "YOUR_LLM_API_KEY",
)
# kimi-k2.5 可能不在 DashScope 上，先测 qwen3.5-plus
MODELS_TO_TEST = ["qwen3.5-plus", "kimi-k2.5"]


# -- Mock validation report (模拟 Phase 2 的输出) --
MOCK_VALIDATION_TEXT = """
## 技术验证结果

### 构建验证
- calculator.html: 结构完整，包含显示屏和按钮区域
- calculator.css: 样式文件正常加载
- calculator.js: JavaScript 无语法错误

### 运行时验证
- 页面可正常打开
- 数字按钮 0-9 点击后显示正确
- 加减乘除运算符正常工作
- 等号按钮可执行计算

### 问题发现
- 删除按钮(Backspace)未实现，用户无法修改输入
- 移动端屏幕下按钮过小，不易点击
- 连续运算时显示区域溢出

## 各需求实现验证

### req-140 计算器显示屏幕
- 显示区域存在且功能正常，能显示输入和结果
- 评分: 95分

### req-141 数字按钮0-9
- 所有数字按钮正常工作
- 评分: 90分

### req-142 四则运算按钮
- 加减乘除运算符按钮存在且功能正常
- 评分: 85分

### req-143 等号按钮
- 等号按钮可执行计算并显示结果
- 评分: 90分

### req-144 清除按钮
- 清除按钮(C)可清空输入
- 但缺少 Backspace 逐位删除功能
- 评分: 60分

### req-145 整体页面布局
- 桌面端布局合理美观
- 移动端适配不佳，按钮过小
- 评分: 70分

## 用户体验观察
- 桌面端体验良好
- 移动端触控体验差
- UX 综合评分: 65
"""

MOCK_REQUIREMENTS = """### Requirement [req-140]
计算器显示屏幕，用于显示输入数字和计算结果

### Requirement [req-141]
数字按钮0-9，用于输入数字

### Requirement [req-142]
四则运算按钮（加减乘除），用于选择运算类型

### Requirement [req-143]
等号按钮，用于执行计算

### Requirement [req-144]
清除按钮，用于清空当前输入

### Requirement [req-145]
整体页面布局设计，确保按钮排布合理美观
"""

REQ_IDS = ["req-140", "req-141", "req-142", "req-143", "req-144", "req-145"]


async def test_scoring(model: str) -> dict | None:
    """Test _score_via_tool_call logic with a specific model."""
    print(f"\n{'='*60}")
    print(f"Testing model: {model}")
    print(f"Endpoint: {BASE_URL}")
    print(f"{'='*60}")

    # Build per-requirement schema
    per_req_props = {}
    for rid in REQ_IDS:
        per_req_props[rid] = {
            "type": "object",
            "properties": {
                "score": {
                    "type": "integer",
                    "description": f"Score for requirement {rid} (0-100)",
                },
                "passed": {"type": "boolean"},
                "reason": {"type": "string"},
            },
            "required": ["score", "passed", "reason"],
        }

    tool_def = {
        "name": "submit_acceptance_result",
        "description": (
            "Submit the structured acceptance validation result. "
            "You MUST call this tool with the scoring."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "score": {
                    "type": "integer",
                    "description": (
                        "Overall score 0-100. "
                        "90-100=passed, 50-89=partial, 0-49=failed."
                    ),
                },
                "status": {
                    "type": "string",
                    "enum": ["passed", "partial", "failed"],
                },
                "checks": {
                    "type": "array",
                    "items": {
                        "type": "object",
                        "properties": {
                            "name": {"type": "string"},
                            "phase": {
                                "type": "string",
                                "enum": [
                                    "technical",
                                    "fulfillment",
                                    "user_experience",
                                ],
                            },
                            "passed": {"type": "boolean"},
                            "reason": {"type": "string"},
                        },
                        "required": ["name", "phase", "passed", "reason"],
                    },
                },
                "per_requirement": {
                    "type": "object",
                    "properties": per_req_props,
                },
                "user_experience": {
                    "type": "object",
                    "properties": {
                        "environment": {"type": "string"},
                        "findings": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "visual_issues": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "score": {"type": "integer"},
                    },
                    "required": ["score"],
                },
                "recommendations": {
                    "type": "array",
                    "items": {"type": "string"},
                },
            },
            "required": ["score", "status", "checks", "recommendations"],
        },
    }

    scoring_prompt = (
        "You are a QA scoring engine. Based on the validation report "
        "below, call the `submit_acceptance_result` tool with "
        "accurate scores.\n\n"
        "**IMPORTANT: ALL text fields (reason, recommendations, "
        "check names, findings, visual_issues) MUST be written in "
        "Chinese (简体中文). Technical terms and code identifiers "
        "can remain in English.**\n\n"
        f"## Requirements\n\n{MOCK_REQUIREMENTS}\n\n"
        f"## Validation Report\n\n{MOCK_VALIDATION_TEXT}\n\n"
        "## Scoring Rules\n\n"
        "- Overall score 90-100 = passed, 50-89 = partial, 0-49 = failed\n"
        "- Runtime errors → overall score < 40\n"
        "- Critical technical failures → overall score < 50\n"
        "- UX score weighs 30% of overall\n"
        "- Non-functional interactive features = failure, not 95%\n"
        "- Be specific in recommendations — include exact errors\n"
    )

    try:
        import anthropic

        client = anthropic.AsyncAnthropic(
            base_url=BASE_URL, api_key=API_KEY,
        )

        print(f"\nSending request to {BASE_URL} with model={model}...")
        response = await asyncio.wait_for(
            client.messages.create(
                model=model,
                max_tokens=4096,
                thinking={"type": "disabled"},
                messages=[
                    {"role": "user", "content": scoring_prompt},
                ],
                tools=[tool_def],
                tool_choice={
                    "type": "tool",
                    "name": "submit_acceptance_result",
                },
            ),
            timeout=60,
        )

        print(f"\nResponse stop_reason: {response.stop_reason}")
        print(f"Response content blocks: {len(response.content)}")

        # Extract tool_use block
        tool_input = None
        for block in response.content:
            print(f"  Block type: {block.type}", end="")
            if block.type == "tool_use":
                print(f", name: {block.name}")
                if block.name == "submit_acceptance_result":
                    tool_input = block.input
            elif block.type == "text":
                print(f", text: {block.text[:100]}...")
            else:
                print()

        if not tool_input:
            print("\n[FAIL] No tool_use block found in response!")
            return None

        data = tool_input if isinstance(tool_input, dict) else json.loads(tool_input)

        # Normalise score
        score = data.get("score", 0)
        if isinstance(score, (int, float)) and score > 1:
            score = score / 100.0
        data["score"] = score

        print(f"\n[OK] Scoring succeeded!")
        print(f"  Score: {data['score']:.0%}")
        print(f"  Status: {data.get('status')}")
        print(f"  Checks: {len(data.get('checks', []))}")

        per_req = data.get("per_requirement", {})
        if per_req:
            print(f"  Per-requirement ({len(per_req)}):")
            for rid, rdata in per_req.items():
                if isinstance(rdata, dict):
                    s = rdata.get("score", "?")
                    if isinstance(s, (int, float)) and s > 1:
                        s = s / 100.0
                    p = rdata.get("passed", "?")
                    r = rdata.get("reason", "")[:60]
                    print(f"    {rid}: score={s}, passed={p}, reason={r}")

        recs = data.get("recommendations", [])
        if recs:
            print(f"  Recommendations ({len(recs)}):")
            for rec in recs[:5]:
                print(f"    - {str(rec)[:80]}")

        ux = data.get("user_experience", {})
        if ux:
            print(f"  UX score: {ux.get('score', '?')}")

        return data

    except Exception as exc:
        print(f"\n[FAIL] {type(exc).__name__}: {exc}")
        return None


async def main():
    print("=" * 60)
    print("Acceptance Scoring Local Test (Anthropic tool_use)")
    print("=" * 60)

    results = {}
    for model in MODELS_TO_TEST:
        result = await test_scoring(model)
        results[model] = result

    print(f"\n\n{'='*60}")
    print("SUMMARY")
    print(f"{'='*60}")
    for model, result in results.items():
        if result:
            print(f"  {model}: OK (score={result['score']:.0%}, status={result['status']})")
        else:
            print(f"  {model}: FAILED")


if __name__ == "__main__":
    asyncio.run(main())
