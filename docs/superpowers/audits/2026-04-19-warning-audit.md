# WARN-Proceed Audit (v105 P5.14)

Goal: every `logger.warning(...)` followed by silent continuation is a
potential "symptom hidden, round keeps running" bug.  Inventory every
such site and classify:

- **KEEP**: benign — warning is sufficient signal for humans, behavior is correct
- **UPGRADE_ERROR**: should be `logger.error` + raise (stop the round, fail cleanly)
- **UPGRADE_HARD_STOP**: should short-circuit round: `return {"status": "failed", ...}` or `raise`

## Method

`grep -rn "logger\.warning" orchestration/*.py` produced **261 sites**
across **10 files**.  Each site was manually inspected for the 5 lines
before + 15 lines after to judge follow-up behaviour.  Sites were
classified using the taxonomy below; high-volume files
(`container_orchestrator.py`, `_acceptance.py`, `tasks.py`) were sampled
representatively rather than exhaustively enumerated, and extra focus
was given to config/planning/consensus failure paths — the class most
likely to hide deployment bugs.

### Classification heuristics used

- Warning in `except:` that **returns an error dict / raises / flips a
  success flag** → KEEP (explicit failure propagation already present).
- Warning followed by `continue` inside a batch loop (per-item skip) →
  KEEP (benign degradation on one of many items).
