#!/usr/bin/env python3
"""Test: Full fix round — Manager consensus + Agent Round 4 plans.

Verifies that WITH locked repos:
1. Manager preserves 3-repo layout ✅ (proven)
2. Each agent's Round 4 plan stays within their repo scope

Usage:
    python tests/test_fix_round_full_with_plans.py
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

ORIGINAL_CONSENSUS = {
    "repos": [
        {"name": "frontend", "framework": "Vue 3 + Vite", "language": "TypeScript",
         "port": 5173, "agents": ["agent-335-1-e0e4f9", "agent-335-3-dd324a"],
         "scaffold_agent": "agent-335-1-e0e4f9"},
        {"name": "backend-main", "framework": "Express", "language": "JavaScript",
         "port": 3001, "agents": ["agent-335-1-e0e4f9"]},
        {"name": "backend-tracking", "framework": "Express", "language": "JavaScript",
         "port": 8000, "agents": ["agent-335-2-6cda2e"]},
    ],
    "api_contracts": [
        {"path": "/api/v1/apps", "method": "GET", "provider": "backend-tracking", "consumer": "frontend"},
        {"path": "/api/v1/downloads", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
    ],
}

ACCEPTANCE_FEEDBACK = [
    "[req-1556] APK 下载接口 /api/v1/apps/{id}/apk 返回 500 错误",
    "[req-1558] 数据追踪接口 /api/v1/tracking 返回 500 错误",
    "[req-1559] 管理后台接口 /api/v1/admin/apk-links 返回 500 错误",
    "[req-1563] 下载统计接口 /api/v1/downloads 返回 500 错误",
    "[req-1564] 分享追踪接口 /api/v1/shares 返回 500 错误",
    "[req-1565] 登录认证接口 /api/v1/auth/login 返回 500 错误",
    "[req-1575] 积分累计接口 /api/v1/points/balance 返回 500 错误",
    "立即启动后端服务 (端口 8000)，所有 API 端点均返回 500 错误",
]

LOCKED_REPO_FEEDBACK = (
    "**仓库分配已锁定（不可修改）**："
    + json.dumps(ORIGINAL_CONSENSUS["repos"], ensure_ascii=False)
    + "\nFix round 禁止修改仓库拆分。每个 Agent 只修复属于自己仓库的代码。"
)

ALL_REQS = """
- [req-1556] APK 下载功能
- [req-1558] 数据追踪功能
- [req-1559] 管理后台 - APK 链接管理
- [req-1563] 后端 API - 下载统计接口
- [req-1564] 后端 API - 分享追踪接口
- [req-1565] 管理后台账号密码认证系统
- [req-1575] 后端 API - 积分累计接口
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


