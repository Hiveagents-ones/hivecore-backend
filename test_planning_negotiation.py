#!/usr/bin/env python3
"""Local test for two-round planning negotiation.

Simulates complex multi-agent planning with actual LLM calls
to verify draft → negotiation → revision flow.

Usage:
    cd backend && python test_planning_negotiation.py
"""
import asyncio
import json
import re
import sys
import os

# -- Config --
BASE_URL = "https://dashscope.aliyuncs.com/apps/anthropic"
API_KEY = os.environ.get(
    "ACCEPTANCE_LLM_API_KEY",
    "YOUR_LLM_API_KEY",
)
MODEL = "qwen3-coder-plus"


# -- Reproduce actual Project #34 misassignment --
# This mirrors the ACTUAL task board where requirements were assigned
# to the WRONG agent (as seen on the monitoring page screenshot).
PROJECT_NAME = "个人博客系统"
REQUIREMENT = "开发一个个人博客系统，包含文章发布与编辑、Markdown 支持、标签分类、文章列表和详情页"

REQUIREMENTS = [
    {"id": "req-149", "content": "博客首页，展示文章列表，支持标签分类筛选"},
    {"id": "req-150", "content": "文章详情页，支持Markdown格式渲染"},
    {"id": "req-151", "content": "文章发布与编辑功能，支持Markdown编辑器"},
    {"id": "req-152", "content": "标签管理系统，支持创建、分类和关联文章"},
    {"id": "req-153", "content": "数据存储功能，保存文章和标签信息"},
    {"id": "req-154", "content": "博客管理后台，统一管理文章和标签"},
]

# Agent configs (same as actual Project #34)
AGENTS = {
    "agent-frontend-001": {"role": "前端开发工程师", "url": "http://localhost:8001"},
    "agent-backend-002": {"role": "后端开发工程师", "url": "http://localhost:8002"},
}

# WRONG assignment (what actually happened in Project #34 container):
# Frontend got "数据存储" (should be backend)
# Backend got "文章详情页" (should be frontend)
AGENT_REQS = {
    "agent-frontend-001": ["req-149", "req-151", "req-153"],  # 首页, 发布编辑, 数据存储(!)
    "agent-backend-002": ["req-150", "req-152", "req-154"],   # 详情页(!), 标签管理, 管理后台(!)
}


def build_project_summary() -> str:
    """Simulate ProjectTaskBoard.to_summary()."""
    lines = [f"# 项目任务板: {PROJECT_NAME}", ""]
    lines.append("## 验收标准")
    lines.append(f"- 描述: {REQUIREMENT[:200]}")
    lines.append("")
    lines.append("## 总体进度")
    lines.append(f"- 全局任务数: {len(REQUIREMENTS)}")
    lines.append(f"- 参与 Agent 数: {len(AGENTS)}")
    lines.append("")
    lines.append("## 全局任务")
    for req in REQUIREMENTS:
        lines.append(f"  - [{req['id']}] {req['content']}")
    lines.append("")
    return "\n".join(lines)


def build_planning_prompt(
    agent_id: str,
    project_summary: str,
) -> str:
    """Build Round 1 planning prompt for an agent."""
    cfg = AGENTS[agent_id]
    req_ids = AGENT_REQS.get(agent_id, [])
    req_map = {r["id"]: r for r in REQUIREMENTS}

    req_parts = []
    for rid in req_ids:
        r = req_map.get(rid)
        if r:
            req_parts.append(f"- [{rid}] {r['content']}")

    team_lines = []
    for aid, acfg in AGENTS.items():
        if aid != agent_id:
            team_lines.append(f"- {acfg['role']} ({aid}): {acfg['url']}")

    prompt = (
        "## Planning Phase\n\n"
        "You are creating an execution plan. Do NOT write any code yet.\n\n"
        f"## Project Task Board\n\n{project_summary}\n\n"
        f"## Your Role: {cfg['role']}\n\n"
        f"## Your Assigned Requirements\n\n"
        + "\n".join(req_parts)
        + "\n\n"
        "## Team Members (A2A Endpoints)\n\n"
        + "\n".join(team_lines)
        + "\n\n"
        "## Shared Directory\n\n"
        "- `/workspace/shared/contracts/` — API schemas and interface agreements\n"
        "- `/workspace/shared/messages/` — notes to other agents\n\n"
    )

    prompt += (
        '## Output Format\n\n'
        'Output EXACTLY this JSON block:\n'
        '```json\n'
        '{\n'
        '  "subtasks": [\n'
        '    {"id": "sub-1", "description": "...", "files": ["path/to/file"]},\n'
        '    {"id": "sub-2", "description": "...", "depends_on": ["sub-1"], "files": ["..."]}\n'
        '  ],\n'
        '  "dependencies_on_others": [\n'
        '    {"agent": "agent-id", "what": "API schema", "blocking": false}\n'
        '  ],\n'
        '  "estimated_files": ["src/models.py", "src/api.py"]\n'
        '}\n'
        '```\n\n'
        'Rules:\n'
        '- Only plan what is assigned to you\n'
        '- Be specific about files you will create/modify\n'
        '- Declare dependencies on other agents if any\n'
    )
    return prompt


