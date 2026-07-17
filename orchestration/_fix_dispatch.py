"""Minimal, owner-scoped fix dispatch (layer ②).

Given the defects produced by :mod:`orchestration._defect_triage`, build
one fix task per defect assigned *only* to the owning agent.  Agents
that own no defect receive an explicit "do not touch anything, keep your
service alive" task instead of a vague repair instruction — this is what
stops healthy-code agents from refactoring during a fix round.

Cross-boundary work is handled cooperatively: a fix task tells the owner
that if the fix genuinely needs another agent, it should *declare* that
in its delivery notes (a ``需要 @agent 配合：...`` line) rather than
reaching into another repo.  :func:`parse_collaboration_requests` turns
those declarations into concrete sub-tasks for the named agent.
"""

from __future__ import annotations

import logging
import re

logger = logging.getLogger(__name__)

_COLLAB_RE = re.compile(
    r"需要\s*@?\s*([A-Za-z0-9_\-]+)\s*(?:配合|协助|帮忙|支持)"
    r"\s*[:：]?\s*(.+)",
)

SILENT_TASK_TEXT = (
    "本轮你负责的代码没有被判定为任何缺陷的根因。\n\n"
    "**本轮不要修改任何代码**：不要重构、不要重排 import、不要"
    "\"顺手优化\"、不要动配置。你的唯一职责是**保持你的服务持续存活**"
    "（如果它在运行）。\n\n"
    "如果其他 agent 在交付说明中声明需要你配合，你会收到一个明确的"
    "子任务；在收到之前，保持现状。"
)


def build_defect_fix_instruction(defect) -> str:
    """Render a single defect into a scoped fix instruction.

    Args:
        defect (`orchestration._defect_triage.Defect`):
            The defect to describe.

    Returns:
        `str`:
            Fix instruction text with root cause, affected requirements
            and an explicit change-scope constraint.
    """
    files_line = ", ".join(defect.files) if defect.files else "(见根因描述)"
    affected = (
        ", ".join(defect.affected_req_ids)
        if defect.affected_req_ids else "(无直接关联需求)"
    )
    scope_paths = defect.file_paths()
    scope_desc = (
        "、".join(scope_paths) + " 及其所在目录"
        if scope_paths else "根因所在文件及同目录"
    )
    hint = f"\n\n诊断建议：{defect.fix_hint}" if defect.fix_hint else ""
    return (
        f"[缺陷修复] 根因：{defect.root_cause}\n\n"
        f"根因文件：{files_line}\n"
        f"受此缺陷连坐的失败需求：{affected}{hint}\n\n"
        "修复范围（硬约束）：\n"
        f"- 只允许修改：{scope_desc}\n"
        "- **禁止**重构、重排 import、移动代码、修改与本缺陷无关的模块\n"
        "- 修改共享文件（路由/配置/DB）时确保已通过的需求行为不变\n"
        "- 修改后必须重启服务并用 curl 验证\n"
        "- 如果修复确实需要其他 agent 配合，在交付说明中写一行"
        "`需要 @<agent_id> 配合：<要做的事>`，不要直接改对方仓库的代码"
    )


def build_fix_dispatch(
    defects,
    all_agent_ids,
    scaffold_nodes=None,
) -> tuple[list[dict], dict[str, list[str]]]:
    """Build fix-graph nodes from defects with minimal assignment.

    Each defect with a resolved owner becomes a node assigned to that
    owner.  Defects without an owner are left unassigned (consensus
    decides).  Every agent that owns no defect gets a silent-keepalive
    node.

    Args:
        defects (`list`):
            Triaged defects.
        all_agent_ids (`list[str]`):
            Every non-MCP agent id in the round.
        scaffold_nodes (`list[dict] | None`, optional):
            Scaffold nodes to preserve verbatim at the front of the
            graph.

    Returns:
        `tuple[list[dict], dict[str, list[str]]]`:
            ``(nodes, node_dependencies)`` in the shape consumed by the
            fix-round executor.
    """
    nodes: list[dict] = list(scaffold_nodes or [])
    scaffold_ids = [
        n.get("node_id", "") for n in (scaffold_nodes or [])
    ]
    owners_with_work: set[str] = set()

    for i, defect in enumerate(defects or []):
        node_id = f"fix-defect-{i}"
        assigned = [defect.owner_agent] if defect.owner_agent else []
        if defect.owner_agent:
            owners_with_work.add(defect.owner_agent)
        nodes.append(
            {
                "node_id": node_id,
                "requirement": build_defect_fix_instruction(defect),
                "assigned_agent_ids": assigned,
                "metadata": {
                    "agent_name": "fix",
                    "defect_index": i,
                    "defect_files": defect.file_paths(),
                    "affected_req_ids": list(defect.affected_req_ids),
                },
            },
        )

    # Agents that own no defect this round → explicit keep-alive.
    for aid in all_agent_ids or []:
        if aid in owners_with_work:
            continue
        nodes.append(
            {
                "node_id": f"fix-keepalive-{aid}",
                "requirement": SILENT_TASK_TEXT,
                "assigned_agent_ids": [aid],
                "metadata": {"agent_name": "fix", "keepalive": True},
            },
        )

    # Dependencies: every fix node depends on scaffold (if present).
    deps: dict[str, list[str]] = {}
    if scaffold_ids:
        for n in nodes:
            nid = n.get("node_id", "")
            if nid and nid not in scaffold_ids:
                deps[nid] = list(scaffold_ids)
    return nodes, deps


def parse_collaboration_requests(delivery_text: str) -> list[dict]:
    """Extract ``需要 @agent 配合：...`` declarations from delivery notes.

    Args:
        delivery_text (`str`):
            Free-text delivery notes produced by a fix-owner agent.

    Returns:
        `list[dict]`:
            ``{"to_agent", "task"}`` dicts, one per declaration.
    """
    out: list[dict] = []
    if not delivery_text:
        return out
    for line in delivery_text.splitlines():
        m = _COLLAB_RE.search(line.strip())
        if not m:
            continue
        to_agent = m.group(1).strip()
        task = m.group(2).strip().lstrip("：: ").strip()
        if to_agent and task:
            out.append({"to_agent": to_agent, "task": task})
    return out
