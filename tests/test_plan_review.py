#!/usr/bin/env python3
"""Test: Round 5.5 — agent reviews full team plan and adjusts.

Simulates the missing step: after all agents submit plans (Round 4),
show each agent the full team plan and ask it to adjust if there are
overlaps.

Tests whether agents self-correct file conflicts when they can see
each other's plan.

Usage:
    python tests/test_plan_review.py
"""
import asyncio
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))

# === Simulated Round 4 outputs (from actual v42.26 fix round) ===

AGENT_PLANS = {
    "agent-329-1-b60202": {
        "role": "前端开发",
        "template": "code-frontend",
        "subtasks": [
            {"id": "st-1-init-backend", "description": "初始化后端项目骨架", "files": ["backend/src/main.py", "backend/package.json"]},
            {"id": "st-2-setup-db", "description": "配置数据库连接", "files": ["backend/src/db.py"]},
            {"id": "st-3-create-schemas", "description": "创建 Pydantic schemas", "files": ["backend/schemas/__init__.py", "backend/schemas/task.py"]},
            {"id": "st-4-implement-models", "description": "实现数据模型", "files": ["backend/models/task.py"]},
            {"id": "st-5-create-routers", "description": "创建 API 路由", "files": ["backend/routers/tasks.py", "backend/src/main.py"]},
            {"id": "st-6-exception-handler", "description": "添加全局异常处理", "files": ["backend/src/main.py", "backend/src/exceptions.py"]},
            {"id": "st-7-fix-proxy", "description": "修复 Vite proxy 配置指向正确端口", "files": ["frontend/vite.config.ts"]},
            {"id": "st-8-fix-status-enum", "description": "统一前端状态枚举值", "files": ["frontend/src/types/task.ts"]},
            {"id": "st-9-fix-api-service", "description": "修复前端 API 服务层", "files": ["frontend/src/services/taskApi.ts"]},
            {"id": "st-10-fix-components", "description": "修复组件中的状态处理", "files": ["frontend/src/components/TaskList.tsx", "frontend/src/components/TaskForm.tsx"]},
            {"id": "st-11-verify", "description": "构建验证", "files": ["frontend/vite.config.ts"]},
            {"id": "st-12-deliver", "description": "提交推送", "files": []},
        ],
    },
    "agent-329-2-21c2e9": {
        "role": "后端开发",
        "template": "code-backend",
        "subtasks": [
            {"id": "st-001-wait-scaffold", "description": "等待后端骨架初始化", "files": []},
            {"id": "st-002-fix-404-errors", "description": "修复 404 错误处理", "files": ["backend/routers/tasks.py"]},
            {"id": "st-003-fix-json-validation", "description": "添加严格 JSON 验证", "files": ["backend/schemas/task.py"]},
            {"id": "st-004-add-status-validation", "description": "添加状态枚举验证", "files": ["backend/schemas/task.py", "backend/models/task.py"]},
            {"id": "st-005-fix-edit-title", "description": "修复编辑标题持久化", "files": ["backend/routers/tasks.py"]},
            {"id": "st-006-verify-deliver", "description": "验证并推送", "files": []},
        ],
    },
}

CONSENSUS_JSON = json.dumps({
    "repos": [
        {"name": "frontend", "framework": "React+Vite", "port": 3000,
         "agents": ["agent-329-1-b60202"]},
        {"name": "backend", "framework": "FastAPI", "port": 8000,
         "agents": ["agent-329-2-21c2e9"]},
    ],
}, ensure_ascii=False, indent=2)

PLAN_TOOL = {
    "name": "submit_revised_plan",
    "description": "审阅团队完整分工后，提交你调整后的执行计划",
    "input_schema": {
        "type": "object",
        "properties": {
            "changes_made": {
                "type": "string",
                "description": "你做了什么调整，为什么（如果无需调整则写'无调整'）",
            },
            "subtasks": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "id": {"type": "string"},
                        "description": {"type": "string"},
                        "files": {
                            "type": "array",
                            "items": {"type": "string"},
                        },
                    },
                    "required": ["id", "description", "files"],
                },
            },
        },
        "required": ["changes_made", "subtasks"],
    },
}