def build_revision_prompt(
    agent_id: str,
    project_summary: str,
    own_plan: dict,
    other_plans: dict[str, dict],
) -> str:
    """Build Round 2 revision prompt."""
    cfg = AGENTS[agent_id]
    req_ids = AGENT_REQS.get(agent_id, [])
    req_map = {r["id"]: r for r in REQUIREMENTS}

    req_parts = []
    for rid in req_ids:
        r = req_map.get(rid)
        if r:
            req_parts.append(f"- [{rid}] {r['content']}")

    team_lines = []
    for aid, acfg in AGENTS.items():
        if aid != agent_id:
            team_lines.append(f"- {acfg['role']} ({aid}): {acfg['url']}")

    prompt = (
        "## Planning Phase\n\n"
        "You are creating an execution plan. Do NOT write any code yet.\n\n"
        f"## Project Task Board\n\n{project_summary}\n\n"
        f"## Your Role: {cfg['role']}\n\n"
        f"## Your Assigned Requirements\n\n"
        + "\n".join(req_parts)
        + "\n\n"
        "## Team Members (A2A Endpoints)\n\n"
        + "\n".join(team_lines)
        + "\n\n"
    )

    # Own draft (full JSON)
    own_json = json.dumps(own_plan, indent=2, ensure_ascii=False)[:3000]

    # Others' plans (summary)
    others_text = ""
    for aid, plan in other_plans.items():
        if aid == agent_id:
            continue
        acfg = AGENTS.get(aid, {})
        role = acfg.get("role", aid)
        subtasks = plan.get("subtasks", [])
        files = plan.get("estimated_files", [])
        lines = [f"### {role}"]
        for st in subtasks:
            f_list = ", ".join(st.get("files", []))
            lines.append(
                f"  - {st.get('description', '')[:120]}"
                + (f" [{f_list}]" if f_list else "")
            )
        if files:
            lines.append(f"  Files: {', '.join(files)}")
        lines.append("")
        others_text += "\n".join(lines)

    prompt += (
        "## Round 2: Plan Negotiation\n\n"
        "You already created a draft plan. Now review your "
        "teammates' plans and revise yours to avoid conflicts.\n\n"
        "### Your Draft Plan\n\n"
        f"```json\n{own_json}\n```\n\n"
        "### Other Agents' Plans\n\n"
        + others_text + "\n"
        "### Revision Guidelines\n\n"
        "1. **No file conflicts**: If another agent plans to "
        "create/modify the same file, coordinate — one of you "
        "should own that file.\n"
        "2. **API contracts**: If you depend on another agent's "
        "output (API, data schema, shared component), explicitly "
        "declare the interface in `dependencies_on_others`.\n"
        "3. **Tech stack alignment**: Ensure your approach is "
        "compatible with your teammates' (e.g., if frontend "
        "expects REST API, backend should provide REST, not "
        "GraphQL).\n"
        "4. **Stay in your lane**: Only plan tasks that match "
        "your role. If a task was assigned to you but clearly "
        "belongs to another role, note it in "
        "`dependencies_on_others` instead of implementing it "
        "yourself.\n\n"
        '## Output Format\n\n'
        'Output EXACTLY this JSON block:\n'
        '```json\n'
        '{\n'
        '  "subtasks": [\n'
        '    {"id": "sub-1", "description": "...", "files": ["path/to/file"]},\n'
        '    {"id": "sub-2", "description": "...", "depends_on": ["sub-1"], "files": ["..."]}\n'
        '  ],\n'
        '  "dependencies_on_others": [\n'
        '    {"agent": "agent-id", "what": "API schema", "blocking": false}\n'
        '  ],\n'
        '  "estimated_files": ["src/models.py", "src/api.py"]\n'
        '}\n'
        '```\n\n'
        'Rules:\n'
        '- Only plan what is assigned to you\n'
        '- Be specific about files you will create/modify\n'
        '- Declare dependencies on other agents if any\n'
    )
    return prompt


