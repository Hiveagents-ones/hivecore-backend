# P0-P4 Production Closure E2E Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Prove the production P0-P4 execution framework end to end, fix any defects found, and finish with all Project 800 user-facing pages rendering correctly.

**Architecture:** One controller owns every production mutation. Three parallel observers cover browser behavior, backend/runtime state, and cross-layer evidence. The campaign advances through deterministic User Gate, ScheduledRound, and world-state acceptance gates; a failed gate enters an evidence-preserving diagnose/fix/redeploy/retest loop before the next phase starts.

**Tech Stack:** React/Vite, Playwright, Django/DRF, Celery Beat, Redis/SSE, ECI orchestrator and sidecars, PostgreSQL, OSS bundles.

## Global Constraints

- Production target is `https://bit.yisuitec.com`, Project 800「拾光咖啡」.
- Initial backend commit is `eee38699`; initial production bundle is `eee38699-34b1862`.
- Only the controller may start/cancel rounds, approve a User Gate, or create/pause/delete a schedule.
- Observer agents are read-only unless the controller sends an explicit one-action instruction.
- Do not delete a failed container before backend and analysis agents finish evidence capture.
- Before editing any project call site, locate the exact definition and signature with `rg`/Read.
- Any bug fix must add a regression test, pass focused tests, deploy, and be reverified through the same production path.
- Phase B starts only after Phase A passes; Phase C starts only after Phase B passes.
- Completion requires the main project page, replay, worktree, files, delivery/schedule surfaces, and produced site to render without user-visible raw Agent IDs, duplicate components, console errors, or broken navigation.

---

### Task 1: Establish the controller ledger and observer team

**Files:**
- Reference: `docs/superpowers/specs/2026-07-28-p0-p4-production-closure-e2e-design.md`
- Reference: `frontend/src/App.tsx:131-161`
- Reference: `frontend/src/api/scheduledRounds.ts:15-104`

**Interfaces:**
- Consumes: production Project 800 and current BundleRelease state.
- Produces: one controller timeline with observer ownership and immutable baseline identifiers.

- [ ] **Step 1: Spawn three focused observer agents**

Spawn `frontend_monitor`, `backend_monitor`, and `evidence_analyst`. Give each agent one domain, read-only constraints, evidence format, and the exact Project 800 scope.

- [ ] **Step 2: Verify production baseline**

Run read-only checks for backend Git HEAD, current production BundleRelease, service health, Project 800 latest round/status, active rounds, wallet headroom, and existing ScheduledRound rows.

Expected: backend HEAD `eee38699`; production bundle `eee38699-34b1862`; all required services active; no active Project 800 round; enough wallet headroom to finish one round.

- [ ] **Step 3: Create the evidence ledger**

Record timestamps in CST, round ID, bundle, page URL, screenshot path, API/DB evidence, container evidence, and verdict for every transition. The controller must serialize all write actions in this ledger.

### Task 2: Prepare login and capture the browser baseline

**Files:**
- Reference: `.agents/skills/test-e2e/SKILL.md`
- Reference: `frontend/src/App.tsx:131-161`

**Interfaces:**
- Consumes: injected SMS code `888888` for `15312909181`.
- Produces: authenticated Playwright session and screenshots/DOM baselines for every Project 800 page.

- [ ] **Step 1: Inject the verification code**

Run the exact Redis injection command from `test-e2e/SKILL.md` and require output `OK`. Stop if injection fails.

- [ ] **Step 2: Log in through Playwright**

Navigate to `https://bit.yisuitec.com`; if the session is not authenticated, enter the pre-injected phone/code without clicking “获取验证码”.

- [ ] **Step 3: Sweep baseline pages**

Visit and capture:

```text
/projects
/project/800
/project/800/replay
/project/800/worktree
/project/800/files
```

For each page record URL, title, visible Agent labels, console errors/warnings, failed requests, DOM item counts, and a screenshot.

- [ ] **Step 4: Capture produced-site baseline**

Open the current delivery URL from the project API/UI and record the announcement text, matching element count, document title, HTTP/navigation success, and screenshot.

Expected: one visible frontend-engineer identity, zero raw `Agent-800-*`/`Agent 800-*`/`008-1agent`, and exactly one announcement component.

### Task 3: Execute the next production round (expected Round 12) deterministic User Gate

**Files:**
- Reference: `orchestration/container_orchestrator.py:368-420`
- Reference: `deploy/agent/agent_server/executor.py:368-403`
- Reference: `deploy/agent/agent_server/executor.py:539-576`
- Test: `tests/execution_evidence_test.py`
- Test: `deploy/agent/test_executor_user_gate_preflight.py`

