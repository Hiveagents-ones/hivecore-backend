#!/usr/bin/env python3
"""Local test: compare old vs new Manager consensus prompt.

Calls DashScope LLM with the submit_consensus tool to check whether
the new prompt produces better repo splits and dependency declarations.

Usage:
    python tests/test_consensus_prompt.py
"""
import asyncio
import json
import os
import sys

# Ensure backend on path
sys.path.insert(0, os.path.dirname(os.path.dirname(__file__)))
os.environ.setdefault("DJANGO_SETTINGS_MODULE", "backend.settings")


# ── Simulated Round 1 agent responses ──────────────────────────────
REQUIREMENT = """
开发一个待办事项管理应用：
1. 用户可以创建、编辑、删除待办事项
2. 支持待办事项分类（工作、生活、学习）
3. 支持按状态筛选（待完成、已完成）
4. 前端使用 React + TypeScript + Tailwind CSS
5. 后端使用 Express + SQLite
6. 响应式设计，支持移动端
"""

AGENT_IDS = [
    {"agent_id": "agent-329-1-b60202", "role": "前端开发"},
    {"agent_id": "agent-329-2-21c2e9", "role": "后端开发"},
    {"agent_id": "agent-329-3-1a4ee6", "role": "UI设计师"},
]

ROUND1_RESPONSES = """
### 前端开发 (agent-329-1-b60202)
1. 仓库拆分：前端独立仓库，使用 React+Vite+TypeScript。
2. 技术选型：React 18 + TypeScript + Tailwind CSS + Vite。
3. 目录结构：src/components, src/pages, src/hooks, src/api。
4. 接口需求：需要后端提供 CRUD API (/api/todos)。
5. 端口：前端 3000。
6. 子任务：项目初始化、组件开发、API对接、响应式适配。

### 后端开发 (agent-329-2-21c2e9)
1. 仓库拆分：后端独立仓库。
2. 技术选型：Express + SQLite + better-sqlite3。
3. 目录结构：src/routes, src/models, src/middleware。
4. 接口需求：提供 RESTful API，GET/POST/PUT/DELETE /api/todos。
5. 端口：后端 8000。
6. 子任务：项目初始化、数据库设计、CRUD API、分类过滤。

### UI设计师 (agent-329-3-1a4ee6)
1. 仓库拆分：和前端共享仓库，我负责视觉层面。
2. 技术选型：Tailwind CSS 自定义主题 + CSS 变量。
3. 目录结构：src/styles/, src/components/ 中的样式部分。
4. 接口需求：不需要API，但需要前端的组件结构就位后我再美化。
5. 端口：无。
6. 子任务：设计系统定义、组件样式美化、响应式优化、动效添加。
"""

# ── Tool schema (same as production) ────────────────────────────────
AGENT_ID_ENUM = [a["agent_id"] for a in AGENT_IDS]
AGENT_ID_DESC = ", ".join(
    f"{a['agent_id']} ({a['role']})" for a in AGENT_IDS
)

CONSENSUS_TOOL = {
    "name": "submit_consensus",
    "description": "提交团队共识或分歧分析结果",
    "input_schema": {
        "type": "object",
        "properties": {
            "has_conflicts": {
                "type": "boolean",
                "description": "是否存在分歧",
            },
            "conflicts": {
                "type": "array",
                "items": {
                    "type": "object",
                    "properties": {
                        "topic": {"type": "string"},
                        "positions": {"type": "object"},
                        "suggestion": {"type": "string"},
                    },
                },
            },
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
                                    "items": {
                                        "type": "string",
                                        "enum": AGENT_ID_ENUM,
                                    },
                                    "description": (
                                        "负责该仓库的 Agent ID 列表。"
                                        "只能从以下 ID 中选择: "
                                        + AGENT_ID_DESC
                                        + "。每个仓库至少一个 Agent。"
                                    ),
                                },
                                "scaffold_agent": {
                                    "type": "string",
                                    "enum": AGENT_ID_ENUM,
                                    "description": (
                                        "负责项目初始化的 Agent ID。"
                                        "多 Agent 共享仓库时必填。"
                                    ),
                                },
                                "dirs": {
                                    "type": "array",
                                    "items": {"type": "string"},
                                },
                            },
                            "required": [
                                "name", "framework", "language",
                                "agents",
                            ],
                        },
                    },
                    "api_contracts": {
                        "type": "array",
                        "items": {
                            "type": "object",
                            "properties": {
                                "path": {"type": "string"},
                                "method": {"type": "string"},
                                "provider": {"type": "string"},
                                "consumer": {"type": "string"},
                                "description": {"type": "string"},
                            },
                        },
                    },
                    "shared_env": {"type": "object"},
                },
            },
        },
        "required": ["has_conflicts"],
    },
}


# ── Prompts ─────────────────────────────────────────────────────────