def parse_plan(output: str) -> dict:
    """Extract JSON from LLM response."""
    # Try ```json block
    m = re.search(r"```json\s*([\s\S]*?)\s*```", output)
    if m:
        try:
            return json.loads(m.group(1))
        except json.JSONDecodeError:
            pass
    # Try raw JSON
    m = re.search(r"\{[\s\S]*\"subtasks\"[\s\S]*\}", output)
    if m:
        try:
            return json.loads(m.group(0))
        except json.JSONDecodeError:
            pass
    return {"subtasks": [], "dependencies_on_others": [], "estimated_files": []}


def print_plan(agent_id: str, plan: dict, label: str = ""):
    """Pretty-print a plan."""
    cfg = AGENTS[agent_id]
    tag = f" ({label})" if label else ""
    print(f"\n{'='*60}")
    print(f"  {cfg['role']} [{agent_id}]{tag}")
    print(f"{'='*60}")

    subtasks = plan.get("subtasks", [])
    print(f"  Subtasks ({len(subtasks)}):")
    for st in subtasks:
        files = ", ".join(st.get("files", []))
        deps = st.get("depends_on", [])
        dep_str = f" (depends: {', '.join(deps)})" if deps else ""
        print(f"    [{st.get('id','?')}] {st.get('description','')[:80]}")
        if files:
            print(f"         files: {files}")
        if dep_str:
            print(f"         {dep_str}")

    est_files = plan.get("estimated_files", [])
    if est_files:
        print(f"  Estimated files: {', '.join(est_files)}")

    cross_deps = plan.get("dependencies_on_others", [])
    if cross_deps:
        print(f"  Cross-agent dependencies:")
        for d in cross_deps:
            blocking = " [BLOCKING]" if d.get("blocking") else ""
            print(f"    → {d.get('agent','?')}: {d.get('what','')}{blocking}")


def find_file_conflicts(plans: dict[str, dict]) -> list[str]:
    """Detect file conflicts between agents."""
    file_owners: dict[str, list[str]] = {}
    for aid, plan in plans.items():
        files = set()
        for st in plan.get("subtasks", []):
            files.update(st.get("files", []))
        files.update(plan.get("estimated_files", []))
        for f in files:
            file_owners.setdefault(f, []).append(AGENTS[aid]["role"])

    conflicts = []
    for f, owners in file_owners.items():
        if len(owners) > 1:
            conflicts.append(f"{f} → {', '.join(owners)}")
    return conflicts


async def call_llm(prompt: str) -> str:
    """Call LLM and return text response."""
    import anthropic
    client = anthropic.AsyncAnthropic(base_url=BASE_URL, api_key=API_KEY)
    response = await asyncio.wait_for(
        client.messages.create(
            model=MODEL,
            max_tokens=4096,
            thinking={"type": "disabled"},
            messages=[{"role": "user", "content": prompt}],
        ),
        timeout=60,
    )
    return " ".join(
        b.text for b in response.content if b.type == "text"
    )


