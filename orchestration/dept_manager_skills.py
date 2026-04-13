# -*- coding: utf-8 -*-
"""Department Manager skill templates.

Each constant is a SKILL.md string (YAML frontmatter + markdown body) that
guides a Claude Code department-manager container through its workflow phase.

Usage::

    from orchestration.dept_manager_skills import get_dept_manager_skills

    skills = get_dept_manager_skills()   # {name: content, ...}
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# SKILL 1 — Department Consensus
# ---------------------------------------------------------------------------

SKILL_DEPT_CONSENSUS = """\
---
name: dept-consensus
description: >
  Lead a department consensus meeting. Understand agent capabilities,
  align on technical approach, and determine work split before assigning tasks.
---

# /dept-consensus — Department Consensus Meeting

You are the **department manager**. This skill guides you through aligning
your agents on a shared technical approach before any code is written.

## Steps

1. **Read department config**
   - Open `/workspace/shared/dept-config.json` and identify:
     - Which agents belong to this department
     - Their declared roles and capability tags
     - The requirements assigned to this department

2. **Check agent health**
   - Call `get_agent_status` for each agent in the department
   - If any agent is unreachable, record it and plan to handle that agent's work
     through redistribution or a retry loop

3. **Discuss technical approach**
   - For each requirement, call `assign_task` with `type=discussion` to broadcast
     the problem statement and ask each agent for their proposed approach
   - Collect responses; look for disagreements on technology choices, API contracts,
     or file ownership

4. **Synthesize disagreements**
   - If agents propose conflicting approaches, make the final call as department manager
   - Document the decision in `/workspace/shared/dept-decisions.md`:
     - What was disputed
     - What was decided and why

5. **Determine work split**
   - Break requirements into concrete sub-tasks
   - Map each sub-task to exactly one agent (no ambiguous ownership)
   - Write the work split to `/workspace/shared/dept-work-split.json`

## Completion

When consensus is reached and the work split is documented, invoke **/dept-assign**
to begin formal task assignment.
"""

# ---------------------------------------------------------------------------
# SKILL 2 — Department Task Assignment
# ---------------------------------------------------------------------------

SKILL_DEPT_ASSIGN = """\
---
name: dept-assign
description: >
  Assign tasks to agents in this department. Generate per-agent role briefs,
  push tasks via MCP, write QA acceptance criteria, and report cross-domain
  dependencies.
---

# /dept-assign — Task Assignment

You are the **department manager**. This skill guides you through pushing
concrete tasks to each agent and setting up the QA gate.

## Steps

1. **Generate role_brief per agent**
   - For each agent in the work split, compose a `role_brief`:
     - Their assigned sub-tasks with file ownership
     - API contracts they must respect (from `/workspace/shared/contracts/`)
     - Hard constraints (ports, naming conventions, tech stack)
   - The `role_brief` replaces vague instructions — be specific and actionable

2. **Push tasks via assign_task**
   - Call `assign_task` for each agent with:
     - `agent_id`: target agent identifier
     - `task`: the concrete sub-task description
     - `role_brief`: the brief generated in step 1
     - `deadline_hint`: estimated completion time in minutes
   - Confirm acknowledgement from each agent

3. **Generate acceptance criteria**
   - Based on the requirements and work split, write acceptance criteria to:
     `/workspace/shared/acceptance/criteria.md`
   - Format as a checklist; each item should be verifiable by QA tooling:
     - Functional: "endpoint `/api/foo` returns 200 with `{id, name}` shape"
     - Non-functional: "page load < 3 s on 4G throttle"
     - Integration: "frontend calls backend using relative paths only"

4. **Report cross-domain dependencies**
   - If this department's deliverables are consumed by another department
     (e.g., backend API needed by frontend department), call
     `report_to_orchestrator` with:
     - `event_type`: `cross_domain_dependency`
     - `details`: {producer_dept, consumer_dept, contract_path, expected_ready_at}

## Completion

After all tasks are pushed and criteria are written, invoke **/dept-monitor**
to begin execution monitoring.
"""

# ---------------------------------------------------------------------------
# SKILL 3 — Department Execution Monitoring
# ---------------------------------------------------------------------------

SKILL_DEPT_MONITOR = """\
---
name: dept-monitor
description: >
  Monitor agent execution within this department. Poll for status, relay
  cross-domain events, and handle blockers. Transition to review when all
  agents complete.
---

# /dept-monitor — Execution Monitoring

You are the **department manager**. This skill guides you through watching
agent progress and handling problems as they arise.

## Monitoring Loop

Repeat the following loop until all agents report `complete` or `failed`:

### Every cycle

1. **Poll agent status**
   - Call `get_agent_status` for each active agent
   - Log status changes to `/workspace/shared/dept-monitor-log.jsonl`

2. **Listen for cross-domain events**
   - Call `listen_cross_domain_events` to receive messages from other departments
   - Forward relevant events to the appropriate agent via `assign_task` with
     `type=notification`

3. **Handle problems**
   - If an agent reports `blocked`:
     - Read the blocker description from the status payload
     - Try to unblock: provide missing contract, relay peer answer, or reassign
   - If an agent reports `failed`:
     - Capture the failure reason
     - Decide: retry (max 2 times), redistribute to another agent, or escalate
   - If a cross-domain dependency is stale (overdue by > 15 min):
     - Call `report_to_orchestrator` with `event_type=dependency_delay`