OLD_PROMPT = (
    f"# 项目需求\n\n{REQUIREMENT}\n\n"
    "# 各 Agent 的讨论发言\n\n"
    f"{ROUND1_RESPONSES}\n\n"
    "# 你的任务\n\n"
    "1. 识别分歧点和不兼容的技术选型\n"
    "2. 针对每个分歧提出解决建议\n"
    "3. 如果没有分歧，直接输出共识\n\n"
    "**仓库拆分原则**：\n"
    "- 按**部署单元**拆分：前端一个仓库，后端一个仓库\n"
    "- API 定义放在后端仓库中，前端通过 api_contracts 知道接口规范\n"
    "- 不要把 API 拆成独立仓库——API 属于后端\n\n"
    "**Agent 分配原则**：\n"
    "- 每个 Agent 只分配到与自己角色匹配的仓库\n"
    "- 前端 Agent → 只负责前端仓库，后端 Agent → 只负责后端仓库\n"
    "- 前端 Agent 不写后端代码，后端 Agent 不写前端代码\n"
    "- 前后端之间的协作通过 api_contracts 定义，不通过共享仓库\n"
    "- 同一角色的多个 Agent 可以共享仓库"
    "（如前端+UIUX 共同开发 frontend）\n"
    "- 同一 Agent 可负责多个同类仓库"
    "（如前端 Agent 开发 user-app + admin-panel）\n\n"
    "**api_contracts 规则**：\n"
    "- 多仓库时，列出仓库间的 API 调用契约\n"
    "- 单仓库可省略\n\n"
    "**示例**（注意每个 Agent 只出现在自己角色的仓库中）：\n"
    "```json\n"
    '{"repos": [\n'
    '  {"name": "frontend", "framework": "React", "port": 3000, '
    '"agents": ["frontend-dev"]},\n'
    '  {"name": "backend", "framework": "Express", "port": 8000, '
    '"agents": ["backend-dev"]}\n'
    '],\n'
    '"api_contracts": [\n'
    '  {"path": "/api/apps", "method": "GET", '
    '"provider": "backend", "consumer": "frontend"},\n'
    '  {"path": "/api/stats/track", "method": "POST", '
    '"provider": "backend", "consumer": "frontend"}\n'
    "]}\n"
    "```\n"
)

NEW_PROMPT = (
    f"# 项目需求\n\n{REQUIREMENT}\n\n"
    "# 各 Agent 的讨论发言\n\n"
    f"{ROUND1_RESPONSES}\n\n"
    "# 你的任务\n\n"
    "1. 识别分歧点和不兼容的技术选型\n"
    "2. 针对每个分歧提出解决建议\n"
    "3. 如果没有分歧，直接输出共识\n\n"
    "**仓库拆分原则**：\n"
    "- 按**部署单元**拆分：不同语言/运行时必须分仓库\n"
    "- API 定义放在后端仓库中，前端通过 api_contracts 知道接口规范\n"
    "- 不要把 API 拆成独立仓库——API 属于后端\n\n"
    "**Agent 分配原则**：\n"
    "- 每个 Agent 分配到与自己职责匹配的仓库\n"
    "- 不同部署单元的 Agent 分到不同仓库\n"
    "- 同一部署单元的多个 Agent 可以共享仓库\n"
    "- 跨仓库协作通过 api_contracts 定义\n\n"
    "**共享仓库协作原则**：\n"
    "- 同仓库多 Agent 时，必须指定 scaffold_agent"
    "（负责项目初始化的 Agent）\n"
    "- scaffold_agent 负责：创建项目骨架（包管理器配置、构建工具、"
    "目录结构、路由框架）\n"
    "- 其他 Agent 在 Round 4 执行计划中声明 "
    "dependencies_on_others blocking 依赖 scaffold_agent\n"
    "- 共享仓库的 Agent 应明确各自负责的目录范围，减少文件冲突\n\n"
    "**api_contracts 规则**：\n"
    "- 多仓库时，列出仓库间的 API 调用契约\n"
    "- 单仓库可省略\n\n"
    "**示例1**（2 Agent 各自独立仓库）：\n"
    "```json\n"
    '{"repos": [\n'
    '  {"name": "frontend", "framework": "React", "port": 3000, '
    '"agents": ["agent-A"]},\n'
    '  {"name": "backend", "framework": "Express", "port": 8000, '
    '"agents": ["agent-B"]}\n'
    '],\n'
    '"api_contracts": [\n'
    '  {"path": "/api/todos", "method": "GET", '
    '"provider": "backend", "consumer": "frontend"}\n'
    "]}\n"
    "```\n\n"
    "**示例2**（多 Agent 共享仓库 + scaffold_agent）：\n"
    "```json\n"
    '{"repos": [\n'
    '  {"name": "frontend", "framework": "React+Vite", "port": 3000, '
    '"agents": ["agent-A", "agent-C"], "scaffold_agent": "agent-A"},\n'
    '  {"name": "backend", "framework": "Express", "port": 8000, '
    '"agents": ["agent-B"]}\n'
    '],\n'
    '"api_contracts": [\n'
    '  {"path": "/api/todos", "method": "GET", '
    '"provider": "backend", "consumer": "frontend"}\n'
    "]}\n"
    "```\n"
    "示例2中 agent-C 共享 frontend 仓库，scaffold_agent 为 agent-A，"
    "agent-C 在 Round 4 中声明 blocking 依赖 agent-A 的项目骨架。\n"
)


