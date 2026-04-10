#!/usr/bin/env python3
"""Test: Full fix round consensus (Round 1-5) for project 335.

Reproduces the actual bug: Manager re-splits repos in fix round.
Runs the full _run_consensus flow locally via LLM API.

Tests two scenarios:
A) Without locked repos — Manager may re-split (BUG)
B) With locked repos injected into feedback — Manager should preserve layout

Usage:
    python tests/test_fix_round_full_consensus.py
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
        {"path": "/api/v1/tracking", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
        {"path": "/api/v1/shares", "method": "POST", "provider": "backend-tracking", "consumer": "frontend"},
    ],
}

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
    "[req-1575] 积分累计接口 /api/v1/points/balance 返回 500 错误",
    "[req-1576] 积分兑换接口 /api/v1/points/redeem 返回 500 错误",
    "立即启动后端服务 (端口 8000)，所有 15 个 API 端点均返回 500 错误",
]

REQUIREMENT = """贷款超市 APK 分发中心：H5 首页、App 详情弹层、分享功能、APK 下载、
安装教程、数据追踪、管理后台（APK 链接管理、动态内容管理、隐私政策编辑、数据看板）、
后端 API（下载统计、分享追踪、积分累计、积分兑换、认证登录）"""


async def run_mini_consensus(
    *, with_locked_repos: bool, label: str,
):
    """Run a simplified Round 1 + Round 2 (Manager) to see if repos change."""
    import anthropic

    api_key = os.environ.get("ANTHROPIC_API_KEY", "")
    base_url = os.environ.get("ANTHROPIC_BASE_URL", "")
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    client = anthropic.AsyncAnthropic(base_url=base_url, api_key=api_key)

    # Simulate Round 1 agent responses (abbreviated)
    agent_responses = """
### 前端开发 (agent-335-1-e0e4f9)
前端负责 H5 页面和管理后台 UI。后端 API 全部 500，需要后端修复。
我会修复前端代理配置确保指向正确的后端端口。

### 后端开发 (agent-335-2-6cda2e)
所有 API 返回 500，需要修复后端服务启动和路由配置。
我负责 backend-tracking 仓库的所有 API 端点修复。

### UI 设计师 (agent-335-3-dd324a)
前端 UI 已通过验收。等待后端 API 修复后，优化交互细节和错误提示样式。
"""

    # Build feedback
    feedback_items = list(ACCEPTANCE_FEEDBACK)
    if with_locked_repos:
        repos_desc = json.dumps(ORIGINAL_CONSENSUS["repos"], ensure_ascii=False)
        feedback_items.insert(0, (
            "**仓库分配已锁定（不可修改）**：" + repos_desc
            + "\nFix round 禁止修改仓库拆分。每个 Agent 只修复属于自己仓库的代码。"
        ))

    fb_text = "\n".join(f"- {f}" for f in feedback_items)

    # Build agent ID enum
    _agent_id_enum = [a["agent_id"] for a in AGENT_IDS]
    _agent_id_desc = ", ".join(
        f"{a['agent_id']} ({a['role']})" for a in AGENT_IDS
    )

    consensus_tool = {
        "name": "submit_consensus",
        "description": "提交团队共识",
        "input_schema": {
            "type": "object",
            "properties": {
                "has_conflicts": {"type": "boolean"},
                "consensus": {
                    "type": "object",
                    "properties": {
                        "repos": {
                            "type": "array",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "name": {"type": "string"},
                                    "framework": {"type": "string"},
                                    "language": {"type": "string"},
                                    "port": {"type": "integer"},
                                    "agents": {
                                        "type": "array",
                                        "items": {"type": "string", "enum": _agent_id_enum},
                                        "description": f"Agent IDs: {_agent_id_desc}",
                                    },
                                },
                                "required": ["name", "framework", "language", "agents"],
                            },
                        },
                        "api_contracts": {"type": "array", "items": {"type": "object"}},
                    },
                },
            },
            "required": ["has_conflicts"],
        },
    }

    manager_prompt = (
        f"# 项目需求\n\n{REQUIREMENT}\n\n"
        f"# 各 Agent 的讨论发言\n\n{agent_responses}\n\n"
        f"# 上一轮验收反馈\n\n{fb_text}\n\n"
        "# 你的任务\n\n"
        "1. 识别分歧点\n"
        "2. 输出共识\n\n"
        "**仓库拆分原则**：\n"
        "- 按部署单元拆分：不同语言/运行时必须分仓库\n\n"
        "**Agent 分配原则**：\n"
        "- 每个 Agent 分配到与自己职责匹配的仓库\n\n"
    )

    resp = await client.messages.create(
        model=model,
        max_tokens=4096,
        system=(
            "你是项目经理，负责综合各 Agent 的观点并解决分歧。"
            "你必须调用 submit_consensus 工具来输出结果。"
        ),
        tools=[consensus_tool],
        tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": manager_prompt}],
    )

    result = None
    for block in resp.content:
        if block.type == "tool_use":
            result = block.input
            break

    if not result:
        print(f"  [{label}] No tool_use response")
        return

    consensus = result.get("consensus", {})
    repos = consensus.get("repos", [])

    print(f"  [{label}] Repos: {len(repos)}")
    for r in repos:
        agents = r.get("agents", [])
        print(f"    {r.get('name')}: port={r.get('port')} agents={agents}")

    # Check: did it preserve the 3-repo layout?
    original_names = {r["name"] for r in ORIGINAL_CONSENSUS["repos"]}
    new_names = {r.get("name", "") for r in repos}
    if original_names == new_names:
        print(f"  ✅ Repo layout preserved ({len(repos)} repos)")
    else:
        missing = original_names - new_names
        added = new_names - original_names
        print(f"  ❌ Repo layout CHANGED!")
        if missing:
            print(f"    Removed: {missing}")
        if added:
            print(f"    Added: {added}")

    # Check: did design agent get backend repos?
    design_aid = "agent-335-3-dd324a"
    design_repos = [
        r.get("name") for r in repos
        if design_aid in r.get("agents", [])
    ]
    backend_repos = [n for n in design_repos if "backend" in n.lower()]
    if backend_repos:
        print(f"  ❌ Design agent assigned to backend repos: {backend_repos}")
    else:
        print(f"  ✅ Design agent not in backend repos")

    return repos


async def main():
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))
    os.environ.setdefault("ANTHROPIC_API_KEY", "YOUR_LLM_API_KEY")
    os.environ.setdefault("ANTHROPIC_BASE_URL", "https://dashscope.aliyuncs.com/apps/anthropic")

    print("=" * 60)
    print("  Full Fix Round Consensus — Manager Repo Split Test")
    print("=" * 60)
    print(f"  Original: 3 repos (frontend + backend-main + backend-tracking)")
    print()

    await run_mini_consensus(with_locked_repos=False, label="NO LOCK")
    print()
    await run_mini_consensus(with_locked_repos=True, label="WITH LOCK")


if __name__ == "__main__":
    asyncio.run(main())