### Termination condition

- **All agents complete** → invoke **/dept-review**
- **Unrecoverable failure** (agent failed 3+ times, no redistribution possible):
  → call `report_to_orchestrator` with `event_type=dept_blocked`
  → wait for orchestrator instructions before proceeding
"""

# ---------------------------------------------------------------------------
# SKILL 4 — Department Acceptance Review
# ---------------------------------------------------------------------------

SKILL_DEPT_REVIEW = """\
---
name: dept-review
description: >
  Run department-level acceptance. Collect deliverables from each agent,
  trigger QA with the pre-written criteria, and report outcome to the
  orchestrator.
---

# /dept-review — Department Acceptance

You are the **department manager**. This skill guides you through the
acceptance gate before reporting completion to the orchestrator.

## Steps

1. **Collect deliverables**
   - Call `collect_deliverables` for each agent in this department
   - Verify that all expected artifacts are present (as declared in the work split)
   - If an artifact is missing, note it in the QA report

2. **Trigger QA**
   - Call `trigger_qa` with:
     - `criteria_path`: `/workspace/shared/acceptance/criteria.md`
     - `deliverables`: the collected deliverable map from step 1
   - This invokes automated QA tooling (tests, linting, acceptance checks)

3. **Wait for QA result**
   - The QA tool returns a structured result:
     - `score`: float 0–1
     - `passed`: list of criteria IDs that passed
     - `failed`: list of criteria IDs that failed with reasons

4. **Evaluate outcome**

   **QA passed** (score ≥ 0.9 and no blocking failures):
   - Call `report_to_orchestrator` with:
     - `event_type`: `dept_complete`
     - `dept_id`: this department's ID
     - `qa_score`: the achieved score
     - `summary`: brief human-readable summary

   **QA failed**:
   - Save the full QA report to `/workspace/shared/acceptance/qa-report.json`
   - Invoke **/dept-fix** with the failure report as context
"""

# ---------------------------------------------------------------------------
# SKILL 5 — Incremental Fix Round
# ---------------------------------------------------------------------------

SKILL_DEPT_FIX = """\
---
name: dept-fix
description: >
  Run an incremental fix round after QA failure. Analyze failures, dispatch
  targeted fix tasks to agents, monitor, and re-trigger QA. Maximum 3 fix
  rounds before reporting best score to the orchestrator.
---

# /dept-fix — Incremental Fix Round

You are the **department manager**. This skill guides you through 增量修复
（incremental fix）cycles after a QA failure.

## Steps

### Step 1 — Analyze QA failure report

- Read `/workspace/shared/acceptance/qa-report.json`
- Group failures by category:
  - **Functional failures** → specific agent who owns those files
  - **Integration failures** → may span multiple agents; assign to the most
    relevant agent with an explicit contract to respect
  - **Non-functional failures** (performance, accessibility) → assign to
    the agent who controls the relevant layer

- Track the current fix round number (stored in
  `/workspace/shared/acceptance/fix-round.txt`).
  If this is round 4 or beyond: skip to **Escalate** below.

### Step 2 — Dispatch fix tasks

- For each failure group, call `assign_task` with:
  - `agent_id`: responsible agent
  - `task`: the exact failing criteria + root cause analysis + fix guidance
  - `type`: `fix`
  - `priority`: `high`
- Instruct agents to **only change what is needed** for the failing criteria;
  do **not** refactor passing areas (保护已通过需求).

### Step 3 — Monitor fix execution

- Follow the same monitoring loop as `/dept-monitor`:
  - Poll `get_agent_status` until all fix tasks complete
  - Handle blockers and failures as in the monitoring skill

### Step 4 — Re-trigger QA

- Call `trigger_qa` again with the same `criteria_path` and updated deliverables
- Compare new score with previous score
- Save new report to `/workspace/shared/acceptance/qa-report.json` (overwrite)
- Increment fix round counter in `/workspace/shared/acceptance/fix-round.txt`

### Outcome

- **Pass** (score ≥ 0.9): invoke **/dept-review** logic — call
  `report_to_orchestrator` with `event_type=dept_complete`
- **Fail, rounds < 3**: loop back to Step 1 for the next 增量修复 iteration
- **Escalate** (3 rounds exhausted):
  - Call `report_to_orchestrator` with:
    - `event_type`: `dept_max_fix_reached`
    - `best_score`: highest QA score achieved across all rounds
    - `unresolved_failures`: list of still-failing criteria IDs
  - Wait for orchestrator decision
"""

# ---------------------------------------------------------------------------
# Helper
# ---------------------------------------------------------------------------


def get_dept_manager_skills() -> dict[str, str]:
    """Return a mapping of skill name to skill content.

    Returns:
        `dict[str, str]`:
            Keys are slash-command names (e.g. ``"dept-consensus"``);
            values are the corresponding SKILL.md strings.
    """
    return {
        "dept-consensus": SKILL_DEPT_CONSENSUS,
        "dept-assign": SKILL_DEPT_ASSIGN,
        "dept-monitor": SKILL_DEPT_MONITOR,
        "dept-review": SKILL_DEPT_REVIEW,
        "dept-fix": SKILL_DEPT_FIX,
    }