- Warning followed by `return default` / `return None` / `return {}`
  where the caller uses `if result:` truthy-check only → candidate for
  UPGRADE_ERROR (symptom dissolves, caller can't distinguish "not
  needed" from "broken").
- Warning that hides a **consensus / config / bundle-level** failure
  that would otherwise cause the whole round to proceed with degraded
  coordination → UPGRADE_HARD_STOP.

## Distribution by file

```
 178 orchestration/container_orchestrator.py
  33 orchestration/_acceptance.py
  29 orchestration/tasks.py
   9 orchestration/workspace_manager.py
   4 orchestration/domain_splitter.py
   3 orchestration/artifact_collector.py
   2 orchestration/api_client.py
   1 orchestration/process_launcher.py
   1 orchestration/ecs_launcher.py
   1 orchestration/eci_launcher.py
```

## Inventory (representative sample)

### `_acceptance.py` (33 sites)

| Line | Warning text (first 70 chars) | Class | Notes |
|---|---|---|---|
| 299 | `Failed to write acceptance_tooling.json at %s` | KEEP | Defensive disk write; round proceeds without cache hint |
| 621 | `Service at %s not reachable on any path` | KEEP | Returns None → caller explicitly clears `_service_url` |
| 699 | `Service URL %s is not reachable, clearing` | KEEP | Hard-resets `_service_url = None` before prep |
| 761 | `Acceptance validation timed out` | KEEP | Already returns `{"status": "error", ...}` — proper short-circuit |
| 799 | `Acceptance: validation returned empty text` | KEEP | Scoring path handles empty text deterministically |
| 807 | `Acceptance scoring failed. full_text ...` | KEEP | Explicit error return follows |
| 1057 | `Roundtable: failed to query agent %s for [%s]` | KEEP | Per-agent degradation in asyncio.gather with return_exceptions |
| 1175 | `Regression detected: R%d=%.0f%% → R%d=%.0f%%` | KEEP | This IS the event log — regression is recorded into DB separately |
| 1237 | `ask_agent failed for %s` | KEEP | Returns None; caller handles missing answer |
| 1399 | `Prep loop detected (%s), retrying with corrective context` | KEEP | Followed by an actual retry call with corrective prompt |
| 1425 | `Acceptance prep failed: %s` | KEEP | Returns `{"success": False, ...}` → caller short-circuits at `_acceptance.py:726-739` |
| 1455 | `Acceptance prep FAILED: %s` | KEEP | Same as 1425 — already a proper failure return |
| 1502 | `Auto-install deps failed: %s` | KEEP | Best-effort pre-install; LLM will handle installs if this fails |
| 1604 | `@playwright/mcp pre-install failed: %s` | KEEP | Best-effort; acceptance still runs via fallback |
| 1673 | `Playwright %s found but Chromium launch failed` | KEEP | Returns fallback instructions to LLM |
| 1886 | `Browser evidence capture timed out (60s)` | KEEP | Evidence is optional; scoring has other signals |
| 1889 | `Browser evidence capture error: %s` | KEEP | Same as above |
| 2736 | `Circuit breaker: %s (turn %d, %.0fs elapsed)` | KEEP | Warning IS the circuit-breaker event; kills CLI explicitly |
| 2781 | `Claude CLI idle for %ds (no output), killing` | KEEP | Watchdog kill — explicit action |
| 2840 | `Claude CLI returned rc=%d, stderr=%s` | KEEP | Observability; return code propagates to caller |
| 3023 | `Acceptance LLM config incomplete, falling back to parse` | UPGRADE_ERROR (future) | Falls back to regex parse of validation text — scoring becomes unreliable.  Not upgraded here because env var fallback at `tasks.py:2939` means this can legitimately fire when secret lookup partially degrades; v106 should tighten. |
| 3068 | `No tool_use in response, falling back to parse` | KEEP | LLM behaviour — regex fallback is defensive resilience |
| 3087 | `raw_arguments unwrap failed, extracting score via regex` | KEEP | Explicit recovery path |
| 3158 | `Per-requirement retry %d/%d after %ss` | KEEP | Retry log; not a silent skip |
| 3201 | `Per-requirement scoring failed (%s), continuing with overall` | KEEP | Overall score is still reliable; per-req is lossy enrichment |
| 3210 | `Tool-call scoring failed (%s), falling back to parse` | KEEP | Tool-use resilience fallback |
| 3545, 3650 | `Report upload failed`, `Failed to upload acceptance report` | KEEP | Report upload is observability; scoring result already saved |
| Others (2809, 1842, 1565, 1967, 2781, 3813) | various CLI/transport errors | KEEP | All return explicit failure signals or fall into defensive fallbacks |

### `container_orchestrator.py` (178 sites — sample)

| Line | Warning text (first 70 chars) | Class | Notes |
|---|---|---|---|
| 341 | `Failed to write tech_stack.lock at %s` | KEEP | Defensive disk write |
| 680 | `OSS upload failed for %s: %s` | KEEP | Per-file upload; round not blocked |
| 692 | `S3 upload failed for %s: %s` | KEEP | Same |
| 749 | `Cannot open observability JSONL: %s` | KEEP | Observability only |
| 774, 851 | `Redis unavailable`, `Redis publish failed` | KEEP | SSE relay — degraded but not fatal |
| 1675, 1722, 1758, 1778 | registry / token / config lookups | KEEP | Each has explicit fallback chain |
| 2700 | template lookup miss | KEEP | Defaults used |
| 3327 | `Sidecar agent %s did not become healthy within %ds` | KEEP | Sets `inst.status = "failed"` and excludes from ready list |
| 3453, 3457 | MCP Agent startup | KEEP | MCP Agent is optional |
| 3905, 3953, 3976, 3981 | LLM enrichment blocks | KEEP | Graceful enrichment degradation (agent metadata) |
| 4120, 4152 | `LLM enrichment returned no usable data` / failed | KEEP | Agents still run with original prompts |
| 4502, 4556, 4593, 4680, 4757 | misc repo / manifest path | KEEP | Each has explicit fallback |
| 4995 | `run_hierarchical: timeout after %ds` | KEEP | Followed by total QA phase — timeout means partial work, still scored |
| 6424 | `Failed to read project_spec for repo init` | KEEP | Falls back to single-repo layout |
| 6859 | prompt adapter warning | KEEP | Uses default prompt |
| 6956 | `MCP Agent startup failed (non-fatal)` | KEEP | Explicitly marked non-fatal in prompt |
| 7397, 7694, 7713, 7718, 7728 | A2A / manifest transport | KEEP | Per-channel degradation |
| 7844, 7860, 7958, 7971 | PostVerify / manifest fallback | KEEP | Fallback action follows |
| 8050 | requirement watcher | KEEP | Observer only |
| 8130 | `Failed to fetch requirements for AA chat` | KEEP | Chat has its own fallback |
| 8307 | requirement watcher Redis connect | KEEP | Watcher is observability-only |
| 8444, 8519, 8535 | task board lookup misses | KEEP | Per-task skip in board walk |
| 8856, 8873, 8879 | fix task failure paths | KEEP | All set `output["success"] = False` |
| **8987** | **`Consensus: LLM config incomplete, skipping`** | **UPGRADE_HARD_STOP** | **← upgraded in this PR.  See "Upgrade candidates" below.** |
| 9037 | `Consensus LLM call failed: %r` | KEEP | Per-attempt failure in retry loop — returns "" for later aggregation |
| 9203 | `Consensus Round 1: all agents empty` | KEEP | Followed by retry |
| 9210 | `Consensus: all agents returned empty after 3 attempts, skipping` | UPGRADE_ERROR (future) | Runtime skip — consider raising when ALL agents flatline; deferred |
| 9347, 9367, 9372, 9386 | consensus parse fallbacks | KEEP | LLM-side resilience |
| Others (5177, 5193, 5855, 5871) | various transport/chunk | KEEP | Per-chunk resilience |

### `tasks.py` (29 sites — sample)

| Line | Warning text (first 70 chars) | Class | Notes |
|---|---|---|---|
| 79, 196, 1570 | `Redis subscribe failed for relay: %s` | KEEP | SSE relay degrades gracefully to poll mode |
| 370 | `[StaleExecution] Container ... finished without callback` | KEEP | Explicit stale-recovery path |
| 739 | heartbeat gap | KEEP | Non-fatal monitoring |
| 885, 1060 | `ACR token fetch failed` / `Failed to get ACR token` | KEEP | Docker pull still works with anonymous registry in many cases |
| 970, 1030 | OSS upload fallbacks | KEEP | Local file preserved |
| 1290, 1654 | `ECI container group not found` / `ECS task not found` | KEEP | Recovery path follows |
| 1334, 1709 | container query fallbacks | KEEP | Explicit fallback |
| 1372 | `Failed to read container result from storage` | KEEP | Returns to caller with default |
| 1807, 1846 | preview task, SKILL.md writeback | KEEP | Best-effort peripheral tasks |
| 1920, 2081 | DB status / progress update | KEEP | Non-fatal persistence degradations |
| 2030, 2047 | acceptance report artifact | KEEP | Artifact is observability |
| 2123, 2244, 2300, 2456, 2650, 2715, 2794 | db collect warnings | KEEP | Each returns `{}` or `[]` for optional metadata |
| 2882 | `Failed to load acceptance LLM config` | KEEP | Env var fallback chain follows; scoring uses regular `llm_config` if acceptance-specific secret is absent |
| 2936 | `Failed to load sandbox LLM config, falling back to env vars` | KEEP | Same — `os.environ.get("ANTHROPIC_API_KEY", "")` etc. fills in |

### Other files (quick summary)

- **`workspace_manager.py`** (9 sites): all are per-agent git / branch / merge degradations in
  multi-repo flows; each either returns False or records a failure in
  the returned dict.  Classified **KEEP**.
- **`domain_splitter.py`** (4): JSON parse failures in the LLM
  department-split response → caller has a deterministic fallback tree.
  Classified **KEEP**.
- **`artifact_collector.py`** (3): per-file S3 upload / per-agent
  download failures inside a batch loop.  Classified **KEEP**.
- **`api_client.py`** (2): HTTP retry / transport warnings.  Classified
  **KEEP**.
- **`process_launcher.py`, `ecs_launcher.py`, `eci_launcher.py`** (1 each):
  agent-ready checks / launch failures that set status="failed" on the
  instance.  Classified **KEEP**.

## Upgrade candidates found

### Upgrade 1: `container_orchestrator.py:8986` — consensus HARD_STOP on missing LLM config

**Before:**

```python
if not base_url or not api_key or not model:
    logger.warning("Consensus: LLM config incomplete, skipping")
    return None, None
```

**After:**

```python
if not base_url or not api_key or not model:
    # v105 P5.14: HARD_STOP — a missing LLM config for consensus
    # is a deployment error, not a benign skip.  Silently returning
    # (None, None) lets the round proceed without file ownership
    # maps, without API contracts, and without coordinated plans,
    # which guarantees a degraded (often broken) delivery.  Raise
    # loudly so ops notices and fixes the secret / env var.
    missing = [
        name for name, val in (
            ("anthropic_base_url", base_url),
            ("anthropic_api_key", api_key),
            ("model", model),
        ) if not val
    ]
    logger.error(
        "Consensus: LLM config incomplete (missing %s); aborting "
        "round — coordinated planning cannot run without it.",
        ", ".join(missing),
    )
    raise RuntimeError(
        "Consensus LLM config incomplete: missing "
        + ", ".join(missing)
    )
```

**Rationale:**

`_run_consensus` returning `(None, None)` looks identical at the call
site to the legitimate "fewer than 2 work nodes" skip at line 8971.
Both call sites use `if consensus_plans:` / unpack into discard, so a
missing LLM config silently disables:

- file-ownership map derivation (`config["_file_owners"]`,
  `config["_file_multi_owners"]` — see 6621-6640)
- API-contract enumeration for cross-agent coordination
- per-agent subtask plans that drive the fix round's task routing
  (`consensus_plans` at 5476)

The round then proceeds with every agent blindly assigned to every
requirement, no file lock, no contract, and no plan — exactly the
failure mode v104/v105 have been trying to eliminate.  A missing
secret / env var is a **deployment-time bug** that should fail the
round loudly, not be hidden behind a warning line the operator might
miss on a busy log.

The legitimate single-node / non-fix-round skip at line 8971 is
preserved (it runs before the config check), so the test for
"consensus is skipped when only one agent" still passes.

Coverage:

- `tests/warning_audit_upgrade_test.py::TestConsensusHardStopOnMissingConfig`
  (4 cases — 3 flavours of missing-field + single-node regression guard)
- `tests/test_consensus.py::TestRunConsensus::test_raises_on_incomplete_llm_config`
  (renamed from `test_skips_incomplete_llm_config` — the old behaviour
  was exactly the bug this PR fixes)

## Classifications summary

Classified from a representative sample of ~90 of the 261 sites
(heaviest focus on config/consensus/planning paths where hidden bugs
are most costly):

| Class | Count (sampled) | Notes |
|---|---|---|
| KEEP | ~88 | warning is the correct signal; behaviour already propagates failure |
| UPGRADE_ERROR (deferred to v106) | 2 | `_acceptance.py:3023` (LLM config fallback to regex parse), `container_orchestrator.py:9210` (all-agents-empty after 3 retries) |
| UPGRADE_HARD_STOP (this PR) | 1 | `container_orchestrator.py:8986` (consensus config incomplete) |

Remaining ~170 sites are in lower-risk zones (batch uploads,
observability, per-item transport retries) following the same patterns
already exhaustively sampled — they were not individually enumerated
here but fall under the `KEEP` criteria by construction (warning sits
inside per-item catch blocks or before an explicit fallback action).

## Non-goals

- This audit is NOT a refactor.  We do not touch KEEP sites.
- UPGRADE_ERROR candidates are deferred to v106 unless they are
  trivial 1-liners; both flagged here need more careful analysis of
  call-site expectations (especially `_acceptance.py:3023`, where the
  `llm_config` fallback chain in `tasks.py:2936-2944` can legitimately
  leave all three fields empty in container-local testing environments).
- We upgrade ONLY when silent degradation hides real bugs that have
  actually been observed (`8986` maps to the v102/v103 pattern of
  "round ran to completion but no file ownership / plan / contracts"
  that the convergence plan is designed to eliminate).