async def main():
    project_summary = build_project_summary()

    print("=" * 60)
    print(f"  Two-Round Planning Negotiation Test")
    print(f"  Project: {PROJECT_NAME}")
    print(f"  Requirements: {len(REQUIREMENTS)}")
    print(f"  Agents: {len(AGENT_REQS)}")
    print("=" * 60)

    # ══════════════════════════════════════════════════════════
    # Round 1: Independent Draft
    # ══════════════════════════════════════════════════════════
    print("\n" + "▓" * 60)
    print("  ROUND 1: Independent Draft Plans")
    print("▓" * 60)

    draft_plans: dict[str, dict] = {}
    draft_coros = {}
    for agent_id in AGENT_REQS:
        prompt = build_planning_prompt(agent_id, project_summary)
        draft_coros[agent_id] = call_llm(prompt)

    results = await asyncio.gather(
        *[draft_coros[aid] for aid in AGENT_REQS],
        return_exceptions=True,
    )

    for agent_id, result in zip(AGENT_REQS, results):
        if isinstance(result, Exception):
            print(f"\n[FAIL] {agent_id}: {result}")
            continue
        plan = parse_plan(result)
        draft_plans[agent_id] = plan
        print_plan(agent_id, plan, "DRAFT")

    # Check file conflicts in drafts
    conflicts = find_file_conflicts(draft_plans)
    print(f"\n{'─'*60}")
    if conflicts:
        print(f"  ⚠️  File conflicts detected in drafts ({len(conflicts)}):")
        for c in conflicts:
            print(f"    • {c}")
    else:
        print("  ✅ No file conflicts in drafts")
    print(f"{'─'*60}")

    if len(draft_plans) <= 1:
        print("\nOnly one agent drafted. Skipping Round 2.")
        return

    # ══════════════════════════════════════════════════════════
    # Round 2: Negotiation + Revision
    # ══════════════════════════════════════════════════════════
    print("\n" + "▓" * 60)
    print("  ROUND 2: Negotiation (seeing teammates' plans)")
    print("▓" * 60)

    revised_plans: dict[str, dict] = {}
    rev_coros = {}
    for agent_id in draft_plans:
        prompt = build_revision_prompt(
            agent_id, project_summary,
            draft_plans[agent_id], draft_plans,
        )
        rev_coros[agent_id] = call_llm(prompt)

    results2 = await asyncio.gather(
        *[rev_coros[aid] for aid in draft_plans],
        return_exceptions=True,
    )

    for agent_id, result in zip(draft_plans, results2):
        if isinstance(result, Exception):
            print(f"\n[FAIL] {agent_id}: {result}")
            revised_plans[agent_id] = draft_plans[agent_id]
            continue
        plan = parse_plan(result)
        revised_plans[agent_id] = plan
        print_plan(agent_id, plan, "REVISED")

    # Check file conflicts after revision
    conflicts2 = find_file_conflicts(revised_plans)
    print(f"\n{'─'*60}")
    if conflicts2:
        print(f"  ⚠️  File conflicts after revision ({len(conflicts2)}):")
        for c in conflicts2:
            print(f"    • {c}")
    else:
        print("  ✅ No file conflicts after revision")
    print(f"{'─'*60}")

    # ══════════════════════════════════════════════════════════
    # Comparison: Draft vs Revised
    # ══════════════════════════════════════════════════════════
    print("\n" + "▓" * 60)
    print("  COMPARISON: Draft → Revised")
    print("▓" * 60)

    for agent_id in draft_plans:
        cfg = AGENTS[agent_id]
        draft = draft_plans[agent_id]
        revised = revised_plans.get(agent_id, draft)

        draft_files = set()
        for st in draft.get("subtasks", []):
            draft_files.update(st.get("files", []))
        draft_files.update(draft.get("estimated_files", []))

        rev_files = set()
        for st in revised.get("subtasks", []):
            rev_files.update(st.get("files", []))
        rev_files.update(revised.get("estimated_files", []))

        added = rev_files - draft_files
        removed = draft_files - rev_files

        draft_deps = len(draft.get("dependencies_on_others", []))
        rev_deps = len(revised.get("dependencies_on_others", []))

        print(f"\n  {cfg['role']}:")
        print(f"    Subtasks: {len(draft.get('subtasks',[]))} → {len(revised.get('subtasks',[]))}")
        print(f"    Files: {len(draft_files)} → {len(rev_files)}")
        if added:
            print(f"    + Added: {', '.join(added)}")
        if removed:
            print(f"    - Removed: {', '.join(removed)}")
        print(f"    Cross-deps: {draft_deps} → {rev_deps}")

    # Summary
    print(f"\n{'═'*60}")
    print("  SUMMARY")
    print(f"{'═'*60}")
    print(f"  Conflicts: {len(conflicts)} (draft) → {len(conflicts2)} (revised)")
    total_draft_deps = sum(len(p.get("dependencies_on_others", [])) for p in draft_plans.values())
    total_rev_deps = sum(len(p.get("dependencies_on_others", [])) for p in revised_plans.values())
    print(f"  Cross-agent deps: {total_draft_deps} (draft) → {total_rev_deps} (revised)")
    print(f"  Negotiation {'IMPROVED' if len(conflicts2) < len(conflicts) or total_rev_deps > total_draft_deps else 'SAME/MIXED'} the plans")


if __name__ == "__main__":
    asyncio.run(main())