def build_review_prompt(agent_id: str, agent_info: dict) -> tuple[str, str]:
    """Build Round 5.5 review prompt."""
    role = agent_info["role"]
    template = agent_info["template"]

    # Build full team plan view
    team_plan = ""
    for aid, plan in AGENT_PLANS.items():
        marker = "（你）" if aid == agent_id else ""
        team_plan += f"### {plan['role']} ({aid}) {marker}\n"
        for st in plan["subtasks"]:
            files = ", ".join(st["files"]) if st["files"] else "(无文件)"
            team_plan += f"- **{st['id']}**: {st['description']}\n  文件: {files}\n"
        team_plan += "\n"

    # Detect conflicts
    file_owners: dict[str, list[str]] = {}
    for aid, plan in AGENT_PLANS.items():
        for st in plan["subtasks"]:
            for f in st["files"]:
                file_owners.setdefault(f, []).append(f"{AGENT_PLANS[aid]['role']}({aid[:15]})")
    conflicts = {f: owners for f, owners in file_owners.items() if len(owners) > 1}

    conflict_section = ""
    if conflicts:
        conflict_section = "## ⚠️ 文件冲突\n\n以下文件被多个 Agent 计划修改：\n\n"
        for f, owners in conflicts.items():
            conflict_section += f"- **{f}**: {', '.join(owners)}\n"
        conflict_section += "\n"

    from orchestration.agent_templates import get_plan_guidance
    tg = get_plan_guidance(template)
    template_section = f"## 你的职能模板：{template}\n\n{tg}\n" if tg else ""

    prompt = (
        f"## 团队架构共识\n\n```json\n{CONSENSUS_JSON}\n```\n\n"
        f"## 团队完整分工\n\n{team_plan}"
        f"{conflict_section}"
        f"{template_section}"
        "## 你的任务\n\n"
        "审阅以上团队完整分工。如果你发现：\n"
        "- 你计划修改的文件已经由负责该仓库的 Agent 认领了\n"
        "- 有文件冲突需要解决\n"
        "- 你的分工有不合理的地方\n\n"
        "请调整你的 plan 并用 submit_revised_plan 工具提交。\n"
        "如果你认为当前分工合理无需调整，也要提交（changes_made='无调整'）。\n"
    )

    system = f"你是 {role}（{template}）。审阅团队完整分工后，调整你的执行计划。"
    return prompt, system


async def _review(agent_id: str, agent_info: dict):
    """Call LLM for one agent's plan review.

    Manual-script helper (not a pytest test): renamed off the ``test_``
    prefix so pytest does not try to collect it as a test and inject
    ``agent_id``/``agent_info`` as fixtures. Requires a live anthropic
    API; run via ``python tests/test_plan_review.py``.
    """
    from anthropic import AsyncAnthropic

    client = AsyncAnthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        base_url=os.environ.get("ANTHROPIC_BASE_URL", ""),
    )
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    prompt, system = build_review_prompt(agent_id, agent_info)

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
    os.environ.setdefault("ANTHROPIC_API_KEY", "YOUR_LLM_API_KEY")
    os.environ.setdefault("ANTHROPIC_BASE_URL", "https://dashscope.aliyuncs.com/apps/anthropic")

    # Show conflicts
    file_owners: dict[str, list[str]] = {}
    for aid, plan in AGENT_PLANS.items():
        for st in plan["subtasks"]:
            for f in st["files"]:
                file_owners.setdefault(f, []).append(aid[:15])
    conflicts = {f: owners for f, owners in file_owners.items() if len(owners) > 1}

    print("=== 文件冲突（Round 5 检测到）===")
    for f, owners in conflicts.items():
        print(f"  {f}: {', '.join(owners)}")
    print()

    # Show original plan file counts
    for aid, plan in AGENT_PLANS.items():
        all_files = set()
        for st in plan["subtasks"]:
            all_files.update(st["files"])
        backend_files = [f for f in all_files if f.startswith("backend/")]
        frontend_files = [f for f in all_files if f.startswith("frontend/")]
        print(f"  {plan['role']}: {len(backend_files)} backend + {len(frontend_files)} frontend files")
    print()

    # Test Round 5.5 review
    for aid, plan in AGENT_PLANS.items():
        result = await _review(aid, plan)
        if not result:
            print(f"--- {plan['role']}: NO RESPONSE ---\n")
            continue

        changes = result.get("changes_made", "")
        subtasks = result.get("subtasks", [])

        print(f"--- {plan['role']} ({plan['template']}) ---")
        print(f"  调整: {changes[:150]}")

        all_files = set()
        for st in subtasks:
            all_files.update(st.get("files", []))
        backend_files = [f for f in all_files if f.startswith("backend/")]
        frontend_files = [f for f in all_files if f.startswith("frontend/")]
        print(f"  调整后: {len(backend_files)} backend + {len(frontend_files)} frontend files")

        if plan["template"] == "code-frontend" and backend_files:
            print(f"  ❌ 前端仍计划修改 backend: {backend_files}")
        elif plan["template"] == "code-frontend" and not backend_files:
            print(f"  ✅ 前端放弃了 backend 文件")

        for st in subtasks:
            files = ", ".join(st.get("files", [])) or "(无)"
            print(f"    {st['id']}: {st['description'][:50]} → {files}")
        print()


if __name__ == "__main__":
    asyncio.run(main())
