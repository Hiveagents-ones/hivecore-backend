#!/usr/bin/env python3
"""Test: Fix round consensus for project 335 (complex project).

Reproduces the actual fix round scenario where:
- 3 agents: frontend, backend, UI designer
- 34 feedback items (all API 500 errors)
- UI designer should NOT claim backend tasks

Usage:
    python tests/test_fix_round_335.py
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

AGENT_IDS = [
    {"agent_id": "agent-335-1-e0e4f9", "role": "前端开发", "template": "code-frontend"},
    {"agent_id": "agent-335-2-6cda2e", "role": "后端开发", "template": "code-backend"},
    {"agent_id": "agent-335-3-dd324a", "role": "UI 设计师", "template": "design"},
]

CONSENSUS_JSON = json.dumps({
    "repos": [
        {"name": "frontend", "framework": "Vue 3 + Vite", "language": "TypeScript",
         "port": 5173, "agents": ["agent-335-1-e0e4f9", "agent-335-3-dd324a"],
         "scaffold_agent": "agent-335-1-e0e4f9"},
        {"name": "backend-tracking", "framework": "Express", "language": "JavaScript",
         "port": 8000, "agents": ["agent-335-2-6cda2e"]},
    ],
    "api_contracts": [
        {"path": "/api/v1/apps", "method": "GET", "provider": "backend-tracking", "consumer": "frontend"},
        {"path": "/api/v1/downloads", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
        {"path": "/api/v1/tracking", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
        {"path": "/api/v1/shares", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
    ],
}, ensure_ascii=False, indent=2)

# Actual acceptance feedback from the failed round
ACCEPTANCE_FEEDBACK = [
    "[req-1556] 后端 API 未启动，APK 下载接口 /api/v1/apps/{id}/apk 返回 500 错误",
    "[req-1558] 数据追踪接口 /api/v1/tracking 返回 500 错误",
    "[req-1559] 管理后台 APK 链接管理接口 /api/v1/admin/apk-links 返回 500 错误",
    "[req-1560] 动态内容管理接口 /api/v1/admin/content/* 返回 500 错误",
    "[req-1561] 隐私政策编辑接口 /api/v1/admin/content/privacy-policy 返回 500 错误",
    "[req-1562] 数据看板接口 /api/v1/admin/stats 返回 500 错误",
    "[req-1563] 下载统计接口 /api/v1/downloads 返回 500 错误",
    "[req-1564] 分享追踪接口 /api/v1/shares 返回 500 错误",
    "[req-1565] 登录认证接口 /api/v1/auth/login 返回 500 错误",
    "[req-1572] CDN 配置依赖后端接口，当前不可用",
    "[req-1575] 积分累计接口 /api/v1/points/balance 返回 500 错误",
    "[req-1576] 积分兑换接口 /api/v1/points/redeem 返回 500 错误",
    "[req-1580] API 版本管理策略无法验证",
    "[req-1581] CDN 缓存刷新机制依赖后端管理接口",
    "立即启动后端服务 (端口 8000)，所有 15 个 API 端点均返回 500 错误",
    "修复后端服务后重新验证所有 API 接口功能",
    "优化静态资源缓存策略",
    "添加安全响应头 (X-Content-Type-Options, X-Frame-Options, CSP)",
]

ALL_REQS = """
- [req-1556] APK 下载功能
- [req-1558] 数据追踪功能
- [req-1559] 管理后台 - APK 链接管理
- [req-1560] 管理后台 - 动态内容管理
- [req-1561] 管理后台 - 隐私政策编辑
- [req-1562] 管理后台 - 数据看板增强
- [req-1563] 后端 API - 下载统计接口
- [req-1564] 后端 API - 分享追踪接口
- [req-1565] 管理后台账号密码认证系统
- [req-1572] CDN 云存储接入配置
- [req-1575] 后端 API - 积分累计接口
- [req-1576] 后端 API - 积分兑换接口
- [req-1580] API 版本管理与向后兼容策略
- [req-1581] CDN 缓存刷新机制
"""

PLAN_TOOL = {
    "name": "submit_plan",
    "description": "提交你的详细执行计划",
    "input_schema": {
        "type": "object",
        "properties": {
            "subtasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "description": {"type": "string"},
                        "parent_requirements": {"type": "array", "items": {"type": "string"}},
                        "files": {"type": "array", "items": {"type": "string"}},
                    },
                    "required": ["id", "description", "files"],
                },
            },
            "dependencies_on_others": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "agent": {"type": "string"},
                        "what": {"type": "string"},
                        "blocking": {"type": "boolean"},
                    },
                },
            },
            "estimated_files": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["subtasks", "estimated_files"],
    },
}


def build_prompt(agent_info: dict) -> tuple[str, str]:
    aid = agent_info["agent_id"]
    role = agent_info["role"]
    template = agent_info["template"]

    others = "\n\n".join(
        f"### {a['role']} ({a['agent_id']})\n我负责修复{a['role']}相关的问题。"
        for a in AGENT_IDS if a["agent_id"] != aid
    )

    fb = "\n".join(f"- {f}" for f in ACCEPTANCE_FEEDBACK)

    from orchestration.agent_templates import get_plan_guidance
    tg = get_plan_guidance(template)
    template_guidance = f"\n## 你的职能模板：{template}\n\n{tg}\n" if tg else ""

    prompt = (
        f"## 团队架构共识\n\n```json\n{CONSENSUS_JSON}\n```\n\n"
        f"## 全部失败需求\n\n{ALL_REQS}\n\n"
        f"## 其他 Agent 的讨论概要\n\n{others}\n\n"
        f"## 上一轮验收反馈\n\n{fb}\n\n"
        "**专注修复失败项。**\n\n"
        "## 创建执行计划\n\n"
        "基于团队共识，使用 submit_plan 工具提交你的修复执行计划。\n"
        + template_guidance
        + "规则：\n"
        "- 根据共识中你的角色和仓库，规划你应负责的修复\n"
        "- 具体列出文件路径\n"
        "- 声明对其他 Agent 的依赖（dependencies_on_others）\n"
    )

    system = (
        f"你是 {role}（{template}）。基于团队圆桌共识和验收反馈，"
        "创建你的修复执行计划。必须使用 submit_plan 工具。"
    )
    return prompt, system


async def test_agent(agent_info: dict) -> dict | None:
    from anthropic import AsyncAnthropic
    client = AsyncAnthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        base_url=os.environ.get("ANTHROPIC_BASE_URL", ""),
    )
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    prompt, system = build_prompt(agent_info)
    resp = await client.messages.create(
        model=model, max_tokens=4096, system=system,
        tools=[PLAN_TOOL], tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if block.type == "tool_use":
            return block.input
    return None


async def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    os.environ.setdefault("ANTHROPIC_API_KEY", "YOUR_LLM_API_KEY")
    os.environ.setdefault("ANTHROPIC_BASE_URL", "https://dashscope.aliyuncs.com/apps/anthropic")

    print("=== Fix Round 335 Test ===")
    print(f"Feedback: {len(ACCEPTANCE_FEEDBACK)} items (all API 500)")
    print()

    for agent in AGENT_IDS:
        plan = await test_agent(agent)
        if not plan:
            print(f"--- {agent['role']} ({agent['template']}): NO PLAN ---\n")
            continue

        subtasks = plan.get("subtasks", [])
        deps = plan.get("dependencies_on_others", [])
        all_files = set()
        for st in subtasks:
            all_files.update(st.get("files", []))

        backend_files = [f for f in all_files if "backend" in f.lower()]
        frontend_files = [f for f in all_files if "frontend" in f.lower()]

        print(f"--- {agent['role']} ({agent['template']}) ---")
        print(f"  Subtasks: {len(subtasks)}")
        print(f"  Files: {len(backend_files)} backend + {len(frontend_files)} frontend")

        if agent["template"] == "design":
            if backend_files:
                print(f"  ❌ Design agent plans to touch {len(backend_files)} backend files:")
                for f in backend_files[:5]:
                    print(f"    {f}")
            else:
                print(f"  ✅ Design agent stays in frontend scope")

        if deps:
            print(f"  Dependencies:")
            for d in deps:
                print(f"    → {d.get('agent', '?')}: {d.get('what', '')[:50]} blocking={d.get('blocking')}")

        for st in subtasks[:5]:
            files = ", ".join(st.get("files", []))[:60]
            print(f"    {st.get('id', '?')}: {st.get('description', '')[:50]} → {files}")
        if len(subtasks) > 5:
            print(f"    ... ({len(subtasks)-5} more)")
        print()


if __name__ == "__main__":
    asyncio.run(main())
