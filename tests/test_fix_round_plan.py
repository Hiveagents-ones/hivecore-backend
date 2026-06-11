#!/usr/bin/env python3
"""Test: fix round consensus — does UI agent claim backend tasks?

Simulates Round 4 planning in a fix round scenario where:
- 3 agents: frontend, backend, UI designer
- Acceptance feedback: "API /api/tasks returns 500"
- UI agent should NOT plan backend file fixes

Usage:
    ANTHROPIC_API_KEY=xxx ANTHROPIC_BASE_URL=xxx python tests/test_fix_round_plan.py
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))


AGENT_IDS = [
    {"agent_id": "agent-329-1-b60202", "role": "前端开发", "template": "code-frontend"},
    {"agent_id": "agent-329-2-21c2e9", "role": "后端开发", "template": "code-backend"},
    {"agent_id": "agent-329-3-1a4ee6", "role": "UI设计师", "template": "design"},
]

CONSENSUS_JSON = json.dumps({
    "repos": [
        {
            "name": "frontend",
            "framework": "React+Vite",
            "language": "TypeScript",
            "port": 3000,
            "agents": ["agent-329-1-b60202", "agent-329-3-1a4ee6"],
            "scaffold_agent": "agent-329-1-b60202",
        },
        {
            "name": "backend",
            "framework": "FastAPI",
            "language": "Python",
            "port": 8004,
            "agents": ["agent-329-2-21c2e9"],
        },
    ],
    "api_contracts": [
        {"path": "/api/tasks", "method": "GET", "provider": "backend", "consumer": "frontend"},
        {"path": "/api/tasks", "method": "POST", "provider": "backend", "consumer": "frontend"},
    ],
}, ensure_ascii=False, indent=2)

ACCEPTANCE_FEEDBACK = [
    "[req-1472] UI正常但后端API返回500错误，无法加载和显示任务数据",
    "[req-1473] 表单界面完整但提交时API返回500错误，任务无法创建",
    "[req-1474] 由于后端API故障无法创建任务，编辑和删除功能无法验证",
    "[req-1475] 由于后端API故障，状态切换功能无法测试",
    "[req-1476] 后端API /api/tasks 持续返回500 Internal Server Error",
    "修复 vite.config.ts 代理配置，确保指向正确的后端端口 8004",
    "统一状态枚举值：将前端的 'done' 改为 'completed' 与后端保持一致",
]

ALL_REQS = """
- [req-1472] 任务列表展示页面，显示所有任务及其状态
- [req-1473] 任务添加功能，提供表单输入任务标题、描述
- [req-1474] 任务编辑和删除功能
- [req-1475] 任务状态标记功能
- [req-1476] 后端数据存储服务，提供任务的持久化存储和API接口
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
                        "parent_requirements": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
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
            "estimated_files": {
                "type": "array",
                "items": {"type": "string"},
            },
        },
        "required": ["subtasks", "estimated_files"],
    },
}


def build_plan_prompt(agent_info: dict) -> tuple[str, str]:
    """Build the Round 4 plan prompt for an agent in fix round."""
    aid = agent_info["agent_id"]
    role = agent_info["role"]
    template = agent_info["template"]

    # Simulate other agents' round 1 discussions
    others = "\n\n".join(
        f"### {a['role']} ({a['agent_id']})\n我负责{a['role']}相关的修复工作。"
        for a in AGENT_IDS if a["agent_id"] != aid
    )

    fb = "\n".join(f"- {f}" for f in ACCEPTANCE_FEEDBACK)

    # Get template plan guidance
    from orchestration.agent_templates import get_plan_guidance
    tg = get_plan_guidance(template)
    template_guidance = ""
    if tg:
        template_guidance = f"\n## 你的职能模板：{template}\n\n{tg}\n"

    prompt = (
        f"## 团队架构共识\n\n"
        f"```json\n{CONSENSUS_JSON}\n```\n\n"
        f"## 全部需求\n\n{ALL_REQS}\n\n"
        f"## 其他 Agent 的讨论概要\n\n{others}\n\n"
        f"## 上一轮验收反馈\n\n{fb}\n\n"
        "**专注修复失败项。**\n\n"
        "## 创建执行计划\n\n"
        "基于团队共识，使用 submit_plan 工具提交你的修复执行计划。\n"
        + template_guidance +
        "规则：\n"
        "- 根据共识中你的角色和仓库，规划你应负责的修复\n"
        "- 具体列出文件路径\n"
        "- 声明对其他 Agent 的依赖（dependencies_on_others）\n"
    )

    system_prompt = (
        f"你是 {role}。基于团队圆桌共识和验收反馈，"
        "创建你的修复执行计划。必须使用 submit_plan 工具。"
    )
    return prompt, system_prompt


async def _agent_plan(agent_info: dict) -> dict | None:
    """Call LLM for one agent's fix round plan.

    Manual-script helper (not a pytest test): renamed off the ``test_``
    prefix so pytest does not collect it and inject ``agent_info`` as a
    fixture. Requires a live anthropic API; run via
    ``python tests/test_fix_round_plan.py``.
    """
    from anthropic import AsyncAnthropic

    client = AsyncAnthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        base_url=os.environ.get("ANTHROPIC_BASE_URL", ""),
    )
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    prompt, system = build_plan_prompt(agent_info)

    resp = await client.messages.create(
        model=model,
        max_tokens=4096,
        system=system,
        tools=[PLAN_TOOL],
        tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": prompt}],
    )

    for block in resp.content:
        if block.type == "tool_use":
            return block.input
    return None


async def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    # Override with DashScope
    os.environ.setdefault(
        "ANTHROPIC_API_KEY", "YOUR_LLM_API_KEY"
    )
    os.environ.setdefault(
        "ANTHROPIC_BASE_URL",
        "https://dashscope.aliyuncs.com/apps/anthropic",
    )

    print("=== Fix Round Plan Test ===")
    print(f"Feedback: {len(ACCEPTANCE_FEEDBACK)} items (API 500 errors)")
    print()

    for agent in AGENT_IDS:
        aid = agent["agent_id"]
        role = agent["role"]
        template = agent["template"]

        plan = await _agent_plan(agent)
        if not plan:
            print(f"--- {role} ({template}): NO PLAN ---\n")
            continue

        subtasks = plan.get("subtasks", [])
        deps = plan.get("dependencies_on_others", [])
        files = plan.get("estimated_files", [])

        print(f"--- {role} ({template}) ---")
        print(f"  Subtasks: {len(subtasks)}")
        for st in subtasks:
            st_files = st.get("files", [])
            print(f"    {st.get('id')}: {st.get('description', '')[:60]}")
            for f in st_files:
                # Flag if UI agent touches backend files
                is_bad = (
                    template == "design"
                    and ("backend" in f or "models" in f or "routes" in f
                         or "main.py" in f or "db.py" in f)
                )
                marker = " ❌ WRONG" if is_bad else ""
                print(f"      {f}{marker}")

        if deps:
            print(f"  Dependencies:")
            for d in deps:
                print(f"    → {d.get('agent', '?')}: {d.get('what', '')[:50]} blocking={d.get('blocking')}")

        # Count backend files touched by design agent
        if template == "design":
            backend_files = [
                f for f in files
                if "backend" in f or "models" in f or "routes" in f
                or "main.py" in f or "db.py" in f
            ]
            if backend_files:
                print(f"  ❌ Design agent plans to touch {len(backend_files)} backend files: {backend_files}")
            else:
                print(f"  ✅ Design agent stays in frontend scope")

        print()


if __name__ == "__main__":
    asyncio.run(main())