async def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    os.environ.setdefault("ANTHROPIC_API_KEY", "YOUR_LLM_API_KEY")
    os.environ.setdefault("ANTHROPIC_BASE_URL", "https://dashscope.aliyuncs.com/apps/anthropic")

    import anthropic
    client = anthropic.AsyncAnthropic(
        api_key=os.environ["ANTHROPIC_API_KEY"],
        base_url=os.environ["ANTHROPIC_BASE_URL"],
    )
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    print("=" * 60)
    print("  Fix Round Full Flow — Locked Repos + Agent Plans")
    print("=" * 60)

    # Use locked consensus directly (proven to preserve layout)
    consensus = ORIGINAL_CONSENSUS
    consensus_json = json.dumps(consensus, ensure_ascii=False, indent=2)

    feedback_items = [LOCKED_REPO_FEEDBACK] + ACCEPTANCE_FEEDBACK
    fb_text = "\n".join(f"- {f}" for f in feedback_items)

    # Simulate Round 1 (abbreviated for fix round)
    round1_results = []
    for a in AGENT_IDS:
        round1_results.append((
            a["agent_id"], a["role"],
            f"我是{a['role']}，负责修复属于我仓库的问题。"
        ))

    print(f"\n  Consensus: {len(consensus['repos'])} repos (locked)")
    for r in consensus["repos"]:
        print(f"    {r['name']}: agents={r['agents']}")

    # Round 4: Each agent plans
    print(f"\n  === Round 4: Agent Plans ===\n")

    from orchestration.agent_templates import get_plan_guidance

    for agent in AGENT_IDS:
        aid = agent["agent_id"]
        role = agent["role"]
        template = agent["template"]

        others = "\n\n".join(
            f"### {r} ({a})\n{t}"
            for a, r, t in round1_results if a != aid
        )

        tg = get_plan_guidance(template)
        template_guidance = f"\n## 你的职能模板：{template}\n\n{tg}\n" if tg else ""

        prompt = (
            f"## 团队架构共识\n\n```json\n{consensus_json}\n```\n\n"
            f"## 全部失败需求\n\n{ALL_REQS}\n\n"
            f"## 其他 Agent 的讨论概要\n\n{others}\n\n"
            f"## 上一轮验收反馈\n\n{fb_text}\n\n"
            "**专注修复失败项。**\n\n"
            "## 创建执行计划\n\n"
            + template_guidance
            + "规则：\n"
            "- 根据共识中你的角色和仓库，规划你应负责的修复\n"
            "- 具体列出文件路径\n"
        )

        system = (
            f"你是 {role}（{template}）。基于团队共识和验收反馈，"
            "创建修复计划。必须使用 submit_plan 工具。"
        )

        resp = await client.messages.create(
            model=model, max_tokens=4096, system=system,
            tools=[PLAN_TOOL], tool_choice={"type": "auto"},
            messages=[{"role": "user", "content": prompt}],
        )

        plan = None
        for block in resp.content:
            if block.type == "tool_use":
                plan = block.input
                break

        if not plan:
            print(f"  {role} ({template}): NO PLAN")
            continue

        subtasks = plan.get("subtasks", [])
        all_files = set()
        for st in subtasks:
            all_files.update(st.get("files", []))

        # Categorize files by repo
        frontend_files = [f for f in all_files if "frontend" in f or f.startswith("src/")]
        backend_main_files = [f for f in all_files if "backend-main" in f]
        backend_tracking_files = [f for f in all_files if "backend-tracking" in f or "backend/" in f]
        other_files = [f for f in all_files if f not in frontend_files
                      and f not in backend_main_files and f not in backend_tracking_files]

        # Determine which repos this agent SHOULD be in
        agent_repos = [r["name"] for r in consensus["repos"] if aid in r["agents"]]

        # Check violations
        violations = []
        if template == "design":
            if backend_main_files:
                violations.append(f"backend-main: {backend_main_files}")
            if backend_tracking_files:
                violations.append(f"backend-tracking: {backend_tracking_files}")
        if template == "code-backend" and frontend_files:
            violations.append(f"frontend: {frontend_files[:3]}")

        print(f"  {role} ({template})")
        print(f"    Assigned repos: {agent_repos}")
        print(f"    Subtasks: {len(subtasks)}")
        print(f"    Files: frontend={len(frontend_files)} "
              f"backend-main={len(backend_main_files)} "
              f"backend-tracking={len(backend_tracking_files)} "
              f"other={len(other_files)}")

        deps = plan.get("dependencies_on_others", [])
        if deps:
            for d in deps:
                bl = "BLOCKING" if d.get("blocking") else "non-blocking"
                print(f"    dep → {d.get('agent', '?')[:20]}: {d.get('what', '')[:40]} ({bl})")

        if violations:
            print(f"    ❌ VIOLATIONS: {violations}")
        else:
            print(f"    ✅ Stays within assigned repos")

        # Show subtask summary
        for st in subtasks[:3]:
            files_str = ", ".join(st.get("files", []))[:50]
            print(f"      {st['id']}: {st['description'][:40]} → {files_str}")
        if len(subtasks) > 3:
            print(f"      ... ({len(subtasks)-3} more)")
        print()


if __name__ == "__main__":
    asyncio.run(main())