async def run_test(prompt: str, label: str) -> dict | None:
    """Call LLM with consensus tool and return parsed result."""
    from anthropic import AsyncAnthropic

    client = AsyncAnthropic(
        api_key=os.environ.get(
            "ANTHROPIC_API_KEY",
            os.environ.get("AGENT_LLM_API_KEY", ""),
        ),
        base_url=os.environ.get(
            "ANTHROPIC_BASE_URL",
            "https://dashscope.aliyuncs.com/apps/anthropic",
        ),
    )
    model = os.environ.get("AGENT_LLM_MODEL", "qwen3.5-plus")

    print(f"\n{'='*60}")
    print(f"  {label}")
    print(f"{'='*60}")

    resp = await client.messages.create(
        model=model,
        max_tokens=4096,
        system=(
            "你是项目经理，负责综合各 Agent 的观点"
            "并解决分歧。你**必须**调用 "
            "submit_consensus 工具来输出结果。"
            "**禁止**用纯文字回答，只能通过工具调用来提交。"
        ),
        tools=[CONSENSUS_TOOL],
        tool_choice={"type": "auto"},
        messages=[{"role": "user", "content": prompt}],
    )

    result = None
    for block in resp.content:
        if block.type == "tool_use":
            result = block.input
            break

    if not result:
        print("  [WARN] No tool_use in response")
        for block in resp.content:
            if block.type == "text":
                print(f"  Text: {block.text[:300]}")
        return None

    consensus = result.get("consensus", {})
    repos = consensus.get("repos", [])

    print(f"\n  Repos: {len(repos)}")
    for r in repos:
        agents = r.get("agents", [])
        scaffold = r.get("scaffold_agent", "N/A")
        print(
            f"    {r.get('name')}: {r.get('framework')} "
            f"port={r.get('port')} agents={agents} "
            f"scaffold={scaffold}"
        )

    contracts = consensus.get("api_contracts", [])
    if contracts:
        print(f"\n  API Contracts: {len(contracts)}")
        for c in contracts:
            print(
                f"    {c.get('method')} {c.get('path')} "
                f"({c.get('provider')} → {c.get('consumer')})"
            )

    # Evaluate
    issues = []
    # Check: backend and frontend should be separate repos
    all_agents_in_repos = {}
    for r in repos:
        for a in r.get("agents", []):
            all_agents_in_repos.setdefault(a, []).append(r.get("name"))

    # Check: are there repos with multiple agents?
    shared_repos = [r for r in repos if len(r.get("agents", [])) > 1]
    if shared_repos:
        for sr in shared_repos:
            if not sr.get("scaffold_agent"):
                issues.append(
                    f"共享仓库 '{sr['name']}' 缺少 scaffold_agent"
                )
            else:
                print(
                    f"\n  ✅ 共享仓库 '{sr['name']}' "
                    f"scaffold_agent={sr['scaffold_agent']}"
                )

    # Check: backend agent should not be in frontend repo
    backend_agent = "agent-329-2-21c2e9"
    frontend_repos_for_backend = [
        rn for rn in all_agents_in_repos.get(backend_agent, [])
        if "front" in rn.lower()
    ]
    if frontend_repos_for_backend:
        issues.append(
            f"后端 Agent 被分配到前端仓库: {frontend_repos_for_backend}"
        )

    if issues:
        print(f"\n  ❌ Issues:")
        for i in issues:
            print(f"    - {i}")
    else:
        print(f"\n  ✅ No issues found")

    return result


async def main():
    # Load env
    from dotenv import load_dotenv
    load_dotenv(os.path.join(os.path.dirname(__file__), "..", ".env"))

    print("Testing consensus prompt with 3 agents:")
    print("  agent-329-1 (前端开发)")
    print("  agent-329-2 (后端开发)")
    print("  agent-329-3 (UI设计师)")

    old_result = await run_test(OLD_PROMPT, "OLD PROMPT")
    new_result = await run_test(NEW_PROMPT, "NEW PROMPT")

    print(f"\n{'='*60}")
    print("  COMPARISON")
    print(f"{'='*60}")

    for label, result in [("OLD", old_result), ("NEW", new_result)]:
        if not result:
            print(f"  {label}: No result")
            continue
        repos = result.get("consensus", {}).get("repos", [])
        repo_summary = []
        for r in repos:
            agents = r.get("agents", [])
            scaffold = r.get("scaffold_agent")
            s = f"{r.get('name')}({len(agents)} agents"
            if scaffold:
                s += f", scaffold={scaffold}"
            s += ")"
            repo_summary.append(s)
        print(f"  {label}: {', '.join(repo_summary)}")


if __name__ == "__main__":
    asyncio.run(main())