**Interfaces:**
- Consumes: `_confirmation_question_for(requirement_text: str) -> str`, task metadata keys `user_gate_preflight_required` and `user_gate_preflight_question`, sidecar preflight resolver.
- Produces: one confirmed incremental round with no pre-approval writes.

- [ ] **Step 1: Submit one uniquely marked incremental requirement**

Use a unique marker containing the round and timestamp. Require the announcement to be changed to that exact marker and state that implementation must not begin until the user confirms.

- [ ] **Step 2: Start exactly one round**

Complete the existing clarify/team confirmation flow and capture the new round ID and pinned bundle. Do not trigger a second launch action.

- [ ] **Step 3: Verify backend preflight metadata**

Backend monitor must show the first worker task carries `user_gate_preflight_required=true` and a question containing the unique marker.

- [ ] **Step 4: Hold the gate for two minutes**

Do not approve. During the hold, capture project status, pending gate, container task/process state, repository HEAD/worktree, produced-site DOM, and frontend confirmation card.

Expected: `waiting_user`; one request; no Claude Code write execution; no repository or produced-site change.

- [ ] **Step 5: Verify refresh hydration**

Reload `/project/800` and verify the same confirmation request is restored, the lifecycle remains waiting, and no new round appears.

- [ ] **Step 6: Approve once**

After all three observers confirm the unchanged baseline, click the approval once. Capture the request and response, backend transition, and worker resume.

- [ ] **Step 7: Monitor to terminal state**

Poll browser and backend state until terminal. Preserve heartbeats and evidence. Diagnose after 15 minutes of simultaneous frontend/backend silence; do not destroy the container before capture.

- [ ] **Step 8: Judge Phase A**

Pass only when the exact marker appears once, no old duplicate announcement remains, no `confirmation_blocked` result exists, all target requirements pass, and the round terminates successfully.

### Task 4: Diagnose, fix, deploy, and repeat any failing gate

**Files:**
- Modify: only files proven by evidence to cause the failure.
- Test: focused regression test adjacent to each modified subsystem.

**Interfaces:**
- Consumes: failed phase evidence and exact interface definitions read from the current tree.
- Produces: a focused tested fix, deployed production version, and a repeat of the failing phase.

- [ ] **Step 1: Classify the first broken boundary**

Choose exactly one: browser/UI, API/state hydration, task metadata, sidecar preflight, Redis/SSE resume, continuation/work-set, acceptance, scheduling, billing, or produced-site rendering.

- [ ] **Step 2: Reproduce with the narrowest automated test**

Add a failing unit/integration/browser test that demonstrates the observed boundary failure. Run it and preserve the failing output.

- [ ] **Step 3: Implement the minimal evidence-backed fix**

Read every called function/class definition and signature before editing. Do not add fallback behavior that hides a failed contract.

- [ ] **Step 4: Verify locally**

Run the focused regression, adjacent suite, build/type checks for the touched subproject, and `git diff --check`.

- [ ] **Step 5: Deploy the affected subprojects**

Use the repository deploy procedure, restart every owning service (including `hivecore-celery-exec` for round/config changes), and promote a new bundle when orchestrator/sidecar code changes.

- [ ] **Step 6: Repeat the same production phase**

Use a new unique marker and repeat from the baseline step. Continue the loop until the phase passes; do not waive failed criteria.

### Task 5: Execute one controlled ScheduledRound

**Files:**
- Reference: `execution/models.py:2068-2165`
- Reference: `execution/scheduled_rounds.py:46-270`
- Reference: `execution/views.py:708-820`
- Reference: `frontend/src/api/scheduledRounds.ts:15-104`
- Reference: `frontend/src/pages/ProjectShell/stages/deliver/ScheduleCard.tsx`
- Test: `tests/scheduled_rounds_test.py`
- Test: `tests/scheduled_rounds_api_test.py`
- Test: `frontend/src/pages/ProjectShell/stages/deliver/ScheduleCard.test.tsx`

**Interfaces:**
- Consumes: ScheduledRound CRUD API and Beat dispatcher.
- Produces: exactly one provenance-stamped scheduled execution that completes through User Gate.

- [ ] **Step 1: Create a short-interval schedule from the UI**

Use the delivery-stage schedule card and a unique harmless announcement requirement that explicitly needs approval. Record the ScheduledRound UUID and `next_run_at`.

- [ ] **Step 2: Wait for Beat to create one round**

Backend monitor verifies the fired round carries `options.scheduled_round_id` equal to the created schedule and uses the current production bundle.

- [ ] **Step 3: Pause immediately after the first fire**

Controller pauses the schedule through the UI/API and verifies no second round is created.

- [ ] **Step 4: Verify continuation and concurrency**

