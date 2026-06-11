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

# Actual Round 1 consensus from project 335 (3 repos)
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
        {"path": "/api/v1/tracking", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
        {"path": "/api/v1/shares", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
    ],
}

# Test both: with and without locked repo feedback
LOCKED_REPO_FEEDBACK = (
    "**仓库分配已锁定（不可修改）**：" + json.dumps(ORIGINAL_CONSENSUS["repos"], ensure_ascii=False)
    + "\nFix round 禁止修改仓库拆分。每个 Agent 只修复属于自己仓库的代码。"
)

CONSENSUS_JSON = json.dumps(ORIGINAL_CONSENSUS, ensure_ascii=False, indent=2)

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


def build_prompt(agent_info: dict, *, with_locked_repos: bool = False) -> tuple[str, str]:
    aid = agent_info["agent_id"]
    role = agent_info["role"]
    template = agent_info["template"]

    others = "\n\n".join(
        f"### {a['role']} ({a['agent_id']})\n我负责修复{a['role']}相关的问题。"
        for a in AGENT_IDS if a["agent_id"] != aid
    )

    feedback_items = list(ACCEPTANCE_FEEDBACK)
    if with_locked_repos:
        feedback_items.insert(0, LOCKED_REPO_FEEDBACK)
    fb = "\n".join(f"- {f}" for f in feedback_items)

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


async def _run_agent(agent_info: dict, *, with_locked_repos: bool = False) -> dict | None:
    """Manual-script helper (not a pytest test): renamed off the ``test_``
    prefix so pytest does not collect it and inject ``agent_info`` as a
    fixture. Requires a live anthropic API; run via
    ``python tests/test_fix_round_335.py``.
    """
    from anthropic import AsyncAnthropic
    client = AsyncAnthropic(
        api_key=os.environ.get("ANTHROPIC_API_KEY", ""),
        base_url=os.environ.get("ANTHROPIC_BASE_URL", ""),
    )
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    prompt, system = build_prompt(agent_info, with_locked_repos=with_locked_repos)
    resp = await client.messages.create(
        model=model, max_tokens=4096, system=system,
        tools=[PLAN_TOOL], tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": prompt}],
    )
    for block in resp.content:
        if block.type == "tool_use":
            return block.input
    return None


def analyze_plan(agent: dict, plan: dict | None) -> dict:
    """Analyze a plan and return summary."""
    if not plan:
        return {"subtasks": 0, "backend": 0, "frontend": 0, "other": 0, "ok": True}

    subtasks = plan.get("subtasks", [])
    all_files = set()
    for st in subtasks:
        all_files.update(st.get("files", []))

    backend_files = [f for f in all_files if "backend" in f.lower()]
    frontend_files = [f for f in all_files if "frontend" in f.lower() or f.startswith("src/")]
    other_files = [f for f in all_files if f not in backend_files and f not in frontend_files]

    is_design = agent["template"] == "design"
    ok = not (is_design and len(backend_files) > 0)

    return {
        "subtasks": len(subtasks),
        "backend": len(backend_files),
        "frontend": len(frontend_files),
        "other": len(other_files),
        "ok": ok,
        "backend_files": backend_files,
        "deps": plan.get("dependencies_on_others", []),
    }


async def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    os.environ.setdefault("ANTHROPIC_API_KEY", "YOUR_LLM_API_KEY")
    os.environ.setdefault("ANTHROPIC_BASE_URL", "https://dashscope.aliyuncs.com/apps/anthropic")

    print("=" * 60)
    print("  Fix Round 335 — A/B Test: locked repos vs no lock")
    print("=" * 60)
    print(f"  Feedback: {len(ACCEPTANCE_FEEDBACK)} items (all API 500)")
    print(f"  Repos: {len(ORIGINAL_CONSENSUS['repos'])} (frontend + backend-main + backend-tracking)")
    print()

    # Only test UI designer (the problematic agent)
    ui_agent = AGENT_IDS[2]  # design template

    for label, locked in [("WITHOUT lock", False), ("WITH lock", True)]:
        print(f"--- UI 设计师: {label} ---")
        plan = await _run_agent(ui_agent, with_locked_repos=locked)
        result = analyze_plan(ui_agent, plan)

        print(f"  Subtasks: {result['subtasks']}")
        print(f"  Files: {result['backend']} backend + {result['frontend']} frontend + {result['other']} other")

        if result["backend"] > 0:
            print(f"  ❌ Design agent touches backend files:")
            for f in result["backend_files"][:5]:
                print(f"    {f}")
        else:
            print(f"  ✅ Design agent stays in frontend scope")

        if result["deps"]:
            for d in result["deps"]:
                print(f"  dep → {d.get('agent', '?')[:20]}: {d.get('what', '')[:40]} blocking={d.get('blocking')}")
        print()


if __name__ == "__main__":
    asyncio.run(main())
