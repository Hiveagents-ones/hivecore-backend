# Fix Round Plan Review Design

## Problem

v42.52 round 8e7098af: R1=88%, R2=33% (regression), R3=52% (regression).
Fix rounds consistently destroy passing requirements while fixing failed ones.

Root causes identified:
1. **api_contracts too sparse** — 26-requirement project generated only 1 contract. Fixed: prompt now mandates exhaustive contracts.
2. **LLM context truncated** — 13 places truncated plan/contract/requirement data fed to LLM decision-making. Fixed: all harmful truncations removed.
3. **Fix round prompt lacks protection** — agents don't see which requirements passed. Fixed: `_passed_reqs` injected into plan prompt.
4. **No pre-execution review** — agents execute plans without any sanity check, causing regressions discovered only after acceptance.

This spec addresses item 4: adding a pre-execution review between plan generation and execution.

## Solution: Round 4.5a + 4.5b

Insert two steps between existing Round 4 (plan generation) and Round 5 (fine-grained deps):

```
Round 4: Agent Plan (subtask generation) -- unchanged
  |
  v
Round 4.5a: Fast Reject (LLM, max 3 rounds)
  Checks: file boundary violations, interface signature changes, tech stack swaps
  |
  v
Round 4.5b: Contracts Auto-Validation (code, 0 LLM calls)
  Checks: plan files vs api_contracts, annotates warnings on subtasks
  |
  v
Round 5: Fine-grained deps -- unchanged
```

### Round 4.5a: Fast Reject

**When:** After all agent plans are collected and cleaned (after the existing retry/orphan rescue), before R5.5/R5.

**Input:**
- `agent_plans_data` — all agent plans with subtasks and files
- `consensus` — repos, api_contracts, shared_env
- `config_map` — agent role and repo assignments
- `_passed_reqs` — list of requirement IDs that passed in the previous round (fix rounds only)

**LLM prompt checks exactly 3 categories:**
1. File boundary: does any agent modify files outside its assigned repos?
2. Interface breaking: does any plan change a function/API path listed in api_contracts?
3. Tech stack swap: does any plan introduce a framework not in the consensus repos definition?

**Output:** `{"pass": true}` or `{"pass": false, "fatal": [...]}`

**On failure:**
- Send `fatal` list + relevant api_contracts entries back to the failing agent(s)
- Agent revises plan (same `_agent_plan` function, with fatal feedback appended to prompt)
- Re-check. No hard round limit, but expected to converge in 1-2 rounds given full context.
- If 3 rounds fail: log warning, proceed with execution anyway (acceptance is the final safety net).

**Cost:** ~1 LLM call per round (~80-100s with qwen3.5-plus). Expected: 1 round (pass) for most cases.

### Round 4.5b: Contracts Auto-Validation

**When:** Immediately after 4.5a passes. Pure code, no LLM.

**Logic:**
```
For each agent's plan:
  For each subtask:
    For each file in subtask.files:
      1. Check file belongs to agent's repos → if not, remove from files list
      2. Match file against api_contracts:
         - Route files (*/routes/*, */controllers/*) → check if file defines a contract endpoint
         - API client files (*/api/*, */services/*) → check if file consumes a contract endpoint
         - If match found → append warning to subtask._contract_warnings
```

**Output:** Modified plans with `_contract_warnings` annotations. No rejections.

### Contract Warnings in Execution

When orchestrator pushes subtasks to agents via A2A, append `_contract_warnings` to the task context:

```
## Your Task
[subtask description]

## Files
[file list]

## Interface Constraints
- src/routes/api.ts serves GET /api/apps (consumed by frontend) — preserve path and response schema
- src/routes/api.ts serves GET /api/download/:id (consumed by frontend) — preserve path and response schema
```

The agent sees the constraint and naturally avoids breaking the interface. No prohibition, just awareness.

## Implementation Location

All changes in `orchestration/container_orchestrator.py`, method `_run_consensus()`.

Insert point: after the existing "Retry dropped plans" section (line ~8990) and before "Round 5: Fine-grained cross-agent dependencies" (line ~9542).

## Success Criteria

- R1→R2 regression rate drops (currently 88%→33%, target: R2 >= R1 or within 10%)
- Fast reject catches destructive plans in test (Express→NestJS rewrite would be caught)
- Contract warnings appear in agent execution logs
- No increase in consensus time beyond ~2 minutes (1 LLM call for 4.5a)

## Not In Scope

- Full plan-review-execute loop with iterative detail review (tested in v1/v2, doesn't converge reliably)
- Agent plan mode via Claude Code CLI (not supported in non-interactive mode)
- AST-level interface extraction from delivered code (future optimization)