Confirm the prior delivery is restored and the project has only one non-terminal round.

- [ ] **Step 5: Complete the deterministic gate**

Repeat the two-minute no-write hold, refresh hydration, single approval, resume, terminal delivery, and exact-marker checks from Task 3.

- [ ] **Step 6: Reconcile cost and provenance**

Capture ECI dwell charges, LLM charges, schedule provenance, pause state, and terminal result.

### Task 6: Verify action/world-state acceptance

**Files:**
- Reference: `orchestration/_acceptance.py`
- Reference: `orchestration/container_orchestrator.py`
- Test: `tests/execution_evidence_test.py`

**Interfaces:**
- Consumes: `EXECUTION_EVIDENCE` emitted by the worker and the public delivery URL.
- Produces: a binary world-state verdict backed by an independently repeated probe.

- [ ] **Step 1: Identify the action requirement and evidence record**

Use the scheduled announcement deployment as the action. Capture the structured evidence payload, command, expected text, observed status, and timestamp.

- [ ] **Step 2: Independently repeat the public probe**

From the controller, fetch/open the public delivery URL and verify HTTP success plus the exact unique marker.

- [ ] **Step 3: Compare evidence and actual state**

Evidence analyst checks that the Agent evidence matches the independently observed world state and that failure cannot be averaged into passed.

- [ ] **Step 4: Judge Phase C**

Pass only when the action evidence is structured, externally reproducible, and the binary verdict matches reality.

### Task 7: Complete the frontend all-pages acceptance sweep

**Files:**
- Reference: `frontend/src/App.tsx:131-161`
- Test: `frontend/src/pages/ProjectShell/ProjectShell.test.tsx`
- Test: `frontend/src/pages/ProjectShell/stages/execute/ExecuteStage.test.tsx`
- Test: `frontend/src/pages/ProjectShell/stages/execute/subpages/ReplayPage.test.tsx`
- Test: `frontend/src/pages/ProjectShell/stages/execute/subpages/WorktreePage.test.tsx`
- Test: `frontend/src/pages/ProjectShell/stages/execute/subpages/FilesPage.test.tsx`
- Test: `frontend/src/pages/ProjectShell/stages/deliver/DeliverStage.test.tsx`
- Test: `frontend/src/pages/ProjectShell/stages/deliver/ScheduleCard.test.tsx`

**Interfaces:**
- Consumes: the completed next production round and scheduled-round state.
- Produces: browser evidence that every user-facing project surface renders and behaves correctly.

- [ ] **Step 1: Sweep all routes at desktop viewport**

Visit `/projects`, `/project/800`, `/project/800/replay`, `/project/800/worktree`, and `/project/800/files`, plus all lifecycle tabs/controls visible on `/project/800`.

- [ ] **Step 2: Exercise page-specific interactions**

Expand/collapse replay rounds, play/pause and seek the replay, select worktree files, navigate between files/worktree/replay, open delivery preview, inspect schedule card state, and use browser back navigation.

- [ ] **Step 3: Check identity and duplicate rendering**

Require zero visible raw Agent IDs, one current team member, API unique-record counts equal DOM item counts, and no duplicate announcement/components.

- [ ] **Step 4: Check browser health**

Require zero uncaught console errors, zero React duplicate-key warnings, no failed first-party requests, no broken links, and no blank primary panel.

- [ ] **Step 5: Check a mobile viewport**

Repeat the main project page, confirmation/delivery surface, navigation, and produced-site checks at a representative mobile viewport. Capture screenshots and horizontal-overflow evidence.

- [ ] **Step 6: Run frontend regression suites**

Run the route/component tests listed above, the Agent-name tests, production build, and lint. Any failure returns to Task 4.

### Task 8: Final completion audit

**Files:**
- Reference: `docs/superpowers/specs/2026-07-28-p0-p4-production-closure-e2e-design.md`
- Reference: this plan.

**Interfaces:**
- Consumes: every phase ledger and local/production verification result.
- Produces: requirement-by-requirement completion report and archived evidence paths.

- [ ] **Step 1: Audit every explicit criterion**

For User Gate, ScheduledRound, world-state evidence, page rendering, identity normalization, duplicate prevention, console/network health, desktop/mobile behavior, and regression tests, cite authoritative current evidence.

- [ ] **Step 2: Verify repository and deployment state**

Record final backend/deploy/frontend commits, production backend HEAD, current bundle, service status, and working-tree state. Preserve unrelated user files.

- [ ] **Step 3: Publish the final verdict**

Report passed criteria, defects fixed, production rounds/schedules used, screenshots/log evidence, commands/tests, cost, and any remaining non-goal backlog. Do not claim completion while any required criterion lacks evidence.
